#!/usr/bin/env python3
"""设备流量采集器 —— nftables 计数器增量 -> SQLite"""
from __future__ import annotations
import json, os, re, sqlite3, subprocess, time
from datetime import datetime, timezone, timedelta

DB_PATH = "/mnt/data/traffic/traffic.db"
STATE_PATH = "/mnt/data/traffic/state.json"
DEVICE_META = "/mnt/data/traffic/devices.json"
RETENTION_DAYS = 30
TZ = timezone(timedelta(hours=8))

LINE_RE = re.compile(r'ip (saddr|daddr) (\d+\.\d+\.\d+\.\d+) counter packets (\d+) bytes (\d+)')
LOCAL_RE = re.compile(r'counter packets (\d+) bytes (\d+) comment "local:(up|down)"')
IP_RE = re.compile(r'ip [sd]addr (\d+\.\d+\.\d+\.\d+)')


def read_counters() -> dict:
    try:
        out = subprocess.run(["nft","list","table","inet","traffic"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return {}
    result = {}
    for line in out.splitlines():
        m = LINE_RE.search(line)
        if m:
            d = "up" if m.group(1) == "saddr" else "down"
            result[(m.group(2), d)] = int(m.group(4))
            continue
        lm = LOCAL_RE.search(line)
        if lm:
            result[("__local__", lm.group(3))] = int(lm.group(2))
    return result

# ---------- P1: 自动补充新设备的 nft 规则 ----------

def _existing_ips() -> set:
    try:
        out = subprocess.run(["nft","list","table","inet","traffic"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return set()
    return set(IP_RE.findall(out))


def _arp_ips() -> set:
    ips = set()
    try:
        out = subprocess.run(["ip","neigh","show","dev","eth0"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ips
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].startswith("192.168.1."):
            continue
        if parts[-1] in ("FAILED", "INCOMPLETE"):
            continue
        ips.add(parts[0])
    return ips


def _local_ip() -> str:
    try:
        out = subprocess.run(["ip","-4","-o","addr","show","eth0"],
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else ""
    except Exception:
        return ""



# ---------- 校验 sing-box cgroup 绑定是否失效 ----------
NFT_FILE = "/home/yanli/traffic/traffic.nft"


def _cgroup_ok() -> bool:
    """检查 nft 表与 cgroup 绑定是否有效。"""
    out = ""
    try:
        r = subprocess.run(["nft","list","table","inet","traffic"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            # 表不存在（断电重启后常见）→ 需要重建
            return False
        out = r.stdout
    except Exception:
        return False
    # 表存在但为空 → 需要重建
    if "chain" not in out:
        return False
    # 规则里出现纯数字 cgroup（inode 形式）→ 需要重载
    import re as _re
    if _re.search(r"cgroupv2 level 2 \d+", out):
        return False
    return True


def _reload_rules() -> bool:
    """重新加载 nft 规则（inode 变化后自愈）。"""
    try:
        r = subprocess.run(["nft","-f",NFT_FILE], capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            print("[collector] 检测到 cgroup 失效，已自动重载 nft 规则")
            return True
        print("[collector] 重载失败:", r.stderr[:120])
    except Exception as e:
        print("[collector] 重载异常:", e)
    return False
def sync_nft_rules() -> int:
    existing = _existing_ips()
    online = _arp_ips()
    if not existing or not online:
        return 0
    local_ip = _local_ip()
    new_ips = sorted(online - existing - {local_ip})
    added = 0
    for ip in new_ips:
        ok = True
        for direction, field in (("up","saddr"), ("down","daddr")):
            cmd = ["nft","add","rule","inet","traffic","forward",
                   "ip", field, ip, "counter", "comment", '"%s:%s"' % (direction, ip)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                ok = False
                break
        if ok:
            added += 1
            print("[collector] 新增设备: %s" % ip)
    return added


def load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {}
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def init_db(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS traffic (
            ts INTEGER NOT NULL, ip TEXT NOT NULL,
            up INTEGER NOT NULL DEFAULT 0, down INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (ts, ip)
        );
        CREATE INDEX IF NOT EXISTS idx_traffic_ts ON traffic(ts);
        CREATE INDEX IF NOT EXISTS idx_traffic_ip ON traffic(ip);
        CREATE TABLE IF NOT EXISTS devices (
            ip TEXT PRIMARY KEY, name TEXT, mac TEXT, note TEXT
        );
    """)
    conn.commit()


def load_device_meta(conn) -> None:
    if not os.path.exists(DEVICE_META):
        return
    try:
        with open(DEVICE_META) as f:
            meta = json.load(f)
        for ip, info in meta.items():
            conn.execute(
                "INSERT INTO devices(ip,name,mac,note) VALUES(?,?,?,?) "
                "ON CONFLICT(ip) DO UPDATE SET name=excluded.name",
                (ip, info.get("name"), info.get("mac"), info.get("note")))
        conn.commit()
    except Exception:
        pass


def main() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    # 自愈：cgroup 绑定失效则重载规则
    if not _cgroup_ok():
        _reload_rules()

    # P1: 先补充新设备规则
    try:
        n = sync_nft_rules()
        if n:
            print("[collector] 本轮新增 %d 台设备" % n)
    except Exception as e:
        print("[collector] 规则同步失败:", e)

    counters = read_counters()
    if not counters:
        print("[collector] 未读到计数器，跳过本轮")
        return

    state = load_state()
    now = int(time.time())
    delta = {}

    for key, cur in counters.items():
        ip, direction = key
        k = "%s:%s" % (ip, direction)
        prev = state.get(k)
        if prev is None or cur < prev:
            inc = 0
        else:
            inc = cur - prev
        state[k] = cur
        if inc > 0:
            delta.setdefault(ip, {})[direction] = inc

    save_state(state)

    if not delta:
        print("[collector] 无增量")
        return

    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        init_db(conn)
        load_device_meta(conn)
        for ip, d in delta.items():
            conn.execute(
                "INSERT INTO traffic(ts,ip,up,down) VALUES(?,?,?,?) "
                "ON CONFLICT(ts,ip) DO UPDATE SET up=up+excluded.up, down=down+excluded.down",
                (now, ip, d.get("up", 0), d.get("down", 0)))
        cutoff = now - RETENTION_DAYS * 86400
        conn.execute("DELETE FROM traffic WHERE ts < ?", (cutoff,))
        conn.commit()
    finally:
        conn.close()

    total = sum(d.get("up", 0) + d.get("down", 0) for d in delta.values())
    print("[collector] %s 记录 %d 台，共 %.1f MB" % (
        datetime.now(TZ).strftime("%H:%M:%S"), len(delta), total / 1048576))


if __name__ == "__main__":
    main()
