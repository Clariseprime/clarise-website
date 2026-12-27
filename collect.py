#!/usr/bin/env python3
"""Cluster panel collector v2 — runs ON the 大甜心 entry machine.
Fully server-side: no Muse-side pusher needed.
- entry: local /proc stats + service/port checks
- exit: SSH over internal net with the panel key (uptime/load/mem/disk/sing-box)
- 大冰块: SSH with the panel key (uptime/load/mem/disk)
- 大宝贝: multi-port TCP reachability (frozen machine — zero changes made to it)
- 运营机: heartbeat file daxueba.json that the box uploads itself via WebDAV
- 大机灵: static profile (ephemeral by nature)
- relay: latest messages from /srv/relay/messages.json
- muse_tasks: tasks.json synced by Muse only when its schedules/todos change
Writes /srv/webdav/panel/status.json atomically. Never raises.
"""
import json
import re
import socket
import subprocess
import time
from pathlib import Path

PANEL = Path("/srv/webdav/panel")
OUT = PANEL / "status.json"
HISTORY = PANEL / "history.json"
HIST_INTERVAL = 300   # one history sample every 5 minutes
HIST_MAX = 4032       # 14 d of 5-minute samples (namefix1 附带：第 23 项本周 vs 上周对比的前置，14 天保留期；hist2: 范围切换 6h/24h/7d)
EVENTS = PANEL / "events.json"
EVENTS_MAX = 200      # 事件时间线最多保留 200 条（ev1：异常告警 + 事件时间线）
EVENTS_FOLD_WINDOW = 1800  # ev2：同一节点 30 分钟内反复掉线/恢复，折叠成一条（带 ×N）
PLANNED_GAP = 600     # ev2：采集停摆超过 10 分钟 + 入口机刚重启 = 计划内重启
PLANNED_UPTIME = 900  # 入口机 uptime 小于 15 分钟才算刚重启
LOGS = PANEL / "logs.json"
LOGS_WINDOW_MIN = 30  # log1：日志摘要窗口——最近 30 分钟
LOGS_MAX_LINES = 10   # log1：每服务最多留 10 条报错行
LOGS_MAX_CHARS = 220  # log1：每行最多显示 220 字
LOG_SERVICES = (      # log1：面板内直接看日志摘要的三项服务；
    # svcrestart1（路线图第 29 项「服务一键自愈」）：加上面板 TLS 门，
    # 日志区四项服务齐了——relay / 面板采集 / 面板 TLS 门都能一键重启，
    # sing-box 是 VPN 核心，永远不在重启之列
    ("relay", "relay.service", "传话筒 relay"),
    ("panel-collect", "panel-collect.service", "面板采集"),
    ("panel-tls", "panel-tls.service", "面板 TLS 门"),
    ("sing-box", "sing-box.service", "sing-box 节点"),
)
LOG_ERROR_RE = re.compile(
    r"error|failed|failure|traceback|exception|fatal|critical|"
    r"refused|denied|timeout|segfault|panic", re.I)
# log1：已知无害的噪音，过滤掉、只计数不展示——sing-box 的 ERROR
# 行几乎全是入站连接拒绝：面板自己的 TCP 探针（127.0.0.1）与外网
# 扫描器没带 REALITY 握手 / 密码不对 / 垃圾 TLS 握手撞端口，被 inbound
# 正确拒绝——安全机制在工作，不是故障。2 小时实测：165 条 ERROR 全是
# 这类拒绝，零条是真正的服务故障（启动/配置/监听/出站错误不会带
# 'process connection from'，仍会正常进报错）。不滤掉的话 sing-box
# 永远是红的，主人很快就学会无视整个日志区——狼来了。
# access2 巡视附带：客户端主动断流 'canceled by remote with error
# code 0'（对端正常关闭连接，错误码 0 = NO_ERROR）同样是噪音——
# 2 小时实测 63 条非入站 ERROR 全是这一句，零条真故障；晚高峰主人
# 用 VPN 时半小时约 10 条，不滤的话日志区天天报 sing-box 有错。
# 真故障（拨号失败/握手失败/出站错误）不带这两句，仍会正常进报错。
LOG_BENIGN = {"sing-box": ("process connection from",
                           "canceled by remote with error code 0")}
# sing-box 的日志自带 ANSI 颜色码（journalctl -o cat 里可见），short-unix
# 下通常已剥掉；这里再剥一遍，防万一残留的转义码污染面板。
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# scan1（路线图第 8 项「入站拒绝聚合告警」）：sing-box 的入站拒绝现在
# 只计数、不算报错；但同一外网 IP 短时间内反复撞端口（REALITY 探针/
# 密码错误/垃圾 TLS 握手）就是扫描/爆破的苗头。采集器在读日志的同一
# 趟里聚合：同一公网 IP 在 5 分钟内被拒 ≥5 次即记为疑似扫描，写
# rejects.json 供面板在日志区顶部提示。127.0.0.1 是面板自己的端口
# 探测（30 分钟约 40 次），内网/回环地址一律排除，否则面板会天天
# 报警说自己在扫描自己。实测：203.0.113.50 一度 5 分钟 19 次、
# 203.0.113.60 一度 5 分钟 18 次——阈值 5 能抓住真扫描，又不会把
# 零星探针（1–2 次）当成事。
REJECTS = PANEL / "rejects.json"
REJECT_BURST_MIN = 5   # 滚动窗口：5 分钟
REJECT_BURST_N = 5     # 同一 IP 5 分钟内被拒 ≥5 次 = 疑似扫描
REJECTS_MAX = 10       # 面板上最多列 10 个疑似 IP
_REJECT_LINE_RE = re.compile(
    r"process connection from ([0-9a-fA-F:.]+):\d+: (.*)$")
# qual1（路线图第 7 项「出口质量主动探测」）：出口机到外网的真实质量——
# 面板以前只看内网延迟与机器负载，出口到 Google/YouTube/X/Cloudflare
# 通不通、慢不慢是盲区。采集器每 ~5 分钟从出口机（VPN 流量实际走的
# 出口）并行 curl 四个目标，记进 history 画趋势线；连续失败记事件、
# 告警条点名、诊断报告带可疑点。ok = 拿到任何 HTTP 响应（X 对无登录
# curl 也会回 200；403 同样算通——只证明路是活的）；拿不到响应才算不通。
QUALITY_TARGETS = (("google", "https://www.google.com/"),
                   ("youtube", "https://www.youtube.com/"),
                   ("x", "https://x.com/"),
                   ("cloudflare", "https://www.cloudflare.com/"))
QUALITY_LABELS = {"google": "Google", "youtube": "YouTube",
                  "x": "X", "cloudflare": "Cloudflare"}
