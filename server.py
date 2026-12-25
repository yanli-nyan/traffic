#!/usr/bin/env python3
"""设备流量查询服务 —— 提供 API 和前端页面。

端口 8092，通过 nginx 反代到 traffic.n1.lan
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

DB_PATH = "/mnt/data/traffic/traffic.db"
_summary_cache = {}
SUMMARY_TTL = 120
HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
TZ = timezone(timedelta(hours=8))

# 设备名来源：优先从 AdGuard Home 配置同步，其次用本地映射
ADG_YAML = "/opt/adguardhome/conf/AdGuardHome.yaml"
ADG_CACHE = "/mnt/data/traffic/adg_names.json"
ADG_NAMES_TTL = 300   # 5 分钟刷新一次
_adg_cache = {"ts": 0, "map": {}}


def _parse_adg_clients() -> dict:
    """从 AdGuardHome.yaml 解析 persistent clients 的 name/ids 映射。"""
    import re
    try:
        with open(ADG_YAML, encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return {}

    m = re.search(r"^  persistent:\n((?:    .*\n|      .*\n|        .*\n)*)", text, re.M)
    if not m:
        return {}

    result = {}
    cur_name = None
    in_ids = False
    for line in m.group(1).splitlines():
        s = line.strip()
        if s.startswith("- safe_search:"):
            cur_name = None
            in_ids = False
        elif s.startswith("name:"):
            cur_name = s.split(":", 1)[1].strip()
        elif s.startswith("ids:"):
            in_ids = True
        elif in_ids and s.startswith("- 192.168."):
            ip = s.lstrip("- ").strip()
            if cur_name and ip not in result:
                result[ip] = cur_name
        elif in_ids and s and not s.startswith("-"):
            in_ids = False
    return result


def get_device_names() -> dict:
    now = time.time()
    if now - _adg_cache["ts"] < ADG_NAMES_TTL and _adg_cache["map"]:
        return _adg_cache["map"]

    names = {}
    # 1) ADG 实时配置
    try:
        names.update(_parse_adg_clients())
    except Exception:
        pass
    # 2) 落盘缓存兜底
    if not names and os.path.exists(ADG_CACHE):
        try:
            with open(ADG_CACHE) as f:
                names = json.load(f)
        except Exception:
            pass
    else:
        try:
            os.makedirs(os.path.dirname(ADG_CACHE), exist_ok=True)
            with open(ADG_CACHE, "w") as f:
                json.dump(names, f, ensure_ascii=False)
        except Exception:
            pass

    # 3) 数据库里的手填名优先级最高
    try:
        rows = query_db("SELECT ip, name FROM devices WHERE name IS NOT NULL AND name != ''")
        for r in rows:
            names[r["ip"]] = r["name"]
    except Exception:
        pass

    names["__local__"] = "Phicomm-N1"

    _adg_cache["ts"] = now
    _adg_cache["map"] = names
    return names


def _today_start() -> int:
    now = datetime.now(TZ)
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _week_start() -> int:
    """本周一 00:00 的时间戳。"""
    now = datetime.now(TZ)
    start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())

def _month_start() -> int:
    now = datetime.now(TZ)
    return int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())


def query_db(sql: str, args: tuple = ()) -> list:
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()





_rate_hist = []
_RATE_WINDOW = 12
_RATE_MIN_SPAN = 3.0


def _snap() -> dict:
    import re as _re
    try:
        out = subprocess.run(["nft","list","table","inet","traffic"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return {}
    r = {}
    pat = _re.compile(r'ip (saddr|daddr) (\d+\.\d+\.\d+\.\d+) counter packets \d+ bytes (\d+)')
    lpat = _re.compile(r'counter packets \d+ bytes (\d+) comment "local:(up|down)"')
    for line in out.splitlines():
        m = pat.search(line)
        if m:
            d = "up" if m.group(1) == "saddr" else "down"
            r[(m.group(2), d)] = int(m.group(3))
            continue
        lm = lpat.search(line)
        if lm:
            r[("__local__", lm.group(2))] = int(lm.group(1))
    return r


def live_rate() -> dict:
    now = time.time()
    cur = _snap()
    if not cur:
        return {}
    _rate_hist.append((now, cur))
    while len(_rate_hist) > _RATE_WINDOW:
        _rate_hist.pop(0)
    if len(_rate_hist) < 2:
        return {}
    t0, base = _rate_hist[0]
    span = now - t0
    if span < _RATE_MIN_SPAN:
        for t_old, snap_old in _rate_hist:
            if now - t_old >= _RATE_MIN_SPAN:
                t0, base, span = t_old, snap_old, now - t_old
                break
        else:
            return {}
    rates = {}
    for k, v in cur.items():
        prev = base.get(k, v)
        inc = max(0, v - prev)
        ip, d = k
        rates.setdefault(ip, {})[d + "_rate"] = int(inc / span)
    return rates


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _html(self, text: str) -> None:
        data = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlsplit(self.path)
        qs = parse_qs(u.query)

        if u.path == "/":
            try:
                with open(HTML_PATH, encoding="utf-8") as f:
                    self._html(f.read())
            except Exception:
                self._html("<h1>index.html 缺失</h1>")
            return

        if u.path == "/api/summary":
            rng = qs.get("range", [""])[0]
            hours = 0
            if rng == "today":
                since = _today_start()
            elif rng == "week":
                since = _week_start()
            elif rng == "month":
                since = _month_start()
            else:
                hours = int(qs.get("hours", ["24"])[0])
                since = int(time.time()) - hours * 3600

            ck = "%s:%d" % (rng, hours)
            hit = _summary_cache.get(ck)
            if hit and time.time() - hit["ts"] < SUMMARY_TTL:
                self._json(hit["data"])
                return
            rows = query_db(
                "SELECT ip, SUM(up) AS up, SUM(down) AS down "
                "FROM traffic WHERE ts >= ? GROUP BY ip ORDER BY (SUM(up)+SUM(down)) DESC",
                (since,),
            )
            names = get_device_names()
            for r in rows:
                r["name"] = names.get(r["ip"], "")
            payload = {"hours": hours, "devices": rows}
            _summary_cache[ck] = {"ts": time.time(), "data": payload}
            self._json(payload)
            return

        if u.path == "/api/series":
            rng = qs.get("range", [""])[0]
            ip = qs.get("ip", [""])[0]
            now = int(time.time())
            if rng == "today":
                since = _today_start()
                hours = max(1, (now - since) // 3600)
            elif rng == "week":
                since = _week_start()
                hours = max(1, (now - since) // 3600)
            else:
                hours = int(qs.get("hours", ["24"])[0])
                since = now - hours * 3600

            # 服务端降采样：按跨度选择时间桶大小
            if hours <= 1:
                bucket = 15
            elif hours <= 6:
                bucket = 60
            elif hours <= 24:
                bucket = 120
            elif hours <= 168:
                bucket = 900
            else:
                bucket = 3600

            if ip:
                rows = query_db(
                    "SELECT (ts / ?) * ? AS ts, SUM(up) AS up, SUM(down) AS down "
                    "FROM traffic WHERE ts >= ? AND ip = ? GROUP BY ts / ? ORDER BY ts",
                    (bucket, bucket, since, ip, bucket),
                )
            else:
                rows = query_db(
                    "SELECT (ts / ?) * ? AS ts, SUM(up) AS up, SUM(down) AS down "
                    "FROM traffic WHERE ts >= ? GROUP BY ts / ? ORDER BY ts",
                    (bucket, bucket, since, bucket),
                )
            self._json({"hours": hours, "ip": ip, "bucket": bucket, "points": rows})
            return
        if u.path == "/api/heatmap":
            # 按小时聚合：过去 N 天，每天 24 小时
            days = int(qs.get("days", ["30"])[0])
            ip = qs.get("ip", [""])[0]
            since = int(time.time()) - days * 86400

            if ip:
                rows = query_db(
                    "SELECT ts, up, down FROM traffic WHERE ts >= ? AND ip = ?",
                    (since, ip))
            else:
                rows = query_db(
                    "SELECT ts, up, down FROM traffic WHERE ts >= ?", (since,))

            # 聚合成 [weekday][hour] 二维数组
            grid = [[0] * 24 for _ in range(7)]
            for r in rows:
                dt = datetime.fromtimestamp(r["ts"], TZ)
                wd = dt.weekday()          # 0=周一
                hr = dt.hour
                grid[wd][hr] += (r["up"] or 0) + (r["down"] or 0)

            self._json({"days": days, "ip": ip, "grid": grid})
            return

        if u.path == "/api/sparklines":
            hours = int(qs.get("hours", ["24"])[0])
            now = int(time.time())
            since = now - hours * 3600
            # 迷你曲线用固定 60 点，减少数据量
            span = max(60, hours * 3600)
            bucket = max(15, span // 60)
            rows = query_db(
                "SELECT ip, (ts / ?) * ? AS ts, SUM(up) AS up, SUM(down) AS down "
                "FROM traffic WHERE ts >= ? GROUP BY ip, ts / ? ORDER BY ts",
                (bucket, bucket, since, bucket),
            )
            out = {}
            for r in rows:
                out.setdefault(r["ip"], []).append(
                    [r["ts"], (r["up"] or 0) + (r["down"] or 0)])
            self._json({"hours": hours, "bucket": bucket, "series": out})
            return
        if u.path == "/api/rate":
            self._json({"rates": live_rate()})
            return

        self.send_error(404)


def _warm_summary():
    """后台预热 summary 缓存：避免缓存过期后的首次请求长时间等待。"""
    import threading

    def loop():
        while True:
            try:
                for rng, hours, since in (
                    ("today", 0, _today_start()),
                    ("week", 0, _week_start()),
                    ("", 24, int(time.time()) - 24 * 3600),
                ):
                    rows = query_db(
                        "SELECT ip, SUM(up) AS up, SUM(down) AS down "
                        "FROM traffic WHERE ts >= ? GROUP BY ip ORDER BY (SUM(up)+SUM(down)) DESC",
                        (since,),
                    )
                    names = get_device_names()
                    for r in rows:
                        r["name"] = names.get(r["ip"], "")
                    payload = {"hours": hours, "devices": rows}
                    _summary_cache["%s:%d" % (rng, hours)] = {"ts": time.time(), "data": payload}
            except Exception:
                pass
            time.sleep(45)

    threading.Thread(target=loop, daemon=True).start()


def run():
    _warm_summary()
    ThreadingHTTPServer(("0.0.0.0", 8092), Handler).serve_forever()


if __name__ == "__main__":
    run()
