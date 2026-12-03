# 流量统计面板

按设备统计网络流量的轻量监控面板，为旁路由场景设计。基于 nftables 内核计数，不抓包、不代理，对转发性能零影响。

<img width="1994" height="1428" alt="面板截图" src="https://github.com/user-attachments/assets/5a8620f8-0d80-4f6f-81e0-369a51e1bdff" />

## 特性

- **零性能开销** — 计数在 nftables 内核态完成，不经过用户态
- **按设备统计** — 精确到每个内网 IP 的上下行字节数
- **自动发现设备** — 从 ARP 表识别新设备并自动补充计数规则
- **排除代理干扰** — 用 cgroup 匹配排除 sing-box 转发的重复计数
- **服务端降采样** — 按时间跨度自适应聚合，30 天视图仍只需 18ms
- **单设备趋势** — 点击表格行切换趋势图，每行附迷你曲线
- **轻量** — 前端 27KB 单文件，无外部依赖；服务内存约 11MB

## 架构

```
┌─────────────────────────────────────────┐
│ nftables (内核态)                        │
│   forward 链  → 按 IP 统计转发流量        │
│   output/input → 排除 sing-box，统计本机  │
└──────────────┬──────────────────────────┘
               │ 每 15 秒读取计数器
┌──────────────▼──────────────────────────┐
│ collector.py                             │
│   增量累加 → SQLite（30 天滚动）          │
│   cgroup 失效自愈                        │
└──────────────┬──────────────────────────┘
               │
┌──────────────▼──────────────────────────┐
│ server.py (端口 8092)                    │
│   /api/summary /series /sparklines       │
│   /api/heatmap /rate                     │
└──────────────┬──────────────────────────┘
               │
        index.html (SVG 渲染)
```

## 数据流说明

`forward` 链统计设备间转发流量，这是准确的。

`output` 链有个陷阱：**sing-box 是用户态代理，转发时会重新建立连接**，这些包从 N1 本机发出，会被 `output` 链二次计数。如果不排除，N1 会显示占用一半以上的流量。

解决方案是用 `jump + return` 按 cgroup 分离：

```nft
chain out_chk {
    socket cgroupv2 level 2 "system.slice/sing-box.service" counter comment "sb:up"
    socket cgroupv2 level 2 "system.slice/sing-box.service" return
    counter comment "local:up"
}
```

> **注意**：`socket cgroupv2` 不支持 `!=` 运算符，只能用 `jump + return` 实现排除。

> **另一个陷阱**：nft 加载时会把 cgroup 路径解析为 inode 号。sing-box 重启后 inode 变化，规则就失配了。因此 `collector.py` 每轮都会检测规则中是否出现纯数字 inode，发现失配自动重载。


## 部署

### 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Linux（内核 ≥ 5.x，支持 nftables cgroupv2） |
| nftables | v1.0+ |
| Python | 3.8+（仅标准库，无第三方依赖） |
| 目录权限 | 需要 root 加载 nft 规则 |

### 安装

```bash
# 1. 放到任意位置，例如家目录
git clone <仓库地址> ~/traffic
cd ~/traffic

# 2. 修改路径（如果不用默认值）
vim collector.py   # 调整 DB_PATH / NFT_FILE
vim server.py      # 调整监听端口

# 3. 按实际网段调整 nft 规则
vim traffic.nft    # 修改 192.168.1.x 为你的网段

# 4. 加载计数规则
sudo nft -f traffic.nft

# 5. 部署 systemd 服务
sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now traffic-nft traffic-collector.timer traffic-web
```

### systemd 单元

| 文件 | 作用 |
|---|---|
| `traffic-nft.service` | 开机加载 nft 计数规则 |
| `traffic-collector.timer` | 每 15 秒触发一次采集 |
| `traffic-collector.service` | 采集器（oneshot） |
| `traffic-web.service` | Web 服务，监听 8092 |

### 反向代理（可选）