QUALITY = PANEL / "quality.json"
QUALITY_INTERVAL = 240  # 最多每 4 分钟探一次（60 秒 timer 下约 4–5 分钟一采，与 history 采样同频）
QUALITY_TIMEOUT = 8     # 单个目标 curl 最多等 8 秒；四目标并行，总耗时约等于最慢的一个
QUALITY_PROBE_CMD = (
    "for spec in google=https://www.google.com/ youtube=https://www.youtube.com/ "
    "x=https://x.com/ cloudflare=https://www.cloudflare.com/; do "
    "n=${spec%%=*}; u=${spec#*=}; "
    "(c=$(curl -s -o /dev/null -w '%{http_code} %{time_total}' --max-time 8 \"$u\" 2>/dev/null); "
    "echo \"$n $c\") & done; wait"
)
RELAY_MSGS = Path("/srv/relay/messages.json")
# traffic1（路线图第 13 项「入口/出口机流量趋势」）：面板只看负载/内存/
# 延迟，流量（每机进出多少字节、哪个方向在跑）是盲区——主人想知道
# "线在跑多少量"、晚高峰是不是流量顶满了，只能凭感觉。采集器每趟读
# 入口机与出口机公网口 ens7 的 /proc/net/dev（只计外网口，进/出分开），
# 按两次采样的差值算速率（B/s），记进 history 画趋势线；周报加本周总
# 流量；流量突然归零记事件、进可疑点。ens8 是内网口（入口机↔出口机
# 中继），不计——同一份字节会数两遍，且主人问的是公网口的量。
# 计数器重启会清零：差值变负时这趟速率算 None、只重定基线，不断线。
TRAFFIC = PANEL / "traffic.json"
TRAFFIC_PREV = PANEL / "traffic_prev.json"
TRAFFIC_IFACE = "ens7"
TRAFFIC_MIN_GAP = 10    # 两次采样间隔小于 10 秒不算速率（bkreal1 同款）
TRAFFIC_MAX_GAP = 900   # 间隔超过 15 分钟不算（采集停摆过，速率失真）
TRAFFIC_ZERO_STREAK = 15  # 连续 15 趟（约 15 分钟）进出都是 0 才算归零
TRAFFIC_HISTORY_MAX_AGE = 300  # history 采样只取 5 分钟内的速率
# weekly2（路线图第 11 项「每周健康简报」第 2 步：多周对比）：采集器每周汇总一次
# （其实每趟都重算，文件小、计算便宜，汇总永远新鲜），写 weekly.json
# 供面板「📊 每周健康简报」区展示：各机平均/最高负载与内存、掉线次数
# 与时长、出口质量均值与不通次数、扫描 IP Top 3、上周摘要。只读汇总，
# 不动采集频率与事件逻辑；周期按自然周（周一 00:00 北京时间）算。
# 扫描波次另存 weekly_scans.json：同一 IP 的疑似扫描按波次累计（见
# _scan_episodes_update），history 只留 7 天，跨周的往周摘要靠上一份
# weekly.json 的 weeks 列表接着（最多留最近 4 周），prev 仍指向最新
# 一周，不留就丢了。
WEEKLY = PANEL / "weekly.json"
WEEKLY_SCANS = PANEL / "weekly_scans.json"
SCAN_EPISODE_GAP = 2100  # 同一 IP 的疑似扫描波次：上波 last_ts 起 35 分钟内再出现算同一波（30 分钟滚动窗口滑动 + 60 秒采集间隔的容差）；超过则记新的一波
SSH_KEY = "/root/.ssh/panel_ed25519"
REMOTE_CMD = (
    "awk 'BEGIN{"
    "getline u < \"/proc/uptime\"; split(u,a,\" \"); up=int(a[1]);"
    "getline l < \"/proc/loadavg\"; split(l,b,\" \"); ld=b[1];"
    "while((getline line < \"/proc/meminfo\")>0){ split(line,c,\":\"); v=c[2]; gsub(/[ \t]/,\"\",v);"
    " if(c[1]==\"MemTotal\") t=v+0; if(c[1]==\"MemAvailable\") av=v+0 }"
    "mem=(t>0)? sprintf(\"%.1f\", 100*(1-av/t)) : \"null\";"
    "\"df -P / | tail -1\" | getline df; split(df,e,\" \"); gsub(/%/,\"\",e[5]);"
    "printf \"{\\\"uptime_s\\\": %d, \\\"load1\\\": %s, \\\"mem_used_pct\\\": %s, \\\"disk_used_pct\\\": %s}\", up, ld, mem, e[5]"
    "}'"
)


# bkreal1（路线图第 12 项「大冰块真实用量」）：沙箱内 /proc 与磁盘看到的
# 是宿主机数值（负载 15+、磁盘 89% 看着吓人，实为整台宿主机水平）。实测
# 2026-11-29：沙箱是 cgroup v2，/sys/fs/cgroup 就是本沙箱自己的 cgroup——
# memory.max 4724461568（≈4.4 GiB，与 Altare 4 GiB 配额一致）、cpu.max
# 125000 100000（= 1.25 核，与 125% CPU 配额一致）、memory.current 是本
# 沙箱自己的实时用量。CPU 用量用 cpu.stat usage_usec 两次采样之差除以
# 采集间隔算（核数），上一采样存在 bingkuai_cpu_prev.json。磁盘没有真实
# 值：/ 是宿主机 overlay（985G/89%），/home/container 挂载点在沙箱内不
# 可见、du 也只能数到镜像层——磁盘继续用宿主机数值，面板上明确标注，
# 不硬编。命令永远输出 4 行（读不到的行给 MISSING）。
BK_REAL_CMD = (
    "for f in /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.max "
    "/sys/fs/cgroup/cpu.max; do cat \"$f\" 2>/dev/null || echo MISSING; done; "
    "awk '/^usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat 2>/dev/null || echo MISSING"
)
BK_CPU_PREV = PANEL / "bingkuai_cpu_prev.json"


def tcp(host, port, timeout=4):
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {"ok": True, "ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return {"ok": False, "ms": None, "err": type(e).__name__}


def ping(host, timeout=3):
    try:
        r = subprocess.run(["ping", "-c", "1", "-W", str(timeout), host],
                           capture_output=True, text=True, timeout=timeout + 2)
        if r.returncode == 0:
            for part in r.stdout.split():
                if part.startswith("time="):
                    return {"ok": True, "ms": float(part[5:])}
            return {"ok": True, "ms": None}
        return {"ok": False, "ms": None}
    except Exception:
        return {"ok": False, "ms": None}


def quality_probe():
    """Probe exit-to-internet quality from the EXIT machine (the egress VPN
    traffic actually takes): 4 parallel curls via the panel SSH key.
    Returns {"ts": now, "targets": {name: {"ok": bool, "ms": int|None}}}
    with all 4 targets present (a missing/unparseable line = failed, never
    silently dropped). None on SSH failure — the caller keeps the previous
    quality.json, so a dead exit never looks like 'all targets down'.
    Never raises."""
    now = int(time.time())
    targets = {name: {"ok": False, "ms": None} for name, _ in QUALITY_TARGETS}
    try:
        r = subprocess.run(
            ["ssh", "-i", SSH_KEY, "-p", "37629", "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
             "root@10.0.0.2", QUALITY_PROBE_CMD],
            capture_output=True, text=True, timeout=30)
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) != 3 or parts[0] not in targets:
                continue
            code, secs = parts[1], parts[2]
            try:
                ms = int(round(float(secs) * 1000))
            except (TypeError, ValueError):
                ms = None
            # any HTTP response (even 403/5xx) proves the path is alive;
            # 000 = curl got nothing (timeout / DNS fail / refused)
            targets[parts[0]] = {"ok": code.isdigit() and code != "000",
                                 "ms": ms if code.isdigit() and code != "000" else None}
    except Exception:
        return None
    return {"ts": now, "targets": targets}