```nginx
server {
    listen 80;
    server_name traffic.example.lan;

    location / {
        proxy_pass http://127.0.0.1:8092;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

## 配置项

### collector.py

| 常量 | 默认值 | 说明 |
|---|---|---|
| `DB_PATH` | `/mnt/data/traffic/traffic.db` | SQLite 数据库路径 |
| `STATE_PATH` | `/mnt/data/traffic/state.json` | 计数器基线（重启容错） |
| `NFT_FILE` | `<脚本目录>/traffic.nft` | 规则文件，自愈时重载 |
| `RETENTION_DAYS` | `30` | 数据保留天数 |

### 设备名称来源

优先级从高到低：

1. `devices` 表里手工填写的名称
2. AdGuardHome 的客户端配置（`/opt/adguardhome/conf/AdGuardHome.yaml`）
3. 缓存文件 `/mnt/data/traffic/adg_names.json`
4. 显示 IP 地址

改设备名只需在 AdGuardHome 里改，5 分钟内自动同步。


## API

服务监听 `8092`，全部返回 JSON。

| 端点 | 参数 | 说明 |
|---|---|---|
| `/api/summary` | `hours` 或 `range` | 各设备流量汇总 |
| `/api/series` | `hours` / `range` / `ip` | 趋势曲线（服务端降采样） |
| `/api/sparklines` | `hours` / `range` | 所有设备的迷你曲线（一次返回） |
| `/api/heatmap` | `days` / `ip` | 周几 × 小时的流量热力图 |
| `/api/rate` | 无 | 实时速率（12 次快照滑动窗口） |

### 时间范围参数

两种写法二选一：

| 写法 | 含义 |
|---|---|
| `range=today` | 今天 00:00 到现在 |
| `range=week` | 本周一 00:00 到现在 |
| `hours=1` | 过去 1 小时（滚动） |

### 降采样规则

`/api/series` 按跨度自动选择时间桶：

| 跨度 | 桶大小 | 返回点数 |
|---|---|---|
| ≤ 1 小时 | 15 秒 | ~96 |
| ≤ 6 小时 | 1 分钟 | ~340 |
| ≤ 24 小时 | 2 分钟 | ~200 |
| ≤ 7 天 | 15 分钟 | ~30 |
| > 7 天 | 1 小时 | ~8 |

聚合在 SQL 层完成（`GROUP BY ts / bucket`），30 天视图响应稳定在 18ms。

## 数据库结构

```sql
CREATE TABLE traffic (
    ts   INTEGER NOT NULL,   -- Unix 时间戳
    ip   TEXT    NOT NULL,   -- 设备 IP，本机为 '__local__'
    up   INTEGER NOT NULL,   -- 上行字节
    down INTEGER NOT NULL,   -- 下行字节
    PRIMARY KEY (ts, ip)
);

CREATE TABLE devices (
    ip   TEXT PRIMARY KEY,
    name TEXT,               -- 手工指定名称，优先级最高
    mac  TEXT,
    note TEXT
);
```

存储估算：15 秒采集 × 10 台设备 ≈ 每天 5600 行，30 天约 130MB。


## 前端说明

单文件 `index.html`，无外部依赖，图表用 SVG 手绘。

### 界面组成

| 区域 | 说明 |
|---|---|
| 汇总卡片 | 在线设备数、下载/上传总量、当前速率 |
| 双环形图 | 下载与上传分别按设备占比，低流量合并为「其他」 |
| 趋势图 | 平滑曲线 + 光晕 + 十字准线，支持悬停查看数值 |
| 设备表格 | 各设备流量明细，含迷你曲线与真实百分比 |
| 热力图 | 周几 × 小时的使用规律 |

### 交互

- **时间切换** — 今天 / 本周 / 1h / 6h / 24h / 7d / 30d
- **单设备趋势** — 点击表格行切换为该设备，再点恢复全部
- **悬停提示** — 趋势图和饼图支持查看精确数值

### 配色规则

- **下载固定蓝色** `#38bdf8`，**上传固定橙色** `#fb923c`
- 设备颜色按首次出现顺序分配，保证同屏不撞色
- 下载与上传两张饼图共用同一映射，颜色一致

## 故障排查

### N1 本机流量异常偏高

现象：本机占比超过 10%。

原因：sing-box 重启后 cgroup inode 变化，规则失配。

检查：

```bash
# 规则中出现纯数字 inode 说明已失配
sudo nft list chain inet traffic in_chk
```

修复：采集器会自动检测并重载，也可手动执行：

```bash
sudo nft -f ~/traffic/traffic.nft
```

### 页面显示「index.html 缺失」

`server.py` 的 `HTML_PATH` 找不到文件。检查该常量指向是否正确。

### 数据中断

```bash
systemctl status traffic-collector.timer
journalctl -u traffic-collector --since '-10min'
```

### 清理历史脏数据

```bash
sqlite3 /mnt/data/traffic/traffic.db "DELETE FROM traffic WHERE ip='__local__' AND ts < <时间戳>;"
```

同时需清理 `state.json` 中的 `__local__` 基线，否则下次采集会算出巨大增量。

## 设计取舍

**为什么不用 ntopng？** 内存占用 160MB 且界面陈旧，N1 只有 1.8GB 内存。

**为什么不用 Prometheus + Grafana？** 需要 300~500MB 内存，且没有 swap 兜底，OOM 会连带杀掉路由。

**为什么用 SQLite 而不是时序数据库？** 数据量小（每天 5600 行），SQLite 足以支撑，且零运维。

**为什么用 SVG 而不是 Canvas？** 声明式动画、滤镜、事件绑定都更简单，且缩放不模糊。

## 许可证

MIT