def svc_active(name):
    try:
        r = subprocess.run(["systemctl", "is-active", name],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:
        return None


def ssh_stats(host, port, extra_svc=None):
    """Read-only stats from a peer via the panel SSH key."""
    try:
        r = subprocess.run(
            ["ssh", "-i", SSH_KEY, "-p", str(port), "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
             f"root@{host}", REMOTE_CMD + (f"; systemctl is-active {extra_svc}" if extra_svc else "")],
            capture_output=True, text=True, timeout=25)
        raw = r.stdout
        start, end = raw.find("{"), raw.rfind("}")
        d = json.loads(raw[start:end + 1]) if start >= 0 and end > start else {}
        if not isinstance(d, dict) or not d:
            # Remote command printed no usable stats (shell error text, or
            # an empty {}): the peer is NOT ok. Without this, a peer whose
            # stats command failed read as online in status.json with every
            # number blank.
            return {"ok": False, "err": "no_stats"}
        if extra_svc:
            d["svc"] = "active" in raw[end + 1:]
        d["ok"] = True
        return d
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def bingkuai_real():
    """Real sandbox usage for 大冰块 from its own cgroup v2 (bkreal1).
    Returns {"mem_used_pct": float, "mem_quota_gib": float|None,
    "cpu_cores": float|None, "cpu_quota_cores": float|None} or None when
    the cgroup files are unreadable (then main() keeps the old host-level
    numbers with the old note — never crash, never invent). cpu_cores is
    the usage_usec delta over the wall-clock gap since the previous run
    (kept in BK_CPU_PREV); the first run after deploy, or a gap outside
    10–900 s, yields None for CPU this run only — real memory is still
    returned. Never raises."""
    try:
        r = subprocess.run(
            ["ssh", "-i", SSH_KEY, "-p", "32815", "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
             "root@your-host.example.com", BK_REAL_CMD],
            capture_output=True, text=True, timeout=25)
        lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        if len(lines) < 4:
            return None
        mem_cur = _fnum(lines[0])
        mem_max = None if lines[1] in ("max", "MISSING") else _fnum(lines[1])
        quota = period = None
        parts = lines[2].split()
        if len(parts) == 2:
            quota = None if parts[0] in ("max", "MISSING") else _fnum(parts[0])
            period = _fnum(parts[1])
        usage = None if lines[3] == "MISSING" else _fnum(lines[3])
        if mem_cur is None or mem_max is None or mem_max <= 0:
            return None
        out = {
            "mem_used_pct": round(100 * mem_cur / mem_max, 1),
            "mem_quota_gib": round(mem_max / (1024 ** 3), 1),
            "cpu_cores": None,
            "cpu_quota_cores": (round(quota / period, 2)
                                if quota is not None and period else None),
        }
        now = int(time.time())
        try:
            prev = read_json(BK_CPU_PREV)
            if (isinstance(prev, dict) and usage is not None
                    and _fnum(prev.get("usage_usec")) is not None):
                gap = now - _epoch(prev.get("ts"))
                if 10 <= gap <= 900:
                    cores = (usage - _fnum(prev["usage_usec"])) / 1e6 / gap
                    if 0 <= cores <= 99:
                        out["cpu_cores"] = round(cores, 2)
            if usage is not None:
                tmp = BK_CPU_PREV.with_suffix(".tmp")
                tmp.write_text(json.dumps({"usage_usec": usage, "ts": now}))
                tmp.replace(BK_CPU_PREV)
        except Exception:
            pass
        return out
    except Exception:
        return None


def _parse_netdev(text):
    """Parse /proc/net/dev text -> {iface: (rx_bytes, tx_bytes)}.
    Never raises; garbage lines are skipped. rx = first field after the
    colon, tx = ninth field (see `man 5 proc` / /proc/net/dev header)."""
    out = {}
    try:
        for line in (text or "").splitlines():
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            parts = rest.split()
            if len(parts) < 9:
                continue
            try:
                out[iface.strip()] = (int(parts[0]), int(parts[8]))
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    return out


def _read_entry_netdev():
    try:
        with open("/proc/net/dev") as f:
            return _parse_netdev(f.read())
    except Exception:
        return {}


def _read_exit_netdev():
    """Read /proc/net/dev from the EXIT machine via the panel SSH key.
    None on SSH failure — the caller keeps the previous traffic.json,
    so a dead exit never looks like 'zero traffic'."""
    try:
        r = subprocess.run(
            ["ssh", "-i", SSH_KEY, "-p", "37629", "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
             "root@10.0.0.2", "cat /proc/net/dev"],
            capture_output=True, text=True, timeout=25)
        return _parse_netdev(r.stdout)
    except Exception:
        return None


def traffic_collect():
    """Measure public-interface traffic rates for entry + exit (traffic1).
    Returns {"ts": now, "entry": {"rx_bps": int|None, "tx_bps": int|None,
    "zero_streak": int, "zero": bool}, "exit": {...}} and writes it
    atomically to traffic.json (the history sampler and the panel read
    this file; the fresh-collect path reads it too, never re-probes).
    zero = sustained zero traffic: this machine is up but moved 0 bytes
    in both directions for TRAFFIC_ZERO_STREAK consecutive runs (~15 min).
    Rates are None when the counters can't be read or just reset (reboot)
    — that run re-baselines only, never a negative rate, never a fake
    zero. An unknown run resets the streak to 0: 'zero' must mean 'we
    positively measured 0 for 15 runs in a row', never 'we stopped
    looking'. Never raises."""
    now = int(time.time())
    try:
        prev = read_json(TRAFFIC_PREV)
        prev = prev if isinstance(prev, dict) else {}
        prev_ts = _epoch(prev.get("ts"))
        gap = now - prev_ts if prev_ts else None
        entry_dev = _read_entry_netdev()
        exit_dev = _read_exit_netdev()
        counters = {}
        for key, dev in (("entry", entry_dev), ("exit", exit_dev)):
            counters[key] = dev.get(TRAFFIC_IFACE) if isinstance(dev, dict) else None
        # write the new baseline first (always — even a reset run
        # re-baselines, so the NEXT run can measure again)
        try:
            base = {"ts": now}
            for key in ("entry", "exit"):
                if counters.get(key) is not None:
                    base[key] = {"rx": counters[key][0], "tx": counters[key][1]}
            tmp = TRAFFIC_PREV.with_suffix(".tmp")
            tmp.write_text(json.dumps(base, ensure_ascii=False))
            tmp.replace(TRAFFIC_PREV)
        except Exception:
            pass
        old = read_json(TRAFFIC)
        old = old if isinstance(old, dict) else {}
        old_ts = _epoch(old.get("ts"))
        out = {"ts": now}
        for key in ("entry", "exit"):
            rates = {"rx_bps": None, "tx_bps": None}
            cur = counters.get(key)
            prev_c = prev.get(key) if isinstance(prev.get(key), dict) else None
            if (cur is not None and prev_c is not None and gap is not None
                    and TRAFFIC_MIN_GAP <= gap <= TRAFFIC_MAX_GAP):
                prx, ptx = _fnum(prev_c.get("rx")), _fnum(prev_c.get("tx"))
                if prx is not None and ptx is not None:
                    drx, dtx = cur[0] - prx, cur[1] - ptx
                    if drx >= 0 and dtx >= 0:
                        rates = {"rx_bps": int(drx // gap),
                                 "tx_bps": int(dtx // gap)}
            prev_streak = 0
            if (isinstance(old.get(key), dict) and old_ts
                    and now - old_ts <= TRAFFIC_MAX_GAP):
                prev_streak = _epoch(old[key].get("zero_streak"))
            rx, tx = rates["rx_bps"], rates["tx_bps"]
            if rx is None or tx is None:
                streak = 0
            elif rx == 0 and tx == 0:
                streak = prev_streak + 1
            else:
                streak = 0
            out[key] = {"rx_bps": rx, "tx_bps": tx,
                        "zero_streak": streak,
                        "zero": streak >= TRAFFIC_ZERO_STREAK}
        try:
            tmp = TRAFFIC.with_suffix(".tmp")
            tmp.write_text(json.dumps(out, ensure_ascii=False))
            tmp.replace(TRAFFIC)
        except Exception:
            pass
        return out
    except Exception:
        return None


def entry_stats():
    d = {}
    try:
        import os
        d["hostname"] = socket.gethostname()
        with open("/proc/uptime") as f:
            d["uptime_s"] = int(float(f.read().split()[0]))
        with open("/proc/loadavg") as f:
            parts = f.read().split()
            d["load"] = [float(parts[0]), float(parts[1]), float(parts[2])]
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k.strip()] = int(v.split()[0])
        total = mem.get("MemTotal", 0)
        avail = mem.get("MemAvailable", 0)
        d["mem_total_mb"] = total // 1024
        d["mem_used_pct"] = round(100 * (1 - avail / total), 1) if total else None
        st = os.statvfs("/")
        d["disk_total_gb"] = round(st.f_blocks * st.f_frsize / 1e9, 1)
        d["disk_used_pct"] = round(100 * (1 - st.f_bavail / st.f_blocks), 1) if st.f_blocks else None
        d["cpu"] = os.cpu_count()
    except Exception:
        pass
    return d


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return None


def _epoch(v):
    """Coerce an epoch-ish value to int; None/str/garbage -> 0, never raises.

    daxueba.json / tasks.json are hand-written or heartbeat files — one null
    or mistyped timestamp must not take down the whole collector (main() has
    no try/except, so a crash here means status.json is never rewritten and
    the backup snapshot goes stale). Same helper as panel_api.py (sms13)."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def main():
    now = int(time.time())
    # ev1: 上一趟 status.json 是判断「状态变了没有」的基准——先读出来，
    # 再写新的；读不到（首跑/文件坏）就只当基线，不产生事件。
    prev = read_json(OUT)
    data = {"generated_at": now, "entry": entry_stats()}
    data["entry"]["services"] = {
        "sing-box 节点": svc_active("sing-box.service"),
        "订阅 sub": svc_active("sub-server.service"),
        "WebDAV": svc_active("webdav.service"),
        "传话筒 relay": svc_active("relay.service"),
        "面板采集": svc_active("panel-collect.timer"),
    }
    data["entry"]["ports"] = {
        "25682 订阅": tcp("127.0.0.1", 25682, 2)["ok"],
        "25883 WebDAV": tcp("127.0.0.1", 25883, 2)["ok"],
        "25884 传话筒": tcp("127.0.0.1", 25884, 2)["ok"],
        "443 节点": tcp("127.0.0.1", 443, 2)["ok"],
    }
    # exit: SSH deep stats + internal ping
    ex = ssh_stats("10.0.0.2", 37629, extra_svc="sing-box")
    ex["ping_internal"] = ping("10.0.0.2")
    ex["inbound_internal"] = tcp("10.0.0.2", 10443, 3)
    data["exit"] = ex
    # 大冰块 SSH deep stats
    data["bingkuai"] = ssh_stats("your-host.example.com", 32815)
    # bkreal1：cgroup 读得到就把负载/内存换成沙箱自己的真实值（宿主机数值
    # 退到 host_* 附注，趋势线从此画真实 CPU 核数与真实内存）；读不到
    # （cgroup 不可见/SSH 失败）就保持旧的宿主机数值与旧文案，不谎报。
    bk = data["bingkuai"]
    if isinstance(bk, dict) and bk.get("ok"):
        real = bingkuai_real()
        if isinstance(real, dict) and real.get("mem_used_pct") is not None:
            bk["host_load1"] = bk.get("load1")
            bk["host_mem_used_pct"] = bk.get("mem_used_pct")
            bk["host_disk_used_pct"] = bk.get("disk_used_pct")
            bk["mem_used_pct"] = real["mem_used_pct"]
            bk["mem_quota_gib"] = real.get("mem_quota_gib")
            bk["cpu_cores"] = real.get("cpu_cores")
            bk["cpu_quota_cores"] = real.get("cpu_quota_cores")
            bk["load1"] = real.get("cpu_cores")
            bk["real"] = True
    # 大宝贝 multi-port TCP (frozen: no changes to that machine, ever)
    data["baobei"] = {
        "ssh": tcp("203.0.113.10", 22, 5),
        "vless_443": tcp("203.0.113.10", 443, 5),
        "anytls_2096": tcp("203.0.113.10", 2096, 5),
        "sub_25682": tcp("203.0.113.10", 25682, 5),
    }
    # PPFlight LIFT M3（2026-12-24 老大令加入探针）：TCP 版同大宝贝，
    # 只探 SSH 端口在线/延迟，不往那台机器装任何东西、不写公钥。
    data["ppflight"] = {"ssh": tcp("203.0.113.40", 22, 5)}
    # 运营机 self-heartbeat
    hb = read_json(PANEL / "daxueba.json")
    if isinstance(hb, dict):
        hb["age_s"] = now - _epoch(hb.get("ts"))
    else:
        hb = None
    data["daxueba"] = hb
    # 出口质量探测：最多每 4 分钟探一次，平时直接读上次的 quality.json
    # （探一次要 SSH 上出口机跑 4 个并行 curl，60 秒一趟没必要每趟都探）。
    # 探失败（出口机掉线等）保留旧文件——旧文件带 age_s，面板据此写
    # 「探测过期」，绝不把「探不到」谎报成「全不通」。
    q = read_json(QUALITY)
    if not isinstance(q, dict) or now - _epoch(q.get("ts")) >= QUALITY_INTERVAL:
        try:
            fresh = quality_probe()
        except Exception:
            fresh = None
        if isinstance(fresh, dict):
            q = fresh
            try:
                tmpq = QUALITY.with_suffix(".tmp")
                tmpq.write_text(json.dumps(q, ensure_ascii=False))
                tmpq.replace(QUALITY)
            except Exception:
                pass
    if isinstance(q, dict):
        q["age_s"] = now - _epoch(q.get("ts"))
        data["quality"] = q
    else:
        data["quality"] = None
    # 流量趋势（traffic1，路线图第 13 项）：每趟读入口机与出口机公网口
    # ens7 的 /proc/net/dev 算速率，写 traffic.json；history 采样与面板
    # 都读这份文件，不再重探。探失败保留旧文件——旧文件带 age_s，面板
    # 据此写「流量过期」，绝不把「读不到」谎报成「流量为 0」。
    try:
        tr = traffic_collect()
    except Exception:
        tr = None
    if isinstance(tr, dict):
        tr["age_s"] = now - _epoch(tr.get("ts"))
        data["traffic"] = tr
    else:
        old_tr = read_json(TRAFFIC)
        if isinstance(old_tr, dict):
            old_tr["age_s"] = now - _epoch(old_tr.get("ts"))
            data["traffic"] = old_tr
        else:
            data["traffic"] = None
    # relay
    try:
        msgs = json.loads(RELAY_MSGS.read_text())
        data["relay"] = {
            "total": len(msgs),
            "unread_muse": sum(1 for m in msgs if m.get("to") == "muse" and not m.get("read")),
            "unread_cue": sum(1 for m in msgs if m.get("to") == "cue" and not m.get("read")),
            "latest": [
                {"id": m.get("id"), "ts_epoch": m.get("ts_epoch"), "from": m.get("from"),
                 "to": m.get("to"), "read": bool(m.get("read")),
                 "text": str(m.get("text") or "")[:600]}
                for m in msgs[-15:]
            ],
        }
    except Exception as e:
        data["relay"] = {"error": type(e).__name__}
    # Muse tasks (change-driven sync by Muse, not a timer)
    tasks = read_json(PANEL / "tasks.json")
    if isinstance(tasks, dict):
        tasks["age_s"] = now - _epoch(tasks.get("synced_at"))
    else:
        tasks = None
    data["muse_tasks"] = tasks
    PANEL.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(OUT)
    print("wrote", OUT, "at", now)
    # 事件时间线：拿上一趟 status.json 的健康签名和这一趟比对，只在
    # 跃迁时记事件（掉线/恢复、心跳过期/恢复、端口丢/回、服务启停），
    # 同一状态持续多久都不重复记。失败永不影响本趟与下一趟采集。
    events_append(prev, data)
    # 历史趋势采样：每 5 分钟记一个点，面板据此画 7 天内走势。
    # 放在 status.json 写完之后、包在自己的 try/except 里——采样失败
    # 绝不能影响本趟采集与下一趟 timer。
    history_append(data)
    # 服务日志摘要：relay / 面板采集 / sing-box 最近 30 分钟的报错行，
    # 面板直接看，不用 SSH 上 journalctl。同样包在自己的 try/except
    # 里，日志读失败绝不能影响本趟采集与下一趟 timer。
    logs_collect()
    # 每周健康简报：本周汇总写 weekly.json，面板「📊 每周健康简报」区
    # 展示。同样包在自己的 try/except 里，汇总失败绝不能影响本趟采集
    # 与下一趟 timer。
    weekly_collect()


def _fnum(v):
    """Coerce a metric to float; None / garbage -> None, never raises."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _sample(data):
    """One compact history sample from a collect() result. Missing values
    stay None (a gap on the chart), never 0 — 0 would be a lie on a trend
    line. Keys are short to keep the 7 d file small (~420 KB max)."""
    def vals(d, disk_key="disk_used_pct"):
        if not isinstance(d, dict):
            return None
        if isinstance(d.get("load"), list) and d["load"]:
            ld = _fnum(d["load"][0])
        else:
            ld = _fnum(d.get("load1"))
        return {"l": ld, "m": _fnum(d.get("mem_used_pct")),
                "d": _fnum(d.get(disk_key))}

    def live(d):
        # SSH peers: only sample when the peer actually answered with stats
        return vals(d) if isinstance(d, dict) and d.get("ok") else None

    s = {"ts": _epoch(data.get("generated_at"))}
    e = data.get("entry")
    s["entry"] = vals(e) if isinstance(e, dict) and (e.get("load") or e.get("load1") is not None) else None
    s["exit"] = live(data.get("exit"))
    if s["exit"] is not None:
        p = (data.get("exit") or {}).get("ping_internal")
        s["exit"]["ping"] = _fnum(p.get("ms")) if isinstance(p, dict) else None
    s["bingkuai"] = live(data.get("bingkuai"))
    # bkreal1：真实值采样打 r 标记——周报据此诚实写「几成点是真实用量」，
    # 老采样没标记，缺省就是宿主机数值，不用猜。
    if (s["bingkuai"] is not None and isinstance(data.get("bingkuai"), dict)
            and data["bingkuai"].get("real")):
        s["bingkuai"]["r"] = 1
    hb = data.get("daxueba")
    # 运营机心跳过期（>900 s）时不采旧值，留空缺——过期心跳的数字是旧数
    s["daxueba"] = (vals(hb, "data_disk_used_pct") if isinstance(hb, dict)
                    and _epoch(hb.get("age_s")) <= 900 else None)
    bb = data.get("baobei")
    if isinstance(bb, dict) and bb:
        oks = [v for v in bb.values() if isinstance(v, dict)]
        s["baobei"] = {"ok": sum(1 for v in oks if v.get("ok")), "n": len(oks)}
    else:
        s["baobei"] = None
    pp = data.get("ppflight")
    if isinstance(pp, dict) and pp:
        oks = [v for v in pp.values() if isinstance(v, dict)]
        s["ppflight"] = {"ok": sum(1 for v in oks if v.get("ok")), "n": len(oks)}
    else:
        s["ppflight"] = None
    # 出口质量：只有探测新鲜（<=900 秒）且出口机在线时才采样——过期探测
    # 的数字是旧数，出口机掉线时更探不到，两种情况都留空缺、不画假线。
    # 有 q 键 = 这趟探过；某目标为 None = 探过但不通（与「没探」区分开）。
    q = data.get("quality")
    if (isinstance(q, dict) and _epoch(q.get("age_s")) <= 900
            and isinstance(data.get("exit"), dict) and data["exit"].get("ok")
            and isinstance(q.get("targets"), dict)):
        s["q"] = {}
        for name, _url in QUALITY_TARGETS:
            v = q["targets"].get(name)
            ms = _fnum(v.get("ms")) if isinstance(v, dict) else None
            s["q"][name] = (int(round(ms)) if (isinstance(v, dict) and v.get("ok")
                                               and ms is not None) else None)
    # 流量：速率新鲜（<=300 秒）且机器在线时才采样——过期速率是旧数，
    # 机器掉线时更读不到，两种情况都留空缺、不画假线。0 是真值（那 5
    # 分钟确实没流量），与「没采到」区分开。入口机是采集器本机，采到
    # 速率即在线；出口机须 ssh_stats 判 ok。
    tr = data.get("traffic")
    if isinstance(tr, dict) and _epoch(tr.get("age_s")) <= TRAFFIC_HISTORY_MAX_AGE:
        t = {}
        for key in ("entry", "exit"):
            node = tr.get(key)
            peer_ok = (True if key == "entry" else
                       (isinstance(data.get("exit"), dict)
                        and data["exit"].get("ok")))
            if (isinstance(node, dict) and node.get("rx_bps") is not None
                    and node.get("tx_bps") is not None and peer_ok):
                t[key] = {"in": int(node["rx_bps"]), "out": int(node["tx_bps"])}
        if t:
            s["t"] = t
    return s


def _health_signature(data):
    """One compact health signature from a collect() result, for event
    detection: only the dimensions the panel already measures, nothing new
    to probe. None = unknown (no baseline / no data) — unknown never
    generates an event, only a known -> known change does."""
    if not isinstance(data, dict):
        return None
    sig = {}
    for key in ("exit", "bingkuai"):
        v = data.get(key)
        sig[key] = v.get("ok") if isinstance(v, dict) else None
    bb = data.get("baobei")
    if isinstance(bb, dict) and bb:
        oks = [v for v in bb.values() if isinstance(v, dict)]
        sig["baobei"] = (sum(1 for v in oks if v.get("ok")), len(oks)) if oks else None
    else:
        sig["baobei"] = None
    pp = data.get("ppflight")
    if isinstance(pp, dict) and pp:
        oks = [v for v in pp.values() if isinstance(v, dict)]
        sig["ppflight"] = (sum(1 for v in oks if v.get("ok")), len(oks)) if oks else None
    else:
        sig["ppflight"] = None
    hb = data.get("daxueba")
    if not isinstance(hb, dict):
        sig["daxueba"] = "missing"
    elif _epoch(hb.get("age_s")) > 900:
        sig["daxueba"] = "stale"
    else:
        sig["daxueba"] = "ok"
    svcs = data.get("entry").get("services") if isinstance(data.get("entry"), dict) else None
    sig["services"] = dict(svcs) if isinstance(svcs, dict) else None
    # 出口质量：探测过期、出口机掉线、目标表缺失都算未知（None）——未知
    # 不产生事件；出口机掉线已有自己的事件，不再叠加质量事件。
    q = data.get("quality")
    ex = data.get("exit")
    if (isinstance(q, dict) and _epoch(q.get("age_s")) <= 900
            and isinstance(q.get("targets"), dict) and q["targets"]
            and not (isinstance(ex, dict) and ex.get("ok") is False)):
        sig["quality"] = {name: (bool(v.get("ok")) if isinstance(v, dict) else None)
                          for name, v in q["targets"].items()}
    else:
        sig["quality"] = None
    # 流量归零（traffic1）：机器在线、速率已知、且 zero 持续 15 分钟才
    # 算 zero；未知（机器掉线/读不到/速率过期）绝不产生事件。机器掉线
    # 已有自己的事件，不再叠加流量事件。
    tr = data.get("traffic")
    sig["traffic"] = {}
    for key in ("entry", "exit"):
        node = tr.get(key) if isinstance(tr, dict) else None
        peer_ok = (True if key == "entry" else
                   (isinstance(data.get(key), dict) and data[key].get("ok") is True))
        if (not peer_ok or not isinstance(node, dict)
                or node.get("rx_bps") is None or node.get("tx_bps") is None
                or _epoch(tr.get("age_s")) > TRAFFIC_HISTORY_MAX_AGE):
            sig["traffic"][key] = None
        elif node.get("zero"):
            sig["traffic"][key] = "zero"
        else:
            sig["traffic"][key] = "ok"
    return sig


def _fold_into(events, cand):
    """Try to fold a down/up event into an earlier same node+kind event
    when the node flapped within EVENTS_FOLD_WINDOW (down -> up -> down
    again). The earlier event's count grows and its ts moves to the latest
    occurrence, so the timeline shows one line '出口机掉线 ×3' instead of
    three identical lines. Returns True when folded (cand consumed).
    Only folds when the node really flipped in between (an intervening
    event for that node exists) — a repeated record of the same outage
    is a collector bug, not flapping, and must stay visible. Planned
    markers (kind info) never fold."""
    if cand.get("kind") not in ("down", "up"):
        return False
    # 出口质量事件不折叠：同一 node 下是四个不同目标，Google 不通和
    # YouTube 不通折成一条「×2」会把第二个目标吞掉（折叠只认 node+kind，
    # 不认 text）；质量事件本来就只在跃迁时记，不会刷屏。
    if cand.get("node") == "quality":
        return False
    # 流量事件不折叠：同一 node 下是入口机与出口机两台机器，入口机归零
    # 和出口机归零折成一条「×2」会把另一台吞掉；流量事件只在跃迁时记，
    # 不会刷屏。
    if cand.get("node") == "traffic":
        return False
    now = _epoch(cand.get("ts"))
    node = cand.get("node")
    # most recent same node+kind event (list is ts-ascending; use position,
    # not ts comparison, so same-second runs still see the intervening flip)
    idx = None
    for i in range(len(events) - 1, -1, -1):
        if events[i].get("node") == node and events[i].get("kind") == cand.get("kind"):
            idx = i
            break
    if idx is None:
        return False
    target = events[idx]
    if now - _epoch(target.get("ts")) > EVENTS_FOLD_WINDOW:
        return False
    if not any(e.get("node") == node for e in events[idx + 1:]):
        return False
    prev_count = _epoch(target.get("count"))
    target["count"] = prev_count + 1 if prev_count > 0 else 2
    target["ts"] = now
    return True


def events_append(prev_data, data):
    """Detect health transitions (prev status.json vs this run) and append
    events to events.json (atomic, capped at EVENTS_MAX). Never raises —
    an events failure must not break the status.json write that runs right
    before it, nor the next collect. First run ever (no events file yet)
    seeds one honest marker event so the timeline is never mysteriously
    empty; a missing/corrupt previous status.json is just a baseline,
    never a false event."""
    try:
        now = _epoch(data.get("generated_at"))
        if not now:
            return
        prev_sig = _health_signature(prev_data)
        cur_sig = _health_signature(data)
        if cur_sig is None:
            return
        events = read_json(EVENTS)
        if not isinstance(events, list):
            events = []
        events = [e for e in events if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
        events.sort(key=lambda e: _epoch(e.get("ts")))
        new = []
        if not events:
            new.append({"ts": now, "kind": "info", "node": "panel",
                        "text": "事件时间线已启用，开始记录节点状态变化"})
        if prev_sig is not None:
            for key, label in (("exit", "出口机"), ("bingkuai", "大冰块")):
                p, c = prev_sig.get(key), cur_sig.get(key)
                if p is True and c is False:
                    new.append({"ts": now, "kind": "down", "node": key,
                                "text": label + "掉线（SSH 查不到）"})
                elif p is False and c is True:
                    new.append({"ts": now, "kind": "up", "node": key,
                                "text": label + "恢复在线"})
            pb, cb = prev_sig.get("baobei"), cur_sig.get("baobei")
            if pb and cb and pb != cb:
                if cb[0] < cb[1]:
                    new.append({"ts": now, "kind": "down", "node": "baobei",
                                "text": "大宝贝端口不通：" + str(cb[0]) + "/" + str(cb[1])})
                elif cb[0] == cb[1] and pb[0] < pb[1]:
                    new.append({"ts": now, "kind": "up", "node": "baobei",
                                "text": "大宝贝端口全部恢复 " + str(cb[0]) + "/" + str(cb[1])})
            pp_p, pp_c = prev_sig.get("ppflight"), cur_sig.get("ppflight")
            if pp_p and pp_c and pp_p != pp_c:
                if pp_c[0] < pp_c[1]:
                    new.append({"ts": now, "kind": "down", "node": "ppflight",
                                "text": "PPFlight 端口不通：" + str(pp_c[0]) + "/" + str(pp_c[1])})
                elif pp_c[0] == pp_c[1] and pp_p[0] < pp_p[1]:
                    new.append({"ts": now, "kind": "up", "node": "ppflight",
                                "text": "PPFlight 端口全部恢复 " + str(pp_c[0]) + "/" + str(pp_c[1])})
            pd, cd = prev_sig.get("daxueba"), cur_sig.get("daxueba")
            if pd == "ok" and cd in ("stale", "missing"):
                new.append({"ts": now, "kind": "down", "node": "daxueba",
                            "text": "运营机心跳过期（超过 15 分钟没收到）" if cd == "stale"
                            else "运营机心跳丢失"})
            elif pd in ("stale", "missing") and cd == "ok":
                new.append({"ts": now, "kind": "up", "node": "daxueba",
                            "text": "运营机心跳恢复"})
            # 出口质量：每目标单独记跃迁（不通/恢复），node 记 quality——
            # 时间线筛选用「出口质量」按钮；折叠在 _fold_into 里已禁掉。
            pq, cq = prev_sig.get("quality"), cur_sig.get("quality")
            if isinstance(pq, dict) and isinstance(cq, dict):
                for name, _url in QUALITY_TARGETS:
                    p, c = pq.get(name), cq.get(name)
                    if p is True and c is False:
                        new.append({"ts": now, "kind": "down", "node": "quality",
                                    "text": "出口质量：" + QUALITY_LABELS[name]
                                    + "不通（出口机到 " + QUALITY_LABELS[name] + " 连不上）"})
                    elif p is False and c is True:
                        new.append({"ts": now, "kind": "up", "node": "quality",
                                    "text": "出口质量：" + QUALITY_LABELS[name] + "恢复"})
            # 流量归零（traffic1）：机器在线但连续 15 分钟进出都是 0。
            # node 记 traffic（两个机器共用一个筛选按钮「流量」）；不折
            # 叠（见 _fold_into）。半夜没人用 VPN 也会归零，措辞保持中
            # 性——这是一条记录，不是故障宣判。
            pt, ct = prev_sig.get("traffic"), cur_sig.get("traffic")
            if isinstance(pt, dict) and isinstance(ct, dict):
                for key, label in (("entry", "入口机"), ("exit", "出口机")):
                    p, c = pt.get(key), ct.get(key)
                    if p == "ok" and c == "zero":
                        new.append({"ts": now, "kind": "down", "node": "traffic",
                                    "text": label + "流量归零（机器在线，但已 15 分钟无进出流量——可能只是没人用 VPN）"})
                    elif p == "zero" and c == "ok":
                        new.append({"ts": now, "kind": "up", "node": "traffic",
                                    "text": label + "流量恢复"})
            ps, cs = prev_sig.get("services"), cur_sig.get("services")
            if isinstance(ps, dict) and isinstance(cs, dict):
                for name in sorted(set(ps) | set(cs)):
                    if ps.get(name) is True and cs.get(name) is False:
                        new.append({"ts": now, "kind": "down", "node": "entry",
                                    "text": "入口机服务「" + str(name) + "」已停"})
                    elif ps.get(name) is False and cs.get(name) is True:
                        new.append({"ts": now, "kind": "up", "node": "entry",
                                    "text": "入口机服务「" + str(name) + "」恢复"})
        # ev2: 计划内重启标记——上一趟 status.json 距今超过 10 分钟，且
        # 入口机刚重启（uptime < 15 分钟），说明中间的采集停摆是重启
        # 造成，不是故障：写一条计划内标记，解释时间线与曲线里的缺口。
        # 定时器故障造成的停摆（uptime 很大）不写——那不是计划内的。
        if isinstance(prev_data, dict):
            prev_ts = _epoch(prev_data.get("generated_at"))
            ent = data.get("entry") if isinstance(data.get("entry"), dict) else {}
            up_s = _epoch(ent.get("uptime_s"))
            if prev_ts > 0 and now - prev_ts > PLANNED_GAP and 0 < up_s < PLANNED_UPTIME:
                already = any(e.get("planned") and now - _epoch(e.get("ts")) < 3600
                              for e in events)
                if not already:
                    new.append({"ts": now, "kind": "info", "node": "entry",
                                "planned": True,
                                "text": "入口机计划内重启，采集暂停约 "
                                + str((now - prev_ts) // 60)
                                + " 分钟（这段曲线缺口是重启造成，不是故障）"})
        if new:
            kept = []
            for cand in new:
                if not _fold_into(events, cand):
                    kept.append(cand)
            events.extend(kept)
            events.sort(key=lambda e: _epoch(e.get("ts")))
            events = events[-EVENTS_MAX:]
            tmp = EVENTS.with_suffix(".tmp")
            tmp.write_text(json.dumps(events, ensure_ascii=False))
            tmp.replace(EVENTS)
    except Exception:
        pass


def history_append(data):
    """Append one 5-minute sample to history.json (atomic, capped at 7 d).
    Never raises — a history failure must not break the status.json write
    that runs right before it, nor the next collect."""
    try:
        now = _epoch(data.get("generated_at"))
        if not now:
            return
        samples = read_json(HISTORY)
        if not isinstance(samples, list):
            samples = []
        samples = [s for s in samples if isinstance(s, dict) and _epoch(s.get("ts")) > 0]
        samples.sort(key=lambda s: _epoch(s.get("ts")))
        if samples and now - _epoch(samples[-1].get("ts")) < HIST_INTERVAL:
            return
        samples.append(_sample(data))
        samples = samples[-HIST_MAX:]
        tmp = HISTORY.with_suffix(".tmp")
        tmp.write_text(json.dumps(samples, ensure_ascii=False))
        tmp.replace(HISTORY)
    except Exception:
        pass


# 日志行里自带的时间戳前缀（relay 的 '2026-11-28 17:35:06 EST '、
# sing-box 的 '-0500 2026-11-28 17:35:06 '）一律剥掉——面板按 journal
# 的 epoch 显示 CST 时间，行里再留一个 EST 时间会把人看晕。时区组只认
# 真实缩写白名单：绝不能把 sing-box 的 'ERROR' 当成时区吃掉（第一版
# [A-Z]{2,5} 就犯了这个错，离线测试当场抓住）。
_LOG_TS_PREFIX = re.compile(
    r"^(-?\d{4} )?\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    r"( (EST|EDT|CST|CDT|UTC|GMT|PST|PDT|MST|MDT))? ")


def _journal_lines(unit, minutes):
    """One unit's journal lines (short-unix: '<epoch.frac> ident[pid]: msg').
    Returns [(epoch:int, text:str)]. Raises on journalctl failure — the
    caller turns that into an honest 'unreadable' entry, never a crash.
    '-- No entries --' yields an empty list (total 0, clean)."""
    r = subprocess.run(
        ["journalctl", "-u", unit, "--since", "-%d min" % minutes,
         "--no-pager", "-o", "short-unix", "--no-hostname"],
        capture_output=True, text=True, timeout=20)
    out = []
    for raw in r.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("-- "):
            continue
        head, _, rest = line.partition(" ")
        try:
            ts = int(float(head))
        except (TypeError, ValueError):
            continue
        msg = rest
        _, sep, tail = msg.partition(": ")
        if sep:
            msg = tail
        msg = _LOG_TS_PREFIX.sub("", msg)
        msg = _ANSI_RE.sub("", msg)
        out.append((ts, msg))
    return out


def _reject_kind(text):
    """Classify one sing-box inbound-rejection line into a short kind
    for the scan strip. Order matters: REALITY probes dominate the
    volume, password errors are the rarest but the most hostile."""
    if "REALITY" in text and "invalid" in text:
        return "REALITY 探针"
    if "unknown user password" in text or "password" in text.lower():
        return "密码错误"
    if "no cipher suite" in text or "unsupported versions" in text:
        return "TLS 握手异常"
    if "connection reset" in text or text.rstrip().endswith("EOF"):
        return "连接中断"
    if "TLS handshake" in text:
        return "TLS 握手异常"
    return "入站拒绝"


def _is_private_ip(ip):
    """Loopback / RFC1918 / link-local: the panel's own port probes
    (127.0.0.1, ~40 in 30 min) and any internal traffic. A scan strip
    must never name the panel itself."""
    if ip == "::1" or ip.startswith("127.") or ip.startswith("fe80:"):
        return True
    if ip.startswith("10.") or ip.startswith("192.168."):
        return True
    if ip.startswith("172."):
        try:
            return 16 <= int(ip.split(".")[1]) <= 31
        except (ValueError, IndexError):
            return False
    return False


def _rejects_aggregate(raw):
    """Aggregate sing-box inbound rejections [(ts, text)] into per-IP
    suspects. Pure function (unit-testable, no I/O). Returns
    (total, suspects): total = all public-IP rejections in the window;
    a suspect is an IP with >= REJECT_BURST_N rejections inside any
    rolling REJECT_BURST_MIN-minute window. Suspects sorted by burst
    desc, capped at REJECTS_MAX."""
    per_ip = {}
    total = 0
    for ts, text in raw:
        m = _REJECT_LINE_RE.search(text)
        if not m:
            continue
        ip = m.group(1)
        if _is_private_ip(ip):
            continue
        total += 1
        per_ip.setdefault(ip, []).append((ts, _reject_kind(m.group(2))))
    window = REJECT_BURST_MIN * 60
    suspects = []
    for ip, hits in per_ip.items():
        hits.sort()
        best = 0
        j = 0
        for i in range(len(hits)):
            while hits[i][0] - hits[j][0] > window:
                j += 1
            best = max(best, i - j + 1)
        if best < REJECT_BURST_N:
            continue
        kinds = {}
        for _, k in hits:
            kinds[k] = kinds.get(k, 0) + 1
        suspects.append({"ip": ip, "count": len(hits), "burst": best,
                         "first_ts": hits[0][0], "last_ts": hits[-1][0],
                         "kinds": kinds})
    suspects.sort(key=lambda s: (-s["burst"], -s["count"]))
    return total, suspects[:REJECTS_MAX]


def logs_collect():
    """Read recent error lines for relay / panel-collect / panel-tls /
    sing-box from journald (last LOGS_WINDOW_MIN minutes) and write
    logs.json (atomic, capped). Never raises — a logs failure must not
    break the status.json write that runs right before it, nor the next
    collect."""
    try:
        now = int(time.time())
        services = []
        singbox_raw = None  # scan1：同一趟 journal 里顺带聚合入站拒绝，不再单独读一次
        for name, unit, label in LOG_SERVICES:
            entry = {"name": name, "label": label, "unit": unit,
                     "total": None, "errors": None, "filtered": 0,
                     "lines": [], "ok": None}
            try:
                raw = _journal_lines(unit, LOGS_WINDOW_MIN)
                if name == "sing-box":
                    singbox_raw = raw
                benign = LOG_BENIGN.get(name, ())
                errs = []
                filtered = 0
                for ts, text in raw:
                    if not LOG_ERROR_RE.search(text):
                        continue
                    if any(b in text for b in benign):
                        filtered += 1
                        continue
                    errs.append({"ts": ts, "text": text[:LOGS_MAX_CHARS]})
                entry["total"] = len(raw)
                entry["errors"] = len(errs)
                entry["filtered"] = filtered
                entry["lines"] = errs[-LOGS_MAX_LINES:]
                entry["ok"] = len(errs) == 0
            except Exception:
                entry["error"] = "journalctl 读不到"
            services.append(entry)
        data = {"generated_at": now, "window_min": LOGS_WINDOW_MIN,
                "services": services}
        tmp = LOGS.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        tmp.replace(LOGS)
        # scan1：入站拒绝聚合——同一趟读出来的 sing-box 日志直接算，
        # 写 rejects.json（原子写）。sing-box 日志没读出来就不写，留旧
        # 文件（面板按 generated_at 判过期，不把旧疑似当成活的）。
        # 这里包自己的 try/except：聚合失败绝不能影响日志与下一趟采集。
        if singbox_raw is not None:
            try:
                total, suspects = _rejects_aggregate(singbox_raw)
                rdata = {"generated_at": now, "window_min": LOGS_WINDOW_MIN,
                         "burst_min": REJECT_BURST_MIN,
                         "burst_n": REJECT_BURST_N,
                         "total_rejected": total, "suspects": suspects}
                tmpr = REJECTS.with_suffix(".tmp")
                tmpr.write_text(json.dumps(rdata, ensure_ascii=False))
                tmpr.replace(REJECTS)
            except Exception:
                pass
    except Exception:
        pass


def _week_start_cst(now):
    """本周一 00:00（北京时间 UTC+8）的 epoch。纯算术，不依赖入口机
    的 tzdata。Epoch 1970-01-01 是星期四。"""
    cst = now + 8 * 3600
    days = cst // 86400
    weekday = (days + 3) % 7  # Mon=0 .. Sun=6
    return (days - weekday) * 86400 - 8 * 3600


def _week_label(start, end):
    def md(ts):
        t = time.gmtime(ts + 8 * 3600)
        return "%d月%d日" % (t.tm_mon, t.tm_mday)
    return md(start) + "–" + md(end - 86400)


def _weekly_outages(events, week_start, now):
    """events.json 里本周的掉线/恢复配对：每节点掉线次数（折叠的 ×N
    计入次数）与总掉线时长（分钟）。恢复事件按时间顺序消耗——同一节点
    连续两次掉线不重复算同一段恢复时长；没恢复的算到现在。"""
    downs = {}
    ups = {}
    for e in events:
        if not isinstance(e, dict):
            continue
        ts = _epoch(e.get("ts"))
        if ts < week_start:
            continue
        if e.get("kind") == "down":
            downs.setdefault(e.get("node"), []).append(
                (ts, _epoch(e.get("count")) or 1))
        elif e.get("kind") == "up":
            ups.setdefault(e.get("node"), []).append(ts)
    out = {}
    for node, dlist in downs.items():
        ulist = sorted(ups.get(node, []))
        used = set()
        mins = 0
        for ts, _c in sorted(dlist):
            nxt = None
            for i, u in enumerate(ulist):
                if i not in used and u >= ts:
                    nxt = u
                    used.add(i)
                    break
            end = nxt if nxt is not None else now
            mins += max(0, (end - ts) // 60)
        out[node] = {"count": sum(c for _, c in dlist), "mins": mins}
    return out


def _quality_label_from_text(text):
    # "出口质量：YouTube不通（出口机到 YouTube 连不上）" -> "YouTube"
    if not isinstance(text, str):
        return None
    for label in QUALITY_LABELS.values():
        if ("出口质量：" + label + "不通") in text:
            return label
    return None


def _scan_episodes_update(suspects, week_start):
    """把本趟 rejects.json 的疑似 IP 并入本周扫描波次（weekly_scans.json）。
    同一 IP 在上波 last_ts 起 35 分钟内再出现算同一波——30 分钟滚动
    窗口滑动时 first_ts/last_ts 会跟着走，不能按 first_ts 去重；超过
    35 分钟没出现则记新的一波。每波只留峰值（5 分钟最多被拒次数）与
    30 分钟窗口最大总数：滚动窗口里的数不能累加，累加会把同一批拒绝
    数 30 遍。返回本周波次列表。"""
    try:
        old = read_json(WEEKLY_SCANS)
    except Exception:
        old = None
    if (isinstance(old, dict) and _epoch(old.get("week_start")) == week_start
            and isinstance(old.get("episodes"), list)):
        episodes = [e for e in old["episodes"] if isinstance(e, dict)]
    else:
        episodes = []
    episodes = [e for e in episodes if _epoch(e.get("last_ts")) >= week_start]
    for s in suspects or []:
        if not isinstance(s, dict) or not s.get("ip"):
            continue
        first, last = _epoch(s.get("first_ts")), _epoch(s.get("last_ts"))
        burst, count = _epoch(s.get("burst")), _epoch(s.get("count"))
        kinds = s.get("kinds") if isinstance(s.get("kinds"), dict) else {}
        target = None
        for ep in episodes:
            if ep.get("ip") == s["ip"] and first <= _epoch(ep.get("last_ts")) + SCAN_EPISODE_GAP:
                target = ep
                break
        if target is None:
            episodes.append({"ip": str(s["ip"]), "first_ts": first, "last_ts": last,
                             "peak": burst, "count": count, "kinds": kinds})
        else:
            target["last_ts"] = max(_epoch(target.get("last_ts")), last)
            if _epoch(target.get("first_ts")):
                target["first_ts"] = min(_epoch(target.get("first_ts")), first)
            else:
                target["first_ts"] = first
            if burst > _epoch(target.get("peak")):
                target["peak"] = burst
                target["kinds"] = kinds
            if count > _epoch(target.get("count")):
                target["count"] = count
    try:
        tmp = WEEKLY_SCANS.with_suffix(".tmp")
        tmp.write_text(json.dumps({"week_start": week_start,
                                   "episodes": episodes}, ensure_ascii=False))
        tmp.replace(WEEKLY_SCANS)
    except Exception:
        pass
    return episodes


def _weekly_top_scans(episodes):
    """本周扫描最多的 3 个 IP：按波次数排，波次相同按峰值排。每 IP 的
    峰值/总数/种类取其最猛那一波的。"""
    by_ip = {}
    for ep in episodes:
        if isinstance(ep, dict) and ep.get("ip"):
            by_ip.setdefault(str(ep["ip"]), []).append(ep)
    out = []
    for ip, eps in by_ip.items():
        best = max(eps, key=lambda e: _epoch(e.get("peak")))
        out.append({"ip": ip, "waves": len(eps),
                    "peak": _epoch(best.get("peak")),
                    "count": _epoch(best.get("count")),
                    "kinds": best.get("kinds") if isinstance(best.get("kinds"), dict) else {},
                    "last_ts": max(_epoch(e.get("last_ts")) for e in eps)})
    out.sort(key=lambda s: (-s["waves"], -s["peak"]))
    return out[:3]


def weekly_collect():
    """每周健康简报（路线图第 11 项第 2 步：多周对比）：每周汇总一次（其实每趟
    都重算，文件小、计算便宜，汇总永远新鲜），写 weekly.json 供面板
    「📊 每周健康简报」区展示。只读汇总：不动采集频率与事件逻辑。
    周期按自然周（周一 00:00 北京时间）算；history 只留 7 天，跨周
    的往周摘要靠上一份 weekly.json 的 weeks 列表接着（最多留最近 4 周），
    prev 仍指向最新一周。失败永不影响本趟与下一趟采集。"""
    try:
        now = int(time.time())
        week_start = _week_start_cst(now)
        week_end = week_start + 7 * 86400
        samples = read_json(HISTORY)
        if not isinstance(samples, list):
            samples = []
        samples = [s for s in samples if isinstance(s, dict)
                   and week_start <= _epoch(s.get("ts")) <= now]
        samples.sort(key=lambda s: _epoch(s.get("ts")))
        coverage_from = _epoch(samples[0].get("ts")) if samples else None
        events = read_json(EVENTS)
        if not isinstance(events, list):
            events = []
        events = [e for e in events if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
        events.sort(key=lambda e: _epoch(e.get("ts")))
        week_events = [e for e in events if week_start <= _epoch(e.get("ts")) <= now]
        # 扫描波次：先并入本趟 rejects.json 的疑似，再汇总 Top 3
        rj = read_json(REJECTS)
        suspects = rj.get("suspects") if isinstance(rj, dict) else None
        episodes = _scan_episodes_update(suspects, week_start)
        # 各机负载/内存：只算有采样的点；缺采 = 本周总点数 - 该机有点数
        nodes = {}
        total = len(samples)
        for key in ("entry", "exit", "bingkuai", "daxueba"):
            vals_l, vals_m, present = [], [], 0
            real_n = 0  # bkreal1：本周大冰块采样里带 r 标记（真实值）的点数
            for s in samples:
                v = s.get(key)
                if not isinstance(v, dict):
                    continue
                present += 1
                if v.get("r"):
                    real_n += 1
                l, m = _fnum(v.get("l")), _fnum(v.get("m"))
                if l is not None:
                    vals_l.append(l)
                if m is not None:
                    vals_m.append(m)
            nodes[key] = {
                "samples": present,
                "missing": total - present,
                "avg_load": round(sum(vals_l) / len(vals_l), 2) if vals_l else None,
                "max_load": round(max(vals_l), 2) if vals_l else None,
                "avg_mem": round(sum(vals_m) / len(vals_m), 1) if vals_m else None,
                "max_mem": round(max(vals_m), 1) if vals_m else None,
            }
            if key == "bingkuai":
                nodes[key]["real_samples"] = real_n
        bb_ok, bb_down_pts, bb_n = [], 0, 0
        for s in samples:
            v = s.get("baobei")
            if not isinstance(v, dict):
                continue
            ok, n = _epoch(v.get("ok")), _epoch(v.get("n"))
            bb_n = max(bb_n, n)
            bb_ok.append(ok)
            if ok < n:
                bb_down_pts += 1
        # 出口质量：q 采样里的四目标平均/最高延迟与不通次数（某目标为
        # None = 探过但不通，与「没探」区分开）
        quality = {}
        for name, _url in QUALITY_TARGETS:
            ms_list, fails, nq = [], 0, 0
            for s in samples:
                q = s.get("q")
                if not isinstance(q, dict) or name not in q:
                    continue
                nq += 1
                v = q.get(name)
                if v is None:
                    fails += 1
                elif isinstance(v, (int, float)):
                    ms_list.append(v)
            quality[name] = {
                "samples": nq,
                "avg_ms": round(sum(ms_list) / len(ms_list)) if ms_list else None,
                "max_ms": max(ms_list) if ms_list else None,
                "fails": fails,
            }
        outages = _weekly_outages(week_events, week_start, now)
        # 流量（traffic1）：本周总流量 = 各采样点速率 × 5 分钟求和（采样
        # 间隔固定 300 秒；缺采的点不算，本周数是下限，面板上诚实注明）。
        # 功能上线前的采样没有 t 键，不计入。
        traffic = {}
        for key in ("entry", "exit"):
            total_bytes, npts, rx_sum, tx_sum = 0, 0, 0, 0
            for s in samples:
                t = s.get("t")
                if not isinstance(t, dict):
                    continue
                v = t.get(key)
                if not isinstance(v, dict):
                    continue
                rx, tx = _fnum(v.get("in")), _fnum(v.get("out"))
                if rx is None or tx is None:
                    continue
                npts += 1
                rx_sum += rx
                tx_sum += tx
                total_bytes += (rx + tx) * HIST_INTERVAL
            traffic[key] = {
                "samples": npts,
                "bytes": int(total_bytes),
                "avg_rx_bps": int(rx_sum // npts) if npts else None,
                "avg_tx_bps": int(tx_sum // npts) if npts else None,
            }
        qdowns = {}
        for e in week_events:
            if e.get("kind") == "down" and e.get("node") == "quality":
                label = _quality_label_from_text(e.get("text"))
                if label:
                    c = _epoch(e.get("count")) or 1
                    qdowns[label] = qdowns.get(label, 0) + c
        ev_counts = {"total": len(week_events),
                     "down": sum(1 for e in week_events if e.get("kind") == "down"),
                     "up": sum(1 for e in week_events if e.get("kind") == "up"),
                     "planned": sum(1 for e in week_events if e.get("planned"))}
        summary = {
            "week": {"start": week_start, "end": week_end,
                     "label": _week_label(week_start, week_end)},
            "generated_at": now,
            "coverage_from": coverage_from,
            "samples": total,
            "nodes": nodes,
            "baobei": {"samples": len(bb_ok),
                       "avg_ok": round(sum(bb_ok) / len(bb_ok), 2) if bb_ok else None,
                       "ports": bb_n, "down_points": bb_down_pts},
            "quality": quality,
            "traffic": traffic,
            "scans": _weekly_top_scans(episodes),
            "outages": outages,
            "quality_downs": qdowns,
            "events": ev_counts,
        }
        # 上周摘要与多周存档（weekly2，路线图第 11 项第 2 步）：上一份
        # weekly.json 的周变了，就把刚结束的那一周整份归档进 weeks（最多
        # 留最近 4 周），prev 仍指向最新一周（面板上周回顾沿用）。同周
        # 时 weeks/prev 原样接着，不丢。weekly1 时代只有 prev、没有 weeks
        # 的旧文件，归档时把 prev 也并进来，不丢那一周。
        # （history 只留 7 天，跨周后上周采样已不在文件里，不留就丢了。）
        weeks = []
        prev = None
        old = read_json(WEEKLY)
        if isinstance(old, dict):
            ow = old.get("weeks")
            if isinstance(ow, list):
                weeks = [w0 for w0 in ow
                         if isinstance(w0, dict) and isinstance(w0.get("week"), dict)]
            op = old.get("prev")
            if isinstance(op, dict) and isinstance(op.get("week"), dict):
                prev = op
            if (isinstance(old.get("week"), dict)
                    and _epoch(old["week"].get("start")) != week_start
                    and old.get("samples") is not None):
                ended = {k: old.get(k) for k in
                         ("week", "generated_at", "coverage_from", "samples", "nodes", "baobei",
                          "quality", "traffic", "scans", "outages", "quality_downs", "events")}
                starts = [_epoch(w.get("week", {}).get("start")) for w in weeks]
                if _epoch(ended["week"].get("start")) not in starts:
                    weeks.append(ended)
                if prev is not None and _epoch(prev["week"].get("start")) not in [
                        _epoch(w.get("week", {}).get("start")) for w in weeks]:
                    weeks.append(prev)
                weeks.sort(key=lambda w: _epoch(w.get("week", {}).get("start")))
                weeks = weeks[-4:]
                prev = weeks[-1] if weeks else None
        data = dict(summary)
        data["prev"] = prev
        data["weeks"] = weeks
        tmp = WEEKLY.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        tmp.replace(WEEKLY)
    except Exception:
        pass


if __name__ == "__main__":
    main()
