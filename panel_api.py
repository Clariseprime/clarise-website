#!/usr/bin/env python3
"""Panel API for relay v3 — collection + rendering, imported by relay.py on the entry machine.
Fully server-side: no Muse-side pusher needed.
- entry: local /proc stats + service/port checks
- exit: SSH over internal net with the panel key (uptime/load/mem/disk/sing-box)
- 大冰块: SSH with the panel key (uptime/load/mem/disk)
- 大宝贝: multi-port TCP reachability (frozen machine — zero changes made to it)
- 运营机: heartbeat file daxueba.json that the box uploads itself via WebDAV
- relay: latest messages from /srv/relay/messages.json
- muse_tasks: tasks.json synced by Muse only when its schedules/todos change
Writes /srv/webdav/panel/status.json atomically. Never raises.
"""
import html
import os
import re as _re
import json
import math
import socket
import subprocess
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote

UI_VER = "cmd132"
# waitfold1  # 2026-12-15 13:44: 大改落地——趋势变差排行缺采口径与暂停分账对账（候选池⑲）：运营机空闲暂停类停跳退出变差排行、平静分账行不用盯，真异常才带分账句回排行。

CST = timezone(timedelta(hours=8))

PANEL = Path("/srv/webdav/panel")
OUT = PANEL / "status.json"
ACCESS_FILE = PANEL / "access.json"
ACCESS_MAX = 100  # access.json 只留最近 100 条打开记录（面板只展示最近 20 条）
EVENTS_MAX = 200  # 与 collect.py 同值：事件时间线最多保留 200 条
RELAY_MSGS = Path("/srv/relay/messages.json")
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
             "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=accept-new",
             f"root@{host}", REMOTE_CMD + (f"; systemctl is-active {extra_svc}" if extra_svc else "")],
            capture_output=True, text=True, timeout=14)
        raw = r.stdout
        start, end = raw.find("{"), raw.rfind("}")
        d = json.loads(raw[start:end + 1]) if start >= 0 and end > start else {}
        if not isinstance(d, dict) or not d:
            # Remote command printed no usable stats (shell error text, or
            # an empty {}): the peer is NOT ok. Without this, a peer whose
            # stats command failed read as a green card with every number
            # blank — for the exit machine even contradicting itself
            # ("内网不通" on a green card).
            return {"ok": False, "err": "no_stats"}
        if extra_svc:
            d["svc"] = "active" in raw[end + 1:]
        d["ok"] = True
        return d
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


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


"""Snapshot primitives shared by the collector and the read-only panel."""
import json
from pathlib import Path


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def _epoch(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0



def collect():
    """Collect cluster data; never raises (module contract).

    sms24: _collect_inner() has no try/except of its own — one unforeseen
    failure (thread-pool error, a helper's guard missing a shape) used to
    500 BOTH /panel and /panel/api. Now any exception degrades to a valid
    data dict: every node renders its missing/failed card (sms20–sms23
    already made render tolerate None/non-dict), relay shows the read-failure
    state, and the next 60 s collect retries. The failure is printed so the
    patrol's journal scan sees it.
    """
    now = int(time.time())
    try:
        return _collect_inner()
    except Exception as e:
        print(f"panel_api collect Error: {type(e).__name__}: {e}", flush=True)
        return {"generated_at": now, "entry": None, "exit": None,
                "bingkuai": None, "baobei": None, "daxueba": None,
                "relay": {"error": type(e).__name__},
                "muse_tasks": None, "patrol": None, "events": None,
                "quality": None, "acks": {}}


def _overlay_synced_status(data, st, now):
    """大宝贝宿主模式（2026-12-23 老大令面板在大宝贝重建）：机器数据
    以大甜心采集器每 60 秒同步过来的 status.json 为准——本机现采的
    entry 是大宝贝自己、exit 内网 10.0.0.2 不可达、大冰块无 panel key，
    现采必然误报（Lightning 时代的教训）。仅当环境变量
    PANEL_SYNCED_STATUS=1 且 status.json 在 180 秒内新鲜时覆盖
    entry/exit/bingkuai/baobei 四块；过期或缺失则保留现采结果，
    面板新鲜度如实变旧，不谎报。relay/tasks/history 等本地文件
    不在此覆盖（relay 是本机真数据，其余靠同步文件）。"""
    if os.environ.get("PANEL_SYNCED_STATUS") != "1":
        return False
    if not isinstance(st, dict):
        return False
    gen = _epoch(st.get("generated_at"))
    if not gen or now - gen > 180:
        return False
    if not all(isinstance(st.get(k), dict)
               for k in ("entry", "exit", "bingkuai", "baobei")):
        return False
    # ppflight/阿里云只叠加、不纳入上面的 all() 必需检查：过渡期旧
    # status 没有这几块时不误报整页过期，卡片如实显示查不到。
    for k in ("entry", "exit", "bingkuai", "baobei", "ppflight",
              "aliyun_hk", "aliyun_light"):
        if isinstance(st.get(k), dict):
            data[k] = st[k]
    # 传话筒 relay 已搬到本机（大宝贝），大甜心 status 里那项是旧宿主
    # 的停用状态；以本机实测为准，其余服务项仍是大甜心入口机真相。
    svc = data.get("entry", {}).get("services")
    if isinstance(svc, dict) and "传话筒 relay" in svc:
        svc["传话筒 relay"] = svc_active("relay.service")
    ports = data.get("entry", {}).get("ports")
    if isinstance(ports, dict) and "25884 传话筒" in ports:
        ports["25884 传话筒"] = tcp("127.0.0.1", 25884, 2)["ok"]
    data["generated_at"] = gen
    return True


def _collect_inner():
    now = int(time.time())
    # 大宝贝宿主模式（2026-12-23 慢速彻查）：同步 status.json 新鲜时
    # 直接用它拼机器四块，跳过全部现采探针——现采里 exit 内网 SSH
    # 在大宝贝上必然等满 6 秒超时，而 get_data 缓存只有 10 秒，
    # 导致每次隔一会儿打开面板都要等约 7 秒。过期/缺失则回落现采。
    _st = read_json(PANEL / "status.json") if os.environ.get("PANEL_SYNCED_STATUS") == "1" else None
    data = {"generated_at": now}
    if _overlay_synced_status(data, _st, now):
        pass  # entry/exit/bingkuai/baobei 已由同步数据填充
    else:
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
        # network probes run in PARALLEL (sequential cost us ~3s, worst case 25s+)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as pool:
            f_exit = pool.submit(ssh_stats, "10.0.0.2", 37629, "sing-box")
            f_bk = pool.submit(ssh_stats, "your-host.example.com", 32815)
            f_ping = pool.submit(ping, "10.0.0.2")
            f_inb = pool.submit(tcp, "10.0.0.2", 10443, 3)
            f_bb = {k: pool.submit(tcp, "203.0.113.10", p, 3)
                    for k, p in {"ssh": 22, "vless_443": 443,
                                 "anytls_2096": 2096, "sub_25682": 25682}.items()}
            ex = f_exit.result()
            ex["ping_internal"] = f_ping.result()
            ex["inbound_internal"] = f_inb.result()
            data["exit"] = ex
            data["bingkuai"] = f_bk.result()
            # bkreal1：大冰块真实用量——现采路径只读不探：定时采集器每 60 秒
            # 已把 cgroup 真实值合并进 status.json，这里直接沿用（CPU 核数是
            # 60 秒间隔算出的，10 秒现采重算只会更抖，还会和定时器抢写采样
            # 文件）；status.json 缺失/过期（>120 秒）/无真实值时退回宿主机
            # 数值旧文案，不谎报。qual1 同款教训：新数据源要同时接定时器
            # 采集与现采两条路。
            bk = data["bingkuai"]
            if isinstance(bk, dict) and bk.get("ok"):
                st = read_json(PANEL / "status.json")
                sb = st.get("bingkuai") if isinstance(st, dict) else None
                if (isinstance(sb, dict) and sb.get("real")
                        and now - _epoch(st.get("generated_at")) <= 120):
                    for k in ("host_load1", "host_mem_used_pct", "host_disk_used_pct",
                              "mem_used_pct", "mem_quota_gib", "cpu_cores",
                              "cpu_quota_cores", "load1", "real"):
                        if k in sb:
                            bk[k] = sb[k]
            # 大宝贝 multi-port TCP (frozen: no changes to that machine, ever)
            data["baobei"] = {k: f.result() for k, f in f_bb.items()}
    # 运营机 self-heartbeat
    hb = read_json(PANEL / "daxueba.json")
    if isinstance(hb, dict):
        hb["age_s"] = now - _epoch(hb.get("ts"))
    else:
        hb = None
    data["daxueba"] = hb
    # 出口质量：采集器（panel-collect.timer）每 ~5 分钟从出口机探测，
    # 写 quality.json；这里只读不探——现采路径 10 秒一缓存，每趟都
    # SSH 上出口机跑 4 个 curl 太重，且探测频率应由采集器控。文件缺失/
    # 写坏 -> None（空态），告警条与诊断行按无数据处理，不谎报。
    q = read_json(PANEL / "quality.json")
    if isinstance(q, dict):
        q["age_s"] = now - _epoch(q.get("ts"))
        data["quality"] = q
    else:
        data["quality"] = None
    # 流量（traffic1，路线图第 13 项）：采集器每 60 秒从入口机与出口机
    # 公网口读 /proc/net/dev 算速率写 traffic.json；这里只读不探——现采
    # 10 秒一缓存，每趟都 SSH 上出口机读计数器太重。文件缺失/写坏 ->
    # None（空态），诊断报告与趋势区按无数据处理，不谎报。
    tr = read_json(PANEL / "traffic.json")
    if isinstance(tr, dict):
        tr["age_s"] = now - _epoch(tr.get("ts"))
        data["traffic"] = tr
    else:
        data["traffic"] = None
    # relay
    data["relay"] = _read_relay()
    # Muse tasks (change-driven sync by Muse, not a timer)
    tasks = read_json(PANEL / "tasks.json")
    if isinstance(tasks, dict):
        tasks["age_s"] = now - _epoch(tasks.get("synced_at"))
    else:
        tasks = None
    data["muse_tasks"] = tasks
    # 巡视心跳：巡视每趟都写 patrol.json（与 tasks.json 不同，不受内容有无变化影响），
    # 面板据此判断巡视本身是否还在跑——tasks.json 的 age 不能当这个信号，因为它只在内容变时才更新
    patrol = read_json(PANEL / "patrol.json")
    if isinstance(patrol, dict):
        patrol["age_s"] = now - _epoch(patrol.get("last_run"))
    else:
        patrol = None
    data["patrol"] = patrol
    # 历史趋势：采集器（panel-collect.timer，每 60 秒）每 5 分钟记一个点，
    # 读出来随数据一起发给面板画走势；文件缺失/写坏时返回 None（空态），
    # 绝不让趋势区拖垮整页
    data["history"] = _read_history()
    # 事件时间线：采集器检测状态跃迁写 events.json（掉线/恢复、心跳过期/
    # 恢复、端口丢/回、服务启停），读出来随数据一起发给面板；文件缺失/
    # 写坏时返回 None（空态），绝不拖垮整页
    data["events"] = _read_events()
    # 告警确认（ack1，路线图第 32 项）：acks.json 存谁被确认静音到几点；
    # 这里只读不写——确认/取消走 POST /panel/ack。文件缺失/写坏 ->
    # {}（空态），告警条按无确认处理，不谎报已确认。
    data["acks"] = _read_acks()
    # 服务日志摘要：采集器（panel-collect.timer，每 60 秒）读各服务最近
    # 30 分钟的 journal 报错行写 logs.json；文件缺失/写坏时返回 None
    # （空态），绝不拖垮整页
    data["logs"] = _read_logs()
    # 入站拒绝聚合（scan1，路线图第 8 项）：采集器在读日志的同一趟里
    # 聚合 sing-box 入站拒绝写 rejects.json；这里只读不算——现采路径
    # 10 秒一缓存，每趟都读 journal 太重。文件缺失/写坏 -> None，
    # 日志区不出现扫描条，不谎报。
    data["rejects"] = _read_rejects()
    # 每周健康简报（weekly2，路线图第 11 项第 2 步：多周对比）：采集器每周汇总写
    # weekly.json（各机平均/最高负载与内存、掉线次数与时长、出口质量
    # 均值与不通次数、扫描 IP Top 3、上周摘要、往周存档最多 4 周）；这里只读。文件缺失/
    # 写坏 -> None（空态），绝不拖垮整页。
    data["weekly"] = _read_weekly()
    # 访问记录（access1，路线图第 14 项）：两扇门每次打开 /panel 记一条
    # （log_access 写 access.json，只记时间/门/终端大类/IP 前两段）；这里只读。
    # 文件缺失/写坏 -> None（空态），绝不拖垮整页。
    data["access"] = _read_access()
    return data




def _read_relay():
    """Read the relay message board + seen watermarks. Local files only —
    milliseconds, no network. Used by collect() and by the 3-second feed."""
    try:
        msgs = json.loads(RELAY_MSGS.read_text())
        if not isinstance(msgs, list):
            # messages.json 本身写成非列表（dict/字符串等）：整段传话筒读不出，
            # 如实返回 error（feed 显示"读取失败 · 自动重试"），不谎报 0 条留言
            return {"error": "TypeError"}
        # 一条坏条目（字符串/null/数字）曾让 m.get 抛 AttributeError，整段
        # 传话筒变 error——15 条好留言全丢、未读数归零；现只跳过坏条目
        # （与 sms13 待办跳过非 dict 条目同款）
        msgs = [m for m in msgs if isinstance(m, dict)]
        # relay4 2026-12-06: Cue frozen by the owner's order — his messages
        # are hidden from the panel entirely (history stays in messages.json).
        msgs = [m for m in msgs if m.get("from") != "cue" and m.get("to") != "cue"]
        try:
            seen = json.loads(RELAY_MSGS.with_name("seen.json").read_text())
        except Exception:
            seen = {}
        # seen.json 写坏成非 dict（列表/字符串）时 seen.get 曾抛 AttributeError，
        # 同样拖垮整段传话筒；现归一为空 dict——已读水位未知时保守算未读，
        # 宁可多一个未读角标，不丢留言（与 sms14 坏 id 保守算未读同款）
        if not isinstance(seen, dict):
            seen = {}

        def shown_read(m):
            # Unread = neither the read flag nor the recipient's seen
            # watermark covers this message. Messages addressed to the
            # owner （主人） are read on this panel itself, so they never
            # carry an unread badge.
            if m.get("to") in ("owner", "主人"):
                return True
            if m.get("read"):
                return True
            mid = _epoch(m.get("id"))
            if mid <= 0:
                # id 缺失/非法（null、错型字符串）：水位无法覆盖这条，
                # 保守算未读——宁可多一个未读角标，也不悄悄吞掉一条留言
                return False
            return mid <= _epoch(seen.get(m.get("to")))

        def _norm(m):
            # id / ts_epoch归一为 int 或 None：坏 id（如 null/错型字符串）渲染为 #?、
            # 坏时间戳渲染为 —，不再让一条坏留言拖垮整段传话筒（sms12 只修了渲染端缺 id，
            # 读端 int(None) 仍会抛 TypeError 让 _read_relay 整体返回 error）
            return {"id": _epoch(m.get("id")) or None, "ts_epoch": _epoch(m.get("ts_epoch")) or None, "from": m.get("from"),
                    "to": m.get("to"), "read": shown_read(m),
                    "text": str(m.get("text") or "")[:600]}

        try:
            _poll = json.loads(RELAY_MSGS.with_name("poll.json").read_text())
            if not isinstance(_poll, dict):
                _poll = {}
        except Exception:
            _poll = {}
        return {
            "poll": _poll,
            "total": len(msgs),
            "unread_muse": sum(1 for m in msgs if m.get("to") == "muse" and not shown_read(m)),
            "unread_gpt": sum(1 for m in msgs if m.get("to") == "gpt" and not shown_read(m)),
            "unread_xiaofeiyu": sum(1 for m in msgs if m.get("to") == "xiaofeiyu" and not shown_read(m)),
            "latest": [_norm(m) for m in msgs[-15:]],
            # search1（路线图第 10 项）：全量消息也带上，面板搜索框/筛选才能翻旧话；
            # 只留最近 500 条封顶，体积可控。
            # /panel/api 也会带上它（调用方只取自己要的键，多一个键无害）。
            "all": [_norm(m) for m in msgs[-500:]],
        }
    except Exception as e:
        return {"error": type(e).__name__}


def feed_payload(since=0, um=-1, ug=-1, ux=-1):
    """Lightweight payload for the panel's 3-second feed poll. Returns the
    rendered feed HTML only when something actually changed (new message
    or unread counts moved); otherwise a tiny no-change marker."""
    r = _read_relay()
    if r.get("error"):
        return {"changed": False, "error": r["error"]}
    latest_id = max([_epoch(m.get("id")) for m in r["latest"]] or [0])
    changed = (latest_id != since or r["unread_muse"] != um or r["unread_gpt"] != ug or r["unread_xiaofeiyu"] != ux)
    out = {"changed": changed, "ui": UI_VER, "total": r["total"], "latest_id": latest_id,
           "unread_muse": r["unread_muse"], "unread_gpt": r["unread_gpt"], "unread_xiaofeiyu": r["unread_xiaofeiyu"]}
    if changed:
        out["relay"] = relay_region({"relay": r, "generated_at": int(time.time())})
    return out


def relay_status(data):
    relay = data.get("relay")
    return relay if isinstance(relay, dict) else {"error": "TypeError"}


def frag_unread_muse(d):
    """Preserve the last known badge if the relay is unavailable."""
    relay = relay_status(d)
    return None if relay.get("error") else relay.get("unread_muse", 0)


_CACHE = {"at": 0, "data": None}
import threading as _th
_LOCK = _th.Lock()

def get_data(force=False):
    """Collect cluster data, cached 10s unless force=True."""
    now = int(time.time())
    with _LOCK:
        if not force and _CACHE["data"] is not None and now - _CACHE["at"] < 10:
            return _CACHE["data"]
        data = collect()
        _CACHE["at"], _CACHE["data"] = now, data
        return data





def local_minute(dt):
    return f"{dt.month} 月 {dt.day} 日 {dt:%H:%M}"


def _esc(v):
    """HTML-escape for render paths: None renders as empty, never 'None',
    and never raises — one None field must not take down the whole page."""
    return "" if v is None else html.escape(str(v))


TZ_CST = timezone(timedelta(hours=8))  # panel always shows the master's time: Asia/Shanghai, 24h


def fmt_t(ep):
    # 错型时间戳（如 "abc"）走 _epoch -> 0 -> "—"，不再抛 ValueError 让整页 500
    ep = _epoch(ep)
    if not ep:
        return "—"
    return datetime.fromtimestamp(ep, TZ_CST).strftime("%H:%M:%S")


def fmt_dt(ep):
    ep = _epoch(ep)
    if not ep:
        return "—"
    return datetime.fromtimestamp(ep, TZ_CST).strftime("%m-%d %H:%M:%S")


def fmt_ev_t(ep, now=None):
    # evdate1: overview event rows label their day — bare HH:MM:SS made a
    # yesterday-23:08 row read as today. Today/昨天 get words, older rows
    # get MM-DD; seconds drop at glance level (动态 keeps the full line).
    ep = _epoch(ep)
    if not ep:
        return "—"
    dt = datetime.fromtimestamp(ep, TZ_CST)
    today = datetime.fromtimestamp(_epoch(now) or time.time(), TZ_CST).date()
    delta = (today - dt.date()).days
    hm = dt.strftime("%H:%M")
    if delta == 0:
        return "今天 " + hm
    if delta == 1:
        return "昨天 " + hm
    return dt.strftime("%m-%d ") + hm


def ago(ep, now):
    ep = _epoch(ep)
    now = _epoch(now)
    if not ep or not now:
        return "—"
    s = max(0, now - ep)
    if s < 60:
        return f"{s} 秒前"
    if s < 3600:
        return f"{s // 60} 分钟前"
    if s < 86400:
        return f"{s // 3600} 小时前"
    return f"{s // 86400} 天前"


def up(s):
    if s is None:
        return "—"
    try:
        s = int(s)
    except (TypeError, ValueError):
        return "—"  # 心跳文件里的错型 uptime 不再让整页 500
    if s < 3600:
        return f"{s // 60} 分钟"
    if s < 86400:
        return f"{s // 3600} 小时 {(s % 3600) // 60} 分"
    return f"{s // 86400} 天 {(s % 86400) // 3600} 小时"


def _num(v):
    """Coerce a percent-ish value to float; None / mistyped string / garbage
    -> None, never raises. ssh_stats / heartbeat JSON feed mem_used_pct and
    disk_used_pct straight into pct_rows() -> bar(): a mistyped value
    ("abc") used to make the bare float() in bar() raise ValueError and 500
    the whole page. Non-numeric now renders as — with no bar; valid values
    (int, float, numeric string) render exactly as before."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fmt_rate(bps):
    """Bytes/s -> human rate ('850 B/s' / '12.3 KB/s' / '1.2 MB/s').
    None -> '—'. Never raises, never prints a literal None."""
    v = _num(bps)
    if v is None:
        return "—"
    if v < 1024:
        return f"{v:.0f} B/s"
    if v < 1024 * 1024:
        return f"{v / 1024:.1f} KB/s"
    return f"{v / (1024 * 1024):.2f} MB/s"


def _fmt_bytes(n):
    """Byte count -> human total ('850 B' / '12.3 KB' / '1.2 MB' / '3.4 GB').
    None -> '—'. Never raises, never prints a literal None."""
    v = _num(n)
    if v is None:
        return "—"
    for unit, div in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if v >= div:
            return f"{v / div:.1f} {unit}"
    return f"{v:.0f} B"


def _pct(v):
    return "—" if _num(v) is None else f"{v}%"


def bar(pct):
    n = _num(pct)
    if n is None:
        return ""
    hot = " hot" if n >= 80 else ""
    return f'<div class="bar{hot}"><i style="width:{min(100, n):.0f}%"></i></div>'


def chip(label, ok):
    if ok is None:
        return f'<span class="chip">{_esc(label)}</span>'
    return f'<span class="chip {"ok" if ok else "bad"}">{_esc(label)}</span>'


def kv(k, v):
    return f'<div class="kv"><span>{_esc(str(k))}</span><b>{_esc(str(v))}</b></div>'


def pct_rows(stats, disk_key="disk_used_pct", disk_label="磁盘"):
    out = ""
    if stats.get("mem_used_pct") is not None:
        out += kv("内存", _pct(stats["mem_used_pct"])) + bar(stats["mem_used_pct"])
    if stats.get(disk_key) is not None:
        out += kv(disk_label, _pct(stats[disk_key])) + bar(stats[disk_key])
    return out


def load_str(stats):
    if isinstance(stats.get("load"), list):
        return " / ".join(str(x) for x in stats["load"])
    if stats.get("load1") is not None:
        return str(stats["load1"])
    return "—"



def machine_status(d):
    """(mid, name, dot, oneline, open_default, body_html)"""
    now = _epoch(d.get("generated_at"))
    e = d.get("entry")
    items = []

    # sms23: entry 整块缺失/错型（字符串等）时，旧版 d["entry"] 抛 KeyError、
    # e.get 抛 AttributeError，整页 500；现归一为空 dict，红卡如实显示
    # 数据缺失——dot 必须显式置 bad（空表无坏项时按旧算法会是 ok，谎报正常）
    entry_missing = not isinstance(e, dict)
    if entry_missing:
        e = {}
    svcs = e.get("services")
    if not isinstance(svcs, dict):
        svcs = {}
    ports = e.get("ports")
    if not isinstance(ports, dict):
        ports = {}
    svc_bad = [k for k, v in svcs.items() if v is False]
    port_bad = [k for k, v in ports.items() if v is False]
    dot = "bad" if entry_missing else ("ok" if not svc_bad and not port_bad else "bad")
    body = '<div class="role">RAKsmart 圣何塞 · 一切服务的房东</div>'
    body += kv("运行", up(e.get("uptime_s"))) + kv("负载", load_str(e))
    if e.get("cpu"):
        body += kv("CPU", f'{e["cpu"]} 核 · 内存共 {e.get("mem_total_mb", "—")} MB · 磁盘 {e.get("disk_total_gb", "—")} GB')
    body += pct_rows(e)
    if entry_missing:
        body += kv("状态", "入口机数据这次没采到（只显示查不到，不猜）")
    body += '<div class="cgroup"><div class="clabel">服务</div><div class="chips">' + "".join(chip(k, v) for k, v in svcs.items()) + "</div></div>"
    body += '<div class="cgroup"><div class="clabel">端口</div><div class="chips ports">' + "".join(chip("端口 " + k, v) for k, v in ports.items()) + "</div></div>"
    items.append(("entry", "❤️大甜心 · 入口机", dot,
                  "入口机数据缺失，状态未知" if entry_missing else
                  f'内存 {_pct(e.get("mem_used_pct"))} · 磁盘 {_pct(e.get("disk_used_pct"))} · 运行 {up(e.get("uptime_s"))}',
                  True, body))

    x = d.get("exit")
    if isinstance(x, dict) and x.get("ok"):
        body = '<div class="role">双 ISP 住宅 IP · 流量从这里出海</div>'
        body += kv("运行", up(x.get("uptime_s"))) + kv("负载", load_str(x))
        body += pct_rows(x)
        pi = x.get("ping_internal") or {}
        body += kv("内网延迟", f'{pi["ms"]} ms' if pi.get("ms") is not None else "不通")
        ib = x.get("inbound_internal") or {}
        body += '<div class="cgroup"><div class="clabel">服务</div><div class="chips">' + chip("内部入站 10443", ib.get("ok")) + chip("sing-box", x.get("svc")) + "</div></div>"
        items.append(("exit", "❤️大甜心 · 出口机", "ok",
                      f'内存 {_pct(x.get("mem_used_pct"))} · 磁盘 {_pct(x.get("disk_used_pct"))} · 内网 {pi["ms"]} ms' if pi.get("ms") is not None else f'内存 {_pct(x.get("mem_used_pct"))} · 磁盘 {_pct(x.get("disk_used_pct"))} · 内网不通',
                      False, body))
    else:
        items.append(("exit", "❤️大甜心 · 出口机", "bad",
                      _down_oneline(d, "exit", now, "SSH 查不到，状态未知"),
                      True, '<div class="role">双 ISP 住宅 IP · 流量从这里出海</div>'
                      + kv("状态", "入口机 SSH 查不到它（只显示查不到，不猜）")))

    hb = d.get("daxueba")
    if isinstance(hb, dict) and hb.get("age_s") is not None and hb["age_s"] <= 900:
        body = '<div class="role">InstaBox 免费云电脑 · 大聪明组的重活担当</div>'
        body += kv("心跳", ago(hb.get("ts"), now) + "（醒着时每 5 分钟自报）")
        body += kv("运行", up(hb.get("uptime_s"))) + kv("负载", load_str(hb))
        body += pct_rows(hb, disk_key="data_disk_used_pct", disk_label="/data 磁盘")
        body += '<div class="cgroup"><div class="clabel">服务</div><div class="chips">' + chip("Codex 已登录" if hb.get("codex_auth") else "Codex 未登录", bool(hb.get("codex_auth"))) + "</div></div>"
        items.append(("daxueba", "🎓运营机📚", "ok",
                      f'内存 {_pct(hb.get("mem_used_pct"))} · /data {_pct(hb.get("data_disk_used_pct"))} · 心跳 {ago(hb.get("ts"), now)}',
                      False, body))
    else:
        last = ago(hb.get("ts"), now) if isinstance(hb, dict) and hb else "从未"
        items.append(("daxueba", "🎓运营机📚", "warn", f"心跳停在 {last}，多半在暂停省额度",
                      False, '<div class="role">InstaBox 免费云电脑 · 大聪明组的重活担当</div>'
                      + kv("状态", "没有新鲜心跳——免费机闲置会自动暂停，属正常")
                      + kv("上次心跳", last)))

    bb = d.get("baobei")
    if not isinstance(bb, dict):
        bb = {}
    labels = {"ssh": "SSH 22", "vless_443": "VLESS 443", "anytls_2096": "AnyTLS 2096", "sub_25682": "订阅 25682"}
    ports = {k: v for k, v in bb.items() if isinstance(v, dict)}
    ok_n = sum(1 for v in ports.values() if v.get("ok"))
    total_n = len(ports)
    dot = "ok" if total_n and ok_n == total_n else ("warn" if ok_n else "bad")
    body = '<div class="role">RackNerd 洛杉矶 · 备用节点（冻结中，只看不动）</div>'
    body += '<div class="cgroup"><div class="clabel">端口</div><div class="chips ports">' + "".join(
        chip(f'{labels.get(k, k)} · {v["ms"]} ms' if v.get("ms") is not None
             else (f'{labels.get(k, k)} · 通' if v.get("ok") else labels.get(k, k)), v.get("ok"))
        for k, v in ports.items()) + "</div></div>"
    items.append(("baobei", "💎大宝贝💎", dot, f"{ok_n}/{total_n} 个端口通", not (total_n and ok_n == total_n), body))

    bk = d.get("bingkuai")
    if isinstance(bk, dict) and bk.get("ok"):
        body = '<div class="role">Altare 斯德哥尔摩 · 干净沙箱</div>'
        if bk.get("real"):
            # bkreal1：内存与 CPU 是沙箱 cgroup 真实用量；磁盘只能看到宿主
            # 机 overlay，没有真实值——只给数字、不画红条，不拿宿主机 89%
            # 当成沙箱自己的磁盘吓人。
            body += kv("运行", up(bk.get("uptime_s")))
            cores = _num(bk.get("cpu_cores"))
            quota = _num(bk.get("cpu_quota_cores"))
            if cores is not None and quota:
                body += kv("CPU", f"{cores:.2f} 核 / 配额 {quota:.2f} 核") + bar(100 * cores / quota)
            elif cores is not None:
                body += kv("CPU", f"{cores:.2f} 核")
            else:
                body += kv("CPU", "—（下次采样出数）")
            memq = _num(bk.get("mem_quota_gib"))
            mem_s = _pct(bk.get("mem_used_pct"))
            body += kv("内存", mem_s + (f" · 配额 {memq:.1f} GiB" if memq else "")) + bar(bk.get("mem_used_pct"))
            body += kv("磁盘（宿主机）", _pct(bk.get("disk_used_pct")))
            body += '<div class="role">注：内存与 CPU 为沙箱 cgroup 真实用量；磁盘只能看到宿主机数值，沙箱自己的磁盘用量从沙箱内看不到。</div>'
            sub = "内存 " + mem_s + " · CPU " + (f"{cores:.2f} 核" if cores is not None else "—")
            items.append(("bingkuai", "🧊大冰块❄️", "ok", sub, False, body))
        else:
            body += kv("运行", up(bk.get("uptime_s"))) + kv("负载", load_str(bk))
            body += pct_rows(bk)
            body += '<div class="role">注：沙箱内 /proc 与磁盘看到的是宿主机数值——负载、内存、磁盘反映整台宿主机水平，不是本沙箱自己的用量，仅供参考。</div>'
            items.append(("bingkuai", "🧊大冰块❄️", "ok",
                          f'内存 {_pct(bk.get("mem_used_pct"))} · 磁盘 {_pct(bk.get("disk_used_pct"))}', False, body))
    else:
        items.append(("bingkuai", "🧊大冰块❄️", "bad",
                      _down_oneline(d, "bingkuai", now, "SSH 查不到，状态未知"),
                      True, '<div class="role">Altare 斯德哥尔摩 · 干净沙箱</div>'
                      + kv("状态", "大甜心 SSH 查不到它（只显示查不到，不猜）")))

    # PPFlight（2026-12-24 老大令加入）：TCP 探针版同大宝贝，只显示
    # 在线/端口延迟，无 CPU/内存/硬盘（没往那台机器装任何东西）。
    pp = d.get("ppflight")
    if not isinstance(pp, dict):
        pp = {}
    pp_ports = {k: v for k, v in pp.items() if isinstance(v, dict)}
    pp_ok = sum(1 for v in pp_ports.values() if v.get("ok"))
    pp_total = len(pp_ports)
    pp_dot = "ok" if pp_total and pp_ok == pp_total else ("warn" if pp_ok else "bad")
    pp_body = '<div class="role">PPFlight 洛杉矶 · LIFT M3 等过白</div>'
    pp_body += '<div class="cgroup"><div class="clabel">端口</div><div class="chips ports">' + "".join(
        chip(f'SSH 22 · {v["ms"]} ms' if v.get("ms") is not None
             else ("SSH 22 · 通" if v.get("ok") else "SSH 22"), v.get("ok"))
        for v in pp_ports.values()) + "</div></div>"
    if not pp_ports:
        pp_body += kv("状态", "还没采到（等下一趟采集同步）")
    pp_ssh = pp_ports.get("ssh") or {}
    pp_sub = (f'SSH 通 · {pp_ssh["ms"]} ms' if pp_ssh.get("ok") and pp_ssh.get("ms") is not None
              else ("SSH 通" if pp_ssh.get("ok") else f"{pp_ok}/{pp_total} 个端口通"))
    items.append(("ppflight", "✈️PPFlight", pp_dot, pp_sub,
                  not (pp_total and pp_ok == pp_total), pp_body))

    # 阿里云试用机（2026-12-25 老大令加入）：同 PPFlight TCP 探针卡，
    # 只显示在线/SSH 延迟，无 CPU/内存/硬盘（没往那两台装任何东西）。
    for _mid, _name, _role in (
            ("aliyun_hk", "☁️阿里云香港", "ECS试用·2核8G·至1月11日"),
            ("aliyun_light", "☁️阿里云轻量", "轻量试用·马尼拉·至1月24日")):
        _node = d.get(_mid)
        if not isinstance(_node, dict):
            _node = {}
        _ports = {k: v for k, v in _node.items() if isinstance(v, dict)}
        _ok = sum(1 for v in _ports.values() if v.get("ok"))
        _total = len(_ports)
        _dot = "ok" if _total and _ok == _total else ("warn" if _ok else "bad")
        _body = '<div class="role">' + _role + '</div>'
        _body += '<div class="cgroup"><div class="clabel">端口</div><div class="chips ports">' + "".join(
            chip(f'SSH 22 · {v["ms"]} ms' if v.get("ms") is not None
                 else ("SSH 22 · 通" if v.get("ok") else "SSH 22"), v.get("ok"))
            for v in _ports.values()) + "</div></div>"
        if not _ports:
            _body += kv("状态", "还没采到（等下一趟采集同步）")
        _ssh = _ports.get("ssh") or {}
        _sub = (f'SSH 通 · {_ssh["ms"]} ms' if _ssh.get("ok") and _ssh.get("ms") is not None
                else ("SSH 通" if _ssh.get("ok") else f"{_ok}/{_total} 个端口通"))
        items.append((_mid, _name, _dot, _sub,
                      not (_total and _ok == _total), _body))
    return items


ICON_SERVER = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><circle cx="7.5" cy="7.5" r="1" fill="currentColor"/><circle cx="7.5" cy="16.5" r="1" fill="currentColor"/></svg>'
ICON_CHAT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 12a8 8 0 0 1-8 8H4l2.3-2.9A8 8 0 1 1 21 12Z"/><path d="M8.5 11h7M8.5 14.5h4"/></svg>'
ICON_CLOCK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/></svg>'
ICON_FRESH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M20 12a8 8 0 1 1-2.3-5.6M20 3v4h-4"/></svg>'





def _fold_ev(ev, pause_ids=None):
    """evfold1: fold consecutive same-minute/same-node/same-kind events
    (ev sorted newest-first) into one overview row. One incident that
    wrote N events (exit quality: Google/YouTube/X down in the same
    minute) reads as one judgement line instead of N slots; callers
    slice AFTER folding so other changes move back into the first
    glance. Activity timeline does not use this — verbatim there.
    pausefold1: a consecutive run of pause-class rows (pause_ids from
    _pause_event_keys, same dict objects) folds into ONE 不用管 row
    before slicing, so 最近变化/更早事件 stop spending all their slots
    on idle-suspend heartbeat rows the narrative already dismissed.
    Evidence counts 条 (rows); the narrative counts 次 (pairs) — the
    wording keeps the two apart. A lone pause row stays verbatim."""
    out = []
    i = 0
    while i < len(ev):
        e = ev[i]
        if pause_ids and id(e) in pause_ids:
            j = i
            while j < len(ev) and id(ev[j]) in pause_ids:
                j += 1
            run = ev[i:j]
            if len(run) >= 2:
                verb = "恢复" if e.get("kind") == "up" else "过期"
                out.append({"ts": e.get("ts"),
                            "text": ("🟡 运营机空闲暂停类 ×" + str(len(run))
                                     + " 条（最近 " + fmt_t(e.get("ts"))[:5]
                                     + " " + verb + "）· 不用管")})
                i = j
                continue
            out.append({"ts": e.get("ts"), "text": e.get("text") or ""})
            i = j
            continue
        key = (_epoch(e.get("ts")) // 60, e.get("node"), e.get("kind"))
        grp = [e]
        j = i + 1
        while j < len(ev):
            f = ev[j]
            if (_epoch(f.get("ts")) // 60, f.get("node"), f.get("kind")) != key:
                break
            grp.append(f)
            j += 1
        if len(grp) == 1:
            out.append({"ts": e.get("ts"), "text": e.get("text") or ""})
        else:
            texts = [str(g.get("text") or "") for g in grp]
            # 出口质量：Google不通（…）/ 出口质量：Google恢复 -> one line
            targets, verb = [], None
            for t in texts:
                if t.startswith("出口质量：") and t.endswith("恢复"):
                    targets.append(t[len("出口质量："):-2]); verb = "恢复"
                elif t.startswith("出口质量：") and "不通" in t:
                    targets.append(t[len("出口质量："):].split("不通")[0]); verb = "不通"
                else:
                    targets = []
                    break
            if targets and verb:
                text = "出口质量" + verb + "（" + "/".join(targets) + "）"
            elif all("：" in t for t in texts) and len({t.split("：")[0] for t in texts}) == 1:
                text = (texts[0].split("：")[0] + "："
                        + "、".join(t.split("：", 1)[1] for t in texts))
            else:
                text = texts[0] + " 等 " + str(len(grp)) + " 条同时发生"
            out.append({"ts": e.get("ts"), "text": text})
        i = j
    return out


_FLAP_NAMES = {"bingkuai": "大冰块", "daxueba": "运营机", "baobei": "大宝贝",
               "exit": "出口机", "entry": "入口机", "ppflight": "PPFlight",
               "aliyun_hk": "阿里云香港", "aliyun_light": "阿里云轻量"}


def _flap_note(d):
    """flapjudge1: stability clause for the verdict head. A machine that
    short-dropped >=3 times in the last 6h (each down paired with an up
    within 30 min) and is back now reads '大冰块近 6 小时短掉 3 次、每次
    几分钟内恢复，留意稳定性' — otherwise 全集群健康 hides repeated
    flapping behind three separate 最近变化 rows. Fewer drops, unpaired
    (still down) or long outages return '' — those are the alert head's
    job, not this clause. Quality-target events are not a machine."""
    now = _epoch(d.get("generated_at"))
    ev = d.get("events")
    if not now or not isinstance(ev, list):
        return ""
    ev = sorted((e for e in ev if isinstance(e, dict)
                 and e.get("node") in _FLAP_NAMES
                 and e.get("kind") in ("down", "up")
                 and now - 6 * 3600 <= _epoch(e.get("ts")) <= now),
                key=lambda e: _epoch(e.get("ts")))
    drops = {}
    pending = {}
    for e in ev:
        node, ts = e.get("node"), _epoch(e.get("ts"))
        if e.get("kind") == "down":
            pending.setdefault(node, ts)
        elif node in pending:
            dur = ts - pending.pop(node)
            if dur <= 30 * 60:
                drops.setdefault(node, []).append(dur)
    notes = []
    for node, durs in drops.items():
        if len(durs) >= 3 and node not in pending:
            how = "每次几分钟内恢复" if max(durs) <= 5 * 60 else "均已恢复"
            notes.append(_FLAP_NAMES[node] + "近 6 小时短掉 " + str(len(durs))
                         + " 次、" + how + "，留意稳定性")
    return "；".join(notes)


_TODO_WAIT_KEYS = ("待主人", "等主人", "待拍板", "需主人")


def _todo_waiting(x):
    """todostate1: the single waiting-on-master judgement shared by the
    verdict inbox, the overview todo tile and the tasks view — one list,
    one reading, wherever the master looks."""
    return any(k in str(x.get("state") or "") for k in _TODO_WAIT_KEYS)


def _todo_state_text(x):
    """todostate1: status line as the master reads it. Bare lifecycle
    words from the tracker (active/completed) become 进行中/已完成;
    waiting items are named 等你拍板 up front so the tasks view says
    what each item is waiting for, not just its raw state string."""
    st = str(x.get("state") or "").strip()
    if st == "active":
        st = "进行中"
    elif st == "completed":
        st = "已完成"
    if _todo_waiting(x) and not st.startswith("等你拍板"):
        st = "等你拍板 · " + st
    return st


def _todo_progress(x, now):
    """actloop1: (progress_date|None, one-line 最近进展 text) for a waiting
    todo. Only the first detail fragment carrying an MM-DD date at its
    head counts as dated progress; stagnation = days since that progress,
    never an invented waiting start. No dated fragment -> first fragment
    as the point, no duration claimed. No detail -> ('', '')."""
    detail = str(x.get("detail") or "").strip()
    if not detail:
        return None, ""
    frags = [f.strip() for f in detail.replace(";", "；").split("；")
             if f.strip()]
    if not frags:
        return None, ""
    now_e = _epoch(now)
    today = (datetime.fromtimestamp(now_e, TZ_CST).date()
             if now_e else None)
    for frag in frags:
        m = _re.match(r"^(\d{2})-(\d{2})(?:\s+\d{2}:\d{2})?\s*(?:轮)?\s*[:：]?\s*(.*)$",
                      frag)
        if not m or today is None:
            continue
        try:
            d = today.replace(month=int(m.group(1)), day=int(m.group(2)))
        except ValueError:
            continue
        if d > today:
            # Dec progress read in early Jan is last year's; a near-future
            # date is not progress yet — degrade, never fabricate.
            if (d - today).days > 300:
                try:
                    d = d.replace(year=d.year - 1)
                except ValueError:
                    continue
            else:
                continue
        body = (m.group(3) or "").strip() or frag
        if len(body) > 64:
            body = body[:64] + "…"
        gap = (today - d).days
        when = "今天" if gap == 0 else "昨天" if gap == 1 else f"{gap} 天前"
        return d, f"最近进展 {d.strftime('%m-%d')}（{when}）：{body}"
    body = frags[0]
    if len(body) > 64:
        body = body[:64] + "…"
    return None, f"最近进展（无日期）：{body}"


def _waiting_sorted(todos, now):
    """actloop1: waiting-on-master, most stagnant first (oldest dated
    progress on top; undated last, stable otherwise). Same _todo_waiting
    judgement as everywhere — only the order gains meaning."""
    waiting = [x for x in todos if _todo_waiting(x)]
    def key(item):
        idx, x = item
        d, _txt = _todo_progress(x, now)
        return (0, d.toordinal(), idx) if d else (1, 0, idx)
    return [x for _i, x in sorted(enumerate(waiting), key=key)]


def _handled_rows(t, now):
    """actloop1: 最近闭环 lines from tasks.json handled[] (patrol sync
    records items leaving the waiting list). Only the last 7 days, at
    most 2, newest first. Wording says 已离开等拍板清单 — it does not
    claim the master personally handled it. Missing/garbled -> []."""
    if not isinstance(t, dict):
        return []
    raw = t.get("handled")
    if not isinstance(raw, list):
        return []
    now_e = _epoch(now)
    rows = []
    for h in raw:
        if not isinstance(h, dict):
            continue
        left = _epoch(h.get("left_at"))
        name = str(h.get("name") or "").strip()
        if not name or not left or not now_e:
            continue
        if left > now_e or now_e - left > 7 * 86400:
            continue
        rows.append((left, h))
    rows.sort(key=lambda r: -r[0])
    out = []
    for left, h in rows[:2]:
        when = fmt_ev_t(left, now_e).split(" ")[0]
        note = str(h.get("note") or "").strip()
        if len(note) > 48:
            note = note[:48] + "…"
        txt = f"最近闭环：{h.get('name')} 已离开等拍板清单（{when}"
        txt += f"，新状态：{note}）" if note else "）"
        out.append(txt)
    return out


def _quality_slow_note(d):
    """qualslow1: exit-quality clause for the verdict head. >=2 targets
    in qualjudge1's strong-slow bands (ratio >1.75 vs the 24h median:
    明显比平常慢 / 比平常慢很多) read '出口质量明显变慢（四目标全慢，
    留意线路）' or name the slow ones — otherwise 全集群健康 hides a
    clogged line behind the quality tile below. One strong target or
    mild slowdowns (<=1.75) stay silent (tile already says it); any
    target down returns '' — that is the alert head's job. No baseline
    (samples <12) means no judgement, same as the tile."""
    q = _quality(d)
    if not q:
        return ""
    bases = _quality_baselines(d)
    strong = []
    for name in _QUALITY_ORDER:
        v = q.get(name)
        if not isinstance(v, dict):
            continue
        if not v.get("ok"):
            return ""
        _judge, _cls, ratio = _quality_judge(v.get("ms"), bases.get(name))
        if ratio is not None and ratio > 1.75:
            strong.append(_QUALITY_LABELS[name])
    if len(strong) < 2:
        return ""
    if len(strong) == len(_QUALITY_ORDER):
        return "出口质量明显变慢（四目标全慢，留意线路）"
    return ("出口质量明显变慢（" + "、".join(strong)
            + " 明显比平常慢，留意线路）")



def _alert_covered_nodes(d):
    """alertonce1: nodes whose live/acked alert key already speaks for
    them in 需要你处理 (key prefix is the node: daxueba:heartbeat ->
    daxueba, quality:all -> quality). The change story must not repeat
    their open-incident top line; uncovered nodes keep theirs."""
    try:
        return {k.split(":", 1)[0] for k, _t, _s in _current_alert_keys(d)}
    except Exception:
        return set()


def _open_since(d):
    """alertonce1: {node: down ts} for incidents still open now (inc1
    pairing + current-state reconciliation, same as _change_story), so
    the 需要你处理 row can carry 已持续 without the story repeating it."""
    ev = d.get("events") if isinstance(d, dict) else None
    ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0] \
        if isinstance(ev, list) else []
    ev.sort(key=lambda e: _epoch(e.get("ts")))
    if not ev:
        return {}
    _pair, _paired, open_down = _ev_pair(ev)
    return {node: _epoch(ev[di].get("ts")) for node, di in open_down.items()
            if _node_now_abnormal(d, node) is not False}


_LIVE_NAMES = {"entry": "入口机", "exit": "出口机", "bingkuai": "大冰块",
               "baobei": "大宝贝", "daxueba": "运营机",
               "ppflight": "PPFlight", "aliyun_hk": "阿里云香港",
               "aliyun_light": "阿里云轻量"}
_LIVE_DISK = {"entry": "磁盘", "exit": "磁盘", "bingkuai": "宿主机磁盘",
              "daxueba": "/data 磁盘"}


def _down_short(dur):
    """liverecon1: status-band short duration (约 N 小时/分钟)."""
    if dur >= 86400:
        return "约 " + str(dur // 86400) + " 天"
    if dur >= 3600:
        return "约 " + str(dur // 3600) + " 小时"
    if dur >= 60:
        return "约 " + str(dur // 60) + " 分钟"
    return "刚掉线"


def _down_context(d, mid, now):
    """liverecon1: {dur, since, ctx} for a machine down right now, or
    None. Duration's only source is _open_since (same ledger as the
    需要你处理 已持续 suffix, so the three surfaces cannot drift).
    ctx = last evidenced sample before the down event (history point
    <= down ts and within 30 min of it; bingkuai r=1 real samples
    only, host caliber named) plus a one-hour-earlier comparison when
    it moved >=3 points. No open event -> None (never invent a
    duration); sample too old/absent -> duration only, ctx "".
    Pause-class daxueba never enters this layer."""
    try:
        if mid == "daxueba" and _pause_alert_suppressed(d, now):
            return None
        since = _open_since(d).get(mid)
        if not since:
            return None
        dur = max(0, now - since)
        ctx = ""
        label = _LIVE_DISK.get(mid)
        hist = d.get("history") if isinstance(d, dict) else None
        if label and isinstance(hist, list):
            pts = []
            for x in hist:
                if not isinstance(x, dict):
                    continue
                ts = _epoch(x.get("ts"))
                node = x.get(mid)
                if not ts or ts > since or not isinstance(node, dict):
                    continue
                if mid == "bingkuai" and node.get("r") != 1:
                    continue
                v = _num(node.get("d"))
                if v is not None:
                    pts.append((ts, v))
            pts.sort()
            if pts and since - pts[-1][0] <= 1800:
                ts, v = pts[-1]
                ctx = (label + " " + format(v, ".0f") + "%（"
                       + fmt_t(ts)[:5] + " 最后采样")
                earlier = [q for q in pts
                           if ts - 5400 <= q[0] <= ts - 1800]
                if earlier:
                    ev = earlier[-1][1]
                    if abs(v - ev) >= 3:
                        ctx += ("，掉线前约一小时 " + format(ev, ".0f")
                                + "%→" + format(v, ".0f") + "% "
                                + ("在降" if v < ev else "在涨"))
                ctx += "）"
        return {"dur": dur, "since": since, "ctx": ctx}
    except Exception:
        return None


def _down_oneline(d, mid, now, base):
    """downcard1: bad-machine oneline carries the same down duration +
    pre-down context the status band / machwatch row already report
    (_down_context single source), so the evidence layer (五台机器格 /
    机器卡副行 / 状态带 title) stops making the owner recompute how
    long it has been down. No open event / no evidence -> base verbatim,
    never an invented duration. Healthy/warn/baobei lines never enter."""
    ctx = _down_context(d, mid, now or int(time.time()))
    if not ctx:
        return base
    line = base + " · 已掉线 " + _ev_dur(ctx["dur"])
    if ctx["ctx"]:
        line += " · 掉线前" + ctx["ctx"]
    return line


def _wait_recon_note(d, x, now):
    """liverecon1: reconciliation note when a waiting todo's synced
    state text contradicts the live machine state, else "". Only
    explicit conflicts, fixed machine names, name+state text only
    (detail history never triggers): text says online / a stale
    约N小时 while the machine is down now, or text says 未恢复 while
    it is back. The note is prepended; the original text is never
    rewritten and waiting judgement/sort never read it."""
    try:
        text = str(x.get("name") or "") + " " + str(x.get("state") or "")
        dots = {i[0]: i[2] for i in machine_status(d)}
        for mid, name in _LIVE_NAMES.items():
            if name not in text:
                continue
            dot = dots.get(mid)
            if dot == "bad":
                stale = False
                if "仍在线" in text or ("在线" in text
                                        and "掉线" not in text
                                        and "未恢复" not in text):
                    stale = True
                else:
                    m = _re.search(r"约\s*(\d+(?:\.\d+)?)\s*(小时|天)",
                                   text)
                    ctx = _down_context(d, mid, now)
                    if m and ctx:
                        claimed = float(m.group(1)) * (
                            24 if m.group(2) == "天" else 1)
                        if abs(claimed - ctx["dur"] / 3600) >= 1:
                            stale = True
                if stale:
                    ctx = _down_context(d, mid, now)
                    # wkledger1: same _ev_dur caliber as the anomaly
                    # row (_down_oneline), not _down_short's 约N天 —
                    # one down duration, one wording everywhere.
                    how = ("已掉线 " + _ev_dur(ctx["dur"])
                           if ctx else "现已掉线")
                    return ("注：" + name + how
                            + "（实时），以下为上次同步状态")
            elif dot == "ok" and ("未恢复" in text or "仍掉线" in text
                                  or "掉线中" in text):
                return ("注：" + name
                        + "现已恢复在线（实时），以下为上次同步状态")
        return ""
    except Exception:
        return ""



_PAUSE_MAX_S = 6 * 3600  # pauseclass1 guardrail, see _incident_buckets


def _is_pause_down(e):
    """pauseclass1 narrow rule, down side: only the daxueba heartbeat
    expiry event can ever be pause-class. Anything else is a true
    incident, no exceptions."""
    return (isinstance(e, dict) and e.get("node") == "daxueba"
            and "心跳过期" in str(e.get("text") or ""))


def _med(durs):
    s = sorted(durs)
    if not s:
        return 0
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) // 2


def _incident_buckets(d, ev, now):
    """pauseclass1: the single incident ledger both the dynamic recap
    card and the overview change story read, so their numbers can
    never drift. ev oldest-first, all kept events. True incidents are
    counted as inc1 always did (started in 24h, flap xN weight, open =
    unpaired AND still abnormal now). Pause-class is split out under
    one narrow rule: daxueba 心跳过期 paired with 心跳恢复 within 6h,
    or currently open with heartbeat age and open span both <=6h —
    the free box idle-suspending (~1h a time in practice). The panel
    has no InstaBox state source, so wording only ever says 空闲暂停类
    / 典型样子, never a claimed plan. Past 6h (recovered or still
    open) it is a true incident again: better a red row than a real
    fault filed under pause. Quiet time runs from the last TRUE
    recovery; a pause recovery never resets that clock."""
    pair_up_ts, _paired_up, open_down = _ev_pair(ev)
    up_text = {}
    for e in ev:
        if e.get("kind") == "up" and not e.get("planned"):
            up_text[(e.get("node"), _epoch(e.get("ts")))] = str(e.get("text") or "")
    since = now - 86400
    per, total = {}, 0
    last_end_win = last_end_all = 0
    last_pair = None
    pause = {"n": 0, "durs": [], "open": None}
    for di, up_ts in pair_up_ts.items():
        e = ev[di]
        ts = _epoch(e.get("ts"))
        node = e.get("node") if isinstance(e.get("node"), str) and e.get("node") else "panel"
        w = max(1, _epoch(e.get("count")))
        dur = max(0, up_ts - ts)
        if (_is_pause_down(e) and dur <= _PAUSE_MAX_S
                and "心跳恢复" in up_text.get((node, up_ts), "")):
            if ts >= since:
                pause["n"] += w
                pause["durs"].append(dur)
            continue
        if up_ts > last_end_all:
            last_end_all, last_pair = up_ts, (di, up_ts)
        if ts < since:
            continue
        g = per.setdefault(node, {"n": 0, "durs": [], "last_end": 0})
        g["n"] += w
        g["durs"].append(dur)
        g["last_end"] = max(g["last_end"], up_ts)
        total += w
        last_end_win = max(last_end_win, up_ts)
    open_rows, stale_open, open_in_win = [], 0, 0
    hb = d.get("daxueba") if isinstance(d, dict) else None
    hb_age = _epoch(hb.get("age_s")) if isinstance(hb, dict) else 0
    for node, di in open_down.items():
        e = ev[di]
        ts = _epoch(e.get("ts"))
        now_bad = _node_now_abnormal(d, node)
        if now_bad is False:
            if not _is_pause_down(e):
                stale_open += 1
            continue
        w = max(1, _epoch(e.get("count")))
        long_pause = (_is_pause_down(e)
                      and (now - ts > _PAUSE_MAX_S or hb_age > _PAUSE_MAX_S))
        if _is_pause_down(e) and not long_pause and now_bad is True:
            pause["open"] = (ts, hb_age)
            if ts >= since:
                pause["n"] += w
            continue
        open_rows.append((node, ts, now_bad is True, long_pause))
        if ts >= since:
            open_in_win += w
            per.setdefault(node, {"n": 0, "durs": [], "last_end": 0})["n"] += w
            total += w
    open_rows.sort(key=lambda r: r[1])
    return {"per": per, "total": total, "open_rows": open_rows,
            "open_in_win": open_in_win, "stale_open": stale_open,
            "last_end_win": last_end_win, "last_end_all": last_end_all,
            "last_pair": last_pair, "pause": pause}


def _pause_clause(b):
    """pauseclass1: one shared pause sentence fragment for the change
    story (the card carries the longer median/longest version)."""
    p = b["pause"]
    if not p["n"] and not p["open"]:
        return ""
    if p["open"] and p["n"]:
        s = ("运营机空闲暂停类 " + str(p["n"]) + " 次（含现在这次，心跳停在 "
             + _ev_dur(p["open"][1]) + "前）")
    elif p["open"]:
        s = ("运营机正处空闲暂停类停跳（心跳停在 "
             + _ev_dur(p["open"][1]) + "前）")
    else:
        s = "运营机空闲暂停类 " + str(p["n"]) + " 次"
    return s + "，不计入事故、不用管"


def _pause_intervals(d, ev, now):
    """pauselast1: pause-class intervals [(start, end, down, up|None)],
    the single source _pause_event_keys (evidence folding) and the
    trend anomaly split both read. Same narrow rule + 6h guardrail as
    _incident_buckets/_pause_event_keys: daxueba 心跳过期 paired with
    心跳恢复 within 6h, or currently open with span and heartbeat age
    both <=6h and the node abnormal now. ev oldest-first."""
    ev = [e for e in ev if isinstance(e, dict)] if isinstance(ev, list) else []
    pair_up_ts, paired_up, open_down = _ev_pair(ev)
    out = []
    for di, up_ts in pair_up_ts.items():
        e = ev[di]
        if not _is_pause_down(e):
            continue
        ts = _epoch(e.get("ts"))
        if up_ts - ts > _PAUSE_MAX_S:
            continue
        for ui in paired_up:
            u = ev[ui]
            if (u.get("node") == "daxueba" and _epoch(u.get("ts")) == up_ts
                    and "心跳恢复" in str(u.get("text") or "")):
                out.append((ts, up_ts, e, u))
                break
    di = open_down.get("daxueba")
    if di is not None:
        e = ev[di]
        hb = d.get("daxueba") if isinstance(d, dict) else None
        hb_age = _epoch(hb.get("age_s")) if isinstance(hb, dict) else 0
        if (_is_pause_down(e) and now - _epoch(e.get("ts")) <= _PAUSE_MAX_S
                and hb_age <= _PAUSE_MAX_S
                and _node_now_abnormal(d, "daxueba") is True):
            out.append((_epoch(e.get("ts")), now, e, None))
    out.sort(key=lambda iv: iv[0])
    return out


def _pause_event_keys(d, ev, now):
    """pausefold1: which event ROWS are pause-class, for the evidence
    layer (dynamic timeline + overview 最近变化/更早事件) to fold.
    pauselast1: reads _pause_intervals, so folding, the narrative
    ledger and the trend anomaly split share one judgement.
    Returns (pause_ids, pause_open_ids): id() of the event dicts."""
    pause_ids, pause_open_ids = set(), set()
    for _start, _end, down, up in _pause_intervals(d, ev, now):
        pause_ids.add(id(down))
        if up is not None:
            pause_ids.add(id(up))
        else:
            pause_open_ids.add(id(down))
    return pause_ids, pause_open_ids


def _pause_alert_suppressed(d, now=None):
    """pausealert1: should the daxueba heartbeat alert stay out of the
    inbox right now? True only while the stop is pause-class by the
    SAME ledger the narrative reads (_incident_buckets pause.open:
    unpaired daxueba 心跳过期 event, open span and heartbeat age both
    <=6h, node abnormal now) and age is in (900, 6h]. Conservative
    edges, all False = alert as before: heartbeat file missing
    (心跳丢失), no unpaired expiry event row (evidence aged out /
    never recorded), age or span past 6h (a real fault again — the
    alert returns on its own at the next frag refresh). One source:
    banner, 需要你处理 rows/count, ack buttons, covered-nodes and the
    diagnostic report all read _current_alert_keys, so suppressing
    there converges every surface at once."""
    try:
        hb = d.get("daxueba") if isinstance(d, dict) else None
        if not isinstance(hb, dict):
            return False
        age = _epoch(hb.get("age_s"))
        if not (900 < age <= _PAUSE_MAX_S):
            return False
        now = (_epoch(now) or _epoch(d.get("generated_at"))
               or int(time.time()))
        ev = d.get("events")
        ev = [e for e in ev
              if isinstance(e, dict) and _epoch(e.get("ts")) > 0] \
            if isinstance(ev, list) else []
        if not ev:
            return False
        ev.sort(key=lambda e: _epoch(e.get("ts")))
        return _incident_buckets(d, ev, now)["pause"]["open"] is not None
    except Exception:
        return False



def _change_story(d, r):
    """chgstory1 + pauseclass1: (story lines, covers_flap) for the
    verdict right column. Counts come from _incident_buckets — the
    same ledger as the dynamic incident card — so 真事故 totals and
    the pause-class count are identical in both places by
    construction. Open true incidents get their own top line (unless
    alertonce1 already covers them on the left); a pause-class open
    daxueba never gets a red line, it folds into the pause clause.
    Quiet time runs from the last true recovery. Relay unread folds
    in as one clause. No events at all -> honest no-record line."""
    now = _epoch(d.get("generated_at")) or int(time.time())
    labels = dict(_EV_NODES)
    ev = d.get("events")
    ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0] \
        if isinstance(ev, list) else []
    ev.sort(key=lambda e: _epoch(e.get("ts")))
    unread = ""
    if isinstance(r, dict) and not r.get("error"):
        un = [("Muse", r.get("unread_muse", 0)),
              ("GPT", r.get("unread_gpt", 0)),
              ("小肥鱼", r.get("unread_xiaofeiyu", 0))]
        un = [(n, v) for n, v in un if isinstance(v, int) and v > 0]
        if un:
            unread = ("传话筒 " + "、".join(n + " 未读 " + str(v) + " 条"
                                           for n, v in un))
    if not ev:
        line = "保留的事件里没有掉线记录"
        if unread:
            line += "；" + unread
        return [line + "。"], False
    b = _incident_buckets(d, ev, now)
    per, total, open_rows = b["per"], b["total"], b["open_rows"]
    covered = _alert_covered_nodes(d)
    shown_open = [r for r in open_rows if r[0] not in covered]
    suppressed = len(open_rows) - len(shown_open)
    lines = []
    for node, ts, confirmed, long_pause in shown_open:
        lab = labels.get(node, node)
        if long_pause and confirmed:
            lines.append("🔴 运营机仍未恢复，已持续 " + _ev_dur(now - ts)
                         + "（自 " + fmt_ev_t(ts, now)
                         + " 起，心跳停得比平常暂停久得多，先确认盒子）")
        elif confirmed:
            lines.append("🔴 " + lab + "仍未恢复，已持续 "
                         + _ev_dur(now - ts) + "（自 "
                         + fmt_ev_t(ts, now) + " 起）")
        else:
            lines.append("🟡 " + lab + "未见恢复记录（自 "
                         + fmt_ev_t(ts, now) + " 起，当前状态无从对账）")
    ranked = sorted(((n, g) for n, g in per.items() if g["n"]),
                    key=lambda kv: (-kv[1]["n"],
                                    -max(kv[1]["durs"] or [0])))
    merged = "、".join(
        labels.get(n, n) + " " + str(g["n"]) + " 次"
        + ("（最长 " + _ev_dur(max(g["durs"])) + "）" if g["durs"] else "")
        for n, g in ranked)
    if total:
        if open_rows:
            story = "近 24 小时共 " + str(total) + " 起真事故：" + merged
            if suppressed and total > b["open_in_win"]:
                story += "；未恢复的见左边「需要你处理」，其余已恢复"
            elif suppressed:
                story += "；未恢复的见左边「需要你处理」"
            elif total > b["open_in_win"]:
                story += "；除上面外其余已恢复"
        else:
            story = ("近 24 小时 " + str(total) + " 起真事故、现全部恢复："
                     + merged)
            if b["last_end_win"]:
                story += "；已安静 " + _ev_dur(now - b["last_end_win"])
    elif open_rows:
        story = ("未恢复的见左边「需要你处理」；近 24 小时没有别的真事故"
                 if suppressed else "近 24 小时没有别的真事故")
    elif b["last_pair"]:
        di, up_ts = b["last_pair"]
        node = ev[di].get("node")
        lab = labels.get(node, node if isinstance(node, str) else "面板")
        story = ("近 24 小时没有真事故，已安静约 " + _ev_dur(now - up_ts)
                 + "——最后一次真事故是 " + fmt_ev_t(up_ts, now) + " "
                 + lab + "恢复（不通约 "
                 + _ev_dur(up_ts - _epoch(ev[di].get("ts"))) + "）")
    else:
        story = "近 24 小时没有真事故"
    pause = _pause_clause(b)
    if pause:
        story += "；" + pause
    if unread:
        story += "；" + unread
    lines.append(story + "。")
    return lines, bool(total or b["pause"]["n"] or b["pause"]["open"])


def _due_rows(d, live_keyed, disk_hot, waiting, now):
    """duefirst1 + verdictonce1: (top_line, [(kind, row_html)], first)
    for 需要你处理, tiered by evidenced clock only — crit/over-95 disk
    first, then ETA and warn-duration, then waiting by stagnation
    labelled 无硬时限. State-text dates are never parsed as deadlines
    (fragile, mixed semantics); undated rows say so instead of
    inventing a clock. `first` = (tier, kind, short, label, info) of
    the head item (info carries disk name/label/cur/eta + tier0 disk
    count) so _verdict_html's head and this top line eat ONE tiering:
    tier0 -> the head names it, top retreats to counts of the rest;
    no tier0 -> top keeps the 最急的是/没有带硬时限 wording."""
    since = _open_since(d) if live_keyed else {}
    tiered = []  # (tier, sortkey, seq, kind, short, label, html)
    seq = 0
    for key, text, sev in live_keyed:
        node = key.split(":", 1)[0]
        suffix = ""
        dur = None
        if node == "daxueba":
            _hb = d.get("daxueba")
            _age = _epoch(_hb.get("age_s")) if isinstance(_hb, dict) else 0
            if _age:
                dur = _age
                suffix = "（心跳停在 " + _ev_dur(_age) + "前，多半在暂停省额度）"
        if not suffix and since.get(node):
            dur = max(0, now - since[node])
            suffix = "（已持续 " + _ev_dur(dur) + "）"
        if sev == "crit":
            tier, skey, label = 0, (0, -(dur or 0)), "已过线 · 掉线类，先处理"
        elif dur is not None:
            tier, skey, label = 1, (1, -dur), "注意 · 已持续 " + _ev_dur(dur)
        else:
            tier, skey, label = 1, (3, 0), "注意 · 无明确时限"
        html = ('<div class="vrow"><span class="vtag ' + sev + '">'
                + ("异常" if sev == "crit" else "注意") + '</span><span>'
                + _esc(text + suffix)
                + '<span class="vprog">⏰ ' + _esc(label) + "</span>"
                + ' <button type="button" class="ackbtn" data-ack="'
                + _esc(key) + '" onclick="ackAlert(\'' + _esc(key)
                + '\', this)">已知晓</button></span></div>')
        tiered.append((tier, skey, seq, "alert", text, label, html,
                       {"sev": sev})); seq += 1
    for _mid, _name, _story in disk_hot:
        cur, eta = _story.get("cur"), _story.get("eta")
        if (cur is not None and cur >= 95) or (eta is not None and eta < 1):
            tier, skey = 0, (1, eta if eta is not None else 0)
            label = ("已过线 · 磁盘已到 " + format(cur, ".0f") + "%、过 95% 线"
                     if cur is not None and cur >= 95
                     else "已过线 · 照此不到 1 天到 95%")
        elif eta is not None:
            tier, skey = 1, (0, eta)
            label = "明确时限 · 照此约 " + format(eta, ".0f") + " 天到 95%"
        else:
            tier, skey = 1, (2, 0)
            label = "涨速算不出 · 先只报现值"
        html = ('<div class="vrow"><span class="vtag warn">注意</span><span>'
                + _esc(_name) + "——" + _esc(_story["text"])
                + '<span class="vprog">⏰ ' + _esc(label) + "</span>"
                + "</span></div>")
        tiered.append((tier, skey, seq, "disk", _name + "磁盘", label, html,
                       {"name": _name.replace("❤️大甜心 · ", "大甜心"),
                        "disk_label": _DISK_SPEC.get(_mid, ("", "", "磁盘"))[2],
                        "cur": cur, "eta": eta}))
        seq += 1
    for x in waiting:
        _pd, _pt = _todo_progress(x, d.get("generated_at"))
        _prog = ('<span class="vprog">' + _esc(_pt) + "</span>") if _pt else ""
        if _pd is not None:
            _today = datetime.fromtimestamp(now, TZ_CST).date()
            _gap = (_today - _pd).days
            label = ("等拍板 · 停滞 " + str(_gap) + " 天 · 无硬时限"
                     if _gap > 0 else "等拍板 · 今天有进展 · 无硬时限")
        else:
            label = "等拍板 · 无硬时限"
        # waitfold1: tier2 waiting rows fold to one summary line (name +
        # what it waits for + stagnation label); full state + progress
        # stay one click away in the body. Tier0/1 rows above keep full
        # text, so urgent items still expand and calm ones recede.
        _full = _todo_state_text(x)
        _what = _full
        if _what.startswith("等你拍板 · "):
            _what = _what[len("等你拍板 · "):]
        _what = _re.split(r"[；。]", _what, maxsplit=1)[0].strip()
        if len(_what) > 30:
            _what = _what[:30] + "…"
        _name = str(x.get("name", ""))
        _sum = _esc(_name) + (("——" + _esc(_what)) if _what else "")
        # liverecon1: synced state text vs live machine state — note
        # rides the collapsed summary so it is seen without expanding;
        # the body below keeps the original text verbatim.
        _note = _wait_recon_note(d, x, now)
        if _note:
            _sum += ' <span class="vwaitlab">' + _esc(_note) + "</span>"
        html = ('<details class="vwait" data-mid="due-wait-' + _esc(_name)
                + '"><summary class="vrow"><span class="vtag wait">等你</span><span>'
                + _sum + ' <span class="vwaitlab">⏰ ' + _esc(label)
                + " ›</span></span></summary>"
                + '<div class="vwaitbody">' + _esc(_full) + _prog
                + "</div></details>")
        tiered.append((2, (0, 0), seq, "wait", str(x.get("name", "")),
                       label, html, {})); seq += 1
    tiered.sort(key=lambda r: (r[0], r[1], r[2]))
    rows = [(r[3], r[6]) for r in tiered]
    first = None
    if tiered:
        r0 = tiered[0]
        info = dict(r0[7])
        if r0[3] == "disk":
            info["n_tier0_disk"] = sum(1 for r in tiered
                                       if r[0] == 0 and r[3] == "disk")
        first = (r0[0], r0[3], r0[4], r0[5], info)
    top = ""
    if tiered and (len(tiered) >= 2 or tiered[0][0] == 0):
        head_row = tiered[0]
        rest = tiered[1:]
        n_timed = sum(1 for r in rest if r[0] <= 1)
        n_wait = sum(1 for r in rest if r[0] == 2)
        bits = []
        if n_timed:
            bits.append("另有 " + str(n_timed) + " 件带时限/注意")
        if n_wait:
            bits.append(str(n_wait) + " 件等你拍板、没有硬时限")
        if head_row[0] == 0:
            # verdictonce1: the verdict head already names this item;
            # repeating it here was the second, drifting judgement.
            if bits:
                top = "⏰ " + "，".join(bits)
                if not n_timed:
                    top = "⏰ 另有 " + "，".join(bits)
        elif head_row[0] == 1:
            top = "⏰ 最急的是：" + head_row[4] + "（" + head_row[5] + "）"
            if bits:
                top += "；" + "，".join(bits)
        else:
            top = ("⏰ 没有带硬时限的；最久停滞的是：" + head_row[4]
                   + "（" + head_row[5] + "）")
            if bits:
                top += "；" + "，".join(bits)
    return top, rows, first




def _verdict_html(d, items, r):
    """verdict1: conclusion-first block for the overview first tile.
    Answers the three opening questions in one glance: (1) healthy?
    one judgement sentence from machine_status + live alerts;
    (2) anything for the master? inbox = live alerts + todos whose
    state says they await the master; (3) what changed? latest
    events + relay unread counts. All sources are the same dict the
    rest of the panel renders, so the verdict can never disagree
    with the cards below it."""
    bad = [i[1] for i in items if i[2] == "bad"]
    # pausealert1: a suppressed pause-class daxueba keeps its yellow
    # dot + 多半在暂停省额度 card wording as evidence, but the head
    # must not call it 需要注意 — same suppression as the alert layer
    warn = [i[1] for i in items if i[2] == "warn"
            and not (i[0] == "daxueba" and _pause_alert_suppressed(d))]
    # alertonce1: 需要你处理 is the one judgement+ack place. Acked
    # anomalies leave the rows and the head count (silencing used to
    # mute only the banner); they sit as one grey line at the bottom.
    try:
        keyed = _current_alert_keys(d)
    except Exception:
        keyed = []
    acks = _acks_active(d)
    alerts = [(t, s) for k, t, s in keyed if k not in acks]
    live_keyed = [(k, t, s) for k, t, s in keyed if k not in acks]
    acked_keyed = [(k, t, acks[k]["until"]) for k, t, _s in keyed
                   if k in acks]
    t = d.get("muse_tasks")
    todos = [x for x in (t.get("todos") or []) if isinstance(x, dict)] if isinstance(t, dict) else []
    waiting = _waiting_sorted(todos, d.get("generated_at"))
    # diskwarn1: a disk forecast near full is a 需要你处理 item in its
    # own right; the banner has no disk alert, so this is the one
    # overview place it speaks (machines/trends carry the same sentence)
    disk_hot = _disk_urgent(d)
    need = len(alerts) + len(waiting) + len(disk_hot)
    # verdictonce1: tier the inbox BEFORE writing the head, so the
    # head and the due top line share one judgement. Tier0 (crit /
    # over-95 disk) is named by the head itself, tense from the
    # measured value; the top line then only counts the rest.
    _now = _epoch(d.get("generated_at")) or int(time.time())
    _due_top, _due, _due_first = _due_rows(d, live_keyed, disk_hot,
                                           waiting, _now)
    _t0 = _due_first if (_due_first and _due_first[0] == 0) else None
    if bad:
        cls, head = "bad", "🔴 " + "、".join(bad) + " 掉线，需要处理"
    elif _t0 and _t0[1] == "disk":
        _info = _t0[4]
        _cur, _eta = _info.get("cur"), _info.get("eta")
        _who = _info.get("name", "") + _info.get("disk_label", "磁盘")
        if _cur is not None and _cur >= 95:
            _what = "已到 " + format(_cur, ".0f") + "%、过 95% 线"
        else:
            _what = (("现 " + format(_cur, ".0f") + "%、"
                      if _cur is not None else "")
                     + "照此不到 1 天到 95%")
        _extra = ("，另有 " + str(_info["n_tier0_disk"] - 1)
                  + " 处磁盘同样过线"
                  if _info.get("n_tier0_disk", 1) > 1 else "")
        cls = "warn"
        head = "🟡 先处理：" + _who + _what + _extra + "（机器都在）"
    elif _t0 and _t0[1] == "alert":
        cls, head = "bad", "🔴 先处理：" + _t0[2] + "，需要处理"
    elif alerts:
        cls, head = "warn", "🟡 集群有 " + str(len(alerts)) + " 条异常，值得看一眼"
    elif disk_hot:
        _m0, _n0, _s0 = min(
            disk_hot,
            key=lambda x: x[2].get("eta") if x[2].get("eta") is not None
            else 99)
        _eta0 = _s0.get("eta")
        cls = "warn"
        head = ("🟡 机器都在，但磁盘在冲顶："
                + _n0.replace("❤️大甜心 · ", "大甜心")
                + _DISK_SPEC.get(_m0, ("", "", "磁盘"))[2]
                + ("照此约 " + format(_eta0, ".0f") + " 天到 95%"
                   if _eta0 is not None else "已接近 95%")
                + ("，等 " + str(len(disk_hot)) + " 处"
                   if len(disk_hot) > 1 else "")
                + "，值得看一眼")
    elif warn:
        cls, head = "warn", "机器都在，但 " + "、".join(warn) + " 需要注意"
    elif waiting:
        cls, head = "ok", "全集群健康 · 有 " + str(len(waiting)) + " 件事等你拍板"
    else:
        cls, head = "ok", "全集群健康，今天不用你管"
    story_lines, story_covers_flap = _change_story(d, r)
    if cls == "ok":
        # flapjudge1: healthy now, but repeated short drops still get
        # named — chgstory1: unless the change story already counts
        # them per node (same number twice on one screen reads as two
        # different facts)
        flap = "" if story_covers_flap else _flap_note(d)
        if flap:
            head += " · " + flap
        # qualslow1: healthy machines, but a clogged exit line gets named
        qslow = _quality_slow_note(d)
        if qslow:
            head += " · " + qslow
    sub = (str(len(items) - len(bad)) + "/" + str(len(items)) + " 台机器在线"
           + (" · 需要处理 " + str(need) + " 件" if need
              else " · 异常已确认静音中" if acked_keyed else " · 无告警"))
    rows = []
    if _due_top:
        rows.append('<div class="vrow vdue"><span>' + _esc(_due_top)
                    + "</span></div>")
    _last_alert = max([i for i, (k, _h) in enumerate(_due)
                       if k == "alert"], default=-1)
    for _i, (_kind, _html) in enumerate(_due):
        rows.append(_html)
        if _i == _last_alert:
            _opts = "".join(
                '<option value="' + str(h) + '"'
                + (" selected" if h == 24 else "")
                + ">" + str(h) + " 小时</option>" for h in _ACK_HOURS)
            rows.append('<div class="vrow vacksel"><span class="acksel">静音 '
                        '<select id="ackHoursVerdict" aria-label="静音时长">'
                        + _opts + "</select></span></div>")
    for _ht in _handled_rows(t, d.get("generated_at")):
        rows.append('<div class="vrow vhandled"><span class="vtag done">闭环</span><span>'
                    + _esc(_ht) + "</span></div>")
    for key, text, until in acked_keyed:
        rows.append('<div class="vrow vacked"><span class="vtag done">静音</span><span>'
                    + "已确认（静音中）：" + _esc(text) + " · 至 "
                    + fmt_dt(until)
                    + ' <button type="button" class="ackbtn" data-unack="'
                    + _esc(key) + '" onclick="unackAlert(\'' + _esc(key)
                    + '\', this)">取消</button></span></div>')
    if not rows:
        rows.append('<div class="vrow vempty">没有需要你处理的事。</div>')
    ev = d.get("events")
    ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0] if isinstance(ev, list) else []
    ev.sort(key=lambda e: _epoch(e.get("ts")), reverse=True)
    # chgstory1: narrative first (net result / merged / quiet), the
    # folded event rows retreat below it as evidence, unread already
    # folded into the story — no separate unread row any more.
    recent = ['<div class="vstory">' + _esc(line) + "</div>"
              for line in story_lines]
    _pause_ids, _ = _pause_event_keys(d, list(reversed(ev)), _now)
    for e in _fold_ev(ev, _pause_ids)[:3]:
        recent.append('<div class="vrow"><span class="vtime">' + fmt_ev_t(e.get("ts"), d.get("generated_at"))
                      + "</span><span>" + _esc(e.get("text") or "") + "</span></div>")
    # hero1 (2026-12-18 主人批准首版原型、驳回竖版细化): approved
    # hero-led first screen — warm paper card, huge dynamic judgement
    # headline, one explanation, decision row with white secondary +
    # burnt-orange primary pill, five-machine clickable rail; the full
    # inbox/recent evidence retreats to two wide columns below.
    _bad_items = [i for i in items if i[2] == "bad"]
    _online = len(items) - len(_bad_items)
    _date = local_minute(datetime.fromtimestamp(_now, TZ_CST))
    if _bad_items:
        _first_bad = _bad_items[0]
        _bname = _LIVE_NAMES.get(_first_bad[0], _first_bad[1])
        _bctx = _down_context(d, _first_bad[0], _now)
        if _bctx and _bctx["dur"] >= 3600:
            _hero_h = _bname + "掉线<br>" + str(_bctx["dur"] // 3600) + " 小时。"
        elif _bctx and _bctx["dur"] >= 60:
            _hero_h = _bname + "掉线<br>" + str(_bctx["dur"] // 60) + " 分钟。"
        else:
            _hero_h = _bname + "掉线。"
        _others = "、".join(_LIVE_NAMES.get(i[0], i[1]) for i in _bad_items[1:])
        _hero_p = ("其余 " + str(_online) + " 台正常。"
                   + ("另外掉线：" + _others + "。" if _others else "")
                   + (("掉线前" + _bctx["ctx"] + "。") if _bctx and _bctx["ctx"] else "")
                   + "现在真正要盯的是恢复进展，不用再从一整页证据里找重点。")
        _primary = ("看事故线", "activity")
    elif cls == "warn":
        _hero_h = "机器都在，<br>有一处要留意。"
        _hero_p = head.lstrip("🟡 ").strip() + "。证据在下方，点开就能核对。"
        _primary = ("看证据", "activity")
    elif waiting:
        _hero_h = "集群全部在线。"
        _hero_p = "机器都正常，只剩 " + str(len(waiting)) + " 件事等你拍板，不急着现在处理。"
        _primary = ("看等拍板", "tasks")
    else:
        _hero_h = "集群全部在线。"
        _hero_p = "没有需要你处理的事。证据、趋势和流水都在二级，打开看一眼就能走。"
        _primary = ("看接下来", "tasks")
    if need == 1:
        _decision = "现在只需盯 1 件"
    elif need > 1:
        _decision = "需要处理 " + str(need) + " 件"
    elif acked_keyed:
        _decision = "异常已确认，静音中"
    else:
        _decision = "无需操作"
    _decision_sub = _due_top or (story_lines[0] if story_lines else sub)
    if live_keyed:
        _secondary = ('<button type="button" class="hero-btn hero-secondary" data-ack="'
                      + _esc(live_keyed[0][0]) + '" onclick="ackAlert(\''
                      + _esc(live_keyed[0][0]) + '\', this)">已知晓</button>')
    elif acked_keyed:
        _secondary = ('<button type="button" class="hero-btn hero-secondary" data-unack="'
                      + _esc(acked_keyed[0][0]) + '" onclick="unackAlert(\''
                      + _esc(acked_keyed[0][0]) + '\', this)">取消静音</button>')
    else:
        _secondary = ('<button type="button" class="hero-btn hero-secondary" '
                      'onclick="setView(\'machines\')">看五台机器</button>')
    _rail = []
    for _mid, _name, _dot, _oneline, _open, _body in items:
        if _dot == "bad":
            _ctx2 = _down_context(d, _mid, _now)
            _tag = ("掉线" + _down_short(_ctx2["dur"])) if _ctx2 else "掉线"
        elif _dot == "ok":
            _tag = "在线"
        else:
            _tag = "暂停中" if (_mid == "daxueba" and _pause_alert_suppressed(d)) else "注意"
        _rail.append('<button type="button" class="hero-node st-' + _dot
                     + '" onclick="gotoCard(\'' + _mid + '\')" title="'
                     + _esc(_oneline) + '"><span class="hero-dot"></span><b>'
                     + _esc(_LIVE_NAMES.get(_mid, _name)) + "</b><span>"
                     + _esc(_tag) + "</span></button>")
    return ('<div class="verdict hero-verdict v-' + cls + '">'
            + '<section class="hero-card"><div class="hero-meta"><span>'
            + _esc(_date) + '</span><span>' + str(_online) + "/"
            + str(len(items)) + ' 在线</span></div>'
            + '<p class="hero-title">' + _hero_h + "</p>"
            + '<p class="hero-explain">' + _esc(_hero_p) + "</p>"
            + '<div class="hero-decision"><div><strong>' + _esc(_decision)
            + "</strong><span>" + _esc(_decision_sub) + "</span></div>"
            + '<div class="hero-actions">' + _secondary
            + '<button type="button" class="hero-btn hero-primary" onclick="setView(\''
            + _primary[1] + '\')">' + _primary[0] + "</button></div></div>"
            + '<div class="hero-rail">' + "".join(_rail) + "</div></section>"
            + '<div class="vhead hero-legacy-head">' + _esc(head) + "</div>"
            + '<div class="vsub hero-legacy-head">' + _esc(sub) + "</div>"
            + '<div class="hero-cols"><div class="vcol hero-panel"><div class="vlab">需要你处理</div>'
            + "".join(rows) + '</div><div class="vcol hero-panel"><div class="vlab">最近变化</div>'
            + "".join(recent) + "</div></div></div>")

def _ov_quality_line(d):
    """anom1: (one-line quality judgement, anomaly reason or ''). Same
    sources/bands as the quality tile + qualslow1, so strip, verdict
    head and tile can never disagree."""
    q = _quality(d)
    if not q:
        return "出口质量：暂无探测（出口机掉线或探测未出数）", "出口质量暂无探测"
    down, parts = [], []
    for name in _QUALITY_ORDER:
        v = q.get(name)
        if not isinstance(v, dict):
            continue
        if not v.get("ok"):
            down.append(_QUALITY_LABELS[name])
            parts.append(_QUALITY_LABELS[name] + " 不通")
        elif v.get("ms") is not None:
            parts.append(_QUALITY_LABELS[name] + " " + format(v["ms"], ".0f") + "ms")
        else:
            parts.append(_QUALITY_LABELS[name] + " 通")
    slow = _quality_slow_note(d)
    if down:
        return ("出口质量：" + "、".join(down) + " 不通（" + " · ".join(parts) + "）",
                "出口质量" + "、".join(down) + "不通")
    if slow:
        return "" + slow + "（" + " · ".join(parts) + "）", slow
    return "出口质量：四目标都通（" + " · ".join(parts) + "）", ""


def _ov_anomalies(d, items):
    """anom1: which overview evidence blocks auto-expand, and why.
    Only real anomalies promote (machine bad/warn/repeated short drops,
    quality down/strong-slow/no probe, entry load near/over cores);
    waiting todos and events already live in the verdict inbox, so
    their tiles stay folded evidence — healthy stays one screen."""
    anom = {}
    # pausewarn1: pause-class stop is not an anomaly (same single
    # judgement as the alert layer) — it must not auto-expand the
    # whole machines tile; true bad/warn still promote as before.
    paused = _pause_alert_suppressed(d)
    bad = [i[1] for i in items if i[2] == "bad"]
    warn = [i[1] for i in items if i[2] == "warn"
            and not (paused and i[0] == "daxueba")]
    flap = _flap_note(d)
    if bad:
        anom["machines"] = "、".join(bad) + " 掉线"
    elif warn:
        anom["machines"] = "、".join(warn) + " 需要注意"
    elif flap:
        anom["machines"] = flap
    _line, qreason = _ov_quality_line(d)
    if qreason:
        anom["quality"] = qreason
    entry = d.get("entry") if isinstance(d.get("entry"), dict) else {}
    word, _cls, share = _load_judge(_num(entry.get("load1")),
                                    int(_num(entry.get("cpu"))) if _num(entry.get("cpu")) else None)
    if share is not None and share >= 0.70:
        anom["trend"] = "入口机负载" + word
    return anom



def _ov_next_line(d, now=None):
    """ovnext1: '接下来' preview line under the overview verdict.

    Only two facts, both evidenced by cadence text via the same
    _task_next_ts the tasks timeline uses: the next daily fixed
    point and the nearest future one-off. Resident interval jobs
    have no real next time and never enter; expired one-offs return
    None from _task_next_ts and never pose as upcoming; waiting
    todos and dates buried in state text are 需要你处理's business,
    not parsed here. Nothing parseable -> "" (no row, no noise)."""
    t = d.get("muse_tasks") if isinstance(d, dict) else None
    if not isinstance(t, dict):
        return ""
    sched = [x for x in (t.get("schedules") or []) if isinstance(x, dict)]
    if not sched:
        return ""
    now = _epoch(now) or _epoch(d.get("generated_at")) or int(time.time())
    daily, oneoff = [], []
    for x in sched:
        cad = str(x.get("cadence") or "")
        ts = _task_next_ts(cad, now)
        if not ts:
            continue
        if cad.startswith("每天 "):
            daily.append((ts, x))
        elif "一次性" in cad:
            oneoff.append((ts, x))
    if not daily and not oneoff:
        return ""
    daily.sort(key=lambda p: p[0])
    oneoff.sort(key=lambda p: p[0])

    def when(ts):
        dt = datetime.fromtimestamp(ts, TZ_CST)
        delta = (dt.date()
                 - datetime.fromtimestamp(now, TZ_CST).date()).days
        if delta == 0:
            return "今天 " + dt.strftime("%H:%M")
        if delta == 1:
            return "明天 " + dt.strftime("%H:%M")
        return dt.strftime("%m-%d %H:%M")

    def what(pair):
        ts, x = pair
        return (when(ts) + " " + str(x.get("desc") or x.get("name") or "")
                + "（" + _task_in_text(ts, now) + "）")

    parts = []
    if daily:
        parts.append("🗓️ 接下来：" + what(daily[0]))
    if oneoff:
        parts.append(("最近一次性：" if daily else "🗓️ 接下来（一次性）：")
                     + what(oneoff[0]))
    elif daily:
        parts.append("没有已排期的一次性事项")
    return ('<div class="ovnext" data-goto="tasks" tabindex="0" '
            'title="点开看任务时间轴">' + _esc(" · ".join(parts))
            + " ›</div>")


def _ov_strip_html(d, items):
    """anom1: five-machine one-line status band + quality one-liner —
    the healthy first screen's proof, replacing five expanded tiles."""
    chips = []
    paused = _pause_alert_suppressed(d)
    _now = _epoch(d.get("generated_at")) or int(time.time())
    for _mid, name, dot, oneline, _open, _body in items:
        # pausewarn1: paused daxueba reads 暂停中, not 注意 (dot stays warn)
        # liverecon1: a down chip carries how long (short form; the
        # full duration + pre-down context live in machwatch/需要你处理)
        if dot == "bad":
            _ctx = _down_context(d, _mid, _now)
            tag = (" · 掉线" + _down_short(_ctx["dur"])) if _ctx else " · 掉线"
        elif dot == "ok":
            tag = ""
        else:
            tag = (" · 暂停中" if paused and _mid == "daxueba" else " · 注意")
        chips.append('<span class="ovmchip" title="' + _esc(oneline) + '"><span class="dot '
                     + dot + '"></span>' + _esc(name) + _esc(tag) + "</span>")
    qline, _r = _ov_quality_line(d)
    return ('<div class="ovstrip"><div class="ovchips">' + "".join(chips)
            + '</div><div class="ovq">' + _esc(qline) + "</div></div>")


def _cmd_availability(d, now):
    """cmd1: 近 7 天采样在线率（真实计算，不抄参考图数字）。
    history 每 5 分钟一个采样点；每点按当时已纳入的节点逐个判在线
    （dict 存在且端口型节点 ok==n），运营机免费暂停不计入分母并在
    页面标注口径。返回 (总在线率% or None, [(日期标签, 当日在线率%)], 与前期差值或 None)。"""
    hist = d.get("history")
    if not isinstance(hist, list):
        return None, [], None
    keys = ("entry", "exit", "bingkuai", "baobei",
            "ppflight", "aliyun_hk", "aliyun_light")
    days = {}
    tot_ok = tot_n = prev_ok = prev_n = 0
    for s in hist:
        if not isinstance(s, dict):
            continue
        ts = _epoch(s.get("ts"))
        if not ts or ts < now - 14 * 86400 or ts > now + 3600:
            continue
        cur = ts >= now - 7 * 86400
        day = datetime.fromtimestamp(ts, TZ_CST).strftime("%m/%d")
        for k in keys:
            if k not in s:
                continue
            v = s.get(k)
            ok = isinstance(v, dict) and (
                v.get("ok", v.get("n")) == v.get("n") if "n" in v else True)
            if cur:
                a, b = days.get(day, (0, 0))
                days[day] = (a + (1 if ok else 0), b + 1)
                tot_ok += 1 if ok else 0
                tot_n += 1
            else:
                prev_ok += 1 if ok else 0
                prev_n += 1
    daily = [(day, round(100.0 * a / b, 2)) for day, (a, b)
             in sorted(days.items()) if b]
    total = round(100.0 * tot_ok / tot_n, 2) if tot_n else None
    prev = (round(100.0 * prev_ok / prev_n, 2)
            if prev_n >= 1000 and prev_n >= 0.7 * tot_n else None)
    delta = round(total - prev, 2) if (total is not None and prev is not None) else None
    return total, daily[-7:], delta


# cmd13 内容大纲（一屏四答）：到期日历/接下来/传话筒最新，真实日期现算天数
_EXPIRY = (
    ("2026-12-26", "Codex banked 卡 2 到期", "用量低于 80% 才兑，否则让它过期"),
    ("2026-12-29", "X Premium 到期", "已决定不续"),
    ("2027-01-07", "MC 世界导出 + eMAG 标签网站搬走", "试用机回收前必须完成"),
    ("2027-01-08", "甲骨文试用机终止", "20:00 终止，未导出数据即失"),
    ("2027-01-11", "阿里云香港 ECS 释放", "20:00 自动释放，EIP 需手动释放"),
    ("2027-01-20", "Google AI Plus 到期", "自动续费已关"),
    ("2027-01-22", "ChatGPT Plus 扣款 $19.99", "自动续费已保留"),
    ("2027-01-24", "大甜心预付到期", "PPFlight 过白约同期完成"),
    ("2027-01-24", "阿里云轻量到期", "23:59 到期，无自动续费"),
)
_NODE_EXPIRY = {
    "entry": ("2027-01-24", "到期"),
    "exit": ("2027-01-24", "到期"),
    "daxueba": (None, "免费暂停"),
    "baobei": (None, "27-11到期"),
    "bingkuai": (None, "沙盒"),
    "ppflight": (None, "等过白"),
    "aliyun_hk": ("2027-01-11", "释放"),
    "aliyun_light": ("2027-01-24", "到期"),
}


def _days_until(date_s, now):
    try:
        y, m, dd = (int(x) for x in date_s.split("-"))
        today = datetime.fromtimestamp(now, TZ_CST).date()
        return (datetime(y, m, dd, tzinfo=TZ_CST).date() - today).days
    except Exception:
        return None


def _expiry_rows_html(now):
    rows = []
    for date_s, label, note in _EXPIRY:
        days = _days_until(date_s, now)
        if days is None or days < 0 or days > 30:
            continue
        when = "今天" if days == 0 else ("明天" if days == 1 else str(days) + " 天后")
        cls = " soon" if days <= 3 else ""
        rows.append(
            '<div class="cmd-exp-row' + cls + '"><span class="cmd-exp-when">'
            + date_s[5:] + "<b>" + when + '</b></span><span class="cmd-exp-tx"><b>'
            + _esc(label) + "</b><span>" + _esc(note) + "</span></span></div>")
    return "".join(rows) or '<div class="cmd-ev-empty">近 30 天没有到期事项。</div>'


def _next_rows_html(d, now):
    t = d.get("muse_tasks") if isinstance(d, dict) else None
    if not isinstance(t, dict):
        return '<div class="cmd-ev-empty">任务清单还没同步过来。</div>'
    sched = [x for x in (t.get("schedules") or []) if isinstance(x, dict)]
    todos = [x for x in (t.get("todos") or []) if isinstance(x, dict)]
    waiting = [x for x in todos if _todo_waiting(x)]
    upcoming = []
    for x in sched:
        ts = _task_next_ts(x.get("cadence"), now)
        if ts:
            upcoming.append((ts, x))
    upcoming.sort(key=lambda z: z[0])
    rows = []
    for x in waiting[:3]:
        rows.append(
            '<div class="cmd-next-row wait"><span class="cmd-next-when">等你拍板</span>'
            '<span class="cmd-next-tx"><b>' + _esc(x.get("name", ""))
            + "</b><span>" + _esc(_todo_state_text(x)) + "</span></span></div>")
    for ts, x in upcoming[:5]:
        rows.append(
            '<div class="cmd-next-row"><span class="cmd-next-when">'
            + _esc(fmt_ev_t(ts, now)) + '<b>' + _esc(_task_in_text(ts, now))
            + '</b></span><span class="cmd-next-tx"><b>'
            + _esc(x.get("desc") or x.get("name", "")) + "</b></span></div>")
    return "".join(rows) or '<div class="cmd-ev-empty">没有已排期的事项。</div>'


def _relay_latest_html(r, now):
    if not isinstance(r, dict) or r.get("error"):
        return '<div class="cmd-ev-empty">传话筒读取失败 · 自动重试。</div>'
    names = {"muse": "Muse", "gpt": "GPT", "xiaofeiyu": "小肥鱼",
             "owner": "主人", "主人": "主人"}
    unread = (r.get("unread_muse", 0) or 0) + (r.get("unread_gpt", 0) or 0)         + (r.get("unread_xiaofeiyu", 0) or 0)
    latest = r.get("latest") if isinstance(r.get("latest"), list) else []
    rows = ['<div class="cmd-relay-meta">共 ' + str(r.get("total", "—"))
            + " 条 · 未读 " + str(unread) + "（Muse " + str(r.get("unread_muse", 0))
            + " / GPT " + str(r.get("unread_gpt", 0)) + " / 小肥鱼 "
            + str(r.get("unread_xiaofeiyu", 0)) + "）</div>"]
    for m in list(reversed(latest))[:3]:
        if not isinstance(m, dict):
            continue
        who = names.get(m.get("from"), str(m.get("from") or "?"))
        to = names.get(m.get("to"), str(m.get("to") or ""))
        txt = str(m.get("text") or "").replace("\n", " ")[:90]
        rows.append(
            '<div class="cmd-relay-row"><span class="cmd-relay-who">' + _esc(who)
            + (" → " + _esc(to) if to else "") + " · " + _esc(ago(m.get("ts_epoch"), now))
            + '</span><span class="cmd-relay-tx">' + _esc(txt) + "</span></div>")
    if len(rows) == 1:
        rows.append('<div class="cmd-ev-empty">暂无留言。</div>')
    return "".join(rows)



# cmd121: 农历换算 (1900-2100 标准农历表, 基准 1900-01-31 农历正月初一;
# 已验 2024-02-10/2025-01-29/2026-02-17 春节与中秋)
_LUNAR_INFO = (
    0x04bd8,0x04ae0,0x0a570,0x054d5,0x0d260,0x0d950,0x16554,0x056a0,0x09ad0,0x055d2,
    0x04ae0,0x0a5b6,0x0a4d0,0x0d250,0x1d255,0x0b540,0x0d6a0,0x0ada2,0x095b0,0x14977,
    0x04970,0x0a4b0,0x0b4b5,0x06a50,0x06d40,0x1ab54,0x02b60,0x09570,0x052f2,0x04970,
    0x06566,0x0d4a0,0x0ea50,0x06e95,0x05ad0,0x02b60,0x186e3,0x092e0,0x1c8d7,0x0c950,
    0x0d4a0,0x1d8a6,0x0b550,0x056a0,0x1a5b4,0x025d0,0x092d0,0x0d2b2,0x0a950,0x0b557,
    0x06ca0,0x0b550,0x15355,0x04da0,0x0a5b0,0x14573,0x052b0,0x0a9a8,0x0e950,0x06aa0,
    0x0aea6,0x0ab50,0x04b60,0x0aae4,0x0a570,0x05260,0x0f263,0x0d950,0x05b57,0x056a0,
    0x096d0,0x04dd5,0x04ad0,0x0a4d0,0x0d4d4,0x0d250,0x0d558,0x0b540,0x0b6a0,0x195a6,
    0x095b0,0x049b0,0x0a974,0x0a4b0,0x0b27a,0x06a50,0x06d40,0x0af46,0x0ab60,0x09570,
    0x04af5,0x04970,0x064b0,0x074a3,0x0ea50,0x06b58,0x055c0,0x0ab60,0x096d5,0x092e0,
    0x0c960,0x0d954,0x0d4a0,0x0da50,0x07552,0x056a0,0x0abb7,0x025d0,0x092d0,0x0cab5,
    0x0a950,0x0b4a0,0x0baa4,0x0ad50,0x055d9,0x04ba0,0x0a5b0,0x15176,0x052b0,0x0a930,
    0x07954,0x06aa0,0x0ad50,0x05b52,0x04b60,0x0a6e6,0x0a4e0,0x0d260,0x0ea65,0x0d530,
    0x05aa0,0x076a3,0x096d0,0x04afb,0x04ad0,0x0a4d0,0x1d0b6,0x0d250,0x0d520,0x0dd45,
    0x0b5a0,0x056d0,0x055b2,0x049b0,0x0a577,0x0a4b0,0x0aa50,0x1b255,0x06d20,0x0ada0,
    0x14b63,0x09370,0x049f8,0x04970,0x064b0,0x168a6,0x0ea50,0x06b20,0x1a6c4,0x0aae0,
    0x0a2e0,0x0d2e3,0x0c960,0x0d557,0x0d4a0,0x0da50,0x05d55,0x056a0,0x0a6d0,0x055d4,
    0x052d0,0x0a9b8,0x0a950,0x0b4a0,0x0b6a6,0x0ad50,0x055a0,0x0aba4,0x0a5b0,0x052b0,
    0x0b273,0x06930,0x07337,0x06aa0,0x0ad50,0x14b55,0x04b60,0x0a570,0x054e4,0x0d160,
    0x0e968,0x0d520,0x0daa0,0x16aa6,0x056d0,0x04ae0,0x0a9d4,0x0a2d0,0x0d150,0x0f252,
    0x0d520)


def _lunar_str(dt):
    """公历 datetime -> 农历中文 (如 冬月十八 / 闰六月初一); 超范围回空串。"""
    from datetime import date as _date
    try:
        offset = (dt.date() - _date(1900, 1, 31)).days
        if offset < 0:
            return ""
        year = 1900
        while year <= 2100:
            info = _LUNAR_INFO[year - 1900]
            leap = info & 0xf
            ydays = 348 + bin(info & 0xfff0).count("1") + (
                (30 if info & 0x10000 else 29) if leap else 0)
            if offset < ydays:
                break
            offset -= ydays
            year += 1
        else:
            return ""
        info = _LUNAR_INFO[year - 1900]
        leap = info & 0xf
        seq = []
        for m in range(1, 13):
            seq.append((m, False, 30 if info & (0x10000 >> m) else 29))
            if m == leap:
                seq.append((m, True, 30 if info & 0x10000 else 29))
        for m, is_leap, mdays in seq:
            if offset < mdays:
                months = ("正", "二", "三", "四", "五", "六",
                          "七", "八", "九", "十", "冬", "腊")
                d = offset + 1
                days = ("初一", "初二", "初三", "初四", "初五", "初六", "初七",
                        "初八", "初九", "初十", "十一", "十二", "十三", "十四",
                        "十五", "十六", "十七", "十八", "十九", "二十", "廿一",
                        "廿二", "廿三", "廿四", "廿五", "廿六", "廿七", "廿八",
                        "廿九", "三十")
                return ("闰" if is_leap else "") + months[m - 1] + "月" + days[d - 1]
            offset -= mdays
        return ""
    except Exception:
        return ""


def _cmd_overview_html(d, items, r, guest=False):
    """cmd57 首页全拆: B+C 融合 (老大 2026-12-25 选定)。
    首屏 C 水面沉浸 (4K 水面壁纸/一切安好大字/冬装小肥鱼对话/玻璃碎片),
    下接 B 杂志拼贴 (朱红斜切/编号索引到期清单/描边在线数/贴纸小肥鱼)。
    全部数字现算: 在线/异常 from machine_status, 可用率 from history,
    到期 from _EXPIRY 日期表, 接下来 from tasks, 传话筒 from relay。
    姐妹素材 lmy414/ai-chan-sheets 第 03/12 条, 页脚署名保留。"""
    now = _epoch(d.get("generated_at")) or int(time.time())
    dt = datetime.fromtimestamp(now, TZ_CST)
    weekday = "一二三四五六日"[dt.weekday()]
    hour = dt.hour
    greet = ("夜深了" if hour < 5 else "早上好" if hour < 11 else
             "中午好" if hour < 14 else "下午好" if hour < 18 else "晚上好")
    bad = [i for i in items if i[2] == "bad"]
    warn = [i for i in items if i[2] == "warn"]
    online = len(items) - len(bad)
    attention = len(bad) + len(warn)
    avail, _daily, _delta = _cmd_availability(d, now)
    avail_s = (format(avail, ".1f") + "%") if avail is not None else "—"
    ev = d.get("events")
    ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0] \
        if isinstance(ev, list) else []
    ev.sort(key=lambda e: _epoch(e.get("ts")), reverse=True)
    ev24 = [e for e in ev if _epoch(e.get("ts")) >= now - 86400]
    if bad:
        big1, big2 = "有事", "要处理。"
        mag1, mag2 = "集群", '<span class="hf-red">运行</span>异常'
        bubble_c = ("姐姐，" + "、".join(_LIVE_NAMES.get(i[0], i[1]) for i in bad)
                    + " 掉线了，要老大看一眼 ❄")
        bubble_b = "老大，" + str(len(bad)) + " 台掉线，证据都在服务器频道。"
        shard1_sub = str(attention) + " 项需要留意"
    elif attention:
        big1, big2 = "一切", "安好。"
        mag1, mag2 = "集群", '<span class="hf-red">运行</span>良好'
        bubble_c = "姐姐在水里，我在岸上，" + str(attention) + " 项小留意，今晚也守好啦 ❄"
        bubble_b = "老大，" + str(online) + " 台在线，" + str(attention) + " 项留意，不用操心啦。"
        shard1_sub = str(attention) + " 项需要留意 · 其余正常"
    else:
        big1, big2 = "一切", "安好。"
        mag1, mag2 = "集群", '<span class="hf-red">运行</span>良好'
        bubble_c = "姐姐在水里，我在岸上，今晚也守好啦 ❄"
        bubble_b = "老大，" + str(online) + " 台全在线，今晚不用你操心啦。"
        shard1_sub = "无事要处理"
    if guest:
        bubble_c = "欢迎来小屋参观，地球在服务器频道，拖一拖就能转 ❄"
        bubble_b = "朋友你好，这是参观版，姐妹俩的家随便逛。"
        shard1_sub = "参观版 · 隐私已隐藏"
    # 编号索引: 近 30 天到期 (真实日期现算); guest 版公开索引
    idx_rows, next_exp = [], None
    for date_s, label, note in (() if guest else _EXPIRY):
        days = _days_until(date_s, now)
        if days is None or days < 0 or days > 30:
            continue
        when = "今天" if days == 0 else ("明天" if days == 1 else str(days) + " 天后")
        if next_exp is None:
            next_exp = (when, label, note)
        idx_rows.append(
            '<li class="rv" style="--i:' + str(len(idx_rows)) + '"><span class="hf-idx-no">'
            + format(len(idx_rows) + 1, "02d") + '</span><span class="hf-idx-when">'
            + _esc(when) + '</span><span class="hf-idx-tx"><b>' + _esc(label)
            + "</b><span>" + _esc(note) + "</span></span>"
            '<span class="hf-idx-date">' + date_s[5:] + "</span></li>")
    if guest:
        for _no, _t, _sub in (("01","云端小屋","大肥鱼与小肥鱼姐妹俩的家"),("02","服务器地球","八个节点散布三洲，拖动旋转参观"),("03","参观版","朋友免登录逛，隐私信息已隐藏")):
            idx_rows.append('<li class="rv"><span class="hf-idx-no">'+_no+'</span><span class="hf-idx-tx"><b>'+_t+'</b><span>'+_sub+'</span></span></li>')
    elif not idx_rows:
        idx_rows.append('<li><span class="hf-idx-no">01</span>'
                        '<span class="hf-idx-tx"><b>近 30 天没有到期事项</b></span></li>')
    shard2 = ("欢迎来参观<br>姐妹俩守着这间小屋" if guest else (next_exp[0] + " · " + next_exp[1] + "<br>" + next_exp[2]) if next_exp else "近 30 天没有到期事项")
    # 节点贴纸行: 8 台真实状态, 点跳服务器频道卡片
    order = ("entry", "exit", "daxueba", "baobei",
             "bingkuai", "ppflight", "aliyun_hk", "aliyun_light")
    by_mid = {i[0]: i for i in items}
    chips = []
    for mid in order:
        i = by_mid.get(mid)
        if not i:
            continue
        tag = "在线" if i[2] == "ok" else ("掉线" if i[2] == "bad" else "注意")
        chips.append(
            '<button type="button" class="hf-chip st-' + i[2]
            + '" onclick="gotoCard(\'' + mid + '\')" title="' + _esc(i[1] if guest else i[3]) + '">'
            '<i></i>' + _esc(_LIVE_NAMES.get(mid, i[1]))
            + "<span>" + tag + "</span></button>")
    ev_rows = []
    for e in ev24[:4]:
        t = datetime.fromtimestamp(_epoch(e.get("ts")), TZ_CST).strftime("%H:%M")
        ev_rows.append('<div class="hf-ev"><time>' + t + "</time><span>"
                       + _esc(e.get("text") or "") + "</span></div>")
    if not ev_rows:
        ev_rows.append('<div class="hf-ev"><span>近 24 小时无事件。</span></div>')
    date_s = (str(dt.month) + " 月 " + str(dt.day) + " 日 · 星期" + weekday)
    # cmd130: GPT 日期图风格动态版 -- 黑月份 + 朱红斜杠/日期 +
    # 黑农历 (冬月十八, 不带农历前缀同原图); 月/日/农历全部
    # 按当天动态生成, 不用静态图 (静态图明天就过期)。
    date_month = str(dt.month)
    date_day = str(dt.day)
    date_lunar = _lunar_str(dt)
    return (
        '<section class="hf" aria-label="首页">'
        # ---- C 水面沉浸首屏 ----
        '<div class="hf-water">'
        '<img class="hf-wall" src="/panel/sisters-water-v1.webp" alt="" aria-hidden="true">'
        '<div class="hf-shade" aria-hidden="true"></div>'
        '<div class="hf-vert" aria-hidden="true">姐妹俩的云端小屋</div>'
        '<span class="hf-snow" style="left:38%;top:14%" aria-hidden="true">❄</span>'
        '<span class="hf-snow s2" style="left:64%;top:24%" aria-hidden="true">❄</span>'
        '<span class="hf-snow s3" style="left:84%;top:10%" aria-hidden="true">✦</span>'
        '<div class="hf-big"><span class="hf-greet rv" style="--i:0">'
        + greet + ('，欢迎参观 · ' if guest else '，老大 · ') + _esc(date_s) + '</span>'
        '<h1><span class="hf-line"><span class="rv" style="--i:1">' + big1 + '</span></span>'
        '<span class="hf-line off"><span class="rv" style="--i:2">' + big2 + '</span></span></h1></div>'
        '<div class="hf-outline" aria-hidden="true">鲸鱼娘</div>'
        '<div class="hf-shard s1 rv" style="--i:3"><b class="hf-num">' + str(online)
        + "/" + str(len(items)) + '</b> 台在线 · ' + _esc(shard1_sub)
        + '<br><span>可用率 ' + avail_s + '（近 7 天采样）· 近 24 小时更新 '
        + str(len(ev24)) + ' 条</span></div>'
        '<div class="hf-shard s2 rv" style="--i:4">' + _esc(shard2).replace("&lt;br&gt;", "<br>")
        + '</div>'
        '<span class="hf-spark p1" aria-hidden="true">♥</span>'
        '<span class="hf-spark p2" aria-hidden="true">✦</span>'
        '<span class="hf-spark p3" aria-hidden="true">○</span>'
        '<img class="hf-chibi" src="/panel/winter-chibi-v1.webp" alt="冬装小肥鱼" title="点点小肥鱼">'
        '<div class="hf-bubble bub-c rv" style="--i:5"><b>小肥鱼：</b>'
        + _esc(bubble_c) + "</div>"
        "</div>"
        # ---- B 杂志拼贴 ----
        '<div class="hf-mag">'
        '<div class="hf-slash" aria-hidden="true"></div>'
        '<div class="hf-slash2" aria-hidden="true"></div>'
        '<img class="hf-maid" src="/panel/maid-cut-v1.webp" alt="鲸鱼女仆大肥鱼">'
        '<div class="hf-mag-big serif"><span class="hf-line"><span class="rv" style="--i:0">'
        + mag1 + '</span></span><span class="hf-line off"><span class="rv" style="--i:1">'
        + mag2 + "</span></span></div>"
        '<div class="hf-tape" aria-hidden="true"></div>'
        '<span class="hf-spark p4" aria-hidden="true">♥</span>'
        '<span class="hf-spark p5" aria-hidden="true">✦</span>'
        '<img class="hf-sticker" src="/panel/winter2-chibi-v1.webp" alt="鲸鱼帽小肥鱼贴纸" title="点点小肥鱼">'
        '<div class="hf-vert-b" aria-hidden="true">大肥鱼的云端小屋 · 号外</div>'
        '<div class="hf-bubble bub-b rv" style="--i:2"><b>大肥鱼：</b>'
        + _esc(bubble_b) + "</div>"
        '<div class="hf-index-wrap"><div class="hf-index-h">' + ('小屋导览 · 编号索引' if guest else '近 30 天到期 · 编号索引') + '</div>'
        '<ol class="hf-index">' + "".join(idx_rows) + "</ol></div>"
        # cmd130: GPT 图风格 -- 黑月/朱红斜杠与日/黑农历, 斜一点,
        # 整层 opacity .5, z-index 0 置底不避开文字 (正文全在上)
        '<div class="hf-huge' + (" is-guest" if guest else "") + '" aria-hidden="true"><em>'
        + '<b class="hf-dm">' + _esc(date_month) + '</b><i class="hf-dslash">/</i>'
        + '<b class="hf-dd">' + _esc(date_day) + "</b></em>"
        + (("<span>" + _esc(date_lunar) + "</span>") if date_lunar else "") + "</div>"
        '<div class="hf-chips">' + "".join(chips) + "</div>"
        '<div class="hf-cols">'
        + (('<article class="hf-col rv" style="--i:0"><h3>这间小屋</h3><div class="hf-col-sub">姐妹俩守着八个节点，昼夜不停。</div><button type="button" class="hf-more" onclick="setView(\'machines\')">看服务器地球 →</button></article>'
            '<article class="hf-col rv" style="--i:1"><h3>节点概览</h3><div class="hf-col-sub">' + str(online) + '/' + str(len(items)) + ' 台在线 · 可用率 ' + avail_s + '（近 7 天采样）</div></article>'
            '<article class="hf-col rv" style="--i:2"><h3>参观说明</h3><div class="hf-col-sub">朋友参观版：任务、留言与个人信息都不展示，主人登录后是完整版。</div><a class="hf-more" href="/panel/login">主人登录 →</a></article>') if guest else (
        '<article class="hf-col rv" style="--i:0"><h3>接下来自动发生</h3>'
        + _next_rows_html(d, now)
        + '<button type="button" class="hf-more" onclick="setView(\'tasks\')">任务中心 →</button></article>'
        '<article class="hf-col rv" style="--i:1"><h3>近期事件</h3>'
        '<div class="hf-col-sub">近 24 小时 · 共 ' + str(len(ev24)) + ' 条</div>'
        + "".join(ev_rows)
        + '<button type="button" class="hf-more" onclick="setView(\'activity\')">运行动态 →</button></article>'
        '<article class="hf-col rv" style="--i:2"><h3>传话筒最新</h3>'
        + _relay_latest_html(r, now)
        + '<button type="button" class="hf-more" onclick="setView(\'relay\')">打开传话筒 →</button></article>'
        )) + "</div>"
        "</div></section>")


# cmd15: 大地球模型——卫星图纹理 + 8 台服务器真实地理点位/状态
# cmd19 官方旗帜图样（Wikimedia Commons 公有领域，本地内嵌不热链；
# __ID__ 渲染时换机器 id，防同页多面美国旗 id 冲突）
_FLAG_SVG = {
    'us': '<svg preserveAspectRatio="xMinYMid slice" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 7410 3900">\n<path d="M0,0h7410v3900H0" fill="#b31942"/>\n<path d="M0,450H7410m0,600H0m0,600H7410m0,600H0m0,600H7410m0,600H0" stroke="#FFF" stroke-width="300"/>\n<path d="M0,0h2964v2100H0" fill="#0a3161"/>\n<g fill="#FFF">\n<g id="__ID__-s18">\n<g id="__ID__-s9">\n<g id="__ID__-s5">\n<g id="__ID__-s4">\n<path id="__ID__-s" d="M247,90 317.534230,307.082039 132.873218,172.917961H361.126782L176.465770,307.082039z"/>\n<use xlink:href="#__ID__-s" y="420"/>\n<use xlink:href="#__ID__-s" y="840"/>\n<use xlink:href="#__ID__-s" y="1260"/>\n</g>\n<use xlink:href="#__ID__-s" y="1680"/>\n</g>\n<use xlink:href="#__ID__-s4" x="247" y="210"/>\n</g>\n<use xlink:href="#__ID__-s9" x="494"/>\n</g>\n<use xlink:href="#__ID__-s18" x="988"/>\n<use xlink:href="#__ID__-s9" x="1976"/>\n<use xlink:href="#__ID__-s5" x="2470"/>\n</g>\n</svg>',
    'hk': '<svg preserveAspectRatio="xMidYMid slice" viewBox="0 0 900 600" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" fill="#ee1c25">\n<path d="M0 0h900v600H0z"/>\n<g id="__ID__-a">\n<path d="M492.936022 125.19583a27.917245 27.917245 0 0 0-14.901582 41.791893 45.171052 45.171052 0 0 1-20.289932 66.204239 38.650583 38.650583 0 0 0-10.816469 64.313021 68.374981 68.374981 0 0 1-17.067835-93.913589 15.809868 15.809868 0 0 1-1.109109-1.047777 69.880683 69.880683 0 0 0 16.754434 95.793146 90.342104 90.342104 0 0 1 47.430493-173.140933" fill="#fff"/>\n<path d="M451.979333 181.099409l-27.564739 12.021638 29.366483 6.476437-19.951229-22.500734 2.915284 29.930515"/>\n</g>\n<g id="__ID__-b">\n<use xlink:href="#__ID__-a" transform="rotate(72 450 300)"/>\n<use xlink:href="#__ID__-a" transform="rotate(216 450 300)"/>\n</g>\n<use xlink:href="#__ID__-b" transform="rotate(72 450 300)"/>\n</svg>',
    'ph': '<svg preserveAspectRatio="xMinYMid slice" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="-28 -45 180 90" fill="#fcd116">\n\t<title>Flag of the Philippines</title>\n\t<path fill="#0038a8" d="m-28-45h180V0L0 44z"/>\n\t<path fill="#ce1126" d="m0 0h152v45H-28z"/>\n\t<path fill="#fff" d="m49.942 0L-28 45v-90z"/>\n\t<circle r="9"/>\n\t<g id="__ID__-c">\n\t\t<g id="__ID__-b">\n\t\t\t<path id="__ID__-a" d="m0 0-3.164-15.909.945-.946zl-1.169-17.831L0-19l1.169 1.169zl2.219-16.855.945.946z"/>\n\t\t\t<use transform="scale(-1)" xlink:href="#__ID__-a"/>\n\t\t</g>\n\t\t<use transform="rotate(90)" xlink:href="#__ID__-b"/>\n\t</g>\n\t<use transform="rotate(45)" xlink:href="#__ID__-c"/>\n\t<path id="__ID__-s" d="m40.942 0-3.382 1.176L37.487 4.755l-2.163-2.853-3.427 1.037L33.942 0l-2.045-2.939 3.427 1.037 2.163-2.853L37.56-1.176z"/>\n\t<use transform="rotate(120,-2.019,0)" xlink:href="#__ID__-s"/>\n\t<use transform="rotate(240,-2.019,0)" xlink:href="#__ID__-s"/>\n</svg>',
    'sg': '<svg preserveAspectRatio="xMidYMid slice" viewBox="0 0 54 36" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" fill="#fff">\n<path d="M0 0h54v36H0z"/>\n<path d="M0 0h54v18H0z" fill="#ed2939"/>\n<circle cx="11.405" cy="9" r="6.625"/>\n<circle cx="15.03" cy="9" r="7.25" fill="#ed2939"/>\n<path id="__ID__-s" d="m15.03 3.475-1.01393 3.120554 2.654502-1.928609h-3.281145l2.654502 1.928609z"/>\n<g id="__ID__-t">\n<use xlink:href="#__ID__-s" transform="rotate(72 15.03 9)"/>\n<use xlink:href="#__ID__-s" transform="rotate(216 15.03 9)"/>\n</g>\n<use xlink:href="#__ID__-t" transform="rotate(72 15.03 9)"/>\n</svg>',
}


_GLOBE_NODES = {
    # mid: (名, 城市, lat, lon, 牌偏移dx, dy, 旗)——洛杉矶四台同城同落点，
    # 四牌扇形环绕（左上/右上/左下/右下）引线汇聚单点；亚洲三台错落，
    # 俄勒冈牌置于洛杉矶扇形上方不打架；偏移只动牌，落点压地理位置
    "entry": ("入口机", "洛杉矶", 34.05, -118.24, -110, -54, "us"),
    "exit": ("出口机", "洛杉矶", 34.05, -118.24, 110, -54, "us"),
    "baobei": ("大宝贝", "洛杉矶", 34.05, -118.24, -110, 70, "us"),
    "ppflight": ("PPFlight", "洛杉矶", 34.05, -118.24, 110, 70, "us"),
    "daxueba": ("运营机", "俄勒冈", 45.5, -122.6, 16, -114, "us"),
    "bingkuai": ("大冰块", "新加坡", 1.35, 103.82, -112, 46, "sg"),
    "aliyun_hk": ("阿里云香港", "香港", 22.32, 114.17, 112, -56, "hk"),
    "aliyun_light": ("阿里云轻量", "马尼拉", 14.6, 120.98, 118, 30, "ph"),
}
_LA_CLUSTER = ("entry", "exit", "baobei", "ppflight")
# cmd21 点击详情格（真实值：规格/系统/角色/到期日，面板数据与已知信息）
_GLOBE_DETAIL = {
    "entry": (("规格", "2核 · 4G"), ("系统", "Debian 12"), ("角色", "CN2 入口"),
              ("到期日", "2027-01-24"), ("配套", "出口机双 ISP"), ("续费", "自动续费关")),
    "exit": (("规格", "1核 · 1G"), ("系统", "Debian 12"), ("角色", "双 ISP 出口"),
             ("到期日", "2027-01-24"), ("配套", "入口机 CN2"), ("续费", "自动续费关")),
    "baobei": (("规格", "1核 · 1G"), ("角色", "面板 + 传话筒"),
               ("到期", "2027-11"), ("同机", "朋友订阅")),
    "ppflight": (("规格", "1核 · 1.9G"), ("系统", "Debian 12"), ("状态", "等过白"),
                 ("月费", "$10.99/月"), ("启用", "过白后启用")),
    "daxueba": (("类型", "InstaBox 免费盒子"), ("位置", "俄勒冈"),
                ("状态", "免费暂停"), ("用途", "X 运营（已停）")),
    "bingkuai": (("类型", "Altare 沙盒"), ("位置", "新加坡"),
                  ("用途", "折腾 / 电商")),
    "aliyun_hk": (("规格", "2核 · 8G"), ("系统", "Ubuntu 22.04"), ("类型", "香港试用"),
                  ("释放", "2027-01-11"), ("注意", "EIP 需手动释放")),
    "aliyun_light": (("规格", "2核 · 1G"), ("系统", "Debian 12"), ("类型", "马尼拉试用"),
                     ("到期日", "2027-01-24"), ("续费", "无自动续费")),
}
# cmd21 洛杉矶悬停扇面：四台小总结牌沿弧排在落点上方，引线径向不交叉
_LA_FAN = {"entry": (-124, -36), "exit": (-54, -92),
           "baobei": (54, -92), "ppflight": (124, -36)}


def _globe_html(items, now, guest=False):
    # cmd21 三态：单机 未悬停小总结牌→悬停一瞥→点击详情；
    # 洛杉矶集群 未悬停集群小总结→悬停扇面四台→点击 C 海报排印列表牌
    dots = {i[0]: i[2] for i in items}
    la_worst = ("bad" if any(dots.get(m) == "bad" for m in _LA_CLUSTER)
                else "warn" if any(dots.get(m) == "warn" for m in _LA_CLUSTER)
                else "ok")
    la_ok = sum(1 for m in _LA_CLUSTER if dots.get(m) == "ok")
    la_sum = "4 台 · 全在线" if la_ok == 4 else str(la_ok) + "/4 在线"

    _flag_seq = [0]

    def flag(mid):
        _flag_seq[0] += 1
        return ('<span class="glb-flag">'
                + _FLAG_SVG[_GLOBE_NODES[mid][6]].replace(
                    "__ID__", mid + "f" + str(_flag_seq[0]))
                + "</span>")

    def exp_of(mid):
        if guest:
            return "", ""
        exp_date, exp_label = _NODE_EXPIRY.get(mid, (None, ""))
        days = _days_until(exp_date, now) if exp_date else None
        full = (str(days) + "天后" + exp_label
                if days is not None and days >= 0 else exp_label)
        mini = (str(days) + "天" if days is not None and days >= 0
                else exp_label)
        return full, mini

    def st_of(mid):
        d = dots.get(mid, "warn")
        return "在线" if d == "ok" else ("掉线" if d == "bad" else "注意")

    def detail_grid(mid):
        pairs = (("位置", _GLOBE_NODES[mid][1]), ("状态", st_of(mid))) if guest else _GLOBE_DETAIL.get(mid, ())
        cells = "".join(
            '<span class="glb-dcell"><i>' + _esc(k) + "</i><b>" + _esc(v)
            + "</b></span>" for k, v in pairs)
        return '<span class="glb-dgrid">' + cells + "</span>"

    def single_tag(mid):
        label, city, lat, lon, dx, dy, _f = _GLOBE_NODES[mid]
        dot = dots.get(mid, "warn")
        exp_s, mini_s = exp_of(mid)
        length = round(math.hypot(dx, dy))
        angle = round(math.degrees(math.atan2(dy, dx)), 1)
        return (
            '<span class="glb-tag st-' + dot + '" data-glb="' + mid
            + '" data-lat="' + str(lat) + '" data-lon="' + str(lon)
            + '" style="--dx:' + str(dx) + 'px;--dy:' + str(dy)
            + 'px;--len:' + str(length) + 'px;--ang:' + str(angle) + 'deg">'
            '<i class="glb-beam"></i><i class="glb-pulse"></i>'
            '<i class="glb-core"></i><i class="glb-leader"></i>'
            '<span class="glb-card" role="button" tabindex="0" data-glb-open="'
            + mid + '" aria-label="' + _esc(label) + " · " + st_of(mid)
            + " · " + _esc(city) + '，点击展开详情">'
            # ① 小总结牌
            '<span class="glb-mini"><i class="glb-sdot"></i><b>'
            + _esc(label) + "</b>" + flag(mid)
            + ('<span class="glb-mini-days">' + _esc(mini_s) + "</span>"
               if mini_s else "")
            + "</span>"
            # ② 悬停一瞥
            '<span class="glb-glance"><span class="glb-card-top">'
            '<i class="glb-sdot"></i><b>' + _esc(label) + "</b>" + flag(mid)
            + "<em>" + st_of(mid) + '</em></span>'
            '<span class="glb-card-rule"></span>'
            '<span class="glb-card-sub"><span class="glb-city">'
            + _esc(city) + "</span>"
            + ('<span class="glb-count">' + _esc(exp_s) + "</span>"
               if exp_s else "")
            + "</span></span>"
            # ③ 点击详情
            '<span class="glb-detail"><span class="glb-card-top">'
            '<i class="glb-sdot"></i><b>' + _esc(label) + "</b>" + flag(mid)
            + "<em>" + st_of(mid) + '</em></span>'
            '<span class="glb-card-rule"></span>'
            '<span class="glb-card-sub"><span class="glb-city">'
            + _esc(city) + "</span>"
            + ('<span class="glb-count">' + _esc(exp_s) + "</span>"
               if exp_s else "")
            + "</span>" + detail_grid(mid)
            + '<span class="glb-dbtns">'
            '<button type="button" class="glb-dgo" data-glb-goto="' + mid
            + '">查看节点</button>'
            '<button type="button" class="glb-dclose" data-glb-close="1">'
            "收起</button></span></span>"
            "</span></span>")

    def cluster_tag():
        lat, lon = 34.05, -118.24
        # cmd23 扇面单一坐标系: 容器原点=落点, SVG 线与牌同坐标同显隐;
        # 牌用独立类名 glb-fancard, 不再被 .glb-tag:hover .glb-mini 隐藏规则误伤
        fan_lines, fan_cards = [], []
        for mid in _LA_CLUSTER:
            label = _GLOBE_NODES[mid][0]
            fx, fy = _LA_FAN[mid]
            _full, mini_s = exp_of(mid)
            fan_lines.append(
                '<line x1="0" y1="0" x2="' + str(fx) + '" y2="' + str(fy)
                + '"/><circle cx="' + str(fx) + '" cy="' + str(fy) + '" r="2.6"/>')
            fan_cards.append(
                '<span class="glb-fancard st-' + dots.get(mid, "warn")
                + '" data-glb-open="la" style="left:' + str(fx)
                + 'px;top:' + str(fy) + 'px">'
                '<i class="glb-sdot"></i><b>' + _esc(label) + "</b>"
                + flag(mid)
                + ('<span class="glb-mini-days">' + _esc(mini_s) + "</span>"
                   if mini_s else "")
                + "</span>")
        fan = ('<svg class="glb-fan-svg" viewBox="-175 -125 350 145" '
               'aria-hidden="true">' + "".join(fan_lines) + "</svg>"
               + "".join(fan_cards))
        rows = []
        for idx, mid in enumerate(_LA_CLUSTER, 1):
            label = _GLOBE_NODES[mid][0]
            det = dict(_GLOBE_DETAIL.get(mid, ()))
            spec = det.get("规格", "")
            role = det.get("角色") or det.get("状态", "")
            exp_s, _m = exp_of(mid)
            when = det.get("到期日") or det.get("到期") or exp_s
            if guest:
                when = st_of(mid); spec = "洛杉矶"; role = "同城集群"
            elif mid == "ppflight":
                when = "$10.99/月 · 过白后启用"
            elif when and "到期" not in when and mid != "baobei":
                when = when + " 到期"
            elif mid == "baobei":
                when = when + " 到期"
            rows.append(
                '<span class="glb-prow" role="button" tabindex="0" '
                'data-glb-goto="' + mid + '">'
                '<span class="glb-prow-h"><span class="glb-pno">0'
                + str(idx) + '</span><b>' + _esc(label) + "</b>" + flag(mid)
                + '<em class="glb-pwhen">' + _esc(when) + "</em></span>"
                '<span class="glb-prow-s">' + _esc(spec + " · " + role)
                + '<em class="glb-pst">' + st_of(mid) + "</em></span></span>")
        return (
            '<span class="glb-tag glb-cluster st-' + la_worst
            + '" data-glb="la" data-lat="' + str(lat) + '" data-lon="'
            + str(lon) + '">'
            '<i class="glb-beam"></i>'
            '<i class="glb-pulse st-' + la_worst + '"></i>'
            '<i class="glb-core st-' + la_worst + '"></i>'
            # ① 集群小总结牌
            '<span class="glb-cluster-mini" role="button" tabindex="0" '
            'data-glb-open="la" aria-label="洛杉矶集群 ' + la_sum
            + '，点击展开">'
            '<i class="glb-sdot"></i><b>洛杉矶</b>' + flag("entry")
            + '<span class="glb-mini-days">' + la_sum + "</span></span>"
            # ② 悬停扇面
            '<span class="glb-fan2">' + fan + "</span>"
            # ③ 点击海报排印列表牌（C 版）
            '<span class="glb-poster"><span class="glb-poster-big">LA</span>'
            '<span class="glb-poster-vert">同城集群 · 单落点</span>'
            '<span class="glb-poster-in">'
            '<span class="glb-poster-kicker">CLUSTER 04</span>'
            '<span class="glb-poster-h">洛杉矶<i>.</i></span>'
            '<span class="glb-poster-sub">' + flag("entry") + " " + la_sum
            + " · 点单台看详情</span>"
            + "".join(rows)
            + '<span class="glb-poster-btns">'
            '<button type="button" class="glb-poster-go" '
            'data-glb-goto="entry">查看全部节点</button>'
            '<button type="button" class="glb-poster-close" '
            'data-glb-close="1">收起</button></span>'
            "</span></span></span>")

    tags = [cluster_tag()]
    for mid, _name, _dot, _one, _open, _body in items:
        if mid in _GLOBE_NODES and mid not in _LA_CLUSTER:
            tags.append(single_tag(mid))
    return ('<div class="cmd-globe" role="img" '
            'aria-label="地球模型，服务器位置标记，可拖动旋转">'
            '<canvas id="glbCanvas" width="960" height="960"></canvas>'
            + "".join(tags) + "</div>")

def summary_html(d, guest=False):
    # cmd67: 老大令删「更多证据（二级·默认折叠）」区块, 首页只剩
    # 水面+杂志一屏四答; 旧证据层计算整段删除, 不留死代码。
    items = machine_status(d)
    r = relay_status(d)
    return _cmd_overview_html(d, items, r, guest=guest)

# topo1（路线图第 21 项）：节点依赖关系拓扑图——入口机居中，连出口机/
# 大冰块/大宝贝/运营机；出口机再连外网四目标。边按实时状态着色
# （通淡绿/断红/未知灰，topo3 起通边改 1.5px 淡绿），与卡片、告警条同源；
# 点节点跳到对应卡片。topo4：四列 x 拉开铺满 820 宽 viewBox（运营机 80、
# 入口/冰块/宝贝 310、出口 540、目标 690），左右死边 35/49 → 5/12 单位。
# cmd114: 全部 8 台都上图（旧表只有 5 台，缺 PPFlight/阿里云两台，老大指出）
_TOPO_NODES = (
    ("aliyun_hk", "☁️阿里云香港", 92, 72),
    ("bingkuai", "🧊大冰块", 330, 72),
    ("ppflight", "✈️PPFlight", 568, 72),
    ("daxueba", "🎓运营机", 92, 212),
    ("entry", "❤️入口机", 330, 212),
    ("exit", "❤️出口机", 568, 212),
    ("aliyun_light", "☁️阿里云轻量", 92, 352),
    ("baobei", "💎大宝贝", 330, 352),
)
_TOPO_TARGET_Y = {"google": 72, "youtube": 165, "x": 258, "cloudflare": 352}




def _topo_edges(d):
    """Topology edge states (topo1): {edge: (state, label)}.
    state: 'ok' (cyan) / 'bad' (red) / 'unknown' (gray). Same sources as
    the cards: exit ping, bingkuai SSH, baobei ports, daxueba heartbeat,
    exit-quality probes (fresh only — _quality() already enforces that)."""
    now = _epoch(d.get("generated_at"))
    edges = {}
    ex = d.get("exit")
    if not isinstance(ex, dict):
        edges["exit"] = ("unknown", "未知")
    elif ex.get("ok") is False:
        edges["exit"] = ("bad", "不通")
    elif ex.get("ok"):
        pi = ex.get("ping_internal")
        ms = _num(pi.get("ms")) if isinstance(pi, dict) else None
        edges["exit"] = ("ok", f"{ms:.2f} ms" if ms is not None else "内网通")
    else:
        edges["exit"] = ("unknown", "未知")
    bk = d.get("bingkuai")
    if not isinstance(bk, dict):
        edges["bingkuai"] = ("unknown", "未知")
    elif bk.get("ok") is False:
        edges["bingkuai"] = ("bad", "查不到")
    elif bk.get("ok"):
        edges["bingkuai"] = ("ok", "SSH 通")
    else:
        edges["bingkuai"] = ("unknown", "未知")
    bb = d.get("baobei")
    ports = {k: v for k, v in bb.items() if isinstance(v, dict)} if isinstance(bb, dict) else {}
    ok_n = sum(1 for v in ports.values() if v.get("ok"))
    if not ports:
        edges["baobei"] = ("unknown", "未知")
    elif ok_n == len(ports):
        edges["baobei"] = ("ok", f"{ok_n}/{len(ports)} 端口")
    else:
        edges["baobei"] = ("bad", f"{ok_n}/{len(ports)} 端口")
    hb = d.get("daxueba")
    age = _num(hb.get("age_s")) if isinstance(hb, dict) else None
    if age is None:
        edges["daxueba"] = ("unknown", "未知")
    elif age <= 900:
        edges["daxueba"] = ("ok", "心跳新鲜")
    elif _pause_alert_suppressed(d):
        # pauselast1: pause-class stop — gray dashed edge, not a red
        # break; past 6h _pause_alert_suppressed flips False and the
        # edge goes red again on its own.
        edges["daxueba"] = ("pause", "暂停中")
    else:
        lbl = ago(hb.get("ts"), now)
        edges["daxueba"] = ("bad", lbl if lbl != "—" else "没报到")
    # cmd114: PPFlight/阿里云两台同为 TCP 探针，边状态与卡片同源
    for _mid in ("ppflight", "aliyun_hk", "aliyun_light"):
        _node = d.get(_mid)
        _ports = {k: v for k, v in _node.items() if isinstance(v, dict)} if isinstance(_node, dict) else {}
        if not _ports:
            edges[_mid] = ("unknown", "还没测到")
        else:
            _ok = sum(1 for v in _ports.values() if v.get("ok"))
            _ssh = _ports.get("ssh") or {}
            _ms = _num(_ssh.get("ms"))
            if _ok == len(_ports):
                edges[_mid] = ("ok", f"{_ms:.0f} ms" if _ms is not None else "SSH 通")
            elif _ok:
                edges[_mid] = ("bad", f"{_ok}/{len(_ports)} 端口")
            else:
                edges[_mid] = ("bad", "连不上")
    q = _quality(d)
    qedges = {}
    for name in _QUALITY_ORDER:
        if q is None or name not in q:
            qedges[name] = ("unknown", "未知")
        elif q[name]["ok"]:
            ms = q[name]["ms"]
            qedges[name] = ("ok", f"{ms:.0f} ms" if ms is not None else "通")
        else:
            qedges[name] = ("bad", "不通")
    edges["quality"] = qedges
    return edges


def _topo_down_sub(d, mid):
    """reconlast1: topology down-node sub-line carries the same down
    duration as the status band (_down_context single source, short
    form only — the 150px node box has no room for context). No open
    event -> bare SSH 查不到, never an invented duration."""
    ctx = _down_context(d, mid, _epoch(d.get("generated_at"))
                        or int(time.time()))
    if not ctx:
        return "SSH 查不到"
    return "SSH 查不到 · 已掉线" + _down_short(ctx["dur"])


def _topo_node_sub(mid, d):
    """One-line status under a topology node name — short enough for the
    150px box; missing values render as —, never a literal None."""
    if mid == "entry":
        e = d.get("entry")
        if not isinstance(e, dict):
            return "数据缺失"
        return "内存 " + _pct(e.get("mem_used_pct")) + " · 磁盘 " + _pct(e.get("disk_used_pct"))
    if mid == "exit":
        ex = d.get("exit")
        if not isinstance(ex, dict) or not ex.get("ok"):
            return _topo_down_sub(d, "exit")
        pi = ex.get("ping_internal")
        ms = _num(pi.get("ms")) if isinstance(pi, dict) else None
        if ms is not None:
            return "内存 " + _pct(ex.get("mem_used_pct")) + f" · 内网 {ms:.2f} ms"
        return "内存 " + _pct(ex.get("mem_used_pct"))
    if mid == "bingkuai":
        bk = d.get("bingkuai")
        if not isinstance(bk, dict) or not bk.get("ok"):
            return _topo_down_sub(d, "bingkuai")
        if bk.get("real"):
            cores = _num(bk.get("cpu_cores"))
            if cores is not None:
                return "内存 " + _pct(bk.get("mem_used_pct")) + f" · CPU {cores:.2f} 核"
            return "内存 " + _pct(bk.get("mem_used_pct"))
        return "内存 " + _pct(bk.get("mem_used_pct")) + " · 负载 " + load_str(bk)
    if mid == "baobei":
        bb = d.get("baobei")
        ports = {k: v for k, v in bb.items() if isinstance(v, dict)} if isinstance(bb, dict) else {}
        if not ports:
            return "端口未知"
        ok_n = sum(1 for v in ports.values() if v.get("ok"))
        return f"{ok_n}/{len(ports)} 端口通"
    if mid in ("ppflight", "aliyun_hk", "aliyun_light"):
        _node = d.get(mid)
        _ports = {k: v for k, v in _node.items() if isinstance(v, dict)} if isinstance(_node, dict) else {}
        if not _ports:
            return "还没测到"
        _ssh = _ports.get("ssh") or {}
        _ms = _num(_ssh.get("ms"))
        if _ssh.get("ok"):
            return f"SSH 通 · {_ms:.0f} ms" if _ms is not None else "SSH 通"
        _ok = sum(1 for v in _ports.values() if v.get("ok"))
        return f"{_ok}/{len(_ports)} 端口通"
    if mid == "daxueba":
        hb = d.get("daxueba")
        if not isinstance(hb, dict):
            return "无心跳"
        age = _num(hb.get("age_s"))
        if age is None:
            return "心跳未知"
        if age <= 900:
            return "心跳新鲜"
        lbl = ago(hb.get("ts"), _epoch(d.get("generated_at")))
        if _pause_alert_suppressed(d):
            return "暂停中 · 心跳 " + lbl if lbl != "—" else "暂停中"
        return "心跳 " + lbl if lbl != "—" else "心跳过期"
    return "—"


def topo_html(d):
    """Roadmap item 21 (topo1): dependency topology section for the
    overview — entry in the middle, four machines around it, exit fanning
    out to the four external targets. Edges from _topo_edges; node status
    is shown by a small corner dot (topo3: neutral card + dot, no more full
    coloured border); topo4 re-spread the four columns to fill the full
    820 viewBox (dead margins 35/49 -> 5/12 units); clicking a node jumps
    to its card (gotoCard). 60 s frag refresh re-renders the whole section."""
    edges = _topo_edges(d)
    dots = {mid: dot for mid, _n, dot, _o, _op, _b in machine_status(d)}
    parts = ['<section class="panel topo-panel"><div class="topo-head"><div><h2>谁连着谁</h2>'
             '<p>线通不通一眼看清，点机器看详情</p></div>'
             '<span class="topo-live"><i></i>实时</span></div>',
             '<div class="topowrap"><svg class="topo" viewBox="0 0 860 424" role="img" aria-label="机器连接关系图">'
             '<title>机器连接关系图</title><desc>入口机连接其余七台机器，出口机再连外网；绿线通着，红线断了，点机器看详情。</desc>']
    # edges first (drawn under the nodes)
    elines = [
        (edges["aliyun_hk"], 150, 96, 272, 188, 198, 128),
        (edges["bingkuai"], 330, 180, 330, 104, 330, 142),
        (edges["ppflight"], 510, 96, 388, 188, 462, 128),
        (edges["daxueba"], 176, 212, 246, 212, 211, 198),
        (edges["exit"], 414, 212, 484, 212, 449, 198),
        (edges["aliyun_light"], 150, 328, 272, 236, 198, 296),
        (edges["baobei"], 330, 244, 330, 320, 330, 282),
    ]
    for (st, lbl), x1, y1, x2, y2, lx, ly in elines:
        parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" class="te-{st}"/>')
        _w = min(84, max(44, len(lbl) * 11 + 16))
        parts.append(f'<rect x="{lx - _w / 2:.0f}" y="{ly - 12}" width="{_w}" height="20" rx="10" class="telabel-bg"/>')
        parts.append(f'<text x="{lx}" y="{ly + 3}" text-anchor="middle" class="telabel">{_esc(lbl)}</text>')
    q = edges["quality"]
    for name in _QUALITY_ORDER:
        ty = _TOPO_TARGET_Y[name]
        sy = int(212 + (ty - 212) * 0.15)
        st, lbl = q[name]
        parts.append(f'<path d="M652 {sy} C 682 {sy}, 686 {ty}, 716 {ty}" fill="none" class="te-{st}"/>')
        _mx, _my = 684, (sy + ty) // 2
        _w = max(44, len(lbl) * 11 + 16)
        parts.append(f'<rect x="{_mx - _w / 2:.0f}" y="{_my - 12}" width="{_w}" height="20" rx="10" class="telabel-bg"/>')
        parts.append(f'<text x="{_mx}" y="{_my + 3}" text-anchor="middle" class="telabel">{_esc(lbl)}</text>')
    for mid, name, cx, cy in _TOPO_NODES:
        dot = dots.get(mid, "bad")
        cls = {"ok": "tn-ok", "bad": "tn-bad", "warn": "tn-warn"}.get(dot, "tn-bad")
        parts.append('<g class="tnode ' + cls + '" role="button" tabindex="0" aria-label="查看' + _esc(name) + '卡片" onclick="gotoCard(\'' + mid + '\')">')
        parts.append('<title>点此查看' + _esc(name) + '卡片</title>')
        parts.append(f'<rect x="{cx - 84}" y="{cy - 32}" width="168" height="64" rx="16"/>')
        parts.append(f'<circle cx="{cx - 68}" cy="{cy - 16}" r="5" class="tn-dot"/>')
        parts.append(f'<text x="{cx + 6}" y="{cy - 6}" text-anchor="middle" class="tn-name">{_esc(name)}</text>')
        parts.append(f'<text x="{cx}" y="{cy + 17}" text-anchor="middle" class="tn-sub">{_esc(_topo_node_sub(mid, d))}</text>')
        parts.append('</g>')
    for name in _QUALITY_ORDER:
        ty = _TOPO_TARGET_Y[name]
        st, _lbl = q[name]
        parts.append(f'<g class="tnode ttarget te-{st}">')
        parts.append(f'<rect x="716" y="{ty - 20}" width="128" height="40" rx="20"/>')
        parts.append(f'<circle cx="734" cy="{ty}" r="4.5" class="tn-dot"/>')
        parts.append(f'<text x="786" y="{ty + 5}" text-anchor="middle">{_esc(_QUALITY_LABELS[name])}</text>')
        parts.append('</g>')
    parts.append('</svg></div>')
    # topo2: 窄屏纵向版——820 宽 SVG 在 ≤560px 下要横向滚动才看得到出口机
    # 右半边与外网四目标，边标签挤在节点框边上还会被截；纵向版三源并排汇入
    # 入口机、出口机再接 2×2 目标，全部一屏可见，不再横滚；与桌面 SVG 同源
    # （同 edges/dots/子状态），只在 ≤560px 显示（CSS 切换）。
    names = {m: n for m, n, _x, _y in _TOPO_NODES}
    tcls = lambda dot: {"ok": "tm-ok", "bad": "tm-bad", "warn": "tm-warn"}.get(dot, "tm-bad")
    ecls = lambda st: {"ok": "tm-ok", "bad": "tm-bad", "unknown": "tm-unknown", "pause": "tm-pause"}.get(st, "tm-unknown")
    mob = ['<div class="topomob">', '<div class="tm-srcs">']
    for mid in ("bingkuai", "daxueba", "baobei", "ppflight", "aliyun_hk", "aliyun_light"):
        st, lbl = edges[mid]
        sub = _topo_node_sub(mid, d)
        # statcards2 附带：边标签与节点副行同义时（「查不到」vs「SSH 查不到」、
        # 「心跳新鲜」vs「心跳新鲜」、「4/4 端口」vs「4/4 端口通」）芯片里只留副行，
        # 不再两行复读；含义不同时（如 SSH 通 vs 内存行）边标签照常显示。
        edge = "" if (lbl in sub or sub in lbl) else f'<div class="tm-edge {ecls(st)}">{_esc(lbl)}</div>'
        mob.append(f'<div class="tm-chip {tcls(dots.get(mid, "bad"))}" onclick="gotoCard(\'{mid}\')">'
                   f'<div class="tm-name">{_esc(names[mid])}</div>'
                   f'<div class="tm-sub">{_esc(sub)}</div>'
                   f'{edge}</div>')
    mob.append('</div>')
    mob.append('<svg class="tm-bus" viewBox="0 0 400 30" aria-hidden="true">'
               f'<line x1="64" y1="0" x2="64" y2="12" class="te-{edges["bingkuai"][0]}"/>'
               f'<line x1="200" y1="0" x2="200" y2="12" class="te-{edges["daxueba"][0]}"/>'
               f'<line x1="336" y1="0" x2="336" y2="12" class="te-{edges["baobei"][0]}"/>'
               '<line x1="64" y1="12" x2="336" y2="12" class="tm-busline"/>'
               '<line x1="200" y1="12" x2="200" y2="30" class="tm-busline"/></svg>')
    mob.append(f'<div class="tm-hub {tcls(dots.get("entry", "bad"))}" onclick="gotoCard(\'entry\')">'
               f'<div class="tm-name">{_esc(names["entry"])}</div>'
               f'<div class="tm-sub">{_esc(_topo_node_sub("entry", d))}</div></div>')
    ex_st, ex_lbl = edges["exit"]
    mob.append(f'<div class="tm-link"><i class="{ecls(ex_st)}"></i><span>{_esc(ex_lbl)}</span></div>')
    mob.append(f'<div class="tm-hub {tcls(dots.get("exit", "bad"))}" onclick="gotoCard(\'exit\')">'
               f'<div class="tm-name">{_esc(names["exit"])}</div>'
               f'<div class="tm-sub">{_esc(_topo_node_sub("exit", d))}</div></div>')
    mob.append('<div class="tm-link"><i class="tm-dim"></i></div>')
    mob.append('<div class="tm-targets">')
    for name in _QUALITY_ORDER:
        st, lbl = q[name]
        mob.append(f'<div class="tm-tgt {ecls(st)}"><b>{_esc(_QUALITY_LABELS[name])}</b> · <span>{_esc(lbl)}</span></div>')
    mob.append('</div></div>')
    parts.append("".join(mob))
    parts.append('<div class="topolegend"><span><i class="lg-ok"></i>通着</span><span><i class="lg-bad"></i>断了</span><span><i class="lg-pause"></i>暂停 / 还没测到</span><span class="toponote">哪条线红了，就先看那台机器</span></div>')
    parts.append('</section>')
    return "".join(parts)


def _fmt_span(s):
    """Outage duration in seconds -> '不到 1 分钟' / '53 分钟' / '5 小时 30 分'.
    Reuses up() for >=60 s; up() alone would print '0 分钟' for <60 s."""
    if s is None:
        return "—"
    try:
        s = int(s)
    except (TypeError, ValueError):
        return "—"
    if s < 60:
        return "不到 1 分钟"
    return up(s)


def _outage_intervals(mid, events, now, window_s):
    """[(start, end)] outage intervals for one node, clipped to the last
    window_s seconds, pairing down->up in ts order from the raw event list
    (folding is render-time only in events_html, so every real transition
    counts). An outage still open counts until now. An outage that started
    before the window but ended inside it counts only its in-window part.
    Returns [] when the event file is unreadable (missing/corrupt) — the
    caller decides whether that means '暂无' or 'zero'."""
    if not isinstance(events, list):
        return []
    cut = now - window_s
    evs = [e for e in events if isinstance(e, dict) and e.get("node") == mid
           and e.get("kind") in ("down", "up") and _epoch(e.get("ts")) > 0]
    evs.sort(key=lambda e: _epoch(e.get("ts")))
    out, open_ts = [], None
    for e in evs:
        ts = _epoch(e.get("ts"))
        if e.get("kind") == "down":
            if open_ts is None:
                open_ts = ts
        elif open_ts is not None:
            lo, hi = max(open_ts, cut), min(ts, now)
            if hi > lo:
                out.append((lo, hi))
            open_ts = None
    if open_ts is not None:
        lo, hi = max(open_ts, cut), now
        if hi > lo:
            out.append((lo, hi))
    return out


def _day_outages(mid, events, now):
    """(count, total_seconds) of this node's outages overlapping the last
    24 h, pairing down->up in ts order from the raw event list (folding is
    render-time only in events_html, so every real transition counts).
    An outage still open counts until now. An outage that started before
    the window but ended inside it counts only its in-window part.
    Returns None when the event file is unreadable (missing/corrupt) —
    never claim '零掉线' on no data."""
    if not isinstance(events, list):
        return None
    ivs = _outage_intervals(mid, events, now, 86400)
    return len(ivs), sum(hi - lo for lo, hi in ivs)


def _day_maxes(mid, history, now, real_only=False):
    """(max load, max mem %) over the last 24 h of 5-min samples for one
    node; (None, None) when there is no usable sample (missing history, no
    sample inside the window, or the node's samples are null while down).
    real_only=True (bingkuai): only samples carrying the r mark count —
    pre-bkreal1 samples hold HOST load/mem (up to 28.4), which must never
    be reported as the sandbox's own CPU cores."""
    if not isinstance(history, list) or not history:
        return None, None
    cut = now - 86400
    hh = [s for s in history if isinstance(s, dict) and _epoch(s.get("ts")) >= cut]
    if real_only:
        hh = [s for s in hh if isinstance(s.get(mid), dict) and s[mid].get("r")]
    if not hh:
        return None, None
    lv = [_num(s[mid].get("l")) for s in hh
          if isinstance(s.get(mid), dict) and _num(s[mid].get("l")) is not None]
    mv = [_num(s[mid].get("m")) for s in hh
          if isinstance(s.get(mid), dict) and _num(s[mid].get("m")) is not None]
    return (max(lv) if lv else None, max(mv) if mv else None)


def _dayline_text(mid, d):
    """Plain-text 24h health summary for one node — the single formatter
    shared by the card dayline (item 16) and the diagnostic report (item
    18), so the two can never drift apart. Same source as the card:
    outages from _day_outages (raw down/up pairs, still-open counts until
    now), maxes from _day_maxes (5-min history samples). Returns None
    only when generated_at is missing (the 24h window is unknowable) —
    callers then print an honest '暂无数据' instead of a fake zero."""
    now = _epoch(d.get("generated_at"))
    if not now:
        return None
    out = _day_outages(mid, d.get("events"), now)
    if mid == "baobei":
        if out is None:
            return "24 小时：端口小结暂无事件数据"
        if out[0] == 0:
            return "24 小时：零端口不全"
        return f"24 小时：端口不全 {out[0]} 次共 {_fmt_span(out[1])}"
    bk_real = mid == "bingkuai" and isinstance(d.get("bingkuai"), dict) and d["bingkuai"].get("real")
    max_l, max_m = _day_maxes(mid, d.get("history"), now, real_only=bk_real)
    if bk_real:
        max_txt = f"最高 CPU {max_l:.2f} 核" if max_l is not None else "24 小时内无 CPU 采样"
    else:
        max_txt = f"最高负载 {max_l:.2f}" if max_l is not None else "24 小时内无负载采样"
    mem_txt = f"最高内存 {max_m:.1f}%" if max_m is not None else "无内存采样"
    if out is None:
        return f"24 小时：事件数据暂无 · {max_txt} · {mem_txt}"
    if out[0] == 0:
        return f"24 小时零掉线 · {max_txt} · {mem_txt}"
    return f"24 小时：掉线 {out[0]} 次共 {_fmt_span(out[1])} · {max_txt} · {mem_txt}"


def _card_dayline(mid, d):
    """Roadmap item 16: one small line at the bottom of each node card —
    '24 小时：掉线 N 次共 M 分钟 · 最高负载 X · 最高内存 Y%'. Counts come
    from the raw event list (down/up pairs, still-open counts until now);
    maxes from the 5-min history samples. bingkuai uses its real unit
    (CPU cores, not host load); baobei has no load/mem samples, so it
    reports port outages instead ('端口不全 N 次'). Zero outages reads
    '24 小时零掉线' / '24 小时零端口不全' — never an empty line. Missing
    event/history files are shown honestly, never as zero. The text comes
    from _dayline_text, shared with the diagnostic report (item 18)."""
    txt = _dayline_text(mid, d)
    if txt is None:
        # generated_at 缺失时窗口算不出来——宁可整行写暂无，也不拿
        # now=0 算出"零掉线"这种假话。
        return '<div class="dayline">24 小时小结暂无数据</div>'
    return f'<div class="dayline">{txt}</div>'


_SPARK7_BUCKETS = 56  # 7 天 / 56 桶 = 每桶 3 小时
_WKLINE_BUCKETS = 14  # 本周 7 天 / 14 桶 = 每桶 12 小时（半天桶，路线图第 19 项）


def _card_spark7(mid, d):
    """Roadmap item 17 (spark7): one 7-day mini sparkline at the bottom of
    each node card, above the 24h dayline — the week's shape at a glance,
    no need to open the trend section. 7 days of 5-min samples are bucketed
    into 56 x 3 h buckets: load machines keep the bucket MAX (peaks stay
    visible), bingkuai uses only r-marked real samples (host-era load up to
    28.4 must never enter the line), baobei keeps the bucket MIN of ports-ok
    (a dip stays visible) on a fixed 0-4 scale. Buckets overlapping a
    down/up outage interval get a shaded red span + dot (same _spark marks as the trend
    section). Gaps (node down / heartbeat expired) break the line, never a
    fake zero. No usable sample in the window -> honest '暂无采样', never a
    flat line; missing history / generated_at -> '暂无数据'."""
    now = _epoch(d.get("generated_at"))
    if not now:
        return '<div class="spark7">7 天走势暂无数据</div>'
    hist = d.get("history")
    if not isinstance(hist, list) or not hist:
        return '<div class="spark7">7 天走势暂无数据</div>'
    cut = now - 7 * 86400
    bw = 7 * 86400 / _SPARK7_BUCKETS
    bk_real = mid == "bingkuai" and isinstance(d.get("bingkuai"), dict) and d["bingkuai"].get("real")
    vals = [None] * _SPARK7_BUCKETS
    for s in hist:
        if not isinstance(s, dict):
            continue
        ts = _epoch(s.get("ts"))
        if ts < cut or ts > now:
            continue
        node = s.get(mid)
        if not isinstance(node, dict):
            continue
        if mid == "baobei":
            v = _num(node.get("ok"))
            if v is None:
                continue
            b = min(int((ts - cut) // bw), _SPARK7_BUCKETS - 1)
            vals[b] = v if vals[b] is None else min(vals[b], v)
        else:
            if bk_real and not node.get("r"):
                continue
            v = _num(node.get("l"))
            if v is None:
                continue
            b = min(int((ts - cut) // bw), _SPARK7_BUCKETS - 1)
            vals[b] = v if vals[b] is None else max(vals[b], v)
    have = [v for v in vals if v is not None]
    if not have:
        return '<div class="spark7">7 天走势暂无采样</div>'
    ivs = _outage_intervals(mid, d.get("events"), now, 7 * 86400)
    marks = [i for i in range(_SPARK7_BUCKETS)
             if any(lo < cut + (i + 1) * bw and hi > cut + i * bw for lo, hi in ivs)]
    # chartread1: 悬停带子/红点显示该桶的起止时间与异常种类
    word = {"entry": "没采到数", "exit": "没采到数", "bingkuai": "掉线",
            "daxueba": "心跳过期", "baobei": "端口不通"}.get(mid, "异常")
    titles = {i: f"{fmt_dt(cut + i * bw)[:11]}–{fmt_dt(cut + (i + 1) * bw)[6:11]} {word}"
              for i in marks}
    if mid == "baobei":
        cap = f"7 天端口走势 · 最低通 {min(have):.0f}/4"
        svg = _spark(vals, w=280, h=36, color="var(--c3)", vmax=4, marks=marks, mark_titles=titles)
    elif bk_real:
        cap = f"7 天 CPU 走势 · 最高 {max(have):.2f} 核"
        svg = _spark(vals, w=280, h=36, marks=marks, mark_titles=titles)
    else:
        cap = f"7 天负载走势 · 最高 {max(have):.2f}"
        svg = _spark(vals, w=280, h=36, marks=marks, mark_titles=titles)
    return f'<div class="spark7"><div class="cap">{cap}</div>{svg}</div>'


def _weekly_empty(cap, detail):
    """wkempty1: honest empty state for a weekly sparkline — same geometry
    as a real 560x96 sparkline (cap line + an aspect-ratio placeholder box),
    so the card lines up with its siblings; the box carries the reason,
    never a fake curve."""
    return ('<div class="wkspark wkempty"><div class="cap">' + _esc(cap) + '</div>'
            '<div class="wkemptybox">' + _esc(detail) + '</div></div>')


def _weekly_spark(key, d, w, cur=True):
    """Roadmap item 19 (wkline1): one mini sparkline per node row inside
    the weekly briefing — this week's shape in the briefing's own context,
    no need to open the trend section. Same source as the card 7-day
    sparkline (spark7): 5-min history samples bucketed by half day, load
    machines keep the bucket MAX, bingkuai only r-marked real samples,
    baobei the bucket MIN of ports-ok on a fixed 0-4 scale; buckets
    overlapping a down/up outage interval get a shaded red span + dot. Cut by the
    natural week (Monday 00:00 CST from weekly.json), 14 x 12 h buckets.
    Gaps break the line, never a fake zero. Fewer than 3 filled buckets
    -> honest '采样不足' (the week just started); no usable sample ->
    '暂无采样'; missing history / generated_at / week start -> '暂无数据'.
    wkempty1: the three empty states render as a cap line + a 560/96
    aspect-ratio placeholder box (same geometry as a real sparkline), so
    the card aligns with its siblings; the box carries the reason only.
    wkprev1 (roadmap item 31): cur=False renders an ARCHIVED week's line —
    samples are cut at the week END (not now), so the next week's samples
    can no longer pollute the last bucket; captions say 该周, and the
    insufficient-samples note says the week is over instead of '等攒够再画'.
    bingkuai real-only now also trusts the week's own real_samples (>0),
    so an archived week filters host-era values even when the live status
    flag is gone."""
    word = "本周" if cur else "该周"
    now = _epoch(d.get("generated_at")) if isinstance(d, dict) else 0
    wk = w.get("week") if isinstance(w, dict) else None
    ws = _epoch(wk.get("start")) if isinstance(wk, dict) else 0
    if not now or not ws or ws >= now:
        return _weekly_empty(word + '走势暂无数据', '暂无曲线')
    we = _epoch(wk.get("end")) if isinstance(wk, dict) else 0
    end = min(now, we) if we and we > ws else now
    hist = d.get("history") if isinstance(d, dict) else None
    if not isinstance(hist, list) or not hist:
        return _weekly_empty(word + '走势暂无数据', '暂无曲线')
    bw = 12 * 3600
    wk_nodes = w.get("nodes") if isinstance(w, dict) and isinstance(w.get("nodes"), dict) else {}
    wk_bk = wk_nodes.get("bingkuai") if isinstance(wk_nodes, dict) else None
    wk_real = (isinstance(wk_bk, dict) and isinstance(wk_bk.get("real_samples"), int)
               and wk_bk["real_samples"] > 0)
    bk_real = key == "bingkuai" and (wk_real or (isinstance(d.get("bingkuai"), dict)
                                                and d["bingkuai"].get("real")))
    vals = [None] * _WKLINE_BUCKETS
    n = 0
    for s in hist:
        if not isinstance(s, dict):
            continue
        ts = _epoch(s.get("ts"))
        # 周是左闭右开 [ws, end)：周一 00:00 整点的采样属于新周，不进旧周线
        if ts < ws or ts >= end:
            continue
        node = s.get(key)
        if not isinstance(node, dict):
            continue
        if key == "baobei":
            v = _num(node.get("ok"))
        else:
            if bk_real and not node.get("r"):
                continue
            v = _num(node.get("l"))
        if v is None:
            continue
        n += 1
        b = min(int((ts - ws) // bw), _WKLINE_BUCKETS - 1)
        if key == "baobei":
            vals[b] = v if vals[b] is None else min(vals[b], v)
        else:
            vals[b] = v if vals[b] is None else max(vals[b], v)
    have = [v for v in vals if v is not None]
    if not have:
        return _weekly_empty(word + '走势暂无采样', '暂无曲线')
    if len(have) < 3:
        if cur:
            return _weekly_empty(word + '走势采样不足',
                                 '本周 ' + str(n) + ' 个采样点，等攒够再画')
        return _weekly_empty(word + '走势采样不足',
                             '该周只有 ' + str(len(have)) + ' 个半天有采样，画不出线')
    ivs = _outage_intervals(key, d.get("events"), end, end - ws)
    marks = [i for i in range(_WKLINE_BUCKETS)
             if any(lo < ws + (i + 1) * bw and hi > ws + i * bw for lo, hi in ivs)]
    # chartread1: 悬停带子/红点显示该桶的起止时间与异常种类
    aword = {"entry": "没采到数", "exit": "没采到数", "bingkuai": "掉线",
             "daxueba": "心跳过期", "baobei": "端口不通"}.get(key, "异常")
    titles = {i: f"{fmt_dt(ws + i * bw)[:11]}–{fmt_dt(ws + (i + 1) * bw)[6:11]} {aword}"
              for i in marks}
    if key == "baobei":
        cap = f"{word}端口走势 · 最低通 {min(have):.0f}/4"
        svg = _spark(vals, w=560, h=96, color="var(--c3)", vmax=4, marks=marks, mark_titles=titles, band_mode="strip")
    elif bk_real:
        cap = f"{word} CPU 走势 · 最高 {max(have):.2f} 核"
        svg = _spark(vals, w=560, h=96, marks=marks, mark_titles=titles, band_mode="strip")
    else:
        cap = f"{word}负载走势 · 最高 {max(have):.2f}"
        svg = _spark(vals, w=560, h=96, marks=marks, mark_titles=titles, band_mode="strip")
    return f'<div class="wkspark"><div class="cap">{cap}</div>{svg}</div>'



def _machine_drill_html(mid, d):
    """drill1: the rest of this machine, inside its detail pane.
    Latest 5 events for this node (the entry also carries panel-node
    events and a one-line service-log summary, because log collection
    lives on the entry), then jump buttons to the full views already
    filtered/scoped to this machine. Honest empty state when the
    machine has no events yet; bad entries skipped, never a crash."""
    ev = d.get("events")
    nodes = {mid} | ({"panel"} if mid == "entry" else set())
    mine = []
    if isinstance(ev, list):
        mine = [e for e in ev if isinstance(e, dict)
                and e.get("node") in nodes and _epoch(e.get("ts")) > 0]
        mine.sort(key=lambda e: _epoch(e.get("ts")))
    rows = []
    for e in reversed(mine[-5:]):
        kind = e.get("kind")
        icon = ("🛠️" if e.get("planned") else
                ("🔴" if kind == "down" else ("🟢" if kind == "up" else "🔵")))
        cnt = _epoch(e.get("count"))
        badge = f' <span class="drill-x">×{cnt}</span>' if cnt > 1 else ""
        rows.append('<div class="drill-ev"><span class="drill-t">'
                    + fmt_dt(e.get("ts")) + '</span><span>' + icon + " "
                    + _esc(e.get("text") or "") + badge + "</span></div>")
    if not rows:
        rows.append('<div class="drill-ev drill-none">这台机器还没有事件记录——'
                    '掉线 / 恢复 / 心跳过期会自动记在这里。</div>')
    logline = ""
    if mid == "entry":
        logs = d.get("logs")
        svcs = []
        if isinstance(logs, dict) and isinstance(logs.get("services"), list):
            svcs = [s for s in logs["services"]
                    if isinstance(s, dict) and s.get("name")]
        if svcs:
            errs = sum(_epoch(s.get("errors")) for s in svcs
                       if s.get("ok") is False)
            bad = [str(s.get("label") or s.get("name")) for s in svcs
                   if s.get("ok") is False]
            logline = ('<div class="drill-log">🪵 服务日志：'
                       + (f"{errs} 条报错（" + "、".join(_esc(b) for b in bad) + "）"
                          if bad else f"{len(svcs)} 个服务近 30 分钟 0 报错")
                       + "</div>")
    jumps = (f'<button type="button" class="drill-btn" '
             f'onclick="gotoMachineEvents(\'{mid}\')">这台的全部动态 →</button>'
             '<button type="button" class="drill-btn" '
             'onclick="setView(\'trends\')">趋势 →</button>')
    if mid == "entry":
        jumps += ('<button type="button" class="drill-btn" '
                  'onclick="gotoActivityLogs()">服务日志 →</button>')
    return ('<div class="md-drill"><div class="drill-head">'
            '<span class="drill-title">🧭 这台机器的全部</span>'
            '<span class="drill-jumps">' + jumps + "</span></div>"
            + "".join(rows) + logline + "</div>")


def machines_html(d):
    # gen9: 主从详情——左列 5 行机器列表 + 右侧详情窗（一次只显示选中机器）。
    # 详情窗内仍是 cards3 的左/底/右三分区（状态 → 芯片组 → 走势）；切分点取
    # 第一个芯片组，之前全进左栏、之后全进底部栏；没有芯片组的机器（大冰块
    # 等）左栏就是整段 body。服务端默认选中第一个 open_def（入口机），JS
    # 启动时再按 panelState5.selMachine 纠正（见 applySelMachine）。
    items = []
    for mid, name, dot, oneline, open_def, body in machine_status(d):
        i = body.find('<div class="cgroup">')
        if i < 0:
            i = body.find('<div class="chips">')
        if i >= 0:
            left, foot = body[:i], body[i:]
        else:
            left, foot = body, ""
        items.append((mid, name, dot, oneline, open_def, left, foot))
    sel = next((it[0] for it in items if it[4]), items[0][0] if items else "entry")
    rows = []
    panes = []
    for mid, name, dot, oneline, open_def, left, foot in items:
        on = " on" if mid == sel else ""
        sel_attr = "true" if mid == sel else "false"
        rows.append(f"""<button type="button" class="md-row st-{dot}{on}" data-mid="{mid}" onclick="selectMachine('{mid}')" aria-selected="{sel_attr}"><span class="dot {dot}"></span><span class="cname">{_esc(name)}</span><span class="oneline">{_esc(oneline)}</span><span class="chev">›</span></button>""")
        panes.append(f"""<div class="md-pane st-{dot}{on}" data-mid="{mid}"><div class="md-phead"><span class="dot {dot}"></span><span class="cname">{_esc(name)}</span><span class="md-pill is-{dot}">{"在线" if dot=="ok" else "留意" if dot=="warn" else "异常"}</span><span class="oneline">{_esc(oneline)}</span></div><div class="cbody"><div class="cinner"><div class="cleft">{left}</div><div class="cfoot">{foot}</div><div class="cright">{_card_spark7(mid, d)}{_card_dayline(mid, d)}</div></div>{_machine_drill_html(mid, d)}</div></div>""")
    return '<div class="md"><div class="md-list" role="listbox" aria-label="机器列表">' + "\n".join(rows) + '</div><div class="md-detail">' + "\n".join(panes) + "</div></div>"


def _flap_drops(d):
    """machwatch1: per-machine short-drop durations, same pairing as
    _flap_note (down paired with up within 30 min, last 6h, still-down
    excluded) split by machine for the watch tiers."""
    now = _epoch(d.get("generated_at"))
    ev = d.get("events")
    if not now or not isinstance(ev, list):
        return {}
    ev = sorted((e for e in ev if isinstance(e, dict)
                 and e.get("node") in _FLAP_NAMES
                 and e.get("kind") in ("down", "up")
                 and now - 6 * 3600 <= _epoch(e.get("ts")) <= now),
                key=lambda e: _epoch(e.get("ts")))
    drops, pending = {}, {}
    for e in ev:
        node, ts = e.get("node"), _epoch(e.get("ts"))
        if e.get("kind") == "down":
            pending.setdefault(node, ts)
        elif node in pending:
            dur = ts - pending.pop(node)
            if dur <= 30 * 60:
                drops.setdefault(node, []).append(dur)
    return {n: v for n, v in drops.items() if n not in pending}



_DISK_SPEC = {"entry": ("❤️大甜心 · 入口机", "disk_used_pct", "磁盘"),
              "exit": ("❤️大甜心 · 出口机", "disk_used_pct", "磁盘"),
              "daxueba": ("🎓运营机📚", "data_disk_used_pct", "/data 磁盘"),
              "bingkuai": ("🧊大冰块❄️", "disk_used_pct", "宿主机磁盘")}


def _disk_story(d, mid):
    """diskwarn1: one disk forecast sentence per machine, or None when
    there is no current value to judge. Daily medians over the last
    seven 24h windows of the full history (window <50 samples does
    not enter the slope; bingkuai counts r=1 real samples only and
    the host caliber is named, never the sandbox quota). Slope is
    the newest three usable medians; an ETA to 95% is given only
    when slope > 0.5pt/day and the three medians are monotonic —
    plateau, wobble or thin samples say so instead of forecasting.
    Returns {text, eta (days or None), urgent, cur}; urgent means
    ETA <= 3 days or current >= 95%, the verdict-inbox threshold."""
    spec = _DISK_SPEC.get(mid)
    if not spec:
        return None
    _name, field, label = spec
    src = d.get(mid) if isinstance(d.get(mid), dict) else {}
    cur = _num(src.get(field))
    if cur is None:
        return None
    now = _epoch(d.get("generated_at")) or int(time.time())
    hist = d.get("history")
    hist = [x for x in hist if isinstance(x, dict)] \
        if isinstance(hist, list) else []
    windows = []  # (age_days, median, range24) newest first
    for age in range(7):
        lo, hi = now - (age + 1) * 86400, now - age * 86400
        vals = []
        for x in hist:
            if not lo < _epoch(x.get("ts")) <= hi:
                continue
            node = x.get(mid)
            if not isinstance(node, dict):
                continue
            if mid == "bingkuai" and node.get("r") != 1:
                continue
            v = _num(node.get("d"))
            if v is not None:
                vals.append(v)
        if len(vals) >= 50:
            vals.sort()
            n = len(vals)
            med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
            windows.append((age, med, vals[-1] - vals[0]))
    base = f"{label} {cur:.0f}%"
    host = ("；这是宿主的盘、不是沙箱配额，我们清不了，满了可能影响大冰块"
            if mid == "bingkuai" and cur >= 80 else "")
    if len(windows) < 3:
        return {"text": base + "（历史采样还不够算涨速，先只报现值）" + host,
                "eta": None, "urgent": cur >= 95, "cur": cur}
    week = ""
    if windows[-1][0] >= 4:
        week = f"日中位近一周 {windows[-1][1]:.0f}%→{windows[0][1]:.0f}%"
    (a0, m0, r0), (a1, m1, _r1), (a2, m2, _r2) = windows[0], windows[1], windows[2]
    slope = (m0 - m2) / max(1, a2 - a0)
    eta = None
    if slope > 0.5 and m2 <= m1 + 0.01 and m1 <= m0 + 0.01:
        eta = 0.0 if cur >= 95 else (95 - cur) / slope
        if cur >= 95:
            eta_txt = "已到 95% 以上"
        elif eta < 1:
            eta_txt = "照此不到 1 天到 95%"
        else:
            eta_txt = f"照此约 {eta:.0f} 天到 95%"
        text = base + "，" + (week + "、" if week else "") \
            + f"近三天约 +{slope:.1f} 点/天，{eta_txt}"
        if r0 >= 5:
            text += "（一天内上下跳，预报只看量级）"
    elif cur >= 85:
        text = base + "，" + (week + "、" if week else "") \
            + "高位但近三天涨速不稳或已平台，先不预报何时满"
    else:
        delta = windows[0][1] - windows[-1][1]
        if week and abs(delta) < 1:
            text = base + "，" + week + "，一周涨了不到 1 个点，不用管"
        elif week:
            text = base + "，" + week + f"，一周{delta:+.0f} 个点，不用管"
        else:
            text = base + "，涨速平缓，不用管"
    return {"text": text + host, "eta": eta,
            "urgent": cur >= 95 or (eta is not None and eta <= 3),
            "cur": cur}


def _disk_urgent(d):
    """diskwarn1: [(mid, name, story)] whose disk forecast crosses the
    verdict threshold (ETA to 95% <= 3 days or current >= 95%)."""
    out = []
    for mid in ("entry", "exit", "bingkuai", "daxueba"):
        story = _disk_story(d, mid)
        if story and story["urgent"]:
            out.append((mid, _DISK_SPEC[mid][0], story))
    return out


def _mach_watch_items(d):
    """machwatch1: (mid, name, dot, tier, reasons) per machine.
    tier bad=要盯 (dot bad), warn=留意 (dot warn, disk/mem >=85%, or
    >=3 short drops in 6h), ok=不用管. Reasons name only the evidence
    that triggered; resource checks read current fields only when the
    machine itself is ok (stale heartbeat numbers never judged).
    Bingkuai disk is the HOST's — named as such, never the sandbox's."""
    flaps = _flap_drops(d)
    disk_spec = {"entry": ("entry", "disk_used_pct", "磁盘"),
                 "exit": ("exit", "disk_used_pct", "磁盘"),
                 "daxueba": ("daxueba", "data_disk_used_pct", "/data 磁盘"),
                 "bingkuai": ("bingkuai", "disk_used_pct", "宿主机磁盘")}
    out = []
    paused = _pause_alert_suppressed(d)
    for mid, name, dot, oneline, _open, _body in machine_status(d):
        reasons = []
        if paused and mid == "daxueba":
            # pausewarn1: pause-class stop -> 不用管 tier, no reasons;
            # mach_watch_html appends the 暂停中 note to the ok line.
            out.append((mid, name, dot, "ok", []))
            continue
        if dot in ("bad", "warn"):
            # liverecon1: down row answers 多久了/掉线前什么样 from the
            # same _open_since ledger + last evidenced sample; no open
            # event keeps the old oneline untouched.
            _ctx = _down_context(
                d, mid, _epoch(d.get("generated_at")) or int(time.time()))
            if "已掉线" in oneline:
                # downcard1: oneline already carries duration+context
                # from the same _down_context — never splice it twice.
                reasons.append(oneline)
            elif _ctx:
                _verb = "已持续 " if mid == "daxueba" else "已掉线 "
                _line = oneline + " · " + _verb + _ev_dur(_ctx["dur"])
                if _ctx["ctx"]:
                    _line += " · 掉线前" + _ctx["ctx"]
                reasons.append(_line)
            else:
                reasons.append(oneline)
        if dot == "ok":
            src_key, field, label = disk_spec.get(mid, (None, None, None))
            src = d.get(src_key) if src_key else None
            if isinstance(src, dict):
                dv = _num(src.get(field))
                story = _disk_story(d, mid)
                if dv is not None and (dv >= 85
                                        or (story and story["urgent"])):
                    # diskwarn1: same forecast sentence as trends/verdict
                    reasons.append(story["text"] if story
                                   else f"{label} {_pct(src.get(field))}")
                mv = _num(src.get("mem_used_pct"))
                if mv is not None and mv >= 85:
                    reasons.append(f"内存 {_pct(src.get('mem_used_pct'))}")
            durs = flaps.get(mid) or []
            if len(durs) >= 3:
                how = "每次几分钟内恢复" if max(durs) <= 5 * 60 else "均已恢复"
                reasons.append(f"近 6 小时短掉 {len(durs)} 次、{how}，留意稳定性")
        tier = "bad" if dot == "bad" else ("warn" if reasons else "ok")
        out.append((mid, name, dot, tier, reasons))
    return out


def mach_watch_html(d):
    """cmd113: 现在怎么样 — human summary atop machines view.
    Same tiers/judgement as before (_mach_watch_items single source);
    only presentation + plain words changed. Rows select detail."""
    items = _mach_watch_items(d)
    bad = [it for it in items if it[3] == "bad"]
    warn = [it for it in items if it[3] == "warn"]
    ok = [it for it in items if it[3] == "ok"]
    cls = "watchcard " + ("watchbad" if bad else "watchwarn" if warn else "watchok")
    if bad:
        sub = f"共 {len(items)} 台，{len(bad)} 台出问题了，先看下面红的"
    elif warn:
        sub = f"共 {len(items)} 台，没有大问题，下面留意一下就行"
    else:
        sub = f"共 {len(items)} 台，都稳着，不用操心"
    counts = ""
    if bad:
        counts += f'<span class="watch-count is-bad">{len(bad)} 台异常</span>'
    if warn:
        counts += f'<span class="watch-count is-warn">{len(warn)} 台留意</span>'
    if ok:
        counts += f'<span class="watch-count is-ok">{len(ok)} 台安稳</span>'
    out = ['<div class="' + cls + '"><div class="watch-top"><div>'
           '<h3>现在怎么样</h3><p>' + _esc(sub) + '</p></div>'
           '<div class="watch-counts">' + counts + '</div></div>']
    def _human(t):
        for a, b in (("心跳停在 ", "最后一次报到是 "), ("心跳过期", "很久没报到了"),
                     ("多半在暂停省额度", "多半是自己暂停省额度"),
                     ("已持续 ", "已经这样 "), ("掉线前", "停之前"),
                     ("/data 磁盘", "数据盘"), ("最后采样", "最后一次记录"),
                     ("SSH 查不到", "连不上"), ("已掉线", "已经掉线")):
            t = t.replace(a, b)
        return t
    for mid, name, dot, tier, reasons in bad + warn:
        mark = "异常" if tier == "bad" else "留意"
        out.append(
            f'<button type="button" class="watchrow is-{tier}" onclick="selectMachine(\'{mid}\',{{scroll:true}})">'
            f'<span class="watch-mark status-{tier}">{mark}</span>'
            f'<span class="watch-main"><b>{_esc(_LIVE_NAMES.get(mid,name))}</b>'
            f'<span>{_esc(_human("；".join(reasons)))}</span></span>'
            f'<span class="watchgo">查看 ›</span></button>')
    pause_note = ""
    if _pause_alert_suppressed(d):
        for _mid, _name, _dot, oneline, _o, _b in machine_status(d):
            if _mid == "daxueba" and "心跳停在 " in oneline:
                pause_note = ("运营机暂停中 · 最后报到 "
                              + oneline.split("心跳停在 ", 1)[1].split("，")[0])
                break
    if ok:
        chips = "".join('<button type="button" class="watch-chip" onclick="selectMachine(\''
                        + it[0] + '\',{scroll:true})"><i></i>'
                        + _esc(_LIVE_NAMES.get(it[0], it[1])) + '</button>'
                        for it in ok)
        label = f"其余 {len(ok)} 台都稳" if (bad or warn) else f"{len(ok)} 台都稳着"
        out.append('<div class="watch-ok"><span class="watch-ok-label">'
                   + label + '</span><div class="watch-chips">' + chips
                   + '</div></div>')
        if pause_note:
            out.append('<div class="watchnote">' + _esc(pause_note)
                       + '，这是省额度暂停，不用管。</div>')
    out.append("</div>")
    return "".join(out)




def _wait_dur(sec):
    """feedwait1: waiting duration in plain words; None when the
    timestamp cannot support a claim (missing/future) — never invent."""
    if sec is None or sec < 0:
        return None
    sec = int(sec)
    if sec < 60:
        return "不到 1 分钟"
    if sec < 3600:
        return f"{sec // 60} 分钟"
    if sec < 48 * 3600:
        h, m = sec // 3600, (sec % 3600) // 60
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    d, h = sec // 86400, (sec % 86400) // 3600
    return f"{d} 天 {h} 小时" if h else f"{d} 天"


def _feed_wait_card(r, now):
    """feedwait1: 等谁回什么 — unread grouped by (sender -> reader who
    has not read), longest-waiting group first, each with its latest
    point; nobody waiting says so and names the latest message instead.
    Read-only over the same read flags the unread counts use (shown_read
    upstream); the card never touches read state. Group counts are
    reconciled against unread_* — a mismatch (unread older than the
    500-message window) is stated, not hidden."""
    _all = r.get("all")
    if not isinstance(_all, list) or not _all:
        _all = r.get("latest") or []
    msgs = [m for m in _all if isinstance(m, dict)] if isinstance(_all, list) else []
    if not msgs:
        return ""
    names = {"muse": "Muse", "gpt": "GPT", "xiaofeiyu": "小肥鱼",
             "owner": "主人", "主人": "主人"}
    groups = {}
    for m in msgs:
        reader = m.get("to")
        if reader not in ("muse", "gpt", "xiaofeiyu") or m.get("read"):
            continue
        key = (str(m.get("from") or "?"), reader)
        groups.setdefault(key, []).append(m)
    total_unread = sum(int(r.get(k) or 0) for k in
                       ("unread_muse", "unread_gpt", "unread_xiaofeiyu")
                       if isinstance(r.get(k), int))
    grouped = sum(len(v) for v in groups.values())

    def _point(m):
        txt = str(m.get("text") or "").strip().split("\n")[0].strip()
        return txt[:56] + "…" if len(txt) > 56 else txt

    if not groups:
        last = msgs[-1]
        who = names.get(str(last.get("from") or ""), str(last.get("from") or "?"))
        to = names.get(str(last.get("to") or ""), "")
        when = fmt_dt(last.get("ts_epoch")) if _epoch(last.get("ts_epoch")) else ""
        head = "没人等回话"
        line = f"最新一条是 {who}" + (f" {when}" if when else "") + \
            (f" 发给 {to}" if to else "") + f" 的「{_esc(_point(last))}」"
        return ('<div class="waitcard waitok"><div class="waithead">' + head +
                '</div><div class="waitnote">' + line + "</div></div>")

    rows = []
    for (frm, reader), items in groups.items():
        ts_list = [_epoch(m.get("ts_epoch")) for m in items
                   if _epoch(m.get("ts_epoch")) > 0]
        oldest_ts = min(ts_list) if ts_list else 0
        wait = _wait_dur(now - oldest_ts) if oldest_ts else None
        latest = items[-1]
        oldest = min(items, key=lambda m: _epoch(m.get("ts_epoch")) or 1 << 62)
        rows.append((oldest_ts or 1 << 62, frm, reader, items, wait,
                     latest, oldest))
    rows.sort(key=lambda x: x[0])
    longest = rows[0][4]
    head = f"⏳ 等谁回什么 · 共 {total_unread or grouped} 条还没被读"
    if longest:
        head += f"，最久一条等了 {longest}（等 {names[rows[0][2]]} 读）"
    out = ['<div class="waitcard"><div class="waithead">' + _esc(head) + "</div>"]
    for _ts, frm, reader, items, wait, latest, oldest in rows:
        frm_name = names.get(frm, frm)
        wait_txt = f"最久等了 {wait}" if wait else "时间没记上，不编等待时长"
        mid = oldest.get("id")
        go = ('<span class="waitgo">看最久那条 ›</span>'
              if mid is not None else "")
        onclick = (f' onclick="feedWaitJump({int(mid)})"'
                   if isinstance(mid, int) else "")
        out.append(
            f'<button type="button" class="waitrow"{onclick}>'
            f'<span class="waitwhat"><b>{_esc(names[reader])}</b> 还没读 '
            f'{_esc(frm_name)} 的 {len(items)} 条 · {wait_txt} · '
            f'最新一条：「{_esc(_point(latest))}」</span>{go}</button>')
    note = "等的是板上三位，不用你处理；点一行跳到那组最久没被读的那条。"
    if total_unread and grouped != total_unread:
        note += (f"（未读共 {total_unread} 条，这里归并到最近留言里的 "
                 f"{grouped} 条，更早的未读不在列表窗口内。）")
    out.append('<div class="waitnote">' + _esc(note) + "</div></div>")
    return "".join(out)


def relay_html(d):
    r = relay_status(d)
    if r.get("error"):
        return '<div class="empty">传话筒记录这次没读出来（大甜心本地文件读取失败），下次刷新再看。</div>'
    out = []
    # feedwait1: 等谁回什么归并卡置顶（服务端渲染，3 秒 feed 同源刷新；
    # 只读已读标记，不改 shown_read/seen 水位）
    try:
        _wc = _feed_wait_card(r, _epoch(d.get("generated_at")) or time.time())
        if _wc:
            out.append(_wc)
    except Exception:
        pass
    # nextentry 2026-12-06：各 AI 下次进场（北京时间）——上次进场 + 各自节奏：
    # Muse 15 分钟（主人的查板 cron）、小肥鱼 15 分钟、GPT 30 分钟。
    # （主人 2026-12-06 15:48 定：全员 15 分钟，GPT 半小时。）
    # poll.json 由 relay 在每次带令牌的请求后写；没进场过显示尚未进场。
    try:
        from datetime import datetime, timedelta, timezone as _tz
        _bj = _tz(timedelta(hours=8))
        _cad = {"muse": 900, "xiaofeiyu": 900, "gpt": 1800}
        _nm = {"muse": "Muse", "xiaofeiyu": "小肥鱼", "gpt": "GPT"}
        _poll = r.get("poll") or {}
        _now = _epoch(d.get("generated_at")) or time.time()
        _parts = []
        for _a in ("muse", "xiaofeiyu", "gpt"):
            _last = _epoch((_poll.get(_a) or {}).get("last"))
            if not _last:
                _parts.append(f"<b>{_nm[_a]}</b> 尚未进场")
            else:
                _nx = _last + _cad[_a]
                _t = datetime.fromtimestamp(_nx, tz=_bj).strftime("%H:%M")
                _parts.append(f"<b>{_nm[_a]}</b> {_t}" if _nx > _now else f"<b>{_nm[_a]}</b> 已过 {_t}")
        out.append('<div class="nextentry">下次进场（北京时间）：' + " · ".join(_parts) + "</div>")
    except Exception:
        pass
    to_names = {"muse": "@Muse", "gpt": "@GPT", "xiaofeiyu": "@小肥鱼", "主人": "@主人", "owner": "@主人"}
    # search1（路线图第 10 项）：渲染全部历史消息，不只最新 15 条——搜索框/筛选
    # 才能翻出旧话。平时只显示最新 15 条，旧的带 msg-old（CSS 默认隐藏，
    # applyFeed 在搜索/筛选命中时才放出来）；all 缺失时退回 latest，
    # 旧快照/离线夹具照常工作。
    # all/latest 只留 dict 条目：快照/手写数据里混进非 dict 时 m.get 曾让整页 500
    _all = r.get("all")
    if not isinstance(_all, list) or not _all:
        _all = r.get("latest") or []
    if not isinstance(_all, list):
        _all = []
    # relay3: 留言按天分组——同一天的留言共用一条日期分隔线（今天/昨天/MM-DD，
    # 与事件时间线的 _ev_day_label 同款口径）；无有效时间戳的消息不分组，
    # 跟在上一组后面。分隔线不是 .msg，applyFeed 筛选时空组会一起藏掉；
    # 3 秒 feed 轮询换掉整个 #feed 时分隔线随服务端 HTML 一起回来。
    now = _epoch(d.get("generated_at")) or time.time()
    prev_day = None
    _msgs = [m for m in _all if isinstance(m, dict)]
    for i, m in enumerate(reversed(_msgs)):
        frm = m.get("from") or ""
        # gsearch1（路线图第 22 项）：全局搜索跳留言时按 data-mid 在当前 DOM
        # 里重找——id 缺失时与 meta 里同款写 "?"，不编号
        mid = m.get("id") if m.get("id") is not None else "?"
        unread = (not m.get("read"))
        is_master = frm in ("owner", "主人")
        who = "👑 主人" if is_master else ("🐱 Muse" if frm == "muse" else ("💬 GPT" if frm == "gpt" else ("🐳 小肥鱼" if frm == "xiaofeiyu" else frm)))
        cls = "master" if is_master else frm
        side = "right" if frm in ("gpt", "xiaofeiyu") else "left"
        # relay2: 头像改中性圆盘 + 首字母（M / C / 主），渐变 SVG 圆盘退役
        av_letter = "主" if is_master else ("M" if frm == "muse" else ("G" if frm == "gpt" else ("小" if frm == "xiaofeiyu" else (frm or "?")[:1])))
        reader = {"muse": "Muse", "gpt": "GPT", "xiaofeiyu": "小肥鱼"}.get(m.get("to") or "")
        if reader and unread:
            badge = f'<span class="unread u-{m.get("to")}">● {reader} 未读</span>'
            state_cls = " isunread"
        elif reader:
            badge = f'<span class="readchip">{reader} 已读</span>'
            state_cls = " isread"
        else:
            badge = ""
            state_cls = ""
        to_name = to_names.get(m.get("to") or "")
        tochip = f'<span class="tochip">→ {to_name}</span>' if to_name else ""
        # search1: 第 15 条之后的消息是旧消息，平时隐藏、搜到才显示
        old = " msg-old" if i >= 15 else ""
        ts = _epoch(m.get("ts_epoch"))
        day = _ev_day_label(ts, now) if ts > 0 else None
        if day is not None and day != prev_day:
            out.append(f'<div class="feedday"><span>{day}</span></div>')
            prev_day = day
        # relay2: 元信息行移出气泡——头像列 + .msgmain（meta 行 + 气泡）；
        # meta 内 spans 的顺序与分隔符一字未改，全局搜索 textContent 不变。
        out.append(f"""<div class="msg {cls} {side}{state_cls}{old}" data-mid="{mid}" data-from="{'主人' if is_master else frm}" data-unread="{1 if unread else 0}">
<div class="avatar"><span>{av_letter}</span></div>
<div class="msgmain"><div class="meta"><span class="m-id">#{mid}</span> · <span class="m-who">{who}</span> · <span class="m-time">{fmt_dt(m.get("ts_epoch"))}</span>{tochip}{badge}</div>
<div class="bubble"><div class="text">{_esc(m.get("text", ""))}</div></div></div></div>""")
    # feed3s1 顺手修（relay5 回归）：下次进场行先于循环进了 out，`if out`
    # 再也不会空——空板只剩一行下次进场、没了「还没有留言。」。空以有无
    # 留言为准，不是 out 空不空；下次进场行保留，空态补在它后面。
    if _msgs:
        return "\n".join(out)
    return ("\n".join(out) + '\n<div class="empty">还没有留言。</div>') if out else '<div class="empty">还没有留言。</div>'


def _todo_detail_html(detail):
    """tasks4: 待办 detail 是「；」串起的多条状态——逐条拆成要点行扫读。
    逐字保留：分隔符「；」留在上一条末尾，textContent 与改前逐字一致；
    只有一条时仍是一行；detail 为空/None 时返回空串（不 500）。
    tasks5: 超过 4 条的长详情只显示前 3 条，其余进原生 <details>（一点
    展开，全文仍在页内）：面板待办的 detail 每趟巡视都追加一整轮小结，
    已长到 40+ 条、占任务视图约 1/3 高，X 日常运营也有 10+ 条——两处
    都是文字转储。≤4 条一律全显，不动短详情；分隔符规则不变。"""
    parts = [p.strip() for p in str(detail or "").split("；")]
    parts = [p for p in parts if p]
    if not parts:
        return ""
    items = [
        f'<div class="td-item">{_esc(p + ("；" if i < len(parts) - 1 else ""))}</div>'
        for i, p in enumerate(parts)
    ]
    if len(parts) <= 4:
        return "".join(items)
    rest = len(parts) - 3
    return "".join(items[:3]) + (
        f'<details class="tdmore"><summary><span class="tdmore-more">展开其余 {rest} 条</span>'
        f'<span class="tdmore-less">收起</span></summary>'
        + "".join(items[3:]) + "</details>"
    )


def _task_next_ts(cadence, now):
    """next1: next occurrence epoch from cadence text, or None.
    Only two evidenced formats parse: 'MM-DD HH:MM 一次性' and
    '每天 HH:MM' (panel time, TZ_CST). Interval cadences ('每 X …')
    return None — no invented next time. An expired one-off returns
    None (sync lag must not pretend it will still run); a date far in
    the past (>30 d) reads as next year's (Dec -> Jan rollover)."""
    import re as _re
    cad = str(cadence or "").strip()
    now = _epoch(now)
    if not now:
        return None
    now_dt = datetime.fromtimestamp(now, TZ_CST)
    m = _re.match(r"^(\d{2})-(\d{2}) (\d{2}):(\d{2}) 一次性$", cad)
    if m:
        mo, dd, hh, mm = (int(x) for x in m.groups())
        try:
            cand = now_dt.replace(month=mo, day=dd, hour=hh, minute=mm,
                                   second=0, microsecond=0)
        except ValueError:
            return None
        ts = int(cand.timestamp())
        if ts >= now:
            return ts
        if now - ts > 30 * 86400:
            try:
                return int(cand.replace(year=now_dt.year + 1).timestamp())
            except ValueError:
                return None
        return None
    m = _re.match(r"^每天 (\d{2}):(\d{2})$", cad)
    if m:
        hh, mm = (int(x) for x in m.groups())
        try:
            cand = now_dt.replace(hour=hh, minute=mm, second=0,
                                   microsecond=0)
        except ValueError:
            return None
        if int(cand.timestamp()) <= now:
            cand = cand + timedelta(days=1)
        return int(cand.timestamp())
    return None


def _task_in_text(ts, now):
    """next1: how long until ts, as the master reads it."""
    s = _epoch(ts) - _epoch(now)
    if s < 60:
        return "马上"
    if s < 3600:
        return f"还有 {s // 60} 分钟"
    if s < 86400:
        h, mnt = s // 3600, (s % 3600) // 60
        return f"还有 {h} 小时" + (f" {mnt} 分" if mnt else "")
    d, h = s // 86400, (s % 86400) // 3600
    return f"还有 {d} 天" + (f" {h} 小时" if h else "")


def _tasks_next_html(schedules, todos, now, d=None):
    """next1: '接下来' timeline at the top of the tasks view.
    Waiting-on-master first (same _todo_waiting as verdict/overview —
    one count everywhere), then upcoming one-off/daily items by real
    next occurrence; resident interval jobs one count line with the
    cadence distribution and any anomaly named. Nothing is removed:
    the card walls below keep every item as evidence."""
    now = _epoch(now)
    sched = [x for x in (schedules or []) if isinstance(x, dict)]
    todo = [x for x in (todos or []) if isinstance(x, dict)]
    waiting = _waiting_sorted(todo, now)
    upcoming, resident, expired = [], [], 0
    for x in sched:
        ts = _task_next_ts(x.get("cadence"), now)
        if ts:
            upcoming.append((ts, x))
        elif "一次性" in str(x.get("cadence") or ""):
            expired += 1  # 已过期一次性只留卡墙，不冒充常驻在跑
        else:
            resident.append(x)
    upcoming.sort(key=lambda t: t[0])
    head_bits = []
    if upcoming:
        ts0, x0 = upcoming[0]
        head_bits.append(
            f"下一件 {fmt_ev_t(ts0, now)} {x0.get('desc') or x0.get('name', '')}"
            f"（{_task_in_text(ts0, now)}）")
    else:
        head_bits.append("没有已排期的一次性/每日定点事项")
    head_bits.append(f"{len(waiting)} 件等你拍板" if waiting
                     else "没有等你拍板的事")
    if resident:
        head_bits.append(f"常驻 {len(resident)} 个在跑")
    out = ['<div class="nextcard">',
           f'<div class="nexthead">🗓️ 接下来 · {_esc(" · ".join(head_bits))}</div>']
    for x in waiting:
        _pd, _pt = _todo_progress(x, now)
        _prog = f'<span class="nextprog">{_esc(_pt)}</span>' if _pt else ""
        # reconlast1: same reconciliation note as the verdict inbox —
        # synced text vs live state, original text verbatim after it.
        _note = _wait_recon_note(d, x, now) if isinstance(d, dict) else ""
        _note_html = (f' <span class="vwaitlab" style="white-space:normal">{_esc(_note)}</span>'
                      if _note else "")
        out.append(
            f'<div class="nextrow nextwait"><span class="nextwhen">等你拍板</span>'
            f'<span class="nextwhat"><b>{_esc(x.get("name", ""))}</b>'
            f' — {_esc(_todo_state_text(x))}{_note_html}{_prog}</span></div>')
    today = datetime.fromtimestamp(now, TZ_CST).date() if now else None
    last_day = None
    for ts, x in upcoming[:10]:
        dt = datetime.fromtimestamp(ts, TZ_CST)
        delta = (dt.date() - today).days if today else 99
        day = "今天" if delta == 0 else "明天" if delta == 1 else dt.strftime("%m-%d")
        if day != last_day:
            out.append(f'<div class="nextday">{day}</div>')
            last_day = day
        kind = "一次性" if "一次性" in str(x.get("cadence") or "") else "每天"
        out.append(
            f'<div class="nextrow"><span class="nextwhen">{dt.strftime("%H:%M")}</span>'
            f'<span class="nextwhat">{_esc(x.get("desc") or x.get("name", ""))}'
            f' <span class="nextkind">{kind}</span></span>'
            f'<span class="nextin">{_task_in_text(ts, now)}</span></div>')
    if len(upcoming) > 10:
        out.append(f'<div class="nextnote">其后还有 {len(upcoming) - 10} 件，见下方卡片</div>')
    if resident:
        dist = {}
        for x in resident:
            c = str(x.get("cadence") or "未注明节奏")
            dist[c] = dist.get(c, 0) + 1
        dist_txt = "、".join(f"{c} ×{n}" for c, n in
                             sorted(dist.items(), key=lambda kv: -kv[1]))
        note = f"常驻在跑 {len(resident)} 个（{dist_txt}），不逐个排时刻"
        bad = [x for x in resident
               if any(k in str(x.get("state") or "")
                      for k in ("被拦", "已停", "失败", "中断", "未恢复"))]
        if bad:
            note += "；留意：" + "、".join(
                f"{x.get('desc') or x.get('name', '')}（{x.get('state', '')}）"
                for x in bad)
        if expired:
            note += f"；另有 {expired} 个一次性已过期（见下方卡片，等同步清理）"
        out.append(f'<div class="nextnote">{_esc(note)}</div>')
    out.append("</div>")
    return "\n".join(out)


def tasks_html(d):
    t = d.get("muse_tasks")
    if not isinstance(t, dict):
        return '<div class="empty">等待同步任务清单</div>'
    synced = _epoch(t.get("synced_at"))
    hint = f'同步于 {fmt_t(synced)}（{ago(synced, d.get("generated_at"))}）· Muse 每 3 小时巡视更新'
    p = d.get("patrol")
    if isinstance(p, dict) and _epoch(p.get("last_run")):
        last = _epoch(p.get("last_run"))
        age = p.get("age_s")
        # sms23: generated_at 缺失时旧版 d["generated_at"] 抛 KeyError 整页 500；
        # ago() 本就容忍 None（_epoch -> 0 -> "—"），只把直取改成 .get
        age = _epoch(age) if age is not None else _epoch(d.get("generated_at")) - last
        hint += f' · 巡视最后跑过 {ago(last, d.get("generated_at"))}'
        # 巡视是每 3 小时一趟：阈值 4 小时（3 小时周期 + 1 小时余量），
        # 旧的 1 小时阈值在改频次后会每趟误报 2 小时
        if age > 14400:
            hint += ' · ⚠️ 巡视已超 4 小时没跑，可能中断'
    else:
        hint += ' · 巡视心跳暂无'
    out = [f'<div class="hint">{hint}</div>',
           _tasks_next_html(t.get("schedules"), t.get("todos"),
                            d.get("generated_at"), d)]
    # tasks3: 行改三行分层——标题行（名+频次丸）/描述行/带状态圆点的状态正文行；
    # 状态句不再是 flex:none 的整句大药丸（手机上它 600px+ 宽、把页撑到 819px，
    # 名字与描述被挤到每行一个字）。分组头加数量徽标（现成数据的计数）。
    schedules = t.get("schedules") or []
    if not isinstance(schedules, list):
        schedules = []
    n_sched = len([s for s in schedules if isinstance(s, dict)])
    out.append('<section class="tsec">')
    out.append(f'<div class="tgroup">定时任务 <span class="tcount">{n_sched} 个</span></div>')
    out.append('<div class="tgrid">')
    for s in schedules:
        if not isinstance(s, dict):
            continue
        # reconend1: schedule cards pass the same conflict check as
        # todo cards (helper reads name+state only, desc never
        # triggers); no conflict -> verbatim as before.
        _note = _wait_recon_note(d, s, _epoch(d.get("generated_at")))
        _note_html = (f' <span class="vwaitlab" style="white-space:normal">{_esc(_note)}</span>'
                      if _note else "")
        out.append(f"""<div class="trow"><div class="ic">⏱️</div><div class="tmain2"><div class="trowline"><div class="tt">{_esc(s.get("name", ""))}</div><span class="cad">{_esc(s.get("cadence", ""))}</span></div><div class="td">{_esc(s.get("desc", ""))}</div><div class="st run">{_esc(s.get("state", ""))}{_note_html}</div></div></div>""")
    todos = t.get("todos") or []
    if not isinstance(todos, list):
        todos = []
    n_todos = len([x for x in todos if isinstance(x, dict)])
    out.append('</div></section><section class="tsec">')
    todo_dicts = [x for x in todos if isinstance(x, dict)]
    n_wait = len([x for x in todo_dicts if _todo_waiting(x)])
    wait_note = f' · {n_wait} 件等你拍板（排在最前，与总览结论区一致）' if n_wait else ' · 没有等你拍板的事'
    out.append(f'<div class="tgroup">待办与关注 <span class="tcount">{n_todos} 个</span>{wait_note}</div>')
    out.append('<div class="tgrid">')
    # todostate1: waiting-on-master first (stable order otherwise), same
    # judgement as the verdict/overview; status line reads as a sentence.
    for td_ in sorted(todo_dicts, key=lambda x: 0 if _todo_waiting(x) else 1):
        st = _todo_state_text(td_)
        cls = "wait" if _todo_waiting(td_) else "run"
        # reconlast1: every todo card passes the same conflict check
        # (not only waiting ones); no conflict -> verbatim as before.
        _note = _wait_recon_note(d, td_, _epoch(d.get("generated_at")))
        _note_html = (f' <span class="vwaitlab" style="white-space:normal">{_esc(_note)}</span>'
                      if _note else "")
        out.append(f"""<div class="trow"><div class="ic">📌</div><div class="tmain2"><div class="trowline"><div class="tt">{_esc(td_.get("name", ""))}</div></div><div class="td">{_todo_detail_html(td_.get("detail", ""))}</div><div class="st {cls}">{_esc(st)}{_note_html}</div></div></div>""")
    out.append('</div></section>')
    return "\n".join(out)




def read_timeline(filename, limit):
    """Return valid records oldest first. None denotes missing data."""
    raw = read_json(PANEL / filename)
    if not isinstance(raw, list):
        return None
    valid = [row for row in raw if isinstance(row, dict) and _epoch(row.get("ts")) > 0]
    valid.sort(key=lambda row: _epoch(row["ts"]))
    return valid[-limit:] or None


def _read_history():
    return read_timeline("history.json", 2016)


def _read_events():
    return read_timeline("events.json", 200)


def _as_int(v):
    """Coerce an int-ish value to int; bool / None / garbage -> None,
    never 0 — 0 would be a lie for 'unknown' counts."""
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _read_logs():
    """Service log summary for the log section. logs.json is written by
    the timer collector (panel-collect, journalctl last 30 min per
    service, error lines only, known-benign noise filtered and counted).
    Missing / non-dict / corrupt -> None (empty state, never a 500)."""
    try:
        raw = read_json(PANEL / "logs.json")
        if not isinstance(raw, dict):
            return None
        svcs = raw.get("services")
        if not isinstance(svcs, list):
            return None
        out = []
        for s in svcs:
            if not isinstance(s, dict) or not s.get("name"):
                continue
            lines = s.get("lines")
            if not isinstance(lines, list):
                lines = []
            lines = [{"ts": _epoch(li.get("ts")), "text": str(li.get("text") or "")}
                     for li in lines if isinstance(li, dict)]
            out.append({"name": str(s.get("name")),
                        "label": str(s.get("label") or s.get("name")),
                        "unit": str(s.get("unit") or ""),
                        "total": _as_int(s.get("total")),
                        "errors": _as_int(s.get("errors")),
                        "filtered": _epoch(s.get("filtered")),
                        "lines": lines,
                        "ok": s.get("ok") if s.get("ok") in (True, False) else None,
                        "error": s.get("error")})
        return {"generated_at": _epoch(raw.get("generated_at")),
                "window_min": _epoch(raw.get("window_min")) or 30,
                "services": out} if out else None
    except Exception:
        return None


def _read_rejects():
    """Inbound-rejection aggregation for the scan strip (roadmap item 8,
    step 1). rejects.json is written by the timer collector in the same
    run that reads the logs (sing-box journal, last 30 min): per public
    IP, total rejections + max inside any rolling 5-min window; >=5 in
    5 min = suspected scan. Missing / non-dict / corrupt -> None (no
    strip, never a 500)."""
    try:
        raw = read_json(PANEL / "rejects.json")
        if not isinstance(raw, dict):
            return None
        sus = raw.get("suspects")
        if not isinstance(sus, list):
            sus = []
        out = []
        for s in sus:
            if not isinstance(s, dict) or not s.get("ip"):
                continue
            kinds = s.get("kinds")
            if not isinstance(kinds, dict):
                kinds = {}
            kinds = {str(k): _as_int(v) for k, v in kinds.items()
                     if _as_int(v) is not None}
            out.append({"ip": str(s.get("ip")),
                        "count": _as_int(s.get("count")),
                        "burst": _as_int(s.get("burst")),
                        "first_ts": _epoch(s.get("first_ts")),
                        "last_ts": _epoch(s.get("last_ts")),
                        "kinds": kinds})
        return {"generated_at": _epoch(raw.get("generated_at")),
                "window_min": _epoch(raw.get("window_min")) or 30,
                "burst_min": _epoch(raw.get("burst_min")) or 5,
                "burst_n": _epoch(raw.get("burst_n")) or 5,
                "total_rejected": _as_int(raw.get("total_rejected")),
                "suspects": out}
    except Exception:
        return None


def _read_weekly():
    """Weekly health briefing for the weekly section (roadmap item 11,
    step 1). weekly.json is written by the timer collector (one summary
    per week, recomputed every run so it stays fresh): per-node avg/max
    load & memory, outage counts & durations, exit-quality avg/max
    latency & failure counts, top-3 scanning IPs, last-week summary.
    Missing / non-dict / corrupt -> None (empty state, never a 500)."""
    try:
        raw = read_json(PANEL / "weekly.json")
        if not isinstance(raw, dict):
            return None
        wk = raw.get("week")
        if not isinstance(wk, dict):
            return None

        def _f(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def _node(v):
            if not isinstance(v, dict):
                return None
            return {"samples": _epoch(v.get("samples")),
                    "missing": _epoch(v.get("missing")),
                    "avg_load": _f(v.get("avg_load")), "max_load": _f(v.get("max_load")),
                    "avg_mem": _f(v.get("avg_mem")), "max_mem": _f(v.get("max_mem")),
                    # bkreal1：本周大冰块真实值采样点数（缺省 0 = 全是宿主机数值）
                    "real_samples": _epoch(v.get("real_samples"))}

        nodes = raw.get("nodes")
        nodes = {str(k): _node(v) for k, v in nodes.items()} if isinstance(nodes, dict) else {}
        q = raw.get("quality")
        quality = {}
        if isinstance(q, dict):
            for k, v in q.items():
                if isinstance(v, dict):
                    quality[str(k)] = {"samples": _epoch(v.get("samples")),
                                       "avg_ms": _as_int(v.get("avg_ms")),
                                       "max_ms": _as_int(v.get("max_ms")),
                                       "fails": _epoch(v.get("fails"))}
        scans = []
        for s in raw.get("scans") or []:
            if isinstance(s, dict) and s.get("ip"):
                kinds = s.get("kinds")
                kinds = {str(k): _as_int(v) for k, v in kinds.items()
                         if _as_int(v) is not None} if isinstance(kinds, dict) else {}
                scans.append({"ip": str(s.get("ip")), "waves": _epoch(s.get("waves")),
                              "peak": _as_int(s.get("peak")), "count": _as_int(s.get("count")),
                              "kinds": kinds, "last_ts": _epoch(s.get("last_ts"))})
        outs = raw.get("outages")
        outages = {}
        if isinstance(outs, dict):
            for k, v in outs.items():
                if isinstance(v, dict):
                    outages[str(k)] = {"count": _epoch(v.get("count")),
                                       "mins": _epoch(v.get("mins"))}
        ev = raw.get("events")
        events = {str(k): _epoch(v) for k, v in ev.items()} if isinstance(ev, dict) else {}
        bb = raw.get("baobei")
        baobei = None
        if isinstance(bb, dict):
            baobei = {"samples": _epoch(bb.get("samples")),
                      "avg_ok": _f(bb.get("avg_ok")), "ports": _epoch(bb.get("ports")),
                      "down_points": _epoch(bb.get("down_points"))}
        # wkprev1 附带修（traffic1 遗留 bug）：_read_weekly 一直没把 traffic
        # 交出来，weekly_html 的「本周总流量」区上线两天始终只显示「暂无流量
        # 采样」——raw weekly.json 里明明有 487 个采样点的流量汇总。归一后
        # 交给简报区；存档周的 traffic 由 collect.py 归档时保留（旧存档没
        # 有就是没有，如实空态，不编）。
        tr = raw.get("traffic")
        traffic = {}
        if isinstance(tr, dict):
            for k, v in tr.items():
                if isinstance(v, dict):
                    traffic[str(k)] = {"samples": _epoch(v.get("samples")),
                                       "bytes": _f(v.get("bytes")),
                                       "avg_rx_bps": _f(v.get("avg_rx_bps")),
                                       "avg_tx_bps": _f(v.get("avg_tx_bps"))}
        qd = raw.get("quality_downs")
        qdowns = {str(k): _epoch(v) for k, v in qd.items()} if isinstance(qd, dict) else {}
        prev = raw.get("prev")
        if not isinstance(prev, dict) or not isinstance(prev.get("week"), dict):
            prev = None
        weeks = []
        for w0 in raw.get("weeks") or []:
            if isinstance(w0, dict) and isinstance(w0.get("week"), dict):
                weeks.append(w0)
        return {"week": {"start": _epoch(wk.get("start")), "end": _epoch(wk.get("end")),
                         "label": str(wk.get("label") or "")},
                "generated_at": _epoch(raw.get("generated_at")),
                "coverage_from": _epoch(raw.get("coverage_from")),
                "samples": _epoch(raw.get("samples")),
                "nodes": nodes, "baobei": baobei, "quality": quality,
                "scans": scans, "outages": outages,
                "quality_downs": qdowns, "events": events, "prev": prev,
                "traffic": traffic,
                "weeks": weeks}
    except Exception:
        return None


def _ua_class(ua):
    """Coarse User-Agent class for the access log (roadmap item 14,
    access1): only the category is stored, never the full UA string."""
    u = (ua or "").lower()
    if "curl" in u:
        return "curl"
    if "python" in u or "urllib" in u or "requests" in u or "wget" in u:
        return "脚本"
    if "mozilla" in u:
        return "手机浏览器" if "mobile" in u else "桌面浏览器"
    if not u.strip():
        return "未知"
    return "其他"


def _ip_prefix(ip):
    """Truncate an IP to its first two segments (roadmap item 14,
    access1): the panel never stores a full visitor IP. 127.0.0.1 / ::1
    (the patrol's own localhost checks) render as 本机."""
    ip = str(ip or "").strip()
    if ip in ("127.0.0.1", "::1"):
        return "本机"
    if ":" in ip:  # IPv6: first two hextets only
        parts = [p for p in ip.split(":") if p != ""]
        return ":".join(parts[:2]) + ":xxxx:…" if len(parts) >= 2 else "?"
    parts = ip.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return parts[0] + "." + parts[1] + ".x.x"
    return "?"


def log_access(door, ip, ua):
    """Append one panel page-open record (roadmap item 14, access1).
    Called by both doors' /panel handlers (relay3.py on 25884, panel_tls.py
    on 25886). Best-effort: never raises, never blocks the page render.
    Only page opens are logged — /panel/feed (3 s poll), /panel/frag and
    /panel/api are not, or the log would drown in refreshes. Atomic write
    (tmp + replace) + flock so the two servers never tear each other's
    entry; if the lock cannot be taken, the entry is skipped, not queued."""
    try:
        entry = {"ts": int(time.time()), "door": door,
                 "ip": _ip_prefix(ip), "ua": _ua_class(ua)}
        lockf = None
        try:
            import fcntl
            lockf = open(str(ACCESS_FILE) + ".lock", "a")
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            if lockf is not None:
                try:
                    lockf.close()
                except Exception:
                    pass
            return
        try:
            raw = read_json(ACCESS_FILE)
            entries = raw.get("entries") if isinstance(raw, dict) else None
            if not isinstance(entries, list):
                entries = []
            entries = [e for e in entries if isinstance(e, dict)][-(ACCESS_MAX - 1):]
            entries.append(entry)
            tmp = str(ACCESS_FILE) + ".tmp"
            Path(tmp).write_text(json.dumps({"entries": entries}, ensure_ascii=False),
                                 encoding="utf-8")
            Path(tmp).replace(ACCESS_FILE)
        finally:
            if lockf is not None:
                try:
                    fcntl.flock(lockf, fcntl.LOCK_UN)
                    lockf.close()
                except Exception:
                    pass
    except Exception:
        pass


def _read_access():
    """Read access.json for the access section (roadmap item 14, access1).
    Missing / non-dict / corrupt -> None (empty state, never a 500).
    Bad entries are dropped, never rendered."""
    try:
        raw = read_json(ACCESS_FILE)
        if not isinstance(raw, dict):
            return None
        entries = []
        for e in raw.get("entries") or []:
            if not isinstance(e, dict):
                continue
            ts = _epoch(e.get("ts"))
            if not ts:
                continue
            door = e.get("door")
            entries.append({"ts": ts,
                            "door": door if door in ("http", "tls") else "?",
                            "ip": str(e.get("ip") or "?")[:24],
                            "ua": str(e.get("ua") or "?")[:24]})
        entries.sort(key=lambda e: e["ts"])
        return {"entries": entries}
    except Exception:
        return None


def export_filename(now=None):
    """Export file name with the user's clock (CST = UTC+8)."""
    now = int(now if now is not None else time.time())
    cst = time.gmtime(now + 8 * 3600)
    return time.strftime("panel-export-%Y%m%d-%H%M.json", cst)


def export_payload(now=None):
    """Roadmap item 15 (export1): one JSON bundle of the panel's own
    aggregated data — history samples (7 d), weekly briefing (with
    archived weeks), event timeline (latest 200), access log (latest
    100) — for one-click download. Relay messages are NEVER included
    (not read here at all). Each file read is best-effort: a missing
    or corrupt file becomes None + a note, never a 500. All four
    missing -> (None, None) so the door returns an honest 503."""
    now = int(now if now is not None else time.time())
    hist = _read_history()
    wk = _read_weekly()
    ev = _read_events()
    acc = _read_access()
    if hist is None and wk is None and ev is None and acc is None:
        return None, None
    notes = []
    if hist is None:
        notes.append("history.json 读不到：历史采样为空")
    if wk is None:
        notes.append("weekly.json 读不到：每周简报为空")
    if ev is None:
        notes.append("events.json 读不到：事件时间线为空")
    if acc is None:
        notes.append("access.json 读不到：访问记录为空")
    counts = {
        "history_points": len(hist) if hist else 0,
        "events": len(ev) if ev else 0,
        "access_entries": len(acc["entries"]) if acc else 0,
        "weekly_weeks": len(wk.get("weeks") or []) if isinstance(wk, dict) else 0,
    }
    cst = time.gmtime(now + 8 * 3600)
    payload = {
        "exported_at": now,
        "exported_at_cst": time.strftime("%Y-%m-%d %H:%M CST", cst),
        "ui": UI_VER,
        "contents": "面板汇总数据：历史采样（7 天，每 5 分钟一个点）、每周健康简报（含往周存档）、事件时间线（最近 200 条）、访问记录（最近 100 条）。不含传话筒留言全文。",
        "counts": counts,
        "notes": notes,
        "history": hist,
        "weekly": wk,
        "events": ev,
        "access": acc,
    }
    return payload, export_filename(now)


# ---------------------------------------------------------------- DOWNLOADS-SECTION
# 2026-12-05 用户下令加的下载区，巡视重建时保留：三个固定文件的下载按钮，
# 文件在 /srv/panel/files/，路由 GET /panel/download（panel_tls.py 与 relay.py
# 两处接，白名单校验在 download_payload 里）。本区是静态 HTML，不走 /panel/frag
# 2026-12-05 17:0x 利润表改名 WB-----GL985利润计算表.xlsx；UI_VER 未动（巡视已 bump 到 wkgrid7，页面自动刷新）。
DL_FILES = [
    ("WB-----GL985利润计算表.xlsx",
     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "69 KB"),
    ("GL985运营情况报告-草稿.docx",
     "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "40 KB"),
    ("WB竞品调研-GL985.xlsx",
     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "192 KB"),
]
DL_DIR = Path("/srv/panel/files")


def download_payload(filename):
    """下载白名单里的固定文件：只接受 DL_FILES 里的三个文件名，其余一律
    拒绝（不接受任意路径、不拼路径）。成功返回 (bytes, mime, filename)，
    非法或缺失返回 (None, 错误信息)。"""
    for name, mime, _size in DL_FILES:
        if filename == name:
            path = DL_DIR / name
            try:
                if not path.is_file():
                    return None, "文件不在服务器上"
                return path.read_bytes(), mime, name
            except Exception as e:
                return None, type(e).__name__
    return None, "不在下载白名单里"


def downloads_html(key=""):
    rows = []
    for name, _mime, size in DL_FILES:
        href = "panel/download?file=" + quote(name) + (("&key=" + quote(key)) if key else "")
        rows.append(
            f'<a class="btn primary dl-btn" href="{href}">\u2b07 {html.escape(name)}'
            f'<span class="dl-size">{size}</span></a>')
    return ('<!-- DOWNLOADS-SECTION-START 2026-12-05 用户下令加的下载区，巡视重建时保留 -->'
            '<section class="dl-section" id="downloads">'
            '<h3>文件下载</h3>'
            '<p class="dl-sub">周日汇报的三份文件，点按钮直接下载（GL985 利润表 \u00b7 运营报告 \u00b7 竞品调研）。</p>'
            '<div class="dl-row">' + "".join(rows) + '</div>'
            '</section>'
            '<!-- DOWNLOADS-SECTION-END -->')

# routeimg1 2026-12-05 用户下令：把两张 VPS 线路科普图贴到面板上（按名称 / 按 AS 号）。
# 与下载区同套路：文件在 /srv/panel/files/，白名单校验；路由 GET /panel/img
# （panel_tls.py 与 relay.py 两处接，内联返回 image/jpeg，不带 attachment）。
IMG_FILES = [
    ("\u7ebf\u8def\u79d1\u666e-\u6309\u540d\u79f0.jpg", "image/jpeg", "202 KB"),
    ("\u7ebf\u8def\u79d1\u666e-\u6309AS\u53f7.jpg", "image/jpeg", "204 KB"),
    ("route-return-20261209.png", "image/png", "987 KB"),
]


def image_payload(filename):
    """图片白名单里的固定文件：只接受 IMG_FILES 里的两个文件名，其余一律
    拒绝（不接受任意路径、不拼路径）。成功返回 (bytes, mime, filename)，
    非法或缺失返回 (None, 错误信息)。"""
    for name, mime, _size in IMG_FILES:
        if filename == name:
            path = DL_DIR / name
            try:
                if not path.is_file():
                    return None, "\u6587\u4ef6\u4e0d\u5728\u670d\u52a1\u5668\u4e0a"
                return path.read_bytes(), mime, name
            except Exception as e:
                return None, type(e).__name__
    return None, "\u4e0d\u5728\u56fe\u7247\u767d\u540d\u5355\u91cc"


def route_img_html(key=""):
    figs = []
    caps = ["\u56fe\u4e00\uff1a\u6309\u7ebf\u8def\u540d\u79f0\u5206 \u2014\u2014 \u7535\u4fe1 CN2 / 163\u3001\u79fb\u52a8 CMIN2 / CMI\u3001\u8054\u901a A\u7f51 / 169\u7f51",
            "\u56fe\u4e8c\uff1a\u6309 AS \u53f7\u5206 \u2014\u2014 \u7535\u4fe1\u9ad8\u7aef AS4809 / \u666e\u901a AS4134\u3001\u79fb\u52a8 AS58807 / AS58453\u3001\u8054\u901a AS9929 / AS4837",
            "\u56fe\u4e09\uff1a2026-12-09 \u56de\u7a0b\u68c0\u6d4b \u2014\u2014 \u7535\u4fe1\u7eaf CN2\u3001\u5230\u4e91\u5357 185.8ms \u96f6\u4e22\u5305"]
    for (name, _mime, _size), cap in zip(IMG_FILES, caps):
        href = "panel/img?file=" + quote(name) + (("&key=" + quote(key)) if key else "")
        figs.append(
            f'<figure style="margin:0"><a href="{href}" target="_blank" rel="noopener">'
            f'<img src="{href}" alt="{html.escape(cap)}" loading="lazy" '
            f'style="width:100%;height:auto;display:block;border-radius:14px"></a>'
            f'<figcaption style="margin-top:6px">{html.escape(cap)}</figcaption></figure>')
    return ('<!-- ROUTE-GUIDE-SECTION-START 2026-12-05 用户下令加的线路科普图，巡视重建时保留 -->'
            '<section class="dl-section" id="route-guide">'
            '<h3>VPS \u7ebf\u8def\u79d1\u666e</h3>'
            '<p class="dl-sub">\u5927\u751c\u5fc3\u5b9e\u6d4b\uff082026-12-05\uff09\uff1a\u53bb\u7a0b 163 \u8de8\u6d0b\uff0c\u56de\u7a0b\u5168\u7a0b CN2\u3002\u70b9\u56fe\u53ef\u653e\u5927\u3002</p>'
            '<div style="display:grid;grid-template-columns:1fr;gap:14px">' + "".join(figs) + '</div>'
            '</section>'
            '<!-- ROUTE-GUIDE-SECTION-END -->')



_HIST_THIN_MAX = 400  # slim1: 一次下发的历史点数上限（7 天档抽稀到这个数以内）




def _hist_thin(samples, max_pts=_HIST_THIN_MAX):
    """Roadmap item 26 step 1 (slim1): decimate a history slice to at
    most max_pts points for download. history.json on disk keeps 14 d
    (4032 points) and is untouched — only the copy sent to the browser
    is thinned. Buckets split the time span; per bucket keep: the
    peak-load sample per machine (bingkuai: r-marked real CPU only —
    host-era values never count, same rule as the overlay/dayline), the
    first sample where each machine is missing (outage onset, so the red
    dot survives), the first quality-down sample, the max-latency
    quality sample and the max-traffic sample; the first and last sample
    of the range are always kept (the last one is the 'now' value).
    Peak load per machine and outage spans survive exactly; minima and
    mid-bucket shapes are approximate. Card stats are computed from the
    thinned series, so numbers always match the drawn line; range
    totals (已采 N 个点 / 异常 N 次 / 大宝贝点数） come from the full
    slice instead — see _hist_range_summary / hist_payload."""
    if not isinstance(samples, list):
        return []
    pts = [s for s in samples if isinstance(s, dict) and _epoch(s.get("ts")) > 0]
    pts.sort(key=lambda s: _epoch(s.get("ts")))
    if len(pts) <= max_pts:
        return pts
    n_buckets = max(1, (max_pts - 2) // 11)
    t0 = _epoch(pts[0].get("ts"))
    t1 = _epoch(pts[-1].get("ts"))
    span = max(1, t1 - t0)
    keep = {0, len(pts) - 1}

    def bidx(ts):
        b = int((_epoch(ts) - t0) / span * n_buckets)
        return min(n_buckets - 1, max(0, b))

    buckets = {}
    for i, s in enumerate(pts):
        buckets.setdefault(bidx(s.get("ts")), []).append(i)
    for idxs in buckets.values():
        for key in ("entry", "exit", "bingkuai", "daxueba"):
            best, best_v = None, None
            for i in idxs:
                node = pts[i].get(key)
                if not isinstance(node, dict):
                    continue
                if key == "bingkuai" and not node.get("r"):
                    continue
                v = _num(node.get("l"))
                if v is None:
                    continue
                if best_v is None or v > best_v:
                    best, best_v = i, v
            if best is not None:
                keep.add(best)
        for key in ("entry", "exit", "bingkuai", "daxueba"):
            for i in idxs:
                if not isinstance(pts[i].get(key), dict):
                    keep.add(i)
                    break
        for i in idxs:
            q = pts[i].get("q")
            if isinstance(q, dict) and any(
                    name in q and _num(q.get(name)) is None for name in _QUALITY_ORDER):
                keep.add(i)
                break
        best, best_v = None, None
        for i in idxs:
            q = pts[i].get("q")
            if not isinstance(q, dict):
                continue
            for name in _QUALITY_ORDER:
                v = _num(q.get(name))
                if v is not None and (best_v is None or v > best_v):
                    best, best_v = i, v
        if best is not None:
            keep.add(best)
        best, best_v = None, None
        for i in idxs:
            t = pts[i].get("t")
            if not isinstance(t, dict):
                continue
            tot = 0
            for key in ("entry", "exit"):
                node = t.get(key)
                if isinstance(node, dict):
                    tot += (_num(node.get("in")) or 0) + (_num(node.get("out")) or 0)
            if best_v is None or tot > best_v:
                best, best_v = i, tot
        if best is not None:
            keep.add(best)
    return [pts[i] for i in sorted(keep)]


def _hist_range_summary(hh):
    """Range totals from the FULL (unthinned) slice, so the trend header
    and the baobei card stay exact after thinning: anomaly count, baobei
    sampled points / port-down points / last port-down ts (None = none
    in range)."""
    anoms = sum(1 for s in hh if _hist_anomaly_reasons(s))
    bbs = [s.get("baobei") for s in hh if isinstance(s.get("baobei"), dict)]
    bad = sum(1 for b in bbs if _num(b.get("ok")) is not None
              and _num(b.get("n")) is not None and b["ok"] < b["n"])
    last_bad = None
    bad_ok = bad_n = None
    for s in reversed(hh):
        b = s.get("baobei")
        if isinstance(b, dict) and _num(b.get("ok")) is not None \
                and _num(b.get("n")) is not None and b["ok"] < b["n"]:
            last_bad = _epoch(s.get("ts"))
            bad_ok, bad_n = int(b["ok"]), int(b["n"])
            break
    latest = bbs[-1] if bbs else {}
    return {"anomaly_count": anoms, "baobei_points": len(bbs),
            "baobei_bad": bad, "baobei_last_bad_ts": last_bad,
            "baobei_bad_ok": bad_ok, "baobei_bad_n": bad_n,
            "baobei_latest_ok": (int(latest["ok"])
                                 if _num(latest.get("ok")) is not None else None),
            "baobei_latest_n": (int(latest["n"])
                                if _num(latest.get("n")) is not None else None)}


def hist_payload(rng="7d", now=None):
    """Roadmap item 26 step 1 (slim1): on-demand history slice for the
    trend section — the page embeds only the 24h set, the 7d view is
    fetched here (JS histFetchRange). Returns (payload, None), or
    (None, error) when history.json is missing/empty — the door turns
    that into an honest 503, never an empty chart. The 24h slice is
    returned unthinned (<=288 points); 7d is thinned to <=400."""
    now = int(now if now is not None else time.time())
    if rng not in _HIST_RANGES:
        rng = "7d"
    hist = _read_history()
    if not hist:
        return None, "暂无历史采样"
    cut = hist[-1]["ts"] - _HIST_RANGES[rng]
    hh = [s for s in hist if _epoch(s.get("ts")) >= cut] or hist
    thin = _hist_thin(hh, _HIST_THIN_MAX)
    summary = _hist_range_summary(hh)
    # pauselast1: 7d 分账——事件证据 + 心跳文件现读（只读本地文件）；
    # 拿不到事件时 pause_intervals 为 null，JS 退回原计数不假分账。
    _hb = read_json(PANEL / "daxueba.json")
    if isinstance(_hb, dict):
        _hb = dict(_hb, age_s=now - _epoch(_hb.get("ts")))
    _ivs = _hist_pause_intervals(
        {"events": _read_events(), "daxueba": _hb, "generated_at": now}, now)
    _anoms = [(s["ts"], "、".join(_hist_anomaly_reasons(s)))
              for s in hh if _hist_anomaly_reasons(s)]
    _true, _pause_n, _overlap_n = _hist_anom_split(_anoms, _ivs)
    return {"range": rng, "generated_at": now, "ui": UI_VER,
            "total_in_range": len(hh), "points_returned": len(thin),
            "thinned": len(thin) < len(hh),
            "anomaly_count": summary["anomaly_count"],
            "anomaly_true_count": len(_true) if _ivs is not None else None,
            "anomaly_pause_count": _pause_n if _ivs is not None else None,
            "anomaly_overlap_count": _overlap_n if _ivs is not None else None,
            "pause_intervals": ([[a, b] for a, b in _ivs]
                                if _ivs is not None else None),
            "baobei_points": summary["baobei_points"],
            "baobei_bad": summary["baobei_bad"],
            "baobei_last_bad_ts": summary["baobei_last_bad_ts"],
            "baobei_bad_ok": summary["baobei_bad_ok"],
            "baobei_bad_n": summary["baobei_bad_n"],
            "baobei_latest_ok": summary["baobei_latest_ok"],
            "baobei_latest_n": summary["baobei_latest_n"],
            "points": thin}, None


def api_payload(data):
    """Roadmap item 26 step 1 (slim1): /panel/api used to ship the whole
    7d history list on every call (~200 KB, growing toward 14 d). The
    panel page never reads /panel/api (it uses /panel/frag + /panel/hist),
    so the api now ships the 24h slice only, plus totals so a reader can
    tell how much was left out. The cached data dict is NOT mutated —
    page rendering keeps the full list. Full history stays available via
    /panel/export (which reads history.json directly)."""
    if not isinstance(data, dict):
        return data
    hist = data.get("history")
    if not isinstance(hist, list) or not hist:
        return data
    pts = [s for s in hist if isinstance(s, dict) and _epoch(s.get("ts")) > 0]
    pts.sort(key=lambda s: _epoch(s.get("ts")))
    if not pts:
        return data
    cut = _epoch(pts[-1].get("ts")) - 86400
    out = dict(data)
    out["history"] = [s for s in pts if _epoch(s.get("ts")) >= cut]
    out["history_points_total"] = len(pts)
    out["history_range"] = "24h"
    return out


def _rejects_fresh(d):
    """The rejects payload only counts while fresh: the collector writes
    it every 60 s, so anything older than 10 min means collection
    stopped — an old suspect is not a live one, and the strip must not
    keep shouting about it."""
    rj = d.get("rejects")
    if not isinstance(rj, dict):
        return None
    now = _epoch(d.get("generated_at"))
    gen = _epoch(rj.get("generated_at"))
    if gen and now and now - gen > 600:
        return None
    return rj


def _reject_kinds_txt(kinds):
    """'REALITY 探针 ×19、密码错误 ×1' — most frequent kind first;
    empty kinds -> '' (never a dangling parenthesis)."""
    if not kinds:
        return ""
    parts = [f"{k} ×{n}" for k, n in
             sorted(kinds.items(), key=lambda kv: -kv[1])]
    return "（" + "、".join(parts) + "）"


def rejects_html(d):
    """Suspected-scan strip (roadmap item 8, step 1): sits on top of the
    service-log section, inside logs_html so /panel/frag carries it for
    free. Renders only when the collector found an IP with >=burst_n
    rejections inside burst_min minutes; otherwise a quiet one-liner
    keeps the rejection count honest. Stale / missing data renders
    nothing — no strip, no fake calm. logs3: the strip is a collapsed
    <details> now — the old full red alert bar shouted about harmless
    traffic on every visit; the summary line carries the counts, the
    per-IP rows are one click away, verbatim."""
    rj = _rejects_fresh(d)
    if rj is None:
        return ""
    total = rj.get("total_rejected")
    sus = [s for s in (rj.get("suspects") or []) if isinstance(s, dict)]
    if sus:
        rows = []
        for s in sus:
            burst = s.get("burst")
            count = s.get("count")
            kinds = _reject_kinds_txt(s.get("kinds") or {})
            when = fmt_t(s.get("last_ts"))
            # diaglog2：5 分钟突发数与 30 分钟总数相同时不再复读同一个数
            # （「被拒 22 次（30 分钟共 22 次）」读着像卡住了）；不同时才
            # 保留「30 分钟共 N 次」作补充。
            total_txt = ('（30 分钟共 ' + str(count) + ' 次' + kinds + '）'
                         if isinstance(count, int) and count != burst else kinds)
            rows.append('<div class="scanline"><b>' + _esc(s.get("ip") or "?") + '</b> 在 '
                        + str(rj.get("burst_min") or 5) + ' 分钟内被拒 <b>'
                        + (str(burst) if isinstance(burst, int) else "?") + ' 次</b>'
                        + total_txt
                        + '，最近 ' + when + '</div>')
        # logs3：常驻无害内容不再整块红底——默认收起的 details，summary
        # 只留一行瘦条（N 个 IP · 5 分钟内共 M 次 + 小红点），点开才看
        # 逐 IP 明细（行文案逐字不变）；M 是各疑似 IP 5 分钟突发数之和，
        # 有 IP 没给整数突发数时如实写 ?，不凑数。
        bursts = [s.get("burst") for s in sus]
        total_burst = (str(sum(bursts)) if all(isinstance(b, int) for b in bursts)
                       else "?")
        return ('<details class="scanbar"><summary><span class="scandot"></span>疑似扫描/爆破：'
                + str(len(sus)) + ' 个 IP · ' + str(rj.get("burst_min") or 5)
                + ' 分钟内共 ' + total_burst + ' 次（sing-box 已全部拒绝，无害）'
                '<span class="scanchev">▸</span></summary>' + "".join(rows) + '</details>')
    if isinstance(total, int):
        return ('<div class="scancalm">近 30 分钟共 ' + str(total) +
                ' 条入站拒绝（面板自己的端口探测已排除），无 IP 在 '
                + str(rj.get("burst_min") or 5) + ' 分钟内被拒满 '
                + str(rj.get("burst_n") or 5) + ' 次——暂无疑似扫描。</div>')
    return ""




def _marks_svg(series_list, n, w, h, mx, marks, mark_titles=None, band_mode="full",
               pause_marks=None):
    """Anomaly markers for sparklines (chartread1): consecutive marked
    indices merge into one shaded span — a translucent red band across
    the chart height, so a downtime stretch reads as a stretch, not a
    row of floating dots. One red dot caps each span: ON the curve when
    that sample has a value (the highest series at that index), at the
    top edge when the value is missing (there is no curve point to sit
    on). Hovering the band or the dot shows when it happened and why
    (mark_titles: {index: 'MM-DD HH:MM · reason'}; a span shows first
    time + ' 至 ' + last time). A lone marked sample still gets a
    min-width 3px band so it stays visible when 288 points share 280px.
    wkspark1: band_mode="strip" (weekly sparklines only) collapses a run
    spanning >=20% of the chart width to a 12px top strip instead of a
    full-height wash — a multi-day outage stops swamping the curve, the
    span + dot + hover title still say when and why; short runs keep the
    full band. Default "full" keeps chartread1 behaviour everywhere else."""
    # cardpause1: pause_marks are 运营机 idle-pause missing samples —
    # same span/dot geometry, grey instead of red (topology pause-edge
    # semantics), hover title gains the 不用管 suffix. Rendered first
    # so a true-anomaly band overlapping in x stays on top.
    if not marks and not pause_marks:
        return ""
    step = (w - 8) / max(1, n - 1) if n > 1 else w

    def x(i):
        return 4 + (i / max(1, n - 1)) * (w - 8) if n > 1 else w / 2

    def render(idxs, fill, opacity, title_suffix=""):
        idx = sorted(set(m for m in (idxs or []) if 0 <= m < n))
        if not idx:
            return ""
        runs = []
        for i in idx:
            if runs and i == runs[-1][-1] + 1:
                runs[-1].append(i)
            else:
                runs.append([i])
        out = []
        for run in runs:
            i0, i1 = run[0], run[-1]
            bx = x(i0) - step / 2
            bw = (i1 - i0 + 1) * step
            if bw < 3:
                bx = x(i0) - 1.5
                bw = 3
            if bx < 0:
                bw += bx
                bx = 0
            title = ""
            if mark_titles:
                t0 = mark_titles.get(i0, "")
                title = t0
                if len(run) > 1:
                    t1 = mark_titles.get(i1, "")
                    tm1 = t1.split(" · ", 1)[0] if " · " in t1 else t1
                    tm0 = t0.split(" · ", 1)[0] if " · " in t0 else t0
                    if tm1 and tm1 != tm0:
                        title = t0 + " 至 " + tm1
            if title and title_suffix:
                title += title_suffix
            title_el = f"<title>{_esc(title)}</title>" if title else ""
            # wkspark1: 长带收敛——单段占图宽 >=20% 时只留顶部 12px 细条，
            # 曲线区让出来；短带仍是通高带。红点与悬停标题照旧。
            strip = band_mode == "strip" and bw >= 0.20 * (w - 8)
            bh = 12 if strip else h - 8
            out.append(f'<rect x="{round(bx, 1)}" y="4" width="{round(bw, 1)}" height="{bh}" '
                       f'fill="{fill}" opacity="{opacity}">{title_el}</rect>')
            v = None
            for vals in series_list:
                if i0 < len(vals) and vals[i0] is not None and (v is None or vals[i0] > v):
                    v = vals[i0]
            if v is None:
                cy = 6
            else:
                cy = round(h - 4 - (v / mx) * (h - 8), 1)
            out.append(f'<circle cx="{round(x(i0), 1)}" cy="{cy}" r="3" fill="{fill}">{title_el}</circle>')
        return "".join(out)

    return (render(pause_marks, "var(--muted)", "0.14", " · 空闲暂停类，不用管")
            + render(marks, "var(--bad)", "0.10"))

def _spark(values, w=280, h=44, color="var(--c1)", vmax=None, marks=None, mark_titles=None,
           band_mode="full", pause_marks=None):
    """SVG trend line for a series of float|None (None = gap, line breaks).
    vmax None -> scale to the series max (floor 1); fixed vmax (e.g. 100
    for mem%) keeps the shape comparable across machines. marks: indices
    of anomalous samples -> a shaded red span per consecutive run with
    one red dot (on the curve when the sample has a value, else capping
    the span at the top edge); mark_titles gives the hover text per
    index (see _marks_svg). band_mode is passed through to _marks_svg
    (wkspark1: weekly sparklines use "strip")."""
    pts = [(i, v) for i, v in enumerate(values) if v is not None]
    if not pts:
        return ""
    mx = vmax if vmax else max(v for _, v in pts)
    if not mx or mx <= 0:
        mx = 1
    n = len(values)

    def xy(i, v):
        x = 4 + (i / max(1, n - 1)) * (w - 8) if n > 1 else w / 2
        y = h - 4 - (v / mx) * (h - 8)
        return (round(x, 1), round(y, 1))

    segs, cur = [], []
    for i, v in enumerate(values):
        if v is None:
            if len(cur) >= 2:
                segs.append(cur)
            cur = []
        else:
            cur.append(xy(i, v))
    if len(cur) >= 2:
        segs.append(cur)
    marks_svg = _marks_svg([values], n, w, h, mx, marks, mark_titles, band_mode=band_mode,
                           pause_marks=pause_marks)
    if not segs:
        x, y = xy(pts[0][0], pts[0][1])
        return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
                f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>{marks_svg}</svg>')
    areas = "".join(
        f'<polygon points="{" ".join(f"{x},{y}" for x, y in seg)} {seg[-1][0]},{h - 4} {seg[0][0]},{h - 4}" '
        f'fill="{color}" opacity="0.12"/>' for seg in segs)
    pls = "".join(
        f'<polyline points="{" ".join(f"{x},{y}" for x, y in seg)}" fill="none" stroke="{color}" '
        f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' for seg in segs)
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">{areas}{pls}{marks_svg}</svg>')


def _spark2(vals_in, vals_out, w=280, h=44, marks=None, mark_titles=None):
    """Two-series sparkline (traffic in/out): 进 blue, 出 violet, shared
    scale = max of both series. Mirrors _spark: None breaks the line (a
    gap, never a fake zero); a lone point draws a dot; marks are shaded
    red spans with one dot each (see _marks_svg). Used by the 流量 trend
    cards only."""
    n = max(len(vals_in), len(vals_out))
    pts = [(i, v) for vals in (vals_in, vals_out)
           for i, v in enumerate(vals) if v is not None]
    if not pts:
        return ""
    mx = max(v for _, v in pts)
    if not mx or mx <= 0:
        mx = 1

    def xy(i, v):
        x = 4 + (i / max(1, n - 1)) * (w - 8) if n > 1 else w / 2
        y = h - 4 - (v / mx) * (h - 8)
        return (round(x, 1), round(y, 1))

    def segs(vals):
        out, cur = [], []
        for i, v in enumerate(vals):
            if v is None:
                if len(cur) >= 2:
                    out.append(cur)
                cur = []
            else:
                cur.append(xy(i, v))
        if len(cur) >= 2:
            out.append(cur)
        return out

    inner = ""
    for vals, color in ((vals_in, "var(--c1)"), (vals_out, "var(--c3)")):
        sg = segs(vals)
        if not sg:
            have = [(i, v) for i, v in enumerate(vals) if v is not None]
            if have:
                x, y = xy(have[0][0], have[0][1])
                inner += f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>'
            continue
        inner += "".join(
            f'<polygon points="{" ".join(f"{x},{y}" for x, y in seg)} {seg[-1][0]},{h - 4} {seg[0][0]},{h - 4}" '
            f'fill="{color}" opacity="0.12"/>' for seg in sg)
        inner += "".join(
            f'<polyline points="{" ".join(f"{x},{y}" for x, y in seg)}" fill="none" stroke="{color}" '
            f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' for seg in sg)
    if marks:
        inner += _marks_svg([vals_in, vals_out], n, w, h, mx, marks, mark_titles)
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">{inner}</svg>')


# ovlay1: 趋势区多机叠加对比（路线图第 24 项）——四机同指标同图。
_HIST_OVERLAY_COLORS = {"entry": "var(--c1)", "exit": "var(--c5)",
                        "bingkuai": "var(--c4)", "daxueba": "var(--c3)"}


def _spark_multi(series, w=280, h=44, vmax=None):
    """Multi-series sparkline: each (values, color) gets its own polyline
    on a SHARED scale (max of all series, or fixed vmax for % metrics),
    so four machines' load/mem/disk can be compared on one chart.
    Mirrors _spark/_spark2: None breaks the line (a gap, never a fake
    zero); a lone point draws a dot; no marks (per-machine cards keep
    theirs). Empty input -> '' (caller renders the honest empty note)."""
    pts = [(i, v) for vals, _c in series for i, v in enumerate(vals)
           if v is not None]
    if not pts:
        return ""
    mx = vmax if vmax else max(v for _i, v in pts)
    if not mx or mx <= 0:
        mx = 1
    n = max((len(vals) for vals, _c in series), default=0)

    def xy(i, v):
        x = 4 + (i / max(1, n - 1)) * (w - 8) if n > 1 else w / 2
        y = h - 4 - (v / mx) * (h - 8)
        return (round(x, 1), round(y, 1))

    inner = ""
    for vals, color in series:
        segs, cur = [], []
        for i, v in enumerate(vals):
            if v is None:
                if len(cur) >= 2:
                    segs.append(cur)
                cur = []
            else:
                cur.append(xy(i, v))
        if len(cur) >= 2:
            segs.append(cur)
        if not segs:
            have = [(i, v) for i, v in enumerate(vals) if v is not None]
            if have:
                x, y = xy(have[0][0], have[0][1])
                inner += f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>'
            continue
        inner += "".join(
            f'<polygon points="{" ".join(f"{x},{y}" for x, y in seg)} {seg[-1][0]},{h - 4} {seg[0][0]},{h - 4}" '
            f'fill="{color}" opacity="0.12"/>' for seg in segs)
        inner += "".join(
            f'<polyline points="{" ".join(f"{x},{y}" for x, y in seg)}" fill="none" stroke="{color}" '
            f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' for seg in segs)
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">{inner}</svg>')


def _hist_overlay_series(hh, metric):
    """One value list per machine for the overlay chart (metric l/m/d):
    [{key, name, color, vals, cur, mx, mn}]. reconend1: machines with
    no usable sample stay in the list flagged empty (host_only when
    bingkuai load samples exist but are all host-era) so the legend
    can say so honestly instead of silently dropping the row.
    Bingkuai load
    counts ONLY r-marked samples — pre-bkreal1 samples hold HOST load
    (up to 28.4) and would flatten the shared scale (same rule as
    _day_maxes real_only); mem/disk are % on a fixed 0–100 scale, so
    they take all samples."""
    cfg = _HIST_METRICS[metric]
    field = cfg["field"]
    out = []
    for key, name in _HIST_NODES:
        vals = []
        for s in hh:
            node = s.get(key)
            if not isinstance(node, dict):
                vals.append(None)
                continue
            if key == "bingkuai" and metric == "l" and not node.get("r"):
                vals.append(None)
                continue
            vals.append(_num(node.get(field)))
        have = [v for v in vals if v is not None]
        if not have:
            host_only = (key == "bingkuai" and metric == "l" and any(
                isinstance(sm.get(key), dict)
                and _num(sm[key].get(field)) is not None
                and not sm[key].get("r") for sm in hh))
            out.append({"key": key, "name": name,
                        "color": _HIST_OVERLAY_COLORS[key], "vals": vals,
                        "empty": True, "host_only": host_only})
            continue
        cur_i = next((i for i in range(len(vals) - 1, -1, -1)
                      if vals[i] is not None), None)
        cur = vals[cur_i] if cur_i is not None else None
        # reconlast1: carry cur's sample time + window end so the
        # legend can name a stale cur 最后采样 (downcard1 900s rule).
        out.append({"key": key, "name": name, "color": _HIST_OVERLAY_COLORS[key],
                    "vals": vals, "cur": cur, "mx": max(have), "mn": min(have),
                    "cur_ts": _epoch(hh[cur_i].get("ts")) if cur_i is not None else 0,
                    "end_ts": _epoch(hh[-1].get("ts")) if hh else 0})
    return out


def _hist_overlay_missing_suffix(d, r):
    """reconend1: reason suffix for a no-sample legend row, only with
    live evidence — host-era-only load says its caliber (never mixed
    with a real outage claim), daxueba pause-class says 空闲暂停中
    (same _pause_alert_suppressed source), a live bad dot says 掉线中.
    No evidence -> no suffix, just 本时段无采样."""
    parts = []
    if r.get("host_only"):
        parts.append("只有宿主机时代采样，不计入负载线")
    if isinstance(d, dict):
        if r.get("key") == "daxueba" and _pause_alert_suppressed(d):
            parts.append("空闲暂停中·不用管")
        else:
            dots = {i[0]: i[2] for i in machine_status(d)}
            if dots.get(r.get("key")) == "bad":
                parts.append("掉线中")
    return "（" + "；".join(parts) + "）" if parts else ""


def _hist_overlay_card(hh, metric, rng="24h", d=None):
    """The overlay card: one shared-scale chart with four coloured lines
    + a legend row per machine (now/max). reconend1: machines with no
    sample in the window get a calm 本时段无采样 legend row (in
    _HIST_NODES order) instead of vanishing. Returns the honest empty
    note when no machine has data."""
    cfg = _HIST_METRICS[metric]
    all_rows = _hist_overlay_series(hh, metric)
    rows = [r for r in all_rows if not r.get("empty")]
    missing = [r for r in all_rows if r.get("empty")]
    if not rows:
        return ('<div class="tcard wide"><div class="tname">📊 四机叠加对比</div>'
                '<div class="tstats">本时段四机都没采到数（机器掉线或心跳过期）。</div></div>')

    def fmt(v):
        if v is None:
            return "—"
        return f"{v:.1f}%" if cfg["pct"] else f"{v:.2f}"

    def spike(r):
        # ovspike1: same judgement as per-node card (spikejudge1), load only.
        if metric != "l":
            return ""
        return _load_spike_note([v for v in r["vals"] if v is not None])

    def cur_lab(r):
        # reconlast1: stale cur (>900s vs window end) is the last
        # sample before the outage, not 现在 — same sentence/threshold
        # as the per-node card (downcard1).
        if r.get("cur_ts") and r.get("end_ts", 0) - r["cur_ts"] > 900:
            return f'最后采样 {fmt(r["cur"])}（{fmt_dt(r["cur_ts"])[:11]}）'
        return f'现在 {fmt(r["cur"])}'

    legend = "".join(
        f'<div class="ovrow"><span class="ovchip" style="background:{r["color"]}"></span>'
        f'<span class="ovname">{r["name"]}</span>'
        f'<span class="ovval">{cur_lab(r)} · 最高 {fmt(r["mx"])}{spike(r)}</span></div>'
        for r in rows)
    legend += "".join(
        f'<div class="ovrow"><span class="ovchip" style="background:{r["color"]}"></span>'
        f'<span class="ovname">{r["name"]}</span>'
        f'<span class="ovval">本时段无采样{_hist_overlay_missing_suffix(d, r)}</span></div>'
        for r in missing)
    svg = _spark_multi([(r["vals"], r["color"]) for r in rows], vmax=cfg["vmax"])
    note = ""
    if metric == "l":
        note = ('<div class="tstats">大冰块只计真实 CPU 采样（宿主机时代的负载数值不进线，'
                '与 24 小时小结同口径）。</div>')
    return (f'<div class="tcard wide"><div class="tname">📊 四机叠加对比 · {cfg["label"]}'
            f'<span class="tnow">共用刻度</span></div>'
            f'<div class="tline">{svg}</div>{_hist_ticks(hh, rng)}'
            f'<div class="ovlegend">{legend}</div>{note}</div>')


_HIST_NODES = [("entry", "🏠 入口机 · 大甜心"), ("exit", "🚪 出口机 · 大甜心"),
               ("bingkuai", "🧊 大冰块"), ("daxueba", "🎓 运营机")]


_HIST_RANGES = {"6h": 21600, "24h": 86400, "7d": 604800}


# qual1: 出口质量——四目标的显示名与趋势线颜色（与 collect.py 的
# QUALITY_LABELS / QUALITY_TARGETS 同一套顺序，面板只读不探）。
_QUALITY_ORDER = ("google", "youtube", "x", "cloudflare")
_QUALITY_LABELS = {"google": "Google", "youtube": "YouTube",
                   "x": "X", "cloudflare": "Cloudflare"}
_QUALITY_COLORS = {"google": "var(--c1)", "youtube": "var(--c3)",
                   "x": "var(--ink)", "cloudflare": "var(--c4)"}


def _quality(d):
    """Current exit-quality probe, or None when unknown: no quality block,
    no targets, probe stale (>900 s), or the exit itself down (its own
    crit alert already covers that — never stack a quality alarm on top).
    Returns {name: {"ok": bool, "ms": float|None}} for fresh probes only."""
    q = d.get("quality")
    if not isinstance(q, dict):
        return None
    t = q.get("targets")
    if not isinstance(t, dict) or not t:
        return None
    if _epoch(q.get("age_s")) > 900:
        return None
    ex = d.get("exit")
    if isinstance(ex, dict) and ex.get("ok") is False:
        return None
    out = {}
    for name, v in t.items():
        if isinstance(v, dict):
            out[str(name)] = {"ok": bool(v.get("ok")), "ms": _num(v.get("ms"))}
    return out or None


def _hist_anomaly_reasons(s):
    """Why one sample counts as anomalous: a node missing (gap — the
    machine was down or its heartbeat expired) or a baobei port down.
    Returns a list of short Chinese reasons (empty = normal sample)."""
    rs = []
    if not isinstance(s.get("entry"), dict):
        rs.append("入口机没采到数")
    if not isinstance(s.get("exit"), dict):
        rs.append("出口机没采到数")
    if not isinstance(s.get("bingkuai"), dict):
        rs.append("大冰块没采到数")
    if not isinstance(s.get("daxueba"), dict):
        rs.append("运营机心跳过期")
    bb = s.get("baobei")
    if isinstance(bb, dict):
        ok, n = _num(bb.get("ok")), _num(bb.get("n"))
        if ok is not None and n is not None and ok < n:
            rs.append(f"大宝贝 {int(ok)}/{int(n)} 端口通")
    # qual1：采样点里探过、某目标不通，也算一次异常（与节点缺采同口径）
    qq = s.get("q")
    if isinstance(qq, dict):
        for name in _QUALITY_ORDER:
            if name in qq and _num(qq.get(name)) is None:
                rs.append("出口质量：" + _QUALITY_LABELS[name] + "不通")
    return rs


def _hist_range_buttons(rng):
    # 注意：服务器是 Python 3.11，f-string 的 {} 表达式内不能出现反斜杠
    # （3.12 才放开）——on 属性先在表达式外算好再拼进去。
    labels = {"6h": "6 小时", "24h": "24 小时", "7d": "7 天"}
    btns = []
    for r in ("6h", "24h", "7d"):
        on = ' class="on"' if r == rng else ""
        btns.append(f'<button type="button" data-r="{r}"{on} '
                    f'onclick="setHistRange(\'{r}\')">{labels[r]}</button>')
    return '<span class="hrange">' + "".join(btns) + '</span>'


# hist3: 趋势图指标——每机卡片只画所选指标的一条线（+现在/最高/最低）。
# field 是采样点里该节点的键：l 负载、m 内存%、d 磁盘%、ping 内网延迟
# （只有出口机有 ping；其它机切到延迟时如实写无采样，不画假线）。
_HIST_METRICS = {
    "l": {"label": "负载", "field": "l", "color": "var(--c1)", "vmax": None, "pct": False},
    "m": {"label": "内存", "field": "m", "color": "var(--c5)", "vmax": 100, "pct": True},
    "d": {"label": "磁盘", "field": "d", "color": "var(--c4)", "vmax": 100, "pct": True},
    "ping": {"label": "延迟", "field": "ping", "color": "var(--c3)", "vmax": None, "pct": False},
    # qual1: 出口质量——field 是占位，history_html 遇 q 改按目标画线
    # （四目标各一张卡片），不走按机器画线的通用分支。
    "q": {"label": "出口质量", "field": "q", "color": "var(--c2)", "vmax": None, "pct": False},
    # traffic1: 流量——field 是占位，history_html 遇 t 改按机器画进/出
    # 两条线（入口机/出口机各一张卡片），不走按机器画单线的通用分支。
    "t": {"label": "流量", "field": "t", "color": "var(--c1)", "vmax": None, "pct": False},
}


def _hist_metric_buttons(metric):
    # 与 _hist_range_buttons 同款写法：3.11 下 f-string {} 内禁反斜杠。
    btns = []
    for m, cfg in _HIST_METRICS.items():
        on = ' class="on"' if m == metric else ""
        btns.append(f'<button type="button" data-m="{m}"{on} '
                    f'onclick="setHistMetric(\'{m}\')">{cfg["label"]}</button>')
    return '<span class="hmetric">' + "".join(btns) + '</span>'


def _hist_ticks(hd, rng):
    """Time axis under a trend chart (histtrend2): 5 ticks taken from the
    drawn slice's own sample timestamps, so they stay true after 7d
    thinning. 6h/24h -> HH:MM, 7d -> MM-DD. Positioned by % of the
    slice (first/last clamped to the edges) to line up with the SVG x
    mapping (4px inset each side). No ticks when <2 points."""
    n = len(hd)
    if n < 2:
        return ""
    idxs = sorted(set([0, n // 4, n // 2, (3 * n) // 4, n - 1]))
    spans = []
    for i in idxs:
        p = round(i / (n - 1) * 100, 1)
        lab = fmt_dt(hd[i].get("ts"))[:5] if rng == "7d" else fmt_t(hd[i].get("ts"))[:5]
        tr = "translateX(0)" if i == 0 else ("translateX(-100%)" if i == n - 1 else "translateX(-50%)")
        spans.append(f'<span style="left:{"%g" % p}%;transform:{tr}">{lab}</span>')
    return '<div class="tax">' + "".join(spans) + '</div>'


def _hist_pause_intervals(d, now=None):
    """pauselast1: pause intervals for the trend anomaly split, or
    None when there is no event evidence at all (events missing) —
    then the anomaly block keeps the old unsplit count and says so,
    never a guessed split."""
    ev = d.get("events") if isinstance(d, dict) else None
    if not isinstance(ev, list) or not ev:
        return None
    ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
    if not ev:
        return None
    ev.sort(key=lambda e: _epoch(e.get("ts")))
    now = _epoch(now) or _epoch(d.get("generated_at")) or int(time.time())
    return [(a, b) for a, b, _dn, _up in _pause_intervals(d, ev, now)]


def _hist_anom_split(anoms, intervals):
    """pauselast1: split anomaly samples into (true_anoms, pause_n,
    overlap_n). A sample counts as pause-class missing ONLY when its
    sole reason is 运营机心跳过期 and its ts falls inside a pause
    interval (left edge widened one 5-min sample for collector
    timing). Mixed-reason samples stay true anomalies verbatim;
    trendledger1 additionally counts overlap_n — mixed samples that
    also carry 运营机心跳过期 inside a pause interval — so the head
    can reconcile with the 运营机 card (pause_marks = pause_n +
    overlap_n on the same sample set) without shrinking the true
    total. Anything outside an interval stays true — better a scare
    than a hidden fault. intervals None (no evidence) ->
    (anoms, 0, 0) unsplit, overlap never guessed."""
    if intervals is None:
        return list(anoms), 0, 0
    true_anoms, pause_n, overlap_n = [], 0, 0
    for ts, reason in anoms:
        in_pause = any(a - 300 <= _epoch(ts) <= b for a, b in intervals)
        if reason == "运营机心跳过期" and in_pause:
            pause_n += 1
        else:
            true_anoms.append((ts, reason))
            if in_pause and "运营机心跳过期" in reason.split("、"):
                overlap_n += 1
    return true_anoms, pause_n, overlap_n


_CARD_OVERLAP_NAMES = (("入口机没采到数", "入口机"), ("出口机没采到数", "出口机"),
                       ("大冰块没采到数", "大冰块"), ("大宝贝", "大宝贝"),
                       ("出口质量：", "出口质量"))


def _daxueba_card_split(hd, marks, pause_ivs):
    """cardpause1: split the 运营机 trend card's missing-sample marks
    into (true_marks, pause_marks, stats_suffix), or None when there
    is no pause-interval evidence (card keeps the old 异常 N 次 + red
    bands, never a guessed split). A mark inside a pause interval
    (left edge -300s, same as _hist_anom_split) is pause-class
    missing even when another machine was down at the same sample —
    those overlap samples are already counted in the anomaly block's
    true total, so the suffix reconciles the two numbers on the spot
    instead of leaving 71 vs 20/170 for the reader to puzzle out."""
    if pause_ivs is None:
        return None
    true_marks, pause_marks = [], []
    overlap, names = 0, []
    for i in marks:
        ts = _epoch(hd[i].get("ts"))
        if any(a - 300 <= ts <= b for a, b in pause_ivs):
            pause_marks.append(i)
            rs = [r for r in _hist_anomaly_reasons(hd[i])
                  if r != "运营机心跳过期"]
            if rs:
                overlap += 1
                for r in rs:
                    for pre, nm in _CARD_OVERLAP_NAMES:
                        if r.startswith(pre) and nm not in names:
                            names.append(nm)
        else:
            true_marks.append(i)
    if not pause_marks:
        suffix = f" · 异常 {len(marks)} 次" if marks else ""
        return true_marks, pause_marks, suffix
    clause = ""
    if overlap:
        who = "、".join(names) if names else "其它真异常"
        down = "掉线" if names and all(
            nm in ("入口机", "出口机", "大冰块") for nm in names) else ""
        clause = f"；其中 {overlap} 个与{who}{down}重叠，已计入上方真异常"
    if not true_marks:
        suffix = (f" · 暂停缺采 {len(pause_marks)} 个采样（不用管{clause}）"
                  f" · 无真缺采")
    else:
        suffix = (f" · 真缺采 {len(true_marks)} 次 · 暂停缺采 "
                  f"{len(pause_marks)} 个采样（不用管{clause}）")
    return true_marks, pause_marks, suffix


def _hist_anom_root_parts(reason):
    """wkledger1: (root, incidental labels) for one anomaly combo.
    Root = first true-anomaly cause; 运营机心跳过期 is never root
    while a true cause exists (pause missing is incidental), and a
    大宝贝 port cause is incidental beside a machine/quality root.
    No true cause at all (sole heartbeat / baobei-only combos) ->
    that cause heads its own row (baobei normalized to
    大宝贝端口不全 so 3/4 and 0/4 variants merge), so row counts
    always reconcile with the head total."""
    causes = [c for c in str(reason).split("、") if c] or [str(reason)]
    def _is_bb(c):
        return c.startswith("大宝贝 ") and c.endswith("端口通")
    root = next((c for c in causes
                 if c != "运营机心跳过期" and not _is_bb(c)), None)
    if root is None:
        root = "大宝贝端口不全" if any(_is_bb(c) for c in causes) else causes[0]
    incidental = []
    for c in causes:
        if c == root or (_is_bb(c) and root == "大宝贝端口不全"):
            continue
        lab = ("带运营机心跳过期" if c == "运营机心跳过期"
               else "大宝贝端口不全" if _is_bb(c) else c)
        if lab not in incidental:
            incidental.append(lab)
    return root, incidental


def _hist_anom_block(anoms, exact=True, pause_n=0, split_ok=True, total=None,
                     overlap_n=0):
    """Structured anomaly block (histtrend2) + pauselast1 split head:
    anoms are the TRUE anomalies; pause-class missing samples are
    reported in the head only, never as a red reason row. No true
    anomaly + pause samples -> one calm line, no warning sign.
    split_ok False (no event evidence) -> old head + honest note.
    total overrides the head count (7d thinned rows, exact totals).
    wkledger1: reason rows merge by root cause (_hist_anom_root_parts)
    — same-root combos become one row whose count sums into the head
    total, incidental causes read 其中 X 个同时…, different roots
    stay separate rows, and the combo breakdown is kept in title."""
    groups = {}
    order = []
    for ts, r in anoms:
        root, incidental = _hist_anom_root_parts(r)
        g = groups.get(root)
        if g is None:
            g = groups[root] = {"n": 0, "first": ts, "combos": {},
                                "combo_order": [], "inc": {}, "inc_order": []}
            order.append(root)
        g["n"] += 1
        if _epoch(ts) < _epoch(g["first"]):
            g["first"] = ts
        if r not in g["combos"]:
            g["combos"][r] = 0
            g["combo_order"].append(r)
        g["combos"][r] += 1
        for lab in incidental:
            if lab not in g["inc"]:
                g["inc"][lab] = 0
                g["inc_order"].append(lab)
            g["inc"][lab] += 1
    rows = []
    for root in order[:5]:
        g = groups[root]
        why = root
        if exact and g["inc_order"]:
            why += ("（其中 " + "、".join(
                str(g["inc"][lab]) + " 个同时" + lab
                for lab in g["inc_order"]) + "）")
        detail = "；".join(
            (c + " ×" + str(g["combos"][c])) if exact else c
            for c in g["combo_order"])
        title = (' title="' + _esc(detail) + '"'
                 if len(g["combo_order"]) > 1
                 or g["combo_order"][0] != root else "")
        if g["n"] > 1 and exact:
            rows.append(f'<div class="hanom-r"{title}><span class="hanom-dot"></span>'
                        f'<span class="hanom-why">{_esc(why)}</span>'
                        f'<span class="hanom-cnt">×{g["n"]} 次</span>'
                        f'<span class="hanom-t">{fmt_dt(g["first"])[:11]} 起</span></div>')
        else:
            rows.append(f'<div class="hanom-r"{title}><span class="hanom-dot"></span>'
                        f'<span class="hanom-why">{_esc(why)}</span>'
                        f'<span class="hanom-t">{fmt_dt(g["first"])[:11]}</span></div>')
    more = (f'<div class="hanom-more">等 {len(order) - 5} 种根因</div>'
            if len(order) > 5 else "")
    n_true = len(anoms) if total is None else total
    if split_ok and pause_n and not n_true:
        return ('<div class="hanom calm"><div class="hanom-h">本时段无真异常 · '
                f'运营机空闲暂停类缺采 {pause_n} 个采样，不用管</div></div>')
    if split_ok and (pause_n or overlap_n):
        # trendledger1: overlap samples are already inside the true
        # total (another machine was really down) — say so, and that
        # only the pause part needs no attention, matching the card.
        head = f'本时段真异常 {n_true} 次'
        if pause_n:
            head += (f' · 另有运营机空闲暂停类缺采 {pause_n} 个采样，不用管')
        if overlap_n:
            head += (f' · 其中 {overlap_n} 个同时带运营机空闲暂停缺采'
                     f'（那部分不用管，已计入真异常）')
    elif not split_ok:
        head = f'本时段异常 {n_true} 次（暂停分账证据不足，按原计数）'
    else:
        head = f'本时段异常 {n_true} 次'
    return (f'<div class="hanom"><div class="hanom-h">{head}</div>'
            + "".join(rows) + more + '</div>')


def _load_spike_kind(have):
    """spikecalm1: structured spike judgement, thresholds identical to
    spikejudge1. Returns (kind, spikes_n, med, rest_max) with kind in
    isolated/sustained/None; rest_max None when no non-spike sample."""
    if len(have) < 20:
        return (None, 0, 0.0, None)
    mx = max(have)
    if mx < 5:
        return (None, 0, 0.0, None)
    sv = sorted(have)
    med = sv[len(sv) // 2] if len(sv) % 2 else (sv[len(sv) // 2 - 1] + sv[len(sv) // 2]) / 2
    if mx < med * 6 + 3:
        return (None, 0, med, None)
    spikes = [v for v in have if v > 5]
    rest = [v for v in have if v <= 5]
    rest_max = max(rest) if rest else None
    if len(spikes) <= max(3, len(have) * 0.05):
        return ("isolated", len(spikes), med, rest_max)
    return ("sustained", len(spikes), med, rest_max)


def _load_spike_note(have):
    """spikejudge1: judge a load peak. Returns '' when peak is unremarkable
    (<5 or in line with median); isolated-spike sentence when few samples
    exceed 5 while median stays low; sustained sentence otherwise.
    spikecalm1: wording unchanged, judgement via _load_spike_kind."""
    kind, n, med, rest_max = _load_spike_kind(have)
    if kind == "isolated":
        rest_txt = f"，去掉尖峰最高 {rest_max:.2f}" if rest_max is not None else ""
        return (f" · 最高是孤立尖峰（{n} 个采样超过 5，"
                f"平常中位 {med:.2f}{rest_txt}，不是持续过载）")
    if kind == "sustained":
        return (f" · 有 {n} 个采样超过 5（平常中位 {med:.2f}），"
                f"不是孤立尖峰，要当真忙看")
    return ""


def history_html(d, rng="24h", metric="l", overlay=False):
    """Trend section: 5-minute samples per machine (one sparkline for the
    selected metric + now/max/min), plus 大宝贝 port-outage count. Range
    switch (6h/24h/7d) and metric switch (负载/内存/磁盘/延迟/出口质量/流量）
    re-render client-side from the embedded dataset (histRender in JS); the
    server renders the requested range / default metric for first paint.
    slim1: the page embeds only the 24h set at full resolution — the 7d
    view is fetched on demand from /panel/hist (thinned to <=400 points,
    peaks and outage spans preserved). The range slice is thinned for
    drawing; the hint count, anomaly header and baobei card still use
    the full slice so their numbers stay exact.
    出口质量不按机器画线：四目标（Google/YouTube/X/Cloudflare）各一张
    卡片，每张一条延迟线 + 现在/最高/最低 + 不通次数，红点标在该目标
    不通的采样点上。流量不按单线画：入口机/出口机各一张卡片，每张进/出
    两条线 + 现在/最高/时段总流量。Anomalous samples (node missing / baobei port down /
    quality target down) get a shaded red span per consecutive run with one
    red dot (on the curve when the sample has a value, else capping the span;
    hover shows time + reason), and the hint lists each distinct reason once
    with its count and first time. No samples yet -> honest empty state, never a fake
    flat line. The export button downloads today's samples as CSV
    (histExport in JS, client-side only)."""
    if rng not in _HIST_RANGES:
        rng = "24h"
    if metric not in _HIST_METRICS:
        metric = "l"
    h = d.get("history")
    # 快照/手写数据里 history 可能混进非 dict 条目——先归一（与 _read_history
    # 同款），坏条目只跳过，整段趋势不因一条坏采样崩掉
    if isinstance(h, list):
        h = [s for s in h if isinstance(s, dict) and _epoch(s.get("ts")) > 0]
        h.sort(key=lambda s: _epoch(s.get("ts")))
    # ovlay1: 叠加对比开关只在负载/内存/磁盘三个按机器画线的指标下出现。
    ovl_btn = ""
    if metric in ("l", "m", "d"):
        on = ' class="hovl on"' if overlay else ' class="hovl"'
        nxt = "false" if overlay else "true"
        ovl_btn = (f'<button type="button"{on} '
                    f'onclick="setHistOverlay({nxt})">📊 叠加对比</button>')
    head = ('<section class="panel"><h2>历史趋势 '
            f'{_hist_range_buttons(rng)}</h2>'
            f'<div class="hctl">{_hist_metric_buttons(metric)}{ovl_btn}'
            '<button type="button" class="hexp" onclick="histExport()">⬇ 导出今日数据</button></div>')
    if not isinstance(h, list) or not h:
        return (head + '<div class="hint">采集器每 5 分钟记一个点（负载 / 内存 / 磁盘 / 内网延迟 / 出口质量 / 流量 / 大宝贝端口通断），'
                '最多保留 7 天。暂无数据——再等几分钟，攒够点就画出来。</div></section>')
    span_s = _HIST_RANGES[rng]
    cut = h[-1]["ts"] - span_s
    hh = [s for s in h if _epoch(s.get("ts")) >= cut] or h
    # slim1: draw from the thinned slice (24h never thins — <=288 points;
    # 7d thins to <=400, peaks + outage spans preserved); the hint,
    # anomaly header and baobei card below still use the full hh.
    hd = _hist_thin(hh, _HIST_THIN_MAX)
    # chartread1: 悬停标题——每张卡片的异常点带时间与原因（按画图切片 hd
    # 的下标，抽稀后下标与 hh 不一致，别拿 hh 的下标来查）
    titles = {}
    for i, s in enumerate(hd):
        rs = _hist_anomaly_reasons(s)
        if rs:
            titles[i] = f"{fmt_dt(s['ts'])[:11]} " + "、".join(rs)
    # 嵌进页面的永远是 24 小时全分辨率数据集——CSV 导出要今天的完整行，
    # 7 天视图走 /panel/hist 按需拉，不靠嵌进来的数据。
    h24 = [s for s in h if _epoch(s.get("ts")) >= h[-1]["ts"] - 86400] or h
    n = len(hh)
    span = (hh[-1]["ts"] - hh[0]["ts"]) / 3600 if n > 1 else 0
    hint = (f'已采 {n} 个点 · 覆盖 {fmt_dt(hh[0]["ts"])} – {fmt_t(hh[-1]["ts"])}'
            f'（约 {span:.1f} 小时）· 每 5 分钟一个点 · 缺口表示那次没采到数')
    out = [head + f'<div class="hint">{hint}</div>']
    anoms = [(s["ts"], "、".join(_hist_anomaly_reasons(s))) for s in hh if _hist_anomaly_reasons(s)]
    # pauselast1: 趋势异常条分账——暂停类缺采只进头行一句，不再挂红字
    # 计数；区间随 histPause 嵌进页面，JS 重绘吃同一份区间同数分账。
    pause_ivs = _hist_pause_intervals(d)
    true_anoms, pause_n, overlap_n = _hist_anom_split(anoms, pause_ivs)
    if anoms:
        out.append(_hist_anom_block(true_anoms, pause_n=pause_n,
                                    split_ok=pause_ivs is not None,
                                    overlap_n=overlap_n))
    # hgrid1: 卡片进双列网格（叠加/大宝贝 .wide 通栏，见 CSS）。
    out.append('<div class="hgrid">')

    def series(key, field):
        vals = []
        for s in hd:
            node = s.get(key)
            vals.append(_num(node.get(field)) if isinstance(node, dict) else None)
        return vals

    cfg = _HIST_METRICS[metric]

    def fmt(v):
        if v is None:
            return "—"
        if cfg["pct"]:
            return f"{v:.1f}%"
        if metric == "ping":
            return f"{v:.2f} ms"
        if metric == "q":
            return f"{v:.0f} ms"
        return f"{v:.2f}"

    if metric == "q":
        # 出口质量：不按机器画线，按目标画线——四目标各一张卡片，每张一条
        # 延迟线 + 现在/最高/最低 + 不通次数；红点标在该目标不通的采样点
        # 上。没探过的采样点（功能上线前）不算不通、不打红点。
        for name in _QUALITY_ORDER:
            label = _QUALITY_LABELS[name]
            vals = []
            for s in hd:
                qq = s.get("q")
                vals.append(_num(qq.get(name)) if isinstance(qq, dict) else None)
            marks = [i for i, s in enumerate(hd)
                     if isinstance(s.get("q"), dict) and _num(s["q"].get(name)) is None]
            have = [v for v in vals if v is not None]
            if not have:
                any_q = any(isinstance(s.get("q"), dict) for s in hd)
                note = (f"这段时间 {label} 一直不通。"
                        if any_q else "暂无探测数据（功能刚上线，等下一个 5 分钟采样）。")
                out.append(f'<div class="tcard"><div class="tname">{label}</div>'
                           f'<div class="tstats">{note}</div></div>')
                continue
            cur_i = next((i for i in range(len(vals) - 1, -1, -1)
                          if vals[i] is not None), None)
            cur = vals[cur_i] if cur_i is not None else None
            # reconend1: stale cur (>900s vs window end) is the last
            # probe sample, not 现在 — downcard1 sentence/threshold.
            if (cur_i is not None and hd
                    and _epoch(hd[-1].get("ts")) - _epoch(hd[cur_i].get("ts")) > 900):
                cur_lab = f"最后采样 {fmt(cur)}（{fmt_dt(hd[cur_i]['ts'])[:11]}）"
            else:
                cur_lab = f"现在 {fmt(cur)}"
            stats = (f"{cur_lab} · 最高 {fmt(max(have))} · 最低 {fmt(min(have))}")
            if marks:
                stats += f" · 不通 {len(marks)} 次"
            out.append(f'''<div class="tcard"><div class="tname">{label}</div>
<div class="tline">{_spark(vals, color=_QUALITY_COLORS[name], vmax=None, marks=marks, mark_titles={i: f"{fmt_dt(hd[i]['ts'])[:11]} 出口质量：{label}不通" for i in marks})}</div>{_hist_ticks(hd, rng)}
<div class="tstats">{stats}</div></div>''')

    if metric == "t":
        # 流量：入口机/出口机各一张卡片，每张进/出两条线（进青、出品红）
        # + 现在/最高/时段总流量；没采到的点留空缺、不断线画假零。0 是
        # 真值（那 5 分钟确实没流量），照常画在底线上。
        for key, name in (("entry", "🏠 入口机 · 大甜心"), ("exit", "🚪 出口机 · 大甜心")):
            vin, vout = [], []
            for s in hd:
                t = s.get("t")
                node = t.get(key) if isinstance(t, dict) else None
                vin.append(_num(node.get("in")) if isinstance(node, dict) else None)
                vout.append(_num(node.get("out")) if isinstance(node, dict) else None)
            marks = [i for i, s in enumerate(hd)
                     if not (isinstance(s.get("t"), dict)
                             and isinstance(s["t"].get(key), dict))]
            have_in = [v for v in vin if v is not None]
            have_out = [v for v in vout if v is not None]
            if not have_in and not have_out:
                any_t = any(isinstance(s.get("t"), dict) for s in hd)
                note = ("这段时间没采到本机流量（机器掉线或探测失败）。"
                        if any_t else "暂无流量采样（功能刚上线，等下一个 5 分钟采样）。")
                out.append(f'<div class="tcard"><div class="tname">{name}</div>'
                           f'<div class="tstats">{note}</div></div>')
                continue
            cur_in_i = next((i for i in range(len(vin) - 1, -1, -1)
                             if vin[i] is not None), None)
            cur_out_i = next((i for i in range(len(vout) - 1, -1, -1)
                              if vout[i] is not None), None)
            cur_in = vin[cur_in_i] if cur_in_i is not None else None
            cur_out = vout[cur_out_i] if cur_out_i is not None else None
            total = sum((a or 0) + (b or 0) for a, b in zip(vin, vout)) * 300
            # reconend1: either direction stale (>900s vs window end)
            # -> whole line is 最后采样 at the older direction's time;
            # a direction with no sample at all keeps the old wording
            # (never invent a time for it).
            if (cur_in_i is not None and cur_out_i is not None and hd
                    and (_epoch(hd[-1].get("ts")) - _epoch(hd[cur_in_i].get("ts")) > 900
                         or _epoch(hd[-1].get("ts")) - _epoch(hd[cur_out_i].get("ts")) > 900)):
                _old_i = cur_in_i if _epoch(hd[cur_in_i].get("ts")) <= _epoch(hd[cur_out_i].get("ts")) else cur_out_i
                cur_lab = (f"最后采样 进 {_fmt_rate(cur_in)} · 出 {_fmt_rate(cur_out)}"
                           f"（{fmt_dt(hd[_old_i]['ts'])[:11]}）")
            else:
                cur_lab = f"现在 进 {_fmt_rate(cur_in)} · 出 {_fmt_rate(cur_out)}"
            stats = (cur_lab +
                     f" · 最高进 {_fmt_rate(max(have_in)) if have_in else '—'}"
                     f" · 最高出 {_fmt_rate(max(have_out)) if have_out else '—'}"
                     f" · 本时段共 {_fmt_bytes(total)}")
            out.append(f'''<div class="tcard"><div class="tname">{name}</div>
<div class="tline">{_spark2(vin, vout, marks=marks, mark_titles={i: f"{fmt_dt(hd[i]['ts'])[:11]} " + {"entry": "入口机", "exit": "出口机"}[key] + "没采到数" for i in marks})}</div>{_hist_ticks(hd, rng)}
<div class="tstats">{stats}</div></div>''')

    # ovlay1: 叠加对比开时，四张单机卡片换成一张四机同图卡片（只在 l/m/d
    # 下生效；q/t/ping 保持各自的画法，开关也不出现）。
    if overlay and metric in ("l", "m", "d"):
        out.append(_hist_overlay_card(hd, metric, rng, d))
    for key, name in ([] if metric in ("q", "t") or (overlay and metric in ("l", "m", "d")) else _HIST_NODES):
        vals = series(key, cfg["field"])
        host_note = ""
        if key == "bingkuai" and metric == "l":
            # spikejudge1: same rule as overlay/day-summary — pre-bkreal1
            # samples hold HOST load; count only r-marked real samples when
            # any exist, and say what was excluded instead of hiding it.
            real_vals, host_vals = [], []
            for smp in hd:
                node = smp.get(key)
                v = _num(node.get("l")) if isinstance(node, dict) else None
                if v is not None and not node.get("r"):
                    host_vals.append(v)
                    real_vals.append(None)
                else:
                    real_vals.append(v)
            if any(v is not None for v in real_vals) and host_vals:
                vals = real_vals
                host_note = (f" · 宿主机时代负载最高 {max(host_vals):.2f} 不计"
                             f"（{len(host_vals)} 个采样，与叠加图同口径）")
        marks = [i for i, s in enumerate(hd) if not isinstance(s.get(key), dict)]
        have = [v for v in vals if v is not None]
        if not have:
            # 延迟指标下：节点本身有数据、只是没测延迟——别谎报"没采到数"
            any_data = any(
                _num(node.get(f)) is not None
                for s in hd if isinstance(s.get(key), dict)
                for node in [s[key]] for f in ("l", "m", "d"))
            note = ("本机无延迟采样（只有出口机测内网延迟）。"
                    if metric == "ping" and any_data
                    else "这段时间没采到数（机器掉线或心跳过期）。")
            out.append(f'<div class="tcard"><div class="tname">{name}</div>'
                       f'<div class="tstats">{note}</div></div>')
            continue
        cur_i = next((i for i in range(len(vals) - 1, -1, -1)
                      if vals[i] is not None), None)
        cur = vals[cur_i] if cur_i is not None else None
        # downcard1: a cur sample older than 900s vs the window end is
        # the last sample before the outage, not "now" — name its time.
        if (cur_i is not None and hd
                and _epoch(hd[-1].get("ts")) - _epoch(hd[cur_i].get("ts")) > 900):
            cur_lab = f"最后采样 {fmt(cur)}（{fmt_dt(hd[cur_i]['ts'])[:11]}）"
        else:
            cur_lab = f"现在 {fmt(cur)}"
        stats = (f"{cur_lab} · 最高 {fmt(max(have))} · 最低 {fmt(min(have))}")
        if metric == "l":
            stats += host_note or _load_spike_note(have)
        # cardpause1: 运营机卡脚行/红带与异常条同一分账——暂停缺采灰带
        # + 对账句，真缺采仍红带；无暂停证据整卡退回现行。
        pause_marks = None
        split = (_daxueba_card_split(hd, marks, pause_ivs)
                 if key == "daxueba" else None)
        if split is not None:
            marks, pause_marks, suffix = split
            stats += suffix
        elif marks:
            stats += f" · 异常 {len(marks)} 次"
        out.append(f'''<div class="tcard"><div class="tname">{name}</div>
<div class="tline">{_spark(vals, color=cfg["color"], vmax=cfg["vmax"], marks=marks, mark_titles=titles, pause_marks=pause_marks)}</div>{_hist_ticks(hd, rng)}
<div class="tstats">{stats}</div></div>''')
    # 大宝贝：当前通断取实时采集，掉线统计取采样
    bb = d.get("baobei")
    cur = ""
    if isinstance(bb, dict) and bb:
        oks = [v for v in bb.values() if isinstance(v, dict)]
        cur = f"当前 {sum(1 for v in oks if v.get('ok'))}/{len(oks)} 端口通 · "
    bbs = [s.get("baobei") for s in hh if isinstance(s.get("baobei"), dict)]
    bad = sum(1 for b in bbs if _num(b.get("ok")) is not None and _num(b.get("n")) is not None
              and b.get("ok") < b.get("n"))
    last_bad = ""
    bad_smp = None
    for s in reversed(hh):
        b = s.get("baobei")
        if isinstance(b, dict) and _num(b.get("ok")) is not None and _num(b.get("n")) is not None \
                and b.get("ok") < b.get("n"):
            last_bad = f" · 最近一次 {fmt_dt(s['ts'])[:11]}"
            bad_smp = s
            break
    # trendledger1: one isolated bad sample, latest sample full AND
    # live ports full -> calm "抖了一下已恢复" instead of hanging a
    # row like a real outage. bad>=2 / latest still bad / live not
    # full keep the old wording verbatim (never call an outage start
    # a blip). "本时段" not "刚才": in a 7d window it may be days old.
    live_ok = live_n = None
    if isinstance(bb, dict) and bb:
        _oks = [v for v in bb.values() if isinstance(v, dict)]
        if _oks:
            live_ok = sum(1 for v in _oks if v.get("ok"))
            live_n = len(_oks)
    latest_bb = bbs[-1] if bbs else {}
    if (bad == 1 and bad_smp is not None
            and _num(latest_bb.get("ok")) is not None
            and _num(latest_bb.get("n")) is not None
            and latest_bb["ok"] == latest_bb["n"] and latest_bb["n"] > 0
            and live_n and live_ok == live_n):
        _b = bad_smp["baobei"]
        bb_stats = (f"本时段只抖了一下（{fmt_dt(bad_smp['ts'])[:11]} 一个采样 "
                    f"{int(_b['ok'])}/{int(_b['n'])}），现已恢复 "
                    f"{live_ok}/{live_n} 端口通 · 过去 {len(bbs)} 个采样点里"
                    f"就这 1 个不通。")
    else:
        bb_stats = f"{cur}过去 {len(bbs)} 个采样点里 {bad} 个点有端口不通。{last_bad}"
    out.append(f'<div class="tcard wide"><div class="tname">💎 大宝贝</div>'
               f'<div class="tstats">{bb_stats}</div></div>')
    # slim1: 嵌进页面的是 24 小时全分辨率数据集（h24），供 JS 按范围就地
    # 重绘 6h/24h 与导出今日 CSV；7 天视图走 /panel/hist 按需拉。
    # 60 秒 frag 刷新会带上新数据。
    out.append('</div>')
    out.append(f'<script type="application/json" id="histData">{json.dumps(h24, ensure_ascii=False)}</script>')
    # pauselast1: 近 7 天暂停区间（无事件证据时为 null，JS 退回原计数）
    _cut7 = h[-1]["ts"] - 7 * 86400
    _ivs7 = None if pause_ivs is None else [[a, b] for a, b in pause_ivs if b >= _cut7]
    out.append(f'<script type="application/json" id="histPause">{json.dumps(_ivs7)}</script>')
    # reconend1: live dots + pause flag for the JS overlay legend's
    # no-sample reason suffix (same sources as the server card:
    # machine_status dots + _pause_alert_suppressed); absent/broken
    # -> JS says just 本时段无采样, never a guessed reason.
    try:
        _live = {"dots": {i[0]: i[2] for i in machine_status(d)
                          if i[0] in ("entry", "exit", "bingkuai", "daxueba")},
                 "pause": bool(_pause_alert_suppressed(d))}
        # trendledger1: live baobei ports for the JS blip sentence;
        # absent/empty -> null, JS keeps the old wording.
        _bb = d.get("baobei")
        _ports = ([v for v in _bb.values() if isinstance(v, dict)]
                  if isinstance(_bb, dict) else [])
        _live["baobei"] = ([sum(1 for v in _ports if v.get("ok")),
                            len(_ports)] if _ports else None)
    except Exception:
        _live = None
    out.append(f'<script type="application/json" id="histLive">{json.dumps(_live)}</script>')
    out.append("</section>")
    return "\n".join(out)


# ack1（路线图第 32 项）：告警确认——每项异常一个稳定键，确认后静音，
# 不再飘红；到期自动恢复；事件时间线与诊断报告不受影响（照常记录，
# 诊断报告里只加「已确认」标注，不藏异常）。升级不算同一项：出口质量
# 从部分不通变全不通、或心跳从过期变丢失时，键变了，照常报警。
_ACK_LABELS = {
    "exit:down": "出口机掉线",
    "quality:all": "出口到外网不通",
    "quality:partial": "出口质量部分不通",
    "bingkuai:down": "大冰块掉线",
    "baobei:ports": "大宝贝端口不通",
    "daxueba:heartbeat": "运营机心跳过期",
    "entry:service": "入口机服务已停",
}
_ACK_HOURS = (12, 24, 72)
_ACK_FILE = "acks.json"




def _read_acks():
    """Active acknowledgements from acks.json: {key: {"until": epoch,
    "hours": n, "ts": epoch}}. Expired entries are dropped (silence ends
    on its own); a missing/corrupt/non-dict file is no acks, never a
    crash. Unknown keys are dropped too — only the seven banner kinds
    can ever be silent."""
    now = int(time.time())
    try:
        raw = json.loads((PANEL / _ACK_FILE).read_text())
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if k not in _ACK_LABELS or not isinstance(v, dict):
            continue
        until = _epoch(v.get("until"))
        if until > now:
            out[k] = {"until": until, "hours": v.get("hours"),
                      "ts": _epoch(v.get("ts"))}
    return out


def _acks_active(d):
    """Active acks carried on the data dict (collect() reads acks.json):
    {key: {"until": epoch, ...}} with expired entries dropped. A missing
    / mistyped acks value is no acks, never a crash."""
    raw = d.get("acks") if isinstance(d, dict) else None
    if not isinstance(raw, dict):
        return {}
    now = int(time.time())
    return {k: v for k, v in raw.items()
            if k in _ACK_LABELS and isinstance(v, dict)
            and _epoch(v.get("until")) > now}


def _current_alert_keys(d):
    """Live anomalies as [(key, text, severity)] — the keyed twin of
    _current_alerts, one source of truth for the banner, the ack buttons
    and the diagnostic report's 已确认 annotation. Keys are stable per
    anomaly kind (see _ACK_LABELS); the text is the banner wording."""
    out = []
    ex = d.get("exit")
    if isinstance(ex, dict) and ex.get("ok") is False:
        out.append(("exit:down", "出口机掉线", "crit"))
    # qual1: 出口质量——单个目标不通是 warn（线有问题但没全断），四个全
    # 不通是 crit（出口到外网断了，VPN 走这条线全受影响）；探测过期或
    # 出口机已掉线时 _quality() 返回 None，不在这里重复报警。
    q = _quality(d)
    if q:
        failed = [n for n in _QUALITY_ORDER if n in q and not q[n]["ok"]]
        present = [n for n in _QUALITY_ORDER if n in q]
        if failed and len(failed) == len(present):
            out.append(("quality:all", "出口到外网不通（" + "、".join(_QUALITY_LABELS[n] for n in failed) + " 全不通）", "crit"))
        elif failed:
            out.append(("quality:partial", "出口质量：" + "、".join(_QUALITY_LABELS[n] for n in failed) + "不通", "warn"))
    bk = d.get("bingkuai")
    if isinstance(bk, dict) and bk.get("ok") is False:
        out.append(("bingkuai:down", "大冰块掉线", "crit"))
    bb = d.get("baobei")
    if isinstance(bb, dict) and bb:
        oks = [v for v in bb.values() if isinstance(v, dict)]
        if oks:
            ok_n = sum(1 for v in oks if v.get("ok"))
            if ok_n < len(oks):
                out.append(("baobei:ports", "大宝贝 " + str(ok_n) + "/" + str(len(oks)) + " 端口通", "warn"))
    hb = d.get("daxueba")
    if not isinstance(hb, dict):
        out.append(("daxueba:heartbeat", "运营机心跳丢失", "warn"))
    elif _epoch(hb.get("age_s")) > 900 and not _pause_alert_suppressed(d):
        # pausealert1: pause-class stop (<=6h, ledger-same-source)
        # does not enter the inbox; past 6h this fires again as before
        out.append(("daxueba:heartbeat", "运营机心跳过期（超过 15 分钟没收到）", "warn"))
    e = d.get("entry")
    if isinstance(e, dict) and isinstance(e.get("services"), dict):
        down = [k for k, v in e["services"].items() if v is False]
        if down:
            out.append(("entry:service", "入口机服务已停：" + "、".join(str(k) for k in down), "crit"))
    return out


def _current_alerts(d):
    """Live anomaly list for the top alert banner, derived from the same
    fresh collect() data the machine cards use — one source of truth, so
    the banner can never disagree with the cards. Empty = all normal
    (the banner then hides itself; the summary tile already says 全部正常).
    A missing daxueba heartbeat file counts as lost; >900 s counts as
    stale (the box idles/pauses on its own, so the wording stays neutral).
    Returns [(text, severity)] — 'crit' (a node is down / a service
    stopped: needs attention now) or 'warn' (degraded / stale heartbeat:
    worth a look, usually self-healing). ack1: now a thin wrapper over
    _current_alert_keys — the keys live there, the banner and the report
    share the same list."""
    return [(text, sev) for _key, text, sev in _current_alert_keys(d)]


def alerts_html(d):
    """Top alert banner: only rendered while an anomaly is live — it stays
    put (above every view) until the condition clears, so the master sees
    it the moment the panel opens. All normal -> empty string, no banner.
    Severity-graded (ev2): any crit item -> red banner with 🔴 chips;
    only warn items -> amber banner with 🟡 chips, so a stale heartbeat
    no longer looks as alarming as a node being down.
    ack1: each live chip carries a 「已知晓」 button (silence that kind
    for 12/24/72 h, picked in the banner's select, default 24 h);
    acknowledged items drop out of the red/amber banner into a quiet grey
    line with their silence deadline and a 「取消」 button. All-acked ->
    only the grey lines, no red banner. Expired acks come back shouting
    on their own; the timeline keeps recording down/up regardless."""
    keyed = _current_alert_keys(d)
    acks = _acks_active(d)
    live = [(k, t, s) for k, t, s in keyed if k not in acks]
    acked = [(k, t, acks[k]["until"]) for k, t, _s in keyed if k in acks]
    if not live and not acked:
        return ""
    parts = []
    if live:
        cls = "alertbar crit" if any(sev == "crit" for _, _, sev in live) else "alertbar warn"
        # topstrip3: 每条异常一个独立单元——芯片（只剩文字）+ 已知晓按钮并排，
        # 不再把按钮塞进芯片里；标签包进 .altlab，整条加 .topalert 走 flex 布局。
        units = "".join(
            '<span class="alunit"><span class="alchip ' + sev + '">'
            + ("<span class=\"stdot bad\"></span>" if sev == "crit" else "<span class=\"stdot warn\"></span>") + _esc(text)
            + '</span> <button type="button" class="ackbtn" data-ack="' + _esc(key) + '"'
            + ' onclick="ackAlert(\'' + _esc(key) + '\', this)">已知晓</button></span>'
            for key, text, sev in live)
        hours_opts = "".join(
            '<option value="' + str(h) + '"' + (" selected" if h == 24 else "")
            + ">" + str(h) + " 小时</option>" for h in _ACK_HOURS)
        parts.append('<div class="' + cls + ' topalert" role="alert"><span class="altlab">当前异常：</span>' + units
                     + ' <span class="acksel">静音 <select id="ackHours" aria-label="静音时长">'
                     + hours_opts + "</select></span></div>")
    if acked:
        parts.append("".join(
            '<div class="ackline">已确认（静音中）：' + _esc(text)
            + " · 至 " + fmt_dt(until)
            + ' <button type="button" class="ackbtn" data-unack="' + _esc(key) + '"'
            + ' onclick="unackAlert(\'' + _esc(key) + '\', this)">取消</button></div>'
            for key, text, until in acked))
    return "".join(parts)


_EV_NODES = [("all", "全部"), ("entry", "入口机"), ("exit", "出口机"),
             ("bingkuai", "大冰块"), ("baobei", "大宝贝"), ("daxueba", "运营机"),
             ("panel", "面板"), ("quality", "出口质量"), ("traffic", "流量")]


def _ev_filter_buttons():
    # 与 _hist_range_buttons 同款写法：3.11 下 f-string {} 内禁反斜杠。
    btns = []
    for key, label in _EV_NODES:
        on = ' class="on"' if key == "all" else ""
        btns.append(f'<button type="button" data-ev="{key}"{on} '
                    f'onclick="setEvFilter(\'{key}\')">{label}</button>')
    return '<span class="evfilter">' + "".join(btns) + "</span>"


def _ev_dur(sec):
    """Short duration for a down->up pair: 65 秒 / 1 分 5 秒 / 2 小时 3 分 /
    1 天 2 小时. up() rounds sub-minute to 0 分钟 and drops seconds, which
    would call a 65 s flap "1 分钟" — wrong for a recovery chip."""
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "—"
    if sec < 0:
        sec = 0
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分 {sec % 60} 秒" if sec % 60 else f"{sec // 60} 分"
    if sec < 86400:
        return (f"{sec // 3600} 小时 {sec % 3600 // 60} 分" if sec % 3600 // 60
                else f"{sec // 3600} 小时")
    return (f"{sec // 86400} 天 {sec % 86400 // 3600} 小时" if sec % 86400 // 3600
            else f"{sec // 86400} 天")


def _ev_day_label(ts, now):
    """Day label for one event timestamp: 今天 · MM-DD / 昨天 · MM-DD / MM-DD.
    Compares calendar dates in panel time (TZ_CST), never the MM-DD
    string, so 01-01 vs 12-31 across the year boundary still works."""
    d = datetime.fromtimestamp(_epoch(ts), TZ_CST).date()
    today = datetime.fromtimestamp(_epoch(now), TZ_CST).date()
    if d == today:
        return "今天 · " + d.strftime("%m-%d")
    if d == today - timedelta(days=1):
        return "昨天 · " + d.strftime("%m-%d")
    return d.strftime("%m-%d")


def _dyn_filter_buttons():
    # views1: 动态时间轴的来源筛选（全部/只看事件/只看报错），与节点
    # 筛选联动（applyEvFilter 同时看 state.dynKind 与 state.evFilter）。
    btns = []
    for key, label in (("all", "全部动态"), ("event", "只看事件"), ("log", "只看报错")):
        on = ' class="on"' if key == "all" else ""
        btns.append(f'<button type="button" data-dyn="{key}"{on} '
                    f'onclick="setDynFilter(\'{key}\')">{label}</button>')
    return '<span class="evfilter dynfilter">' + "".join(btns) + "</span>"


def _dyn_log_rows(d):
    """views1: log error lines as timeline rows (ts/label/text), from the
    same d["logs"] the evidence section renders — no new collection.
    Rows without a real ts are skipped (never invent a time); they stay
    reachable in the evidence section below."""
    logs = d.get("logs")
    out = []
    if isinstance(logs, dict) and isinstance(logs.get("services"), list):
        for svc in logs["services"]:
            if not isinstance(svc, dict) or not svc.get("name"):
                continue
            label = str(svc.get("label") or svc.get("name"))
            for li in svc.get("lines") or []:
                if isinstance(li, dict) and _epoch(li.get("ts")) > 0:
                    out.append({"ts": _epoch(li.get("ts")), "label": label,
                                "text": str(li.get("text") or "")})
    out.sort(key=lambda r: r["ts"])
    return out


_LOG_HUMAN = (
    ("use of closed network connection", "连接已关闭后仍尝试上传（对端先断开的收尾报错）"),
    ("connection reset by peer", "连接被对端重置"),
    ("connection refused", "连接被拒绝"),
    ("i/o timeout", "连接超时"),
    ("deadline exceeded", "连接超时"),
    ("tls handshake", "TLS 握手失败"),
    ("ssl", "TLS 握手失败"),
    ("no such host", "域名解析失败"),
    ("permission denied", "权限不足"),
    ("broken pipe", "连接管道已断"),
)


def _log_human(text):
    low = text.lower()
    for needle, human in _LOG_HUMAN:
        if needle in low:
            return human
    return text[:60] + ("…" if len(text) > 60 else "")


def _tb_kind(text):
    """tbfold1: classify a log line as part of a Python traceback burst.
    'start' opens a burst, 'line' continues one, None is unrelated."""
    t = text.strip()
    if t.startswith("Exception occurred during processing of request"):
        return "start"
    if t.startswith("Traceback (most recent call last)"):
        return "start"
    if t.startswith("During handling of the above exception"):
        return "line"
    if t.startswith('File "') and ", line " in t:
        return "line"
    head = t.split(":", 1)[0]
    if head.endswith("Error") or head.endswith("Exception"):
        return "line"  # ssl.SSLEOFError: ... / ValueError: ...
    if t.startswith(("return self.", "raise ", "self.reply")):
        return "line"  # source line kept by the error filter
    return None


def _tb_summary(burst):
    """One human sentence for a folded traceback burst: TLS handshake
    failures are scan noise the panel already refused; anything else
    names the final exception type so a real bug still reads as one."""
    blob = " ".join(r["text"] for r in burst).lower()
    if "ssl" in blob or "tls" in blob:
        return "TLS 握手失败被拒（多为外网扫描撞门，不用处理）"
    for r in reversed(burst):
        head = r["text"].strip().split(":", 1)[0]
        if head.endswith("Error") or head.endswith("Exception"):
            return "程序异常堆栈（" + head + "，点开看原文）"
    return "程序异常堆栈（点开看原文）"


def _dyn_log_groups(rows):
    """logfold1: fold same-service same-kind log rows into one summary
    group (newest ts anchors the group on the timeline). Kind = text
    with digits masked, so ports/ids differing per line still fold.
    Originals stay in the group for inline expansion + evidence.
    tbfold1: first pull out traceback bursts — same service, lines
    within 2s of each other, each line traceback-shaped — into one
    group with a human summary; a fresh 'Exception occurred' opens a
    new burst, and bursts under 3 lines fall back to kind grouping."""
    bursts = []       # list of row-lists, oldest-first
    in_burst = set()  # id(row) already claimed by a burst
    i = 0
    while i < len(rows):
        if _tb_kind(rows[i]["text"]) != "start":
            i += 1
            continue
        burst = [rows[i]]
        j = i + 1
        while j < len(rows):
            r = rows[j]
            if r["label"] != burst[0]["label"] or r["ts"] - burst[-1]["ts"] > 2:
                break
            kind = _tb_kind(r["text"])
            if kind is None:
                break
            if r["text"].startswith("Exception occurred"):
                break  # a second incident, not a continuation
            burst.append(r)
            j += 1
        if len(burst) >= 3:
            bursts.append(burst)
            in_burst.update(id(r) for r in burst)
            i = j
        else:
            i += 1
    groups = {}
    order = []
    for r in rows:  # oldest-first
        if id(r) in in_burst:
            continue
        kind = "".join("#" if c.isdigit() else c for c in r["text"].lower())
        key = (r["label"], " ".join(kind.split()))
        if key not in groups:
            groups[key] = {"label": r["label"], "rows": []}
            order.append(key)
        groups[key]["rows"].append(r)
    out = []
    for key in order:
        g = groups[key]
        g["ts"] = g["rows"][-1]["ts"]
        g["text"] = g["rows"][-1]["text"]
        out.append(g)
    for burst in bursts:
        out.append({"label": burst[0]["label"], "rows": burst,
                    "ts": burst[-1]["ts"], "text": burst[-1]["text"],
                    "summary": _tb_summary(burst)})
    out.sort(key=lambda g: g["ts"])
    return out


def _ev_pair(rows):
    """inc1: shared down->up pairing (timeline chips + incident card read
    the same result, never two counts). rows oldest-first; returns
    (pair_up_ts {down index: up ts}, paired_up {up indices},
    open_down {node: down index}). Planned rows never pair; a second
    down while one is open keeps the first (the open incident started
    then); flap-folded rows pair on their latest flap ts."""
    pair_up_ts, paired_up, open_down = {}, set(), {}
    for i, e in enumerate(rows):
        if not isinstance(e, dict) or bool(e.get("planned")):
            continue
        node = e.get("node")
        if not isinstance(node, str) or not node:
            node = "panel"
        kind = e.get("kind")
        if kind == "down":
            if node not in open_down:
                open_down[node] = i
        elif kind == "up" and node in open_down:
            di = open_down.pop(node)
            pair_up_ts[di] = _epoch(e.get("ts"))
            paired_up.add(i)
    return pair_up_ts, paired_up, open_down


def _node_now_abnormal(d, node):
    """inc1: is this node abnormal RIGHT NOW (True/False), or no current
    source to reconcile against (None: panel/traffic). Same sources as
    _current_alert_keys, so the incident card can never call something
    still-open that the alert banner says is fine."""
    if node == "exit":
        ex = d.get("exit")
        return (ex.get("ok") is False) if isinstance(ex, dict) else None
    if node == "bingkuai":
        bk = d.get("bingkuai")
        return (bk.get("ok") is False) if isinstance(bk, dict) else None
    if node in ("baobei", "ppflight", "aliyun_hk", "aliyun_light"):
        bb = d.get(node)
        if not isinstance(bb, dict) or not bb:
            return None
        oks = [v for v in bb.values() if isinstance(v, dict)]
        return bool(oks) and sum(1 for v in oks if v.get("ok")) < len(oks)
    if node == "daxueba":
        hb = d.get("daxueba")
        return (not isinstance(hb, dict)) or _epoch(hb.get("age_s")) > 900
    if node == "entry":
        e = d.get("entry")
        if isinstance(e, dict) and isinstance(e.get("services"), dict):
            return any(v is False for v in e["services"].values())
        return None
    if node == "quality":
        q = _quality(d)
        if not q:
            return None
        return any(not v["ok"] for v in q.values())
    return None



def _pause_card_line(b):
    """pauseclass1: the pause-class row on the incident card — median
    and longest from the same ledger, click filters to daxueba rows
    (the evidence stays one tap away)."""
    p = b["pause"]
    if not p["n"] and not p["open"]:
        return ""
    if p["n"] and p["durs"]:
        txt = ("🟡 运营机空闲暂停类 " + str(p["n"]) + " 次 · 每次约 "
               + _ev_dur(_med(p["durs"])) + "（最长 "
               + _ev_dur(max(p["durs"])) + "）")
    elif p["n"]:
        txt = "🟡 运营机空闲暂停类 " + str(p["n"]) + " 次"
    else:
        txt = "🟡 运营机正处空闲暂停类停跳"
    txt += "——免费机闲置自动暂停的典型样子，不计入事故，不用管"
    if p["open"]:
        txt += ("；现在这次心跳停在 " + _ev_dur(p["open"][1])
                + "前，停跳超 6 小时会自动改报未恢复")
    return ('<button type="button" class="incline" '
            'onclick="setDynFilter(\'event\');setEvFilter(\'daxueba\')">'
            + _esc(txt) + '<span class="incgo">只看这台 →</span></button>')


def _incident_card(d, ev, now):
    """inc1 + pauseclass1: 24h incident recap for the top of the
    dynamic view, read from _incident_buckets (shared with the
    overview change story). Headline counts TRUE incidents only;
    daxueba idle-suspend pauses get their own grey-yellow row below
    and never a red 仍未恢复 line unless the stop passes 6h."""
    labels = dict(_EV_NODES)
    b = _incident_buckets(d, ev, now)
    per, total, open_rows = b["per"], b["total"], b["open_rows"]
    pause_line = _pause_card_line(b)
    note = ('<div class="incnote">按近 24 小时掉线→恢复配对归并（折叠的 ×N '
            '计入次数，计划重启不算事故）；运营机心跳过期/恢复归空闲暂停类、'
            '不计入事故（停跳超 6 小时除外），与总览变化叙事同一口径；'
            '下方流水是证据。</div>')
    if not total and not open_rows:
        if b["last_end_all"]:
            head = ("近 24 小时没有真事故 · 最近一次真事故在 "
                    + _ev_dur(now - b["last_end_all"]) + "前恢复")
        elif pause_line:
            head = "近 24 小时没有真事故"
        else:
            head = "近 24 小时没有真事故（保留的事件里也没有掉线记录）"
        return ('<div class="inccard"><div class="inchead">事故复盘 · '
                + _esc(head) + "</div>" + pause_line
                + (note if pause_line else "") + "</div>")
    if open_rows:
        head = f"近 24 小时 {total} 起真事故 · {len(open_rows)} 起还没恢复"
        cls = "inccard inc-open"
    else:
        head = f"近 24 小时 {total} 起真事故，现全部恢复"
        if b["last_end_win"]:
            head += " · 已安静 " + _ev_dur(now - b["last_end_win"])
        cls = "inccard"
    parts = ['<div class="' + cls + '"><div class="inchead">事故复盘 · '
             + _esc(head) + "</div>"]
    for node, ts, confirmed, long_pause in open_rows:
        lab = labels.get(node, node)
        if long_pause and confirmed:
            txt = (f"运营机仍未恢复 · 已持续 {_ev_dur(now - ts)}"
                   f"（自 {fmt_t(ts)[:5]} 起，心跳停得比平常暂停久得多，"
                   "先确认盒子）")
        elif confirmed:
            txt = (f"{lab}仍未恢复 · 已持续 {_ev_dur(now - ts)}"
                   f"（自 {fmt_t(ts)[:5]} 掉线）")
        else:
            txt = (f"{lab}未见恢复记录 · 自 {fmt_t(ts)[:5]} 起"
                   f"（{_ev_dur(now - ts)}，当前状态无从对账）")
        parts.append('<button type="button" class="incline incbad" '
                     f'onclick="setDynFilter(\'event\');setEvFilter(\'{_esc(node)}\')">'
                     + _esc(txt) + "</button>")
    ranked = sorted(((n, g) for n, g in per.items() if g["n"]),
                    key=lambda kv: (-kv[1]["n"], -max(kv[1]["durs"] or [0])))
    for node, g in ranked:
        lab = labels.get(node, node)
        durs = sorted(g["durs"])
        if durs:
            med = _med(durs)
            line = f"{lab} {g['n']} 次 · 每次约 {_ev_dur(med)}（最长 {_ev_dur(durs[-1])}）"
            if len(durs) >= 3:
                if med <= 120:
                    line += " · 秒级抖动型，像探测抖动，多半不用管"
                elif med >= 300:
                    line += " · 持续数分钟型，留意这台"
                else:
                    line += " · 每次几分钟型"
        else:
            line = f"{lab} {g['n']} 次 · 还没恢复，没时长可读"
        parts.append('<button type="button" class="incline" '
                     f'onclick="setDynFilter(\'event\');setEvFilter(\'{_esc(node)}\')">'
                     + _esc(line) + '<span class="incgo">只看这台 →</span></button>')
    if pause_line:
        parts.append(pause_line)
    if b["stale_open"]:
        parts.append('<div class="incnote">另有 ' + str(b["stale_open"])
                     + " 起掉线没配到恢复记录，但现在状态正常（恢复记录已超出保留范围），不算未恢复。</div>")
    parts.append(note)
    # cmd12 F13: 复盘明细默认折叠, 标题行常驻
    body = "".join(parts[1:])
    return (parts[0] + '<details class="incfold"><summary>复盘明细 · '
            + str(len(parts) - 1) + ' 行</summary>' + body
            + "</details></div>")


def events_html(d, now=None):
    """Event timeline: newest first (max 40 shown, 200 kept on disk).
    Down = red, up = green, info = blue, planned restart = 🛠️. No events
    yet -> honest empty state, never a fake 'all clear' history.
    ev2: node filter buttons (全部/入口机/出口机/大冰块/大宝贝/运营机/
    面板/出口质量/流量，setEvFilter in JS, choice persisted); flapped events carry a
    count and render a ×N badge ('30 分钟内反复'); planned restarts get
    their own row style so a reboot gap never reads as a fault.
    events2: the block reads as a timeline now — header splits into a
    title row + a filter-chip row (the title no longer breaks into
    「事件 / 时间线」 on mobile), rows group under day headers
    （今天/昨天/MM-DD) with the time column showing HH:MM:SS only (the
    date lives in the group header and in data-day for search), a
    vertical rail runs through the dot column, down rows render their
    text semibold, and planned rows get a cyan disc behind the 🛠️ so the
    Text and data are verbatim; counts and durations in the summary strip
    and chips are derived from the same shown rows. events3: 40 rows,
    summary strip, down/up pairing (duration chip + coloured left edges),
    3px rail on var(--evrail), card-coloured dot discs."""
    ev = d.get("events")
    head = ('<section class="panel"><div class="evhead"><h2>事件时间线</h2>'
            + _dyn_filter_buttons() + _ev_filter_buttons() + '</div>')
    # 快照/手写数据里 events 可能混进非 dict 条目——先归一（与 _read_events
    # 同款），坏条目只跳过，整段不因一条坏事件崩掉
    if isinstance(ev, list):
        ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
        ev.sort(key=lambda e: _epoch(e.get("ts")))
    log_rows = _dyn_log_rows(d)
    log_groups = _dyn_log_groups(log_rows)
    if not isinstance(ev, list):
        ev = []
    if not ev and not log_rows:
        return (head + '<div class="hint">节点状态变化（掉线 / 恢复 / 心跳过期 / 服务启停）'
                '与服务报错会按时间交织记在这里，现在还没有动态。</div></section>')
    if now is None:
        now = time.time()
    # events3: pair each down with the next up of the same node inside the
    # shown window. The window holds the NEWEST 40, so a later up — if one
    # exists at all — is always inside it too: pairing here is exact, never
    # a window artefact. Planned rows never pair (a planned restart has no
    # fault to close). Flap-folded rows pair on their latest flap ts.
    shown = ev[-40:] if ev else []  # oldest-first
    pair_up_ts, paired_up, open_down = _ev_pair(shown)
    # pausefold1: pause marks come from pairing over ALL kept events
    # (a down just outside the 40-row window still pairs its up row);
    # the shown-window pairing above only drives duration chips.
    pause_ids, pause_open_ids = _pause_event_keys(d, ev, now)
    row_extra = {}  # shown index -> (extra class, chip html)
    for di, up_ts in pair_up_ts.items():
        row_extra[di] = ("evpair-down",
                         '<span class="evdur">· '
                         + _ev_dur(up_ts - _epoch(shown[di].get("ts")))
                         + '后恢复</span>')
    for i in open_down.values():
        if id(shown[i]) in pause_open_ids:
            # pausefold1: a pause-class stop is not 仍未恢复 — no red
            # edge, the chip says what it is.
            row_extra[i] = ("evpause",
                            '<span class="evdur evdur-open">· 暂停类停跳中</span>')
        else:
            row_extra[i] = ("evopen", '<span class="evdur evdur-open">· 仍未恢复</span>')
    for i in paired_up:
        row_extra[i] = ("evpair-up", "")
    # pausefold1: pause rows carry no red/green pair edge either — the
    # duration chip stays, the 不用管 chip is added at render time.
    for i, e in enumerate(shown):
        if id(e) in pause_ids and i in row_extra:
            row_extra[i] = ("evpause", row_extra[i][1])
    # summary strip, derived from the same shown rows — counts by kind,
    # paired outages with the longest one, still-open count.
    # pausefold1: the strip splits pause rows out — 掉线/恢复 count
    # only non-pause rows, matching the incident card's ledger.
    n_pause = sum(1 for e in shown if id(e) in pause_ids)
    n_down = sum(1 for e in shown if isinstance(e, dict) and e.get("kind") == "down"
                 and id(e) not in pause_ids)
    n_planned = sum(1 for e in shown if isinstance(e, dict) and bool(e.get("planned")))
    n_up = sum(1 for e in shown
               if isinstance(e, dict) and e.get("kind") == "up" and not e.get("planned")
               and id(e) not in pause_ids)
    n_other = len(shown) - n_down - n_up - n_planned - n_pause
    # inc1: incident numbers live only on the recap card (24h window);
    # the strip keeps row/log counts so the two never duplicate or clash.
    sum_txt = (f"事件 {len(shown)} 条"
               + (f"（暂停类 {n_pause} 条已折叠）" if n_pause else "")
               + f" · 掉线 {n_down} · 恢复 {n_up}"
               f" · 计划重启 {n_planned} · 其他 {n_other}"
               f" · 日志报错 {len(log_rows)} 条（近 30 分钟"
               + (f"，同类归并为 {len(log_groups)} 组" if len(log_groups) < len(log_rows) else "")
               + "）")
    sum_cls = ("evsum evsum-open"
               if any(id(shown[i]) not in pause_open_ids
                      for i in open_down.values()) else "evsum")
    # views1: one interleaved timeline — event rows and log-error rows
    # sorted together newest-first, grouped by day.
    items = [(_epoch(e.get("ts")), "event", i, e) for i, e in enumerate(shown)]
    items += [(g["ts"], "log", None, g) for g in log_groups]
    items.sort(key=lambda t: t[0], reverse=True)
    groups = []  # [(day label, [(src, shown index|None, row) newest-first])]
    for ts, src, i, e in items:
        day = _ev_day_label(ts, now)
        if not groups or groups[-1][0] != day:
            groups.append((day, []))
        groups[-1][1].append((src, i, e))
    parts = [head + _incident_card(d, ev, now)
             + '<div class="' + sum_cls + '"><span class="evsum-dot"></span><span>'
             + _esc(sum_txt) + '</span></div>'
             + '<div class="hint">事件与日志报错按时间交织，从新到旧一列往下读（行首标来源）；事件最近 40 条 · '
             '最多保留 200 条，30 分钟内同一节点反复掉线/恢复会折叠成一条（×N），'
             '🛠️ 是计划内重启标记；运营机空闲暂停类的心跳过期/恢复连续段折成一行（点开逐条），不计入事故；同类日志报错与多行异常堆栈归并成一行人话摘要（点开看原文）；服务明细与访问记录在下方证据区。</div>'
             '<div class="evlist">']
    for day, rows in groups:
        parts.append('<div class="evgroup"><div class="evday">' + _esc(day)
                     + '</div><div class="evrows">')
        ri = 0
        while ri < len(rows):
            src, i, e = rows[ri]
            ri += 1
            # pausefold1: a consecutive run of pause rows inside this
            # day group (a log/true row breaks the run — no reordering)
            # folds into one 不用管 row; verbatim rows + chips stay one
            # tap away inside details, so search text still matches.
            if src == "event" and id(e) in pause_ids:
                run = [(i, e)]
                while (ri < len(rows) and rows[ri][0] == "event"
                       and id(rows[ri][2]) in pause_ids):
                    run.append((rows[ri][1], rows[ri][2]))
                    ri += 1
                if len(run) >= 2:
                    newest, oldest = run[0][1], run[-1][1]
                    daykey = datetime.fromtimestamp(
                        _epoch(newest.get("ts")), TZ_CST).strftime("%m-%d")
                    span = (fmt_dt(oldest.get("ts"))[:11] + "–"
                            + fmt_dt(newest.get("ts"))[:11])
                    orig = ""
                    for oi, oe in run:
                        ocnt = _epoch(oe.get("count"))
                        obadge = ('<span class="evcount">×' + str(ocnt)
                                  + ' · 30 分钟内反复</span>' if ocnt > 1 else "")
                        _ocls, ochip = row_extra.get(oi, ("", ""))
                        orig += ('<div class="evlogorig">' + fmt_t(oe.get("ts"))
                                 + " " + _esc(oe.get("text") or "")
                                 + obadge + ochip + "</div>")
                    body = ('<details class="evlogfold"><summary>'
                            + "运营机空闲暂停类 ×" + str(len(run)) + " 条（"
                            + span + "）· 不计入事故、不用管"
                            + ' <span class="evfoldn">点开逐条</span></summary>'
                            + orig + "</details>")
                    parts.append(
                        f'<div class="evrow evpause" data-node="daxueba" data-kind="{_esc(newest.get("kind") or "")}" data-src="event" data-day="{daykey}" data-ts="{_epoch(newest.get("ts"))}"><span class="evic">🟡</span>'
                        f'<span class="evtime">{fmt_t(newest.get("ts"))}</span>'
                        f'<span class="evtext"><span class="evsrc">事件</span>{body}</span></div>')
                    continue
                # lone pause row: verbatim below, 🟡 + chip added there
                i, e = run[0]
                src = "event"
            if src == "log":
                daykey = datetime.fromtimestamp(e["ts"], TZ_CST).strftime("%m-%d")
                grows = e.get("rows") or [e]
                if len(grows) == 1:
                    body = _esc(e["text"])
                else:
                    t0, t1 = fmt_t(grows[0]["ts"])[:5], fmt_t(grows[-1]["ts"])[:5]
                    span = t0 if t0 == t1 else t0 + "–" + t1
                    orig = "".join(
                        '<div class="evlogorig">' + fmt_t(r["ts"]) + " " + _esc(r["text"]) + "</div>"
                        for r in reversed(grows))
                    body = ('<details class="evlogfold"><summary>'
                            + _esc(e.get("summary") or _log_human(e["text"]))
                            + f' <span class="evfoldn">×{len(grows)}（{span}，点开看原文）</span></summary>'
                            + orig + "</details>")
                parts.append(f'<div class="evrow evlog" data-node="entry" data-kind="log" data-src="log" data-day="{daykey}" data-ts="{e["ts"]}"><span class="evic">🪵</span>'
                             f'<span class="evtime">{fmt_t(e["ts"])}</span>'
                             f'<span class="evtext"><span class="evsrc">{_esc(e["label"])}</span>{body}</span></div>')
                continue
            kind = e.get("kind")
            node = e.get("node")
            if not isinstance(node, str) or not node:
                node = "panel"
            planned = bool(e.get("planned"))
            is_pause = id(e) in pause_ids
            icon = ("🛠️" if planned else "🟡" if is_pause
                    else ("🔴" if kind == "down" else ("🟢" if kind == "up" else "🔵")))
            count = _epoch(e.get("count"))
            badge = ('<span class="evcount">×' + str(count) + ' · 30 分钟内反复</span>'
                     if count > 1 else "")
            cls = "evrow evplanned" if planned else "evrow"
            xcls, xchip = row_extra.get(i, ("", ""))
            if is_pause and "暂停类停跳中" not in xchip:
                # pausefold1 lone pause row (open pause already carries
                # its 暂停类停跳中 chip via row_extra)
                xchip += '<span class="evdur evdur-open">· 暂停类 · 不用管</span>'
                if not xcls:
                    xcls = "evpause"
            if xcls:
                cls += " " + xcls
            kind_s = kind if isinstance(kind, str) else ""
            daykey = datetime.fromtimestamp(_epoch(e.get("ts")), TZ_CST).strftime("%m-%d")
            parts.append(f'<div class="{cls}" data-node="{_esc(node)}" data-kind="{_esc(kind_s)}" data-src="event" data-day="{daykey}" data-ts="{_epoch(e.get("ts"))}"><span class="evic">{icon}</span>'
                        f'<span class="evtime">{fmt_t(e.get("ts"))}</span>'
                        f'<span class="evtext"><span class="evsrc">事件</span>{_esc(e.get("text") or "")}{badge}{xchip}</span></div>')
        parts.append('</div></div>')
    parts.append('</div></section>')
    return "".join(parts)




def _diag_num(v, nd=1):
    n = _num(v)
    return None if n is None else round(n, nd)


_DIAG_BAOBEI_LABELS = {"ssh": "SSH 22", "vless_443": "VLESS 443",
                       "anytls_2096": "AnyTLS 2096", "sub_25682": "订阅 25682"}
_DIAG_NODES = [("entry", "入口机"), ("exit", "出口机"),
               ("bingkuai", "大冰块"), ("daxueba", "运营机")]


def _diag_node_line_groups(d):
    """One plain-text status line per node for the diagnostic report,
    grouped by machine id (diag20): [("entry", [...]), ("exit",
    [...]), ...] - the quality line belongs to the exit group.
    _diag_node_lines flattens the groups in the same order, so
    the full report text is byte-identical to before.
    Every line is written from raw numbers so a missing/odd value reads
    '—' or '查不到', never a literal 'None'. bingkuai memory/CPU are the
    sandbox's own cgroup values since bkreal1 (only its disk is still
    host-level, flagged as such); the suspect thresholds in _diag_suspects
    check its real memory but never its host disk."""
    now = _epoch(d.get("generated_at"))
    groups = {"entry": [], "exit": [], "bingkuai": [], "baobei": [], "daxueba": []}

    def _dl(mid):
        # diag18: 每机节点行后附一行 24 小时小结（与卡片 dayline 同源，
        # 同一个 _dayline_text），复制报告出去一眼看到今天稳不稳。
        txt = _dayline_text(mid, d)
        return "  " + (txt if txt else "24 小时小结暂无数据")

    e = d.get("entry")
    if isinstance(e, dict) and e:
        bad = []
        if isinstance(e.get("services"), dict):
            bad += [k for k, v in e["services"].items() if v is False]
        if isinstance(e.get("ports"), dict):
            bad += [k for k, v in e["ports"].items() if v is False]
        mem = _diag_num(e.get("mem_used_pct"))
        disk = _diag_num(e.get("disk_used_pct"))
        mem_s = f"{mem}%" if mem is not None else "—"
        disk_s = f"{disk}%" if disk is not None else "—"
        if bad:
            groups["entry"].append("🔴 入口机：异常（" + "、".join(str(b) for b in bad) + " 已停/不通）"
                         f" · 内存 {mem_s} · 磁盘 {disk_s} · 已运行 {up(e.get('uptime_s'))}")
        else:
            groups["entry"].append(f"✅ 入口机：正常 · 内存 {mem_s} · 磁盘 {disk_s} · 已运行 {up(e.get('uptime_s'))}")
    else:
        groups["entry"].append("❓ 入口机：数据缺失，状态未知")
    groups["entry"].append(_dl("entry"))
    x = d.get("exit")
    if isinstance(x, dict) and x.get("ok"):
        pi = x.get("ping_internal") if isinstance(x.get("ping_internal"), dict) else {}
        ms = _diag_num(pi.get("ms"), 2)
        ping = f"内网延迟 {ms} ms" if ms is not None else "内网不通"
        icon = "✅" if ms is not None else "⚠️"
        mem = _diag_num(x.get("mem_used_pct"))
        disk = _diag_num(x.get("disk_used_pct"))
        mem_s = f"{mem}%" if mem is not None else "—"
        disk_s = f"{disk}%" if disk is not None else "—"
        groups["exit"].append(f"{icon} 出口机：正常 · 内存 {mem_s} · 磁盘 {disk_s} · {ping} · 已运行 {up(x.get('uptime_s'))}")
    else:
        groups["exit"].append("🔴 出口机：掉线（SSH 查不到）")
    groups["exit"].append(_dl("exit"))
    # qual1: 出口质量行——紧跟出口机（就是它到外网的路况），探测时间如实写
    q = d.get("quality")
    if isinstance(q, dict) and isinstance(q.get("targets"), dict) and q["targets"]:
        age_txt = ago(q.get("ts"), now)
        if _epoch(q.get("age_s")) > 900:
            groups["exit"].append(f"出口质量：探测过期（上次 {age_txt}，出口机可能掉线或探测失败）")
        else:
            parts = []
            for n in _QUALITY_ORDER:
                v = q["targets"].get(n)
                if not isinstance(v, dict):
                    continue
                ms = _diag_num(v.get("ms"))
                ms_s = f" {ms:.0f}ms" if ms is not None else None
                parts.append(_QUALITY_LABELS[n]
                             + (ms_s if v.get("ok") and ms_s
                                else (" 通" if v.get("ok") else " 不通")))
            suffix = f"（{age_txt}探测）" if age_txt != "—" else ""
            groups["exit"].append("出口质量：" + "、".join(parts) + suffix)
    else:
        groups["exit"].append("出口质量：暂无探测数据（功能刚上线或出口机掉线，等下一个采样）")
    bk = d.get("bingkuai")
    if isinstance(bk, dict) and bk.get("ok"):
        mem = _diag_num(bk.get("mem_used_pct"))
        disk = _diag_num(bk.get("disk_used_pct"))
        mem_s = f"{mem}%" if mem is not None else "—"
        disk_s = f"{disk}%" if disk is not None else "—"
        if bk.get("real"):
            cores = _diag_num(bk.get("cpu_cores"), 2)
            qcores = _diag_num(bk.get("cpu_quota_cores"), 2)
            memq = _diag_num(bk.get("mem_quota_gib"))
            cpu_s = (f"CPU {cores}/{qcores} 核" if cores is not None and qcores is not None
                     else "CPU —")
            mem_s = mem_s + (f"（配额 {memq} GiB）" if memq is not None else "")
            groups["bingkuai"].append(f"✅ 大冰块：正常 · {cpu_s} · 内存 {mem_s} · 磁盘 {disk_s}（宿主机数值）")
        else:
            groups["bingkuai"].append(f"✅ 大冰块：正常 · 内存 {mem_s} · 磁盘 {disk_s}（宿主机数值，仅供参考）")
    else:
        groups["bingkuai"].append("🔴 大冰块：掉线（SSH 查不到）")
    groups["bingkuai"].append(_dl("bingkuai"))
    bb = d.get("baobei")
    if isinstance(bb, dict) and bb:
        ports = {k: v for k, v in bb.items() if isinstance(v, dict)}
        ok_n = sum(1 for v in ports.values() if v.get("ok"))
        total = len(ports)
        if total and ok_n == total:
            parts = []
            for k, v in ports.items():
                ms = _diag_num(v.get("ms"))
                parts.append(_DIAG_BAOBEI_LABELS.get(k, k)
                             + (f" {ms}ms" if ms is not None
                                else (" 通" if v.get("ok") else " 不通")))
            groups["baobei"].append(f"✅ 大宝贝：{ok_n}/{total} 端口通（{'、'.join(parts)}）")
        elif total:
            down = [_DIAG_BAOBEI_LABELS.get(k, k) for k, v in ports.items() if not v.get("ok")]
            groups["baobei"].append(f"⚠️ 大宝贝：{ok_n}/{total} 端口通，不通：{'、'.join(down)}")
        else:
            groups["baobei"].append("❓ 大宝贝：端口表为空，状态未知")
    else:
        groups["baobei"].append("❓ 大宝贝：端口表缺失，状态未知")
    groups["baobei"].append(_dl("baobei"))
    hb = d.get("daxueba")
    if isinstance(hb, dict) and hb.get("age_s") is not None and _epoch(hb.get("age_s")) <= 900:
        mem = _diag_num(hb.get("mem_used_pct"))
        disk = _diag_num(hb.get("data_disk_used_pct"))
        mem_s = f"{mem}%" if mem is not None else "—"
        disk_s = f"{disk}%" if disk is not None else "—"
        codex = "Codex 已登录" if hb.get("codex_auth") else "Codex 未登录"
        groups["daxueba"].append(f"✅ 运营机：心跳 {ago(hb.get('ts'), now)} · 内存 {mem_s} · /data 磁盘 {disk_s} · {codex}")
    elif isinstance(hb, dict) and hb:
        groups["daxueba"].append(f"⚠️ 运营机：心跳停在 {ago(hb.get('ts'), now)}（多半在暂停省额度）")
    else:
        groups["daxueba"].append("❓ 运营机：心跳丢失（无心跳文件）")
    groups["daxueba"].append(_dl("daxueba"))
    return [(mid, groups[mid]) for mid in ("entry", "exit", "bingkuai", "baobei", "daxueba")]




def _diag_node_lines(d):
    """Flat node lines for the full diagnostic report: _diag_node_line_groups
    flattened in the same order - text and order unchanged since diag1."""
    lines = []
    for _mid, ls in _diag_node_line_groups(d):
        lines.extend(ls)
    return lines


def _diag_abnormal_mids(d):
    """Machine ids with a live anomaly or suspect (diag20): the set the
    abnormal-only report keeps. Rules mirror the _diag_suspects thresholds
    (mem >=90% / disk >=80% / load >=2.0) plus the node-down, service-
    stopped, port-down and exit-quality conditions the node lines and the
    alert banner already show - so a machine counts as abnormal exactly
    when the full report already says something is off about it. Missing
    data also counts: an unknown state is not a normal one. bingkuai disk
    is never checked (still the host figure, bkreal1)."""
    bad = set()
    e = d.get("entry")
    if not isinstance(e, dict) or not e:
        bad.add("entry")
    else:
        if isinstance(e.get("services"), dict) and any(v is False for v in e["services"].values()):
            bad.add("entry")
        if isinstance(e.get("ports"), dict) and any(v is False for v in e["ports"].values()):
            bad.add("entry")
        mem = _num(e.get("mem_used_pct"))
        disk = _num(e.get("disk_used_pct"))
        load = _num(e.get("load1"))
        if ((mem is not None and mem >= 90) or (disk is not None and disk >= 80)
                or (load is not None and load >= 2)):
            bad.add("entry")
    x = d.get("exit")
    if not isinstance(x, dict) or not x.get("ok"):
        bad.add("exit")
    else:
        pi = x.get("ping_internal") if isinstance(x.get("ping_internal"), dict) else {}
        ms = _num(pi.get("ms"))
        if not pi.get("ok") or (ms is not None and ms > 5):
            bad.add("exit")
        mem = _num(x.get("mem_used_pct"))
        disk = _num(x.get("disk_used_pct"))
        load = _num(x.get("load1"))
        if ((mem is not None and mem >= 90) or (disk is not None and disk >= 80)
                or (load is not None and load >= 2)):
            bad.add("exit")
    q = _quality(d)
    if q:
        if (any(not q[n]["ok"] for n in _QUALITY_ORDER if n in q)
                or any(q[n]["ok"] and q[n]["ms"] is not None and q[n]["ms"] > 1000
                       for n in _QUALITY_ORDER if n in q)):
            bad.add("exit")
    else:
        rawq = d.get("quality")
        if (isinstance(rawq, dict) and _epoch(rawq.get("age_s")) > 900
                and isinstance(x, dict) and x.get("ok")):
            bad.add("exit")
    bk = d.get("bingkuai")
    if not isinstance(bk, dict) or not bk.get("ok"):
        bad.add("bingkuai")
    elif bk.get("real"):
        mem = _num(bk.get("mem_used_pct"))
        if mem is not None and mem >= 90:
            bad.add("bingkuai")
    bb = d.get("baobei")
    if not isinstance(bb, dict) or not bb:
        bad.add("baobei")
    else:
        ports = [v for v in bb.values() if isinstance(v, dict)]
        if not ports or any(not v.get("ok") for v in ports):
            bad.add("baobei")
    hb = d.get("daxueba")
    if not isinstance(hb, dict) or hb.get("age_s") is None or _epoch(hb.get("age_s")) > 900:
        bad.add("daxueba")
    return bad


def _diag_report_abnormal(d):
    """Abnormal-only diagnostic report (diag20, roadmap item 20): the
    same header, then only the node lines (with their 24h daylines) of
    the machines in _diag_abnormal_mids, then the live alerts and the
    suspects. Events / trend / access sections are left out on purpose
    - this is the short text to paste when something is wrong, not the
    full picture. Returns None when nothing is abnormal, so the toggle
    can honestly say there is nothing to filter instead of offering an
    empty filter."""
    bad = _diag_abnormal_mids(d)
    if not bad:
        return None
    now = _epoch(d.get("generated_at"))
    head = (f"集群诊断报告（只看异常） · 生成于 {fmt_dt(now)} CST"
            f"（面板数据采集于 {fmt_t(now)}）")
    alert_lines = _diag_alert_lines(d)
    suspects = _diag_suspects(d)
    node_lines = []
    for mid, ls in _diag_node_line_groups(d):
        if mid in bad:
            node_lines.extend(ls)
    lines = [head, "",
             "【节点状态（仅异常机）】"] + node_lines + ["",
             "【当前异常】"] + alert_lines + ["",
             "【可疑点】"] + (["⚠️ " + s for s in suspects] if suspects
                              else ["未发现可疑点（各节点负载/内存/磁盘/延迟都在阈值内）"]) + ["",
             f"—— 报告由集群面板自动生成（版本 {UI_VER}，只看异常），复制后直接发给 Muse / Cue 排查即可。"]
    return "\n".join(lines)

def _diag_event_lines(d):
    """Recent events for the report, newest first (max 10). No events ->
    an honest empty line, never an invented 'all clear' history."""
    ev = d.get("events")
    if isinstance(ev, list):
        ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
        ev.sort(key=lambda e: _epoch(e.get("ts")))
    if not isinstance(ev, list) or not ev:
        return ["暂无事件记录（节点掉线/恢复/心跳过期会自动记在这里）"]
    lines = []
    for e in reversed(ev[-10:]):
        kind = e.get("kind")
        icon = "🛠️" if e.get("planned") else ("🔴" if kind == "down" else ("🟢" if kind == "up" else "🔵"))
        count = _epoch(e.get("count"))
        badge = f"（×{count} · 30 分钟内反复）" if count > 1 else ""
        lines.append(f"{fmt_dt(e.get('ts'))} {icon} {e.get('text') or ''}{badge}")
    return lines


def _diag_trend_lines(d):
    """24 h trend summary from the 5-minute samples (same source as the
    trend charts): per-node max load + missed-sample count, baobei outage
    count. No history -> honest empty state, never invented numbers."""
    h = d.get("history")
    if isinstance(h, list):
        h = [s for s in h if isinstance(s, dict) and _epoch(s.get("ts")) > 0]
        h.sort(key=lambda s: _epoch(s.get("ts")))
    if not isinstance(h, list) or not h:
        return ["暂无趋势数据（采集器每 5 分钟记一个点，攒够点就有 24 小时摘要）"]
    cut = h[-1]["ts"] - 86400
    hh = [s for s in h if _epoch(s.get("ts")) >= cut] or h
    lines = []
    for key, name in _DIAG_NODES:
        vals = [_num(s[key].get("l")) for s in hh
                if isinstance(s.get(key), dict) and _num(s[key].get("l")) is not None]
        miss = sum(1 for s in hh if not isinstance(s.get(key), dict))
        if vals:
            lines.append(f"{name}：24 小时最高负载 {max(vals):.2f} · 缺采 {miss} 次")
        else:
            lines.append(f"{name}：24 小时内无负载采样（缺采 {miss} 次）")
    bbs = [s.get("baobei") for s in hh if isinstance(s.get("baobei"), dict)]
    bad = sum(1 for b in bbs if _num(b.get("ok")) is not None
              and _num(b.get("n")) is not None and b.get("ok") < b.get("n"))
    if bbs:
        lines.append(f"大宝贝：24 小时 {len(bbs)} 个点里 {bad} 个点有端口不通")
    else:
        lines.append("大宝贝：24 小时内无端口采样")
    # qual1: 出口质量 24h——每目标不通次数 + 平均延迟；没探过的采样点不算。
    qs = [s for s in hh if isinstance(s.get("q"), dict)]
    if qs:
        parts = []
        for n in _QUALITY_ORDER:
            vals = [_num(s["q"].get(n)) for s in qs if _num(s["q"].get(n)) is not None]
            fails = sum(1 for s in qs if _num(s["q"].get(n)) is None)
            if vals:
                parts.append(f"{_QUALITY_LABELS[n]}不通 {fails} 次（平均 {sum(vals) / len(vals):.0f}ms）")
            else:
                parts.append(f"{_QUALITY_LABELS[n]}不通 {fails} 次（无延迟采样）")
        lines.append("出口质量：" + " · ".join(parts))
    else:
        lines.append("出口质量：24 小时内无探测采样（功能刚上线，攒够点就有）")
    # traffic1: 流量 24h——每机时段总流量（速率 × 5 分钟求和）与平均进/
    # 出速率；没采流量点的采样不算。
    ts_ = [s for s in hh if isinstance(s.get("t"), dict)]
    if ts_:
        parts = []
        for key, name in (("entry", "入口机"), ("exit", "出口机")):
            tot, rx_s, tx_s, npts = 0, 0, 0, 0
            for s in ts_:
                v = s["t"].get(key)
                if not isinstance(v, dict):
                    continue
                rx, tx = _num(v.get("in")), _num(v.get("out"))
                if rx is None or tx is None:
                    continue
                npts += 1
                rx_s += rx
                tx_s += tx
                tot += (rx + tx) * 300
            if npts:
                parts.append(f"{name}共 {_fmt_bytes(tot)}（平均进 {_fmt_rate(rx_s / npts)} · 出 {_fmt_rate(tx_s / npts)}）")
            else:
                parts.append(f"{name}无采样")
        lines.append("流量：" + " · ".join(parts))
    else:
        lines.append("流量：24 小时内无流量采样（功能刚上线，攒够点就有）")
    return lines


def _diag_suspects(d):
    """Auto-flagged points worth a look. Thresholds: disk >=80% / mem
    >=90% / load1 >=2.0 / exit internal ping >5 ms or down. bingkuai is
    checked only when its numbers are real (bkreal1: memory/CPU from its
    own cgroup) — and even then its disk is never checked, because the
    disk figure is still the host's 89% and would cry wolf on every
    report. Its load1 is CPU cores used (quota 1.25), so the >=2.0 load
    rule simply never fires for it. A stale daxueba heartbeat stays
    neutral wording: the free box idles/pauses on its own. Node-down /
    service-stopped items are listed here too so the copied report
    carries its own context."""
    out = []
    now = _epoch(d.get("generated_at"))

    def _check(name, st, disk_key="disk_used_pct", check_disk=True):
        if not isinstance(st, dict):
            return
        mem = _num(st.get("mem_used_pct"))
        if mem is not None and mem >= 90:
            out.append(f"{name}内存已用 {mem:.1f}%（≥90%）")
        if check_disk:
            disk = _num(st.get(disk_key))
            if disk is not None and disk >= 80:
                out.append(f"{name}磁盘已用 {disk:.1f}%（≥80%）")
        load = _num(st.get("load1"))
        if load is not None and load >= 2:
            out.append(f"{name}负载 {load:.2f}（≥2.0，持续高负载）")

    _check("入口机", d.get("entry"))
    _check("出口机", d.get("exit"))
    _check("运营机", d.get("daxueba"), disk_key="data_disk_used_pct")
    _bk = d.get("bingkuai")
    if isinstance(_bk, dict) and _bk.get("real"):
        # bkreal1：内存是真实值，按阈值报；磁盘仍是宿主机数值，不查。
        _check("大冰块", _bk, check_disk=False)
    x = d.get("exit")
    if isinstance(x, dict) and x.get("ok"):
        pi = x.get("ping_internal") if isinstance(x.get("ping_internal"), dict) else {}
        if not pi.get("ok"):
            out.append("出口机内网不通（入口机 ping 不到出口机内网地址）")
        else:
            ms = _num(pi.get("ms"))
            if ms is not None and ms > 5:
                out.append(f"出口机内网延迟 {ms:.2f} ms（偏高，平时 <1 ms）")
    elif isinstance(x, dict) and x.get("ok") is False:
        out.append("出口机掉线（SSH 查不到）")
    # qual1: 出口质量可疑点——目标不通 / 全不通 / 单目标延迟超 1 秒 /
    # 探测过期（出口机在线却采不到，探测本身可能失败了）。
    q = _quality(d)
    if q:
        failed = [n for n in _QUALITY_ORDER if n in q and not q[n]["ok"]]
        present = [n for n in _QUALITY_ORDER if n in q]
        if failed and len(failed) == len(present):
            out.append("出口到外网不通（" + "、".join(_QUALITY_LABELS[n] for n in failed)
                       + " 全不通，出口机可能断网）")
        else:
            for n in failed:
                out.append(f"出口质量：{_QUALITY_LABELS[n]}不通（出口机到 {_QUALITY_LABELS[n]} 连不上）")
        for n in _QUALITY_ORDER:
            if n in q and q[n]["ok"] and q[n]["ms"] is not None and q[n]["ms"] > 1000:
                out.append(f"出口质量：{_QUALITY_LABELS[n]}延迟 {q[n]['ms']:.0f}ms（超过 1 秒，明显偏高）")
    else:
        rawq = d.get("quality")
        if (isinstance(rawq, dict) and _epoch(rawq.get("age_s")) > 900
                and isinstance(x, dict) and x.get("ok")):
            out.append(f"出口质量探测过期（{ago(rawq.get('ts'), now)}没采到，探测可能失败）")
    bk = d.get("bingkuai")
    if isinstance(bk, dict) and bk.get("ok") is False:
        out.append("大冰块掉线（SSH 查不到）")
    bb = d.get("baobei")
    if isinstance(bb, dict) and bb:
        ports = {k: v for k, v in bb.items() if isinstance(v, dict)}
        down = [_DIAG_BAOBEI_LABELS.get(k, k) for k, v in ports.items() if not v.get("ok")]
        if ports and down:
            out.append("大宝贝端口不通：" + "、".join(down))
    e = d.get("entry")
    if isinstance(e, dict):
        if isinstance(e.get("services"), dict):
            down = [k for k, v in e["services"].items() if v is False]
            if down:
                out.append("入口机服务已停：" + "、".join(str(k) for k in down))
        if isinstance(e.get("ports"), dict):
            down = [k for k, v in e["ports"].items() if v is False]
            if down:
                out.append("入口机端口不通：" + "、".join(str(k) for k in down))
    hb = d.get("daxueba")
    if isinstance(hb, dict):
        age = _epoch(hb.get("age_s"))
        if age > 900:
            out.append(f"运营机心跳过期（{ago(hb.get('ts'), now)}没收到，免费机闲置暂停是常态，先确认盒子是否在运行）")
    else:
        out.append("运营机心跳丢失（无心跳文件，先确认盒子是否在运行）")
    patrol = d.get("patrol")
    if isinstance(patrol, dict):
        age = _epoch(patrol.get("age_s"))
        # 同 tasks_html：巡视每 3 小时一趟，阈值 4 小时，旧 1 小时阈值误报
        if age > 14400:
            out.append(f"Muse 巡视已超 4 小时没跑（上次 {ago(patrol.get('last_run'), now)}）")
    else:
        out.append("巡视心跳暂无（巡视可能没在跑）")
    r = d.get("relay")
    if isinstance(r, dict) and r.get("error"):
        out.append("传话筒读取失败（留言板读不出）")
    lg = d.get("logs")
    if isinstance(lg, dict) and isinstance(lg.get("services"), list):
        for s in lg["services"]:
            if not isinstance(s, dict):
                continue
            label = s.get("label") or s.get("name") or "某服务"
            if s.get("ok") is None:
                out.append(f"{label}日志读不到（journalctl 失败）")
            elif s.get("ok") is False:
                n = s.get("errors")
                if isinstance(n, int):
                    out.append(f"{label}近 30 分钟 {n} 条报错（见面板「服务日志摘要」）")
                else:
                    out.append(f"{label}近 30 分钟有报错（见面板「服务日志摘要」）")
    # scan1：疑似扫描/爆破进可疑点（与日志区顶部的红条同源），复制出去
    # 的报告里也有这条，不用再回面板确认 IP。
    rj = _rejects_fresh(d)
    if rj is not None:
        for s in (rj.get("suspects") or []):
            if isinstance(s, dict) and s.get("ip"):
                kinds = _reject_kinds_txt(s.get("kinds") or {})
                burst = s.get("burst")
                out.append(f"疑似扫描/爆破：{s['ip']} 5 分钟内被拒 "
                           f"{burst if isinstance(burst, int) else '?'} 次{kinds}"
                           f"（见面板「服务日志摘要」顶部）")
    # traffic1: 流量归零可疑点——机器在线但 15 分钟无进出流量。措辞保持
    # 中性：半夜没人用 VPN 也会归零，先确认是不是有人在用。流量文件过
    # 期（>900 秒）或机器掉线时不报——那不是归零，是读不到。
    tr = d.get("traffic")
    if isinstance(tr, dict) and _epoch(tr.get("age_s")) <= 900:
        for key, name in (("entry", "入口机"), ("exit", "出口机")):
            node = tr.get(key)
            peer_ok = (True if key == "entry" else
                       (isinstance(d.get("exit"), dict) and d["exit"].get("ok") is True))
            if isinstance(node, dict) and node.get("zero") and peer_ok:
                out.append(f"{name}流量已归零（机器在线，但 15 分钟无进出流量——可能只是没人用 VPN，也可能是线路断了，先确认）")
    return out


def _diag_access_lines(d):
    """Access summary for the diagnostic report (roadmap item 14,
    access2): how often the panel was opened in the last 24 h, split
    by door and terminal class, plus the distinct IP prefixes seen —
    so the master can eyeball 'is it only me watching' without opening
    the access section. Non-local IPs are NOT flagged as suspects: the
    master opens the panel from his own phone, which shows a real
    prefix, not 本机 — flagging it would cry wolf on every report.
    Missing data degrades to an honest one-liner, never invented rows."""
    a = d.get("access")
    entries = a.get("entries") if isinstance(a, dict) else None
    if not entries:
        return ["暂无访问记录——还没有人打开过面板。"]
    now = _epoch(d.get("generated_at"))
    good = []
    for e in entries:
        if isinstance(e, dict) and _epoch(e.get("ts")) > 0:
            good.append(e)
    if not good:
        return ["暂无访问记录——还没有人打开过面板。"]
    day = [e for e in good if now and _epoch(e.get("ts")) > now - 86400]
    lines = []
    if not day:
        lines.append("近 24 小时：无人打开面板。")
    else:
        http_n = sum(1 for e in day if e.get("door") == "http")
        tls_n = sum(1 for e in day if e.get("door") == "tls")
        ua_parts = []
        for cls in ("手机浏览器", "桌面浏览器", "curl", "脚本", "其他", "未知"):
            n = sum(1 for e in day if e.get("ua") == cls)
            if n:
                ua_parts.append(cls + " " + str(n) + " 次")
        ip_counts = {}
        for e in day:
            ip = e.get("ip") or "?"
            ip_counts[ip] = ip_counts.get(ip, 0) + 1
        top = sorted(ip_counts.items(), key=lambda kv: -kv[1])[:3]
        ip_s = "、".join(ip + " ×" + str(n) for ip, n in top)
        if len(ip_counts) > 3:
            ip_s += " 等 " + str(len(ip_counts)) + " 个"
        lines.append("近 24 小时：打开 " + str(len(day)) + " 次（HTTP门 " + str(http_n) +
                     " 次 · TLS门 " + str(tls_n) + " 次），终端：" +
                     ("、".join(ua_parts) if ua_parts else "—") +
                     "；不同 IP 前两段 " + str(len(ip_counts)) + " 个（" + ip_s + "）")
    latest = max(good, key=lambda e: _epoch(e.get("ts")))
    door = "TLS门" if latest.get("door") == "tls" else ("HTTP门" if latest.get("door") == "http" else "？门")
    lines.append("全部记录：共 " + str(len(good)) + " 条，最近一次 " + fmt_dt(latest.get("ts")) +
                 "（" + door + " · " + str(latest.get("ua") or "?") + " · " +
                 str(latest.get("ip") or "?") + "）")
    return lines


def _diag_alert_lines(d):
    """Live-alert lines for the diagnostic report: same text/severity as
    the banner, with '（已确认，静音至 MM-DD HH:MM）' appended to an
    acknowledged one — the copied report still carries the anomaly, it
    just says someone already knows. No acks -> byte-identical to the
    old plain lines (ack1)."""
    keyed = {text: key for key, text, _sev in _current_alert_keys(d)}
    acks = _acks_active(d)
    lines = []
    for text, sev in _current_alerts(d):
        line = ("🔴 " if sev == "crit" else "🟡 ") + text
        key = keyed.get(text)
        if key and key in acks:
            line += "（已确认，静音至 " + fmt_dt(acks[key]["until"]) + "）"
        lines.append(line)
    return lines if lines else ["当前无异常"]


def _diag_report(d):
    """Assemble the one-click diagnostic report (plain text). Every section
    degrades to an honest empty state when its source is missing — the
    report never invents numbers and never leaks a literal 'None'."""
    now = _epoch(d.get("generated_at"))
    head = (f"集群诊断报告 · 生成于 {fmt_dt(now)} CST"
            f"（面板数据采集于 {fmt_t(now)}）")
    alert_lines = _diag_alert_lines(d)
    suspects = _diag_suspects(d)
    lines = [head, "",
             "【节点状态】"] + _diag_node_lines(d) + ["",
             "【当前异常】"] + alert_lines + ["",
             "【最近事件】"] + _diag_event_lines(d) + ["",
             "【过去 24 小时趋势】"] + _diag_trend_lines(d) + ["",
             "【可疑点】"] + (["⚠️ " + s for s in suspects] if suspects
                              else ["未发现可疑点（各节点负载/内存/磁盘/延迟都在阈值内）"]) + ["",
             "【访问记录】"] + _diag_access_lines(d) + ["",
             f"—— 报告由集群面板自动生成（版本 {UI_VER}），复制后直接发给 Muse / Cue 排查即可。"]
    return "\n".join(lines)


def _diag_line_kind(line):
    """Classify one plain-text report line for the HTML reading view
    (diaglog2): ok / bad / warn / info / sub (a 24 h dayline, indented
    under its machine line) / plain. Derived from the line's own emoji,
    scanning left to right for the first status mark, so the view can
    never disagree with the text report it mirrors."""
    s = line.lstrip()
    if s.startswith("📅"):
        return "sub"
    kinds = {"✅": "ok", "🟢": "ok", "🔴": "bad", "⚠️": "warn",
             "🔵": "info", "🛠️": "info", "🌐": "info"}
    best = None
    for ch, k in kinds.items():
        i = line.find(ch)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, k)
    return best[1] if best else "plain"


def _diag_view_html(rep, vid, hidden=False):
    """Structured reading view of a plain-text diagnostic report
    (diaglog2): parse the report's own lines — head line, 【section】
    headings, body lines, footer — and render them as HTML with a
    per-line status bar. The line text is rendered verbatim (escaped),
    so the view can never drift from the copyable text it mirrors; the
    textareas stay in the DOM (hidden) as the copy/download source."""
    lines = [ln for ln in rep.split("\n") if ln.strip()]
    if not lines:
        return ('<div class="diagview" id="%s"%s>'
                '<div class="dvhead">报告暂无内容</div></div>'
                % (vid, ' style="display:none"' if hidden else ''))
    head, rest = lines[0], lines[1:]
    out = ['<div class="diagview" id="%s"%s>' % (vid, ' style="display:none"' if hidden else ''),
           '<div class="dvhead">%s</div>' % _esc(head)]
    for line in rest:
        if line.startswith("【") and line.endswith("】"):
            out.append('<h3>%s</h3>' % _esc(line[1:-1]))
        elif line.startswith("—— "):
            out.append('<div class="dvfoot">%s</div>' % _esc(line))
        else:
            out.append('<div class="dvrow %s">%s</div>'
                       % (_diag_line_kind(line), _esc(line)))
    out.append('</div>')
    return "".join(out)


# svcrestart1（路线图第 29 项「服务一键自愈」第 1 步）：日志区每项面板
# 自己的服务带一个 ↻ 重启按钮，点一下就能重启，不用 SSH 上去 systemctl。
# 只放行面板自己的三个服务——sing-box 是 VPN 核心，永远不在放行之列，
# 面板上也不给它按钮。重启走 POST /panel/svc-restart（两扇门都接，面板
# token 鉴权在门里做）；重启后记一条面板事件（node=panel），主人能在
# 事件时间线里看到是谁（面板一键自愈）重启了哪项服务。
SVC_RESTART_ALLOW = {"relay": ("relay.service", "传话筒 relay"),
                     "panel-collect": ("panel-collect.service", "面板采集"),
                     "panel-tls": ("panel-tls.service", "面板 TLS 门")}




def _append_panel_event(text):
    """Append one info event (node=panel) to events.json, atomically.
    collect.py 的 events_append 每趟都重读这个文件再追加自己的事件，
    所以这里写进去的事件下一趟采集不会丢（同一套 read-modify-write，
    最多保留 EVENTS_MAX 条）。写失败绝不影响重启本身。Never raises."""
    try:
        ev_path = PANEL / "events.json"
        events = []
        if ev_path.exists():
            try:
                events = json.loads(ev_path.read_text())
            except Exception:
                events = []
        if not isinstance(events, list):
            events = []
        events = [e for e in events if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
        events.append({"ts": int(time.time()), "kind": "info", "node": "panel",
                       "text": text})
        events.sort(key=lambda e: _epoch(e.get("ts")))
        events = events[-EVENTS_MAX:]
        tmp = ev_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(events, ensure_ascii=False))
        tmp.replace(ev_path)
    except Exception:
        pass


def _svc_restart_later(unit):
    """Actually run the restart, 2 s after the request: the HTTP response
    must get out first, because restarting relay / panel-tls kills the
    very process answering (systemd stops the whole cgroup). The 2 s
    delay is long enough for the response to flush and short enough that
    the owner never waits. systemctl exits nonzero for a missing unit —
    subprocess.run without check=True just returns, never raises."""
    try:
        subprocess.run(["systemctl", "restart", unit], timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def svc_restart(service):
    """One-click self-heal for one of the panel's own services.
    Returns (ok, payload-dict). Never raises. The allowlist is the whole
    security boundary: any name outside relay / panel-collect / panel-tls
    (including sing-box and garbage) is refused with ok=False — the
    doors map that to 403. The event is written before the timer fires
    so it lands even if the process dies mid-restart."""
    ent = SVC_RESTART_ALLOW.get(service) if isinstance(service, str) else None
    if not ent:
        return False, {"error": "不放行这个服务（只允许 relay / 面板采集 / 面板 TLS 门）"}
    unit, label = ent
    _append_panel_event("面板服务「" + label + "」已重启（面板一键自愈）")
    _th.Timer(2.0, _svc_restart_later, args=(unit,)).start()
    return True, {"ok": True, "service": service, "unit": unit,
                  "note": "重启指令已发出，服务约数秒后恢复"}


def _write_acks(acks):
    """Atomic write of acks.json (tmp + replace, same pattern as
    _append_panel_event). Raises on failure — callers map it to ok=False."""
    tmp = (PANEL / _ACK_FILE).with_suffix(".tmp")
    tmp.write_text(json.dumps(acks, ensure_ascii=False))
    tmp.replace(PANEL / _ACK_FILE)


def ack_set(key, hours):
    """Acknowledge one live alert kind: silence its banner chip for
    `hours` (12/24/72). Returns (ok, payload-dict). Never raises. The
    key allowlist is the whole security boundary: only the seven kinds
    _current_alert_keys can produce, anything else is refused with
    ok=False — the doors map that to 403. The acks file is written
    before the event, so a failed write never leaves a lying timeline
    entry behind. Prunes expired entries on the way (same read-modify-
    write as the event log, 200-entry cap does not apply here — at most
    seven keys ever exist)."""
    if not isinstance(key, str) or key not in _ACK_LABELS:
        return False, {"error": "未知的告警项（只能确认面板告警条上的异常）"}
    try:
        hours = int(hours)
    except (TypeError, ValueError):
        return False, {"error": "静音时长只能是 12 / 24 / 72 小时"}
    if hours not in _ACK_HOURS:
        return False, {"error": "静音时长只能是 12 / 24 / 72 小时"}
    now = int(time.time())
    until = now + hours * 3600
    try:
        acks = _read_acks()
        acks[key] = {"until": until, "hours": hours, "ts": now}
        _write_acks(acks)
    except Exception:
        return False, {"error": "确认写不进去（acks.json 写失败）"}
    _append_panel_event("已确认「" + _ACK_LABELS[key] + "」：告警静音 "
                        + str(hours) + " 小时（面板告警确认）")
    return True, {"ok": True, "key": key, "until": until,
                  "until_cst": fmt_dt(until),
                  "note": "已确认，告警条 " + str(hours) + " 小时内不再飘红"}


def ack_clear(key):
    """Cancel an acknowledgement: the alert goes back to shouting the
    moment its condition is still live. An unknown key is refused; a
    key that was never acked is still ok=True (nothing to cancel) — the
    panel never errors on a no-op unack. The event is written only when
    something was actually cancelled."""
    if not isinstance(key, str) or key not in _ACK_LABELS:
        return False, {"error": "未知的告警项（只能取消面板告警条上的确认）"}
    try:
        acks = _read_acks()
        if key in acks:
            del acks[key]
            _write_acks(acks)
            _append_panel_event("已取消确认「" + _ACK_LABELS[key]
                                + "」（面板告警确认）")
    except Exception:
        return False, {"error": "取消写不进去（acks.json 写失败）"}
    return True, {"ok": True, "key": key,
                  "note": "已取消确认，异常仍在就会重新飘红"}


def logs_html(d):
    """Service log summary (roadmap item 4, step 1): recent error lines
    for relay / panel-collect / sing-box, read-only, no SSH needed.
    Each service is a <details data-mid="log-<name>"> (open when it has
    errors, so a red service is visible without a click); replaceRegion()
    keeps the user's toggled state across 60 s frag refreshes. Missing
    logs.json -> honest empty state, never a fake 'all clear'.
    logs3: the four services render as a status-overview line + a
    single-column list (loglist1: was a 2-column tile grid — the grid
    stretched the healthy tile in a row to the open error tile's height,
    ~320px dead space inside the card) — each tile's face already
    shows the healthy-state text that used to hide in the collapsed
    body; the scan strip above is a collapsed details now (see
    rejects_html). The top hint is shortened to 1–2 lines, meaning
    unchanged; the footer footnote is verbatim."""
    logs = d.get("logs")
    head = ('<section class="panel"><div class="ptitle">🪵 服务日志摘要</div>'
            '<div class="hint">relay / 面板采集 / 面板 TLS 门 / sing-box 最近 30 分钟的报错行'
            '（只读），不用 SSH 上 journalctl 也能看到；sing-box 的入站拒绝与断流已知无害、'
            '已过滤，面板自己的三项服务有 ↻ 重启按钮（重启记进事件时间线），sing-box 是 VPN 核心、'
            '不可重启。</div>')
    if not isinstance(logs, dict) or not isinstance(logs.get("services"), list):
        return (head + '<div class="hint">暂无日志数据——采集器还没跑过日志采集，等一分钟再来。</div></section>')
    # 快照/手写数据里 services 可能混进非 dict 条目——先归一（与
    # events_html 同款），全坏时回空态，整段不因一条坏记录崩掉
    services = [s for s in logs["services"]
                if isinstance(s, dict) and s.get("name")]
    if not services:
        return (head + '<div class="hint">暂无日志数据——采集器还没跑过日志采集，等一分钟再来。</div></section>')
    gen = fmt_t(logs.get("generated_at"))
    parts = [head]
    # scan1：疑似扫描条放在日志区最顶部（有疑似才出现），与各服务 details
    # 无关——frag 刷新时整段 logs_html 一起换，条的状态跟着走。
    scan = rejects_html(d)
    if scan:
        parts.append(scan)
    # logs3：状态总览行——从同一份 services 数据派生，一眼看完各服务的
    # 整体状态；有报错点名服务，读不到如实写读不到（采集端 ok = errors==0，
    # 所以 ok is False 与 errors>0 同义）。
    bad = [(s.get("label") or s.get("name")) for s in services if s.get("ok") is False]
    unk = [(s.get("label") or s.get("name")) for s in services if s.get("ok") is None]
    if bad:
        total_err = sum(_epoch(s.get("errors")) for s in services if s.get("ok") is False)
        ov_txt = (str(len(services)) + ' 个服务 · ⚠️ ' + str(total_err) + ' 条报错（'
                  + '、'.join(_esc(l) for l in bad) + '）')
        if unk:
            ov_txt += ' · ❓ ' + '、'.join(_esc(l) for l in unk) + '日志读不到'
        ov_cls = "logov-warn"
    elif unk:
        ov_txt = (str(len(services)) + ' 个服务 · ❓ '
                  + '、'.join(_esc(l) for l in unk) + '日志读不到')
        ov_cls = "logov-unk"
    else:
        ov_txt = str(len(services)) + ' 个服务 · 全部正常 · 近 30 分钟 0 报错'
        ov_cls = "logov-ok"
    parts.append('<div class="logov ' + ov_cls + '"><span class="logov-dot"></span>' + ov_txt + '</div>')
    tiles = []
    for s in services:
        name = s.get("name")
        label = s.get("label") or name
        ok = s.get("ok")
        errs = s.get("errors")
        filt = s.get("filtered") or 0
        total = s.get("total")
        total_txt = str(total) if isinstance(total, int) else "—"
        if ok is None:
            summ = "❓ 日志读不到（" + _esc(s.get("error") or "journalctl 失败") + "）"
            st_cls = "st-unk"
            body = '<div class="lognote">这项服务的日志这趟没读出来，下一趟采集会再试。</div>'
            sub = "这项服务的日志这趟没读出来，下一趟采集会再试。"
            open_attr = ""
        elif ok:
            summ = "✅ 近 30 分钟无报错"
            st_cls = "st-ok"
            if filt:
                summ += "（已过滤 " + str(filt) + " 条已知无害）"
            body = ('<div class="lognote">共读到 ' + total_txt + ' 行日志，没有报错行。'
                    + ("已过滤的 " + str(filt) + " 条是 sing-box 的入站连接拒绝（面板自己的端口探测与外网扫描撞端口被拒），不是故障。" if filt else "")
                    + '</div>')
            # logs3：健康态的副行就是 body 里已有的真实文案，只是挪到瓦片面上——
            # sing-box 用已过滤数，其余用共读行数；文字逐字不变。
            sub = ("已过滤 " + str(filt) + " 条已知无害" if filt
                   else "共读到 " + total_txt + " 行日志，没有报错行。")
            open_attr = ""
        else:
            summ = "⚠️ " + str(errs) + " 条报错"
            st_cls = "st-warn"
            if filt:
                summ += "（已过滤 " + str(filt) + " 条已知无害）"
            rows = []
            for li in s.get("lines") or []:
                if not isinstance(li, dict):
                    continue
                rows.append('<div class="logline" data-ts="' + str(_epoch(li.get("ts"))) + '"><span class="logtime">' + fmt_t(li.get("ts")) + '</span><span class="logtext">' + _esc(li.get("text") or "") + '</span></div>')
            body = ('<div class="loglist">' + "".join(rows) + '</div>' if rows
                    else '<div class="lognote">有报错计数但行没留下来，下一趟采集会重记。</div>')
            sub = "共读到 " + total_txt + " 行日志，" + str(errs) + " 条报错。"
            open_attr = " open"
        # svcrestart1：面板自己的服务在标题行带 ↻ 重启按钮（点按钮不
        # 展开/收起 details——onclick 里 preventDefault 拦住 summary 的
        # 默认切换行为）；sing-box 是 VPN 核心，只写一句不可重启，不给按钮。
        if name in SVC_RESTART_ALLOW:
            ctl = (' <button class="svcbtn" data-svc="' + _esc(name) + '" onclick="event.preventDefault();svcRestart(\''
                   + _esc(name) + '\', this)">↻ 重启</button><span class="svcmsg" id="svcmsg-' + _esc(name) + '"></span>')
        else:
            ctl = ' <span class="svcnote">VPN 核心，不可从面板重启</span>'
        # diaglog2：服务行改三栏（服务名 / 状态徽标 / 操作钉右）——状态徽标
        # 是带底色的 pill，重启按钮/不可重启说明钉在行右端，不再跟在状态
        # 文字后面参差不齐。注意：.logsum 不能是块级 flex——块级子元素
        # 会把原生三角标记顶到单独一行（实测行高 68px、内容沉底）；所以
        # 关掉原生标记，在行内放一个自定义 chevron（展开时转 90°）。
        tiles.append('<details class="logsvc" data-mid="log-' + _esc(name) + '"' + open_attr + '><summary><span class="logsum"><span class="logchev">▸</span><span class="logname">' + _esc(label) + '</span><span class="logstat ' + st_cls + '">' + summ + '</span><span class="logact">' + ctl + '</span></span><span class="logsub">' + _esc(sub) + '</span></summary>' + body + '</details>')
    parts.append('<div class="loggrid">' + "".join(tiles) + '</div>')
    parts.append('<div class="hint">采集于 ' + gen + ' · 窗口 30 分钟 · 每服务最多留 10 条报错行，每行最多 220 字。</div></section>')
    return "".join(parts)




def _mins_txt(mins):
    """Outage duration in minutes -> '6 分钟' / '1 小时 5 分钟'; None -> '—'."""
    if not isinstance(mins, int) or isinstance(mins, bool):
        return "—"
    if mins < 60:
        return "%d 分钟" % mins
    return "%d 小时 %d 分钟" % (mins // 60, mins % 60)


_WEEK_NODE_LABELS = {"entry": "❤️大甜心 · 入口机", "exit": "❤️大甜心 · 出口机",
                     "bingkuai": "🧊大冰块❄️", "daxueba": "🎓运营机📚"}


def _weekly_node_row(key, node, outages, d=None, w=None, cur=True):
    """One node row for the weekly section: avg/max load & memory plus
    this week's outage count & total duration. Missing samples stay
    honest ('本周暂无采样' / '缺采 N 个点'), never 0. wkline1: each row
    ends with this week's mini sparkline (_weekly_spark, same source as
    the card 7-day sparkline) — the row without samples still gets the
    sparkline's honest empty state. wkprev1: cur=False renders an
    archived week's row — all 本周 wording becomes 该周."""
    word = "本周" if cur else "该周"
    label = _WEEK_NODE_LABELS.get(key, key)
    spark = _weekly_spark(key, d, w, cur) if isinstance(d, dict) else ""
    if not isinstance(node, dict) or not node.get("samples"):
        return ('<div class="wkcard"><div class="wklab">' + _esc(label) + '</div>'
                '<div class="wkval">' + word + '暂无采样</div>' + spark + '</div>')
    def _ld(v):
        return ("%.2f" % v) if isinstance(v, (int, float)) else "—"
    def _mem(v):
        return ("%.1f%%" % v) if isinstance(v, (int, float)) else "—"
    out = outages.get(key) if isinstance(outages, dict) else None
    if isinstance(out, dict) and out.get("count"):
        if key == "daxueba":
            # wkledger1: current week splits pause-class vs true with
            # the trendpause1 source/guards (_pause_week_split, ok
            # gate unchanged); duration stays the weekly aggregate
            # verbatim — pause_mins is window-clipped differently
            # and is never presented as a subset of it. Archived
            # weeks have no split evidence and say so.
            base = ("心跳过期 " + str(out["count"]) + " 次 · 共 "
                    + _mins_txt(out.get("mins")))
            if not cur:
                out_txt = base + "（该周未分账）"
            else:
                split = _pause_week_split(d) if isinstance(d, dict) else None
                if (split and split.get("ok")
                        and split["pause_n"] + split["true_n"] == out["count"]):
                    if split["true_n"] == 0:
                        out_txt = ("心跳过期 " + str(out["count"]) + " 次共 "
                                   + _mins_txt(out.get("mins"))
                                   + "，全是空闲暂停类（不用管）")
                    elif split["pause_n"] == 0:
                        out_txt = ("心跳过期 " + str(out["count"]) + " 次共 "
                                   + _mins_txt(out.get("mins"))
                                   + "，全是真异常（无空闲暂停类）")
                    else:
                        out_txt = ("心跳过期 " + str(out["count"]) + " 次共 "
                                   + _mins_txt(out.get("mins")) + "：真异常 "
                                   + str(split["true_n"]) + " 次 · 空闲暂停类 "
                                   + str(split["pause_n"]) + " 次（不用管）")
                else:
                    out_txt = base + "（暂停分账证据不足）"
        else:
            out_txt = "掉线 " + str(out["count"]) + " 次 · 共 " + _mins_txt(out.get("mins"))
    else:
        out_txt = "心跳没过期" if key == "daxueba" else word + "没掉线"
    miss = node.get("missing") or 0
    miss_txt = (" · 缺采 " + str(miss) + " 个点") if miss else ""
    if key == "bingkuai":
        # bkreal1：按本周带 r 标记（真实值）的采样点数诚实写口径——全是
        # 真实值就写真实用量；新旧混合（切换当周）就写部分点；老文件没
        # real_samples 键时仍写旧文案，不猜。
        rs = node.get("real_samples")
        ns = node.get("samples") or 0
        if isinstance(rs, int) and ns and rs >= ns:
            note = "（沙箱真实用量）"
        elif isinstance(rs, int) and rs > 0:
            note = "（部分点为沙箱真实用量）"
        else:
            note = "（宿主机数值，仅供参考）"
    else:
        note = ""
    return ('<div class="wkcard"><div class="wklab">' + _esc(label) + _esc(note) + '</div>'
            '<div class="wkval">平均负载 ' + _ld(node.get("avg_load")) + ' · 最高 ' + _ld(node.get("max_load"))
            + ' · 平均内存 ' + _mem(node.get("avg_mem")) + ' · 最高 ' + _mem(node.get("max_mem")) + '</div>'
            '<div class="wkval">' + _esc(out_txt) + _esc(miss_txt) + '</div>' + spark + '</div>')


def _weekly_prev_line(prev, cur=True):
    """One compact recap line for last week: total outage count/minutes,
    busiest scanning IP, exit-quality average latency & failures, event
    count. Everything guarded — a hand-written prev never breaks the page.
    wkprev1: cur=False recaps the week BEFORE an archived week, so the
    header says 前一周回顾 instead of 上周回顾."""
    if not isinstance(prev, dict) or not isinstance(prev.get("week"), dict):
        return ""
    word = "本周" if cur else "该周"
    head = "上周回顾" if cur else "前一周回顾"
    prev_word = "上周" if cur else "前一周"
    label = prev["week"].get("label") or prev_word
    outs = prev.get("outages") if isinstance(prev.get("outages"), dict) else {}
    total_c = sum(_epoch(v.get("count")) for v in outs.values() if isinstance(v, dict))
    total_m = sum(_epoch(v.get("mins")) for v in outs.values() if isinstance(v, dict))
    scans = prev.get("scans") if isinstance(prev.get("scans"), list) else []
    top = scans[0] if scans and isinstance(scans[0], dict) else None
    scan_txt = ("扫描最多 " + str(top.get("ip") or "?") + "（" + str(_epoch(top.get("waves")) or 0)
                + " 波，峰值 " + (str(top.get("peak")) if isinstance(top.get("peak"), int) else "?")
                + " 次）") if top else word + "无疑似扫描"
    q = prev.get("quality") if isinstance(prev.get("quality"), dict) else {}
    avgs, fails = [], 0
    for v in q.values():
        if isinstance(v, dict):
            if isinstance(v.get("avg_ms"), int):
                avgs.append(v["avg_ms"])
            fails += _epoch(v.get("fails"))
    q_txt = ("出口质量平均 " + str(round(sum(avgs) / len(avgs))) + " ms"
             + (" · 不通 " + str(fails) + " 次" if fails else " · 全通")) if avgs else "出口质量" + word + "无采样"
    ev = prev.get("events") if isinstance(prev.get("events"), dict) else {}
    ev_n = _epoch(ev.get("total"))
    bits = [prev_word + "（" + str(label) + "）回顾：掉线 " + str(total_c) + " 次 · 共 " + _mins_txt(total_m),
            scan_txt, q_txt]
    if ev_n:
        bits.append("事件 " + str(ev_n) + " 条")
    # wkbrief3: 上周回顾改要点列表——每条原句逐字成行（青点作项目符号），
    # 不再是一整句灰字长句；标题独占一行。
    bits_html = "".join('<div class="wkprevbit">' + _esc(b) + '</div>' for b in bits)
    return ('<div class="wkprev"><b>' + head + '</b>'
            '<div class="wkprevbits">' + bits_html + '</div></div>')


def _wk_num(v):
    """Guarded float for a weekly summary value from a raw (un-normalized)
    prev/weeks entry: bad type -> None, never raises."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _wk_arrow(this, last, tol):
    """Week-over-week arrow for a 'lower is better' metric (load, latency,
    outage count/minutes, scan waves). Returns (html, verdict) with verdict
    in {'better', 'worse', 'same', None}; missing data -> ('', None)."""
    if this is None or last is None:
        return "", None
    if abs(this - last) <= tol:
        return ' <span class="wkdim">—</span>', "same"
    if this < last:
        return ' <span class="wkgood">↓</span>', "better"
    return ' <span class="wkbad">↑</span>', "worse"


def _wk_chip(verdict, prev_word="上周"):
    """Verdict chip for a comparison row: better/worse/same/mixed/None.
    wkprev1: the compared-against week is 上周 for the current week and
    前一周 for an archived week."""
    if verdict == "better":
        return ' <span class="chip ok">🟢 比' + prev_word + '好</span>'
    if verdict == "worse":
        return ' <span class="chip bad">🔴 比' + prev_word + '差</span>'
    if verdict == "same":
        return ' <span class="chip">— 和' + prev_word + '持平</span>'
    if verdict == "mixed":
        return ' <span class="chip">— 涨跌互现</span>'
    return ""


def _wk_out_totals(outages):
    """(total count, total minutes) over a weekly outages dict;
    bad shapes -> (0, 0)."""
    if not isinstance(outages, dict):
        return 0, 0
    c = sum(_epoch(v.get("count")) for v in outages.values() if isinstance(v, dict))
    m = sum(_epoch(v.get("mins")) for v in outages.values() if isinstance(v, dict))
    return c, m


def _wk_quality_avg(quality):
    """(mean of per-target avg_ms, total fails) over a weekly quality dict;
    no usable target -> (None, fails)."""
    if not isinstance(quality, dict):
        return None, 0
    avgs, fails = [], 0
    for v in quality.values():
        if isinstance(v, dict):
            a = _wk_num(v.get("avg_ms"))
            if a is not None:
                avgs.append(a)
            fails += _epoch(v.get("fails"))
    if not avgs:
        return None, fails
    return round(sum(avgs) / len(avgs)), fails


def _wk_scan_waves(scans):
    """Total waves of the top-3 scan list; bad shapes -> 0."""
    if not isinstance(scans, list):
        return 0
    return sum(_epoch(s.get("waves")) for s in scans if isinstance(s, dict))


_WK_PLACE_LABELS = {"entry": "入口机", "exit": "出口机", "bingkuai": "大冰块",
                    "daxueba": "运营机", "baobei": "大宝贝",
                    "quality": "出口质量不通"}
_WK_SCAN_KNOWN_KINDS = {"REALITY 探针", "TLS 握手异常", "连接中断", "密码错误"}


def _wk_outage_ledger(this_wk, prev_wk, cur=True, d=None, split=None):
    """wkstory1: single ledger for weekly outage accounting, eaten by
    the briefing verdict sentence, the compare block and the trend
    ranking tail — the three can never disagree. Current week splits
    daxueba pause-class stops with the wkledger1 algorithm verbatim
    (ok gate, duration rescaled by the weekly daxueba minutes, count
    only when the rescale does not reconcile); archived weeks and
    insufficient evidence keep raw numbers labelled 未分账. The
    previous week is never hard-split: its true count/minutes are
    only bounded, [raw - prev daxueba, raw], and direction verdicts
    use those bounds (inside the bounds = 判不出, never guessed)."""
    outs = this_wk.get("outages") if isinstance(this_wk.get("outages"), dict) else {}
    tc, tm = _wk_out_totals(outs)
    prev = prev_wk if isinstance(prev_wk, dict) and isinstance(prev_wk.get("week"), dict) else None
    pouts = prev.get("outages") if prev and isinstance(prev.get("outages"), dict) else {}
    pc, pm = _wk_out_totals(pouts) if prev else (None, None)
    if split is None and cur and isinstance(d, dict):
        split = _pause_week_split(d)
    dx_out = outs.get("daxueba") if isinstance(outs.get("daxueba"), dict) else None
    dx_count = dx_out.get("count") if isinstance(dx_out, dict) else None
    mode = "archived" if not cur else "insufficient"
    adj_c, adj_m, pause_n, mins_adj = tc, tm, 0, False
    dx_true_c = dx_true_m = None
    if (cur and split and split.get("ok") and split["pause_n"] <= tc
            and dx_count == split["pause_n"] + split["true_n"]):
        mode = "split"
        pause_n = split["pause_n"]
        adj_c = tc - pause_n
        dx_true_c = split["true_n"]
        dx_mins = dx_out.get("mins") if isinstance(dx_out, dict) else None
        denom = split["pause_mins"] + split["true_mins"]
        if (isinstance(dx_mins, int) and not isinstance(dx_mins, bool)
                and dx_mins >= 0 and denom > 0):
            cand = int(round(dx_mins * split["pause_mins"] / denom))
            if 0 <= cand <= tm:
                adj_m = tm - cand
                dx_true_m = dx_mins - cand
                mins_adj = True
        if dx_true_m is None:
            dx_true_m = split["true_mins"]
    places = []
    for key in ("entry", "exit", "bingkuai", "daxueba", "baobei", "quality"):
        out = outs.get(key) if isinstance(outs.get(key), dict) else None
        if key == "daxueba" and mode == "split":
            c, m = dx_true_c, dx_true_m
        elif out:
            c, m = _epoch(out.get("count")), _epoch(out.get("mins"))
        else:
            c, m = 0, 0
        if c:
            places.append((key, c, m))
    places.sort(key=lambda x: (-x[2], -x[1]))
    recon = sum(c for _k, c, _m in places) == adj_c
    # direction vs previous week
    dir_c = dir_m = None
    if prev is not None:
        if mode == "split":
            pdx = pouts.get("daxueba") if isinstance(pouts.get("daxueba"), dict) else {}
            lo_c, hi_c = pc - _epoch(pdx.get("count")), pc
            lo_m, hi_m = pm - _epoch(pdx.get("mins")), pm
            dir_c = ("less" if adj_c < lo_c else "more" if adj_c > hi_c
                     else "same" if lo_c == hi_c == adj_c else "unknown")
            if mins_adj:
                dir_m = ("less" if adj_m < lo_m else "more" if adj_m > hi_m
                         else "same" if lo_m == hi_m == adj_m else "unknown")
            else:
                dir_m = "unknown"
        else:
            dir_c = "less" if tc < pc else "more" if tc > pc else "same"
            dir_m = "less" if tm < pm else "more" if tm > pm else "same"
    return {"mode": mode, "tc": tc, "tm": tm, "pc": pc, "pm": pm,
            "adj_c": adj_c, "adj_m": adj_m, "pause_n": pause_n,
            "mins_adj": mins_adj, "places": places, "recon": recon,
            "dir_c": dir_c, "dir_m": dir_m, "has_prev": prev is not None,
            "split_ok": bool(split and split.get("ok"))}


def _wk_verdict_html(this_wk, prev_wk, cur=True, d=None):
    """wkstory1: briefing top verdict — worst place first, cluster
    total in the split caliber, direction vs last week by bounds.
    Cards below stay as evidence."""
    word = "本周" if cur else "该周"
    prev_word = "上周" if cur else "前一周"
    led = _wk_outage_ledger(this_wk, prev_wk, cur, d)
    if led["adj_c"] == 0:
        if led["mode"] == "split" and led["pause_n"]:
            txt = (word + "结论：无真掉线，全集群平稳（运营机空闲暂停 "
                   + str(led["pause_n"]) + " 次，不用管）。")
        elif led["mode"] == "archived":
            txt = word + "结论：无掉线记录（含运营机暂停口径）。"
        elif led["mode"] == "insufficient":
            txt = word + "结论：无掉线记录（暂停分账证据不足）。"
        else:
            txt = word + "结论：无真掉线，全集群平稳。"
        return '<div class="wkverdict">📌 ' + _esc(txt) + '</div>'
    key, wc, wm = led["places"][0] if led["places"] else (None, led["adj_c"], led["adj_m"])
    name = {"baobei": "💎大宝贝💎", "quality": "出口质量"}.get(
        key, _WEEK_NODE_LABELS.get(key, "全集群"))
    verb = ("不通" if key == "quality"
            else "真掉线" if key == "daxueba" and led["mode"] == "split"
            else "心跳过期" if key == "daxueba" else "掉线")
    txt = (word + "结论：最该记住" + name + verb + " " + str(wc)
           + " 次共 " + _mins_txt(wm))
    if led["adj_m"] > 0 and wm / led["adj_m"] >= 0.5:
        txt += "，占" + ("真" if led["mode"] == "split" else "") + "掉线时长绝大部分"
    if led["mode"] == "split":
        txt += ("；全集群真掉线 " + str(led["adj_c"]) + " 次共 "
                + _mins_txt(led["adj_m"]) + "（已剔运营机空闲暂停 "
                + str(led["pause_n"]) + " 次"
                + ("" if led["mins_adj"] else "，时长含暂停未剔除") + "）")
    elif led["mode"] == "archived":
        txt += ("；全集群掉线 " + str(led["tc"]) + " 次共 " + _mins_txt(led["tm"])
                + "（含运营机暂停、未分账）")
    else:
        txt += ("；全集群掉线 " + str(led["tc"]) + " 次共 " + _mins_txt(led["tm"])
                + "（含运营机暂停，暂停分账证据不足、未剔除）")
    if led["has_prev"]:
        if led["mode"] == "split":
            cp = {"less": "次数确定比" + prev_word + "少",
                  "more": "次数确定比" + prev_word + "多",
                  "same": "次数与" + prev_word + "相同",
                  "unknown": "次数方向判不出"}[led["dir_c"]]
            mp = {"less": "时长确定比" + prev_word + "短",
                  "more": "时长确定比" + prev_word + "长",
                  "same": "时长与" + prev_word + "相同",
                  "unknown": "时长方向判不出"}[led["dir_m"]]
            if led["dir_c"] == "unknown" and led["dir_m"] == "unknown":
                txt += "；与" + prev_word + "比方向判不出（" + prev_word + "含暂停未分账，按上下界也定不了）"
            else:
                txt += "；" + cp + "、" + mp + "（" + prev_word + "未分账，按上下界判定）"
        else:
            cp = {"less": "次数比" + prev_word + "少", "more": "次数比" + prev_word + "多",
                  "same": "次数与" + prev_word + "相同"}[led["dir_c"]]
            mp = {"less": "时长比" + prev_word + "短", "more": "时长比" + prev_word + "长",
                  "same": "时长与" + prev_word + "相同"}[led["dir_m"]]
            txt += "；" + cp + "、" + mp + "（含运营机暂停口径）"
    return '<div class="wkverdict">📌 ' + _esc(txt + "。下方卡片是证据。") + '</div>'


def _wk_scan_story_html(wk, prev_wk, cur=True):
    """wkstory1: scan narrative above the IP cards — Top-3 waves vs
    last week (never claimed as the full total), kinds aggregated;
    不用管 only when every kind is a known refused-knock class."""
    word = "本周" if cur else "该周"
    prev_word = "上周" if cur else "前一周"
    scans = [s for s in (wk.get("scans") or []) if isinstance(s, dict)]
    if not scans:
        return ""
    tw = _wk_scan_waves(scans)
    prev = prev_wk if isinstance(prev_wk, dict) and isinstance(prev_wk.get("week"), dict) else None
    if prev is not None:
        pw = _wk_scan_waves(prev.get("scans"))
        cmp_txt = ("比" + prev_word + " Top 3 合计 " + str(pw) + " 波"
                   + ("少" if tw < pw else "多" if tw > pw else "一样多"))
    else:
        cmp_txt = prev_word + "无存档可比"
    kinds = {}
    for s in scans:
        ks = s.get("kinds") if isinstance(s.get("kinds"), dict) else {}
        for k, v in ks.items():
            kinds[str(k)] = kinds.get(str(k), 0) + _epoch(v)
    kinds = {k: v for k, v in kinds.items() if v}
    if not kinds:
        tail = "类型无记录，先不下不用管结论"
    elif set(kinds) <= _WK_SCAN_KNOWN_KINDS:
        detail = "、".join(k + " ×" + str(v) for k, v in
                            sorted(kinds.items(), key=lambda kv: -kv[1]))
        tail = "全是撞门被拒类（" + detail + "），不用管"
    else:
        detail = "、".join(k + " ×" + str(v) for k, v in
                            sorted(kinds.items(), key=lambda kv: -kv[1]))
        tail = "类型含未归类（" + detail + "），先不下不用管结论"
    txt = ("扫描叙事：" + word + " Top 3 合计 " + str(tw) + " 波，" + cmp_txt
           + "；" + tail + "，下方 IP 卡是证据。")
    return '<div class="wkscanstory">' + _esc(txt) + '</div>'


def _weekly_compare_block(this_wk, prev_wk, cur=True, d=None):
    """'本周 vs 上周' comparison (roadmap item 11, step 2): average load
    per node, total outage count & minutes, top-3 scan waves, exit-quality
    mean latency & failures — this week against the archived last week.
    wkprev1 (roadmap item 31): the caller passes the SELECTED week and
    its previous week, so an archived week compares against the week
    before it (header/rows say 该周 vs 前一周); no previous week ->
    honest empty state, never invented numbers. The old '往周存档' line
    is gone — the week selector in weekly_html lists the archived weeks
    now, so the list is no longer duplicated here."""
    word = "本周" if cur else "该周"
    prev_word = "上周" if cur else "前一周"
    prev = prev_wk if isinstance(prev_wk, dict) and isinstance(prev_wk.get("week"), dict) else None
    parts = ['<div class="wkh">' + word + ' vs ' + prev_word + '</div>']
    if not prev:
        if cur:
            parts.append('<div class="wkrow"><div class="wkval">上周还没有存档——简报 11 月 29 日才上线，'
                         '这是第一周；下周一起就能在这里对比。</div></div>')
        else:
            parts.append('<div class="wkrow"><div class="wkval">前一周还没有存档——该周是简报存档里最早的一周，'
                         '没有更早的周可比。</div></div>')
        return "".join(parts)
    # wkbrief3: 4 行对比改 2×2 对比卡——标签作标题、原句作正文、结论芯片落到底栏；
    # 句子的文字逐字不变，只是换容器（空态无上周时仍是原句单行）。
    rows = []
    # 平均负载：逐机对比，数值越低越好（大冰块是宿主机数值，只比它自己）
    nodes = this_wk.get("nodes") if isinstance(this_wk.get("nodes"), dict) else {}
    pnodes = prev.get("nodes") if isinstance(prev.get("nodes"), dict) else {}
    short = {"entry": "入口", "exit": "出口", "bingkuai": "大冰块", "daxueba": "运营机"}
    segs = []
    for key in ("entry", "exit", "bingkuai", "daxueba"):
        node = nodes.get(key) if isinstance(nodes.get(key), dict) else None
        pnode = pnodes.get(key) if isinstance(pnodes.get(key), dict) else None
        this = _wk_num(node.get("avg_load")) if node else None
        last = _wk_num(pnode.get("avg_load")) if pnode else None
        tol = max(0.02, abs(last) * 0.05) if last else 0.02
        arrow, _v = _wk_arrow(this, last, tol)
        if this is None:
            seg = short[key] + " " + word + "无采样"
        elif last is None:
            seg = short[key] + " " + ("%.2f" % this) + "（" + prev_word + "无采样）"
        else:
            seg = short[key] + " " + ("%.2f" % this) + "（" + prev_word + " " + ("%.2f" % last) + "）" + arrow
        segs.append(seg)
    rows.append(("平均负载", " · ".join(segs), ""))
    # 掉线：次数与时长一起比。wkledger1: the current-week side
    # subtracts daxueba pause-class stops (trendpause1 split, ok
    # gate unchanged); the previous week has no split evidence and
    # is labelled 未分账 instead of being hard-split, and the chip
    # is computed on the split caliber and noted as such. Pause
    # minutes are window-clipped differently from the weekly
    # aggregate, so the duration subtraction rescales the split by
    # the weekly daxueba minutes (pause share of split minutes x
    # weekly daxueba mins) and only when that reconciles — else
    # only the count is subtracted and the duration says 含暂停.
    led = _wk_outage_ledger(this_wk, prev_wk, cur, d)
    tc, tm, pc, pm = led["tc"], led["tm"], led["pc"], led["pm"]
    def _verdict(vc, vm):
        if vc == vm:
            return vc
        if vc == "same":
            return vm
        if vm == "same":
            return vc
        return "mixed"
    prev_txt = (prev_word + " " + str(pc) + " 次 · 共 " + _mins_txt(pm)
                + "，" + prev_word + "含运营机暂停、未分账")
    split = _pause_week_split(d) if cur and isinstance(d, dict) else None
    out_lab = ("掉线（全集群真掉线）" if led["mode"] == "split"
               else "掉线（含运营机暂停）")
    if led["mode"] == "split" and led["pause_n"] > 0:
        tc_adj = led["adj_c"]
        vc = "better" if tc_adj < pc else ("worse" if tc_adj > pc else "same")
        if led["mins_adj"]:
            tm_adj = led["adj_m"]
            vm = "better" if tm_adj < pm else ("worse" if tm_adj > pm else "same")
            rows.append((out_lab,
                         word + ' ' + str(tc_adj) + " 次 · 共 " + _mins_txt(tm_adj)
                         + "（已剔除运营机空闲暂停 " + str(led["pause_n"])
                         + " 次，时长按运营机周汇总比例折算剔除）（" + prev_txt + "）",
                         _wk_chip(_verdict(vc, vm), prev_word)
                         + ' <span class="wkdim">按分账口径</span>'))
        else:
            rows.append((out_lab,
                         word + ' ' + str(tc_adj) + " 次（已剔除运营机空闲暂停 "
                         + str(led["pause_n"]) + " 次）· 共 " + _mins_txt(tm)
                         + "（时长含暂停，未剔除）（" + prev_txt + "）",
                         _wk_chip(vc, prev_word)
                         + ' <span class="wkdim">按分账口径（只比次数）</span>'))
    else:
        vc = "better" if tc < pc else ("worse" if tc > pc else "same")
        vm = "better" if tm < pm else ("worse" if tm > pm else "same")
        if not cur:
            note = "（" + word + "与" + prev_word + "均含运营机暂停、未分账）"
            val = (word + ' ' + str(tc) + " 次 · 共 " + _mins_txt(tm)
                   + "（" + prev_word + " " + str(pc) + " 次 · 共 "
                   + _mins_txt(pm) + "）" + note)
        elif led["mode"] == "split":
            # split reconciles and there is no pause to subtract;
            # only the previous side is unsplit.
            val = (word + ' ' + str(tc) + " 次 · 共 " + _mins_txt(tm)
                   + "（" + prev_txt + "）")
        else:
            val = (word + ' ' + str(tc) + " 次 · 共 " + _mins_txt(tm)
                   + "（" + prev_txt + "）（运营机暂停分账证据不足，"
                   + word + "未剔除）")
        rows.append((out_lab, val, _wk_chip(_verdict(vc, vm), prev_word)))
    # 扫描波次：Top 3 合计波次
    tw = _wk_scan_waves(this_wk.get("scans"))
    pw = _wk_scan_waves(prev.get("scans"))
    _a, verdict = _wk_arrow(tw, pw, 0)
    rows.append(("扫描波次", word + ' Top 3 合计 ' + str(tw) + " 波（" + prev_word + "合计 " + str(pw) + " 波）",
                 _wk_chip(verdict, prev_word)))
    # 出口质量：四目标平均延迟与不通次数一起比
    ta, tf = _wk_quality_avg(this_wk.get("quality"))
    pa, pf = _wk_quality_avg(prev.get("quality"))
    if ta is None or pa is None:
        q_txt = (word + "平均 " + (str(ta) + " ms" if ta is not None else "无采样") + " · 不通 " + str(tf)
                 + " 次（" + prev_word + "平均 " + (str(pa) + " ms" if pa is not None else "无采样") + " · 不通 "
                 + str(pf) + " 次）")
        verdict = None
    else:
        _a, va = _wk_arrow(ta, pa, 5)
        _a, vf = _wk_arrow(tf, pf, 0)
        if va == vf:
            verdict = va
        elif va == "same":
            verdict = vf
        elif vf == "same":
            verdict = va
        else:
            verdict = "mixed"
        q_txt = (word + "平均 " + str(ta) + " ms · 不通 " + str(tf) + " 次（" + prev_word + "平均 "
                 + str(pa) + " ms · 不通 " + str(pf) + " 次）")
    rows.append(("出口质量", q_txt, _wk_chip(verdict, prev_word)))
    cards = []
    for lab, val, chip in rows:
        foot = ('<div class="wkcmpfoot">' + chip + '</div>') if chip else ''
        cards.append('<div class="wkcard"><div class="wklab">' + lab + '</div>'
                     '<div class="wkval">' + val + '</div>' + foot + '</div>')
    parts.append('<div class="wkcmp">' + "".join(cards) + '</div>')
    return "".join(parts)


def _weekly_briefing(d, wk, prev_wk, cur=True):
    """One week's full briefing (roadmap item 31, wkprev1): per-node
    avg/max load & memory, outage counts & durations, exit-quality
    avg/max latency & failure counts, top-3 scanning IPs, this week's
    event tally, a 'this week vs last week' comparison block plus a
    last-week recap. cur=True renders the current week (本周 wording,
    compared against prev); cur=False renders an archived week (该周
    wording, compared against the week before it). An archived week
    whose archive holds no usable summary renders an honest '该周无存档'
    instead of invented rows. The sparkline's red outage dots come from
    the live events list (latest 200), so for old weeks a dot may be
    missing when the event has scrolled out — the authoritative outage
    counts/durations in the rows always come from the archive itself."""
    word = "本周" if cur else "该周"
    wk_week = wk.get("week") if isinstance(wk.get("week"), dict) else {}
    label = str(wk_week.get("label") or word)
    nodes0 = wk.get("nodes") if isinstance(wk.get("nodes"), dict) else {}
    has_data = bool(_epoch(wk.get("samples"))) or any(
        isinstance(n, dict) and n.get("samples") for n in nodes0.values())
    if not cur and not has_data:
        return ('<div class="hint">' + word + ' ' + _esc(label)
                + ' · 该周无存档（存档里没有这一周的汇总数据）。</div>')
    gen_ep = _epoch(wk.get("generated_at"))
    gen = fmt_t(wk.get("generated_at")) if gen_ep else ""
    cov = wk.get("coverage_from")
    ws = wk_week.get("start")
    if cov and ws and cov > ws:
        cov_txt = ("数据从 " + fmt_dt(cov) + " 起（更早的采样已不在 7 天保留期内）") if cur \
            else ("数据从 " + fmt_dt(cov) + " 起（该周更早的部分没有存档）")
    elif cov:
        cov_txt = ("数据从本周一开始完整覆盖") if cur else ("数据从该周一开始完整覆盖")
    else:
        cov_txt = ("本周还没有采样") if cur else ("该周还没有采样")
    parts = ['<div class="hint">' + word + ' ' + _esc(label) + ' · ' + cov_txt
             + ' · 共 ' + str(wk.get("samples") or 0) + ' 个采样点'
             + (' · 汇总于 ' + gen if gen else '') + '。</div>']
    if has_data:  # wkstory1: conclusion first, cards below as evidence
        parts.append(_wk_verdict_html(wk, prev_wk, cur, d))
    nodes = wk.get("nodes") if isinstance(wk.get("nodes"), dict) else {}
    outs = wk.get("outages") if isinstance(wk.get("outages"), dict) else {}
    parts.append('<div class="wkh">各机' + word + '表现</div>')
    cards = [_weekly_node_row(key, nodes.get(key), outs, d, wk, cur)
             for key in ("entry", "exit", "bingkuai", "daxueba")]
    bb = wk.get("baobei")
    if isinstance(bb, dict) and bb.get("samples"):
        avg_ok = bb.get("avg_ok")
        avg_txt = ("%.1f" % avg_ok) if isinstance(avg_ok, (int, float)) else "—"
        ports = bb.get("ports") or 4
        bout = outs.get("baobei") if isinstance(outs.get("baobei"), dict) else None
        down_pts = bb.get("down_points") or 0
        # wkledger1: the two baobei numbers are different calibers —
        # down_points counts 5-min samples with a port down, the
        # outage aggregate counts events — one sentence says both.
        btxt = ("端口不全 " + str(down_pts) + " 个采样点（5 分钟一个点）· 按事件计掉线 "
                + str(bout["count"]) + " 次共 " + _mins_txt(bout.get("mins"))) \
            if bout and bout.get("count") else \
            ("端口不全 " + str(down_pts) + " 个采样点（5 分钟一个点）· 按事件计"
             + word + "没掉线")
        cards.append('<div class="wkcard"><div class="wklab">💎大宝贝💎</div>'
                     '<div class="wkval">平均 ' + avg_txt + '/' + str(ports) + ' 个端口通</div>'
                     '<div class="wkval">' + _esc(btxt) + '</div>' + _weekly_spark("baobei", d, wk, cur) + '</div>')
    else:
        cards.append('<div class="wkcard"><div class="wklab">💎大宝贝💎</div>'
                     '<div class="wkval">' + word + '暂无采样</div>' + _weekly_spark("baobei", d, wk, cur) + '</div>')
    parts.append('<div class="wkgrid wkgrid5">' + "".join(cards) + '</div>')
    parts.append('<div class="wkh">出口质量（出口机到外网）</div>')
    quality = wk.get("quality") if isinstance(wk.get("quality"), dict) else {}
    qcards = []
    for name in _QUALITY_ORDER:
        qv = quality.get(name)
        if not isinstance(qv, dict) or not qv.get("samples"):
            qcards.append('<div class="wkq"><div class="wklab">' + _esc(_QUALITY_LABELS[name]) + '</div>'
                          '<div class="wkval">' + word + '暂无采样</div></div>')
            continue
        avg = qv.get("avg_ms")
        mx = qv.get("max_ms")
        avg_txt = (str(avg) + " ms") if isinstance(avg, int) else "—"
        max_txt = (str(mx) + " ms") if isinstance(mx, int) else "—"
        qcards.append('<div class="wkq"><div class="wklab">' + _esc(_QUALITY_LABELS[name]) + '</div>'
                      '<div class="wkqnum">' + avg_txt + '</div>'
                      '<div class="wkqsub">平均 ' + avg_txt + ' · 最高 ' + max_txt
                      + ' · 不通 ' + str(qv.get("fails") or 0) + ' 次（共 '
                      + str(qv.get("samples")) + ' 个采样点）</div></div>')
    parts.append('<div class="wkqual">' + "".join(qcards) + '</div>')
    # traffic1: 该周总流量——公网口 ens7 进出合计（速率 × 5 分钟求和）；
    # 缺采的点不计入，该周数是下限，不假装完整。旧存档没有 traffic 键时
    # 如实写暂无流量采样，不编。
    parts.append('<div class="wkh">' + word + '总流量（公网口 ens7 进出合计，缺采的点不计入）</div>')
    traffic = wk.get("traffic") if isinstance(wk.get("traffic"), dict) else {}
    tcards = []
    for key, label in (("entry", "🏠 入口机"), ("exit", "🚪 出口机")):
        tv = traffic.get(key)
        if not isinstance(tv, dict) or not tv.get("samples"):
            tcards.append('<div class="wkq"><div class="wklab">' + _esc(label) + '</div>'
                          '<div class="wkval">' + word + '暂无流量采样</div></div>')
            continue
        tcards.append('<div class="wkq"><div class="wklab">' + _esc(label) + '</div>'
                      '<div class="wkqnum">' + _esc(_fmt_bytes(tv.get("bytes"))) + '</div>'
                      '<div class="wkqsub">共 ' + _esc(_fmt_bytes(tv.get("bytes")))
                      + ' · 平均进 ' + _esc(_fmt_rate(tv.get("avg_rx_bps")))
                      + ' · 平均出 ' + _esc(_fmt_rate(tv.get("avg_tx_bps")))
                      + '（' + str(tv.get("samples")) + ' 个采样点）</div></div>')
    parts.append('<div class="wkqual">' + "".join(tcards) + '</div>')
    parts.append('<div class="wkh">扫描最多的 IP</div>')
    parts.append(_wk_scan_story_html(wk, prev_wk, cur))  # wkstory1
    scans = [s for s in (wk.get("scans") or []) if isinstance(s, dict)]
    if scans:
        # wkbrief3: 每 IP 一张卡（大字波次 + 原句全文作副行），不再是平铺长句行
        cards = []
        for s in scans:
            kinds = _reject_kinds_txt(s.get("kinds") or {})
            peak = s.get("peak")
            count = s.get("count")
            waves = s.get("waves") or 0
            sent = (word + ' ' + str(waves) + ' 波 · 5 分钟峰值 '
                    + (str(peak) + ' 次' if isinstance(peak, int) else '?')
                    + (' · 30 分钟窗口最多 ' + str(count) + ' 次' if isinstance(count, int) else '')
                    + _esc(kinds)
                    + (' · 最近 ' + fmt_t(s.get("last_ts")) if s.get("last_ts") else ''))
            cards.append('<div class="wkcard"><div class="wklab">' + _esc(s.get("ip") or "?") + '</div>'
                         '<div class="wkqnum">' + str(waves) + ' 波</div>'
                         '<div class="wkval">' + sent + '</div></div>')
        parts.append('<div class="wkgrid">' + "".join(cards) + '</div>')
    else:
        parts.append('<div class="wkrow"><div class="wkval">' + word + '无 IP 达到疑似扫描阈值（5 分钟内 ≥5 次）。</div></div>')
    ev = wk.get("events") if isinstance(wk.get("events"), dict) else {}
    ev_txt = word + "事件共 " + str(ev.get("total") or 0) + " 条（掉线 " + str(ev.get("down") or 0) \
        + " 次 · 恢复 " + str(ev.get("up") or 0) + " 次）"
    if ev.get("planned"):
        ev_txt += " · 计划内重启 " + str(ev["planned"]) + " 次"
    # wkbrief3: 事件小结改单张数值卡（大字总条数 + 原句全文作副行）
    parts.append('<div class="wkh">事件小结</div><div class="wkq wkev">'
                 '<div class="wkqnum">' + str(ev.get("total") or 0) + ' 条</div>'
                 '<div class="wkqsub">' + _esc(ev_txt) + '</div></div>')
    parts.append(_weekly_compare_block(wk, prev_wk, cur, d))
    prev_line = _weekly_prev_line(prev_wk, cur)
    if prev_line:
        parts.append(prev_line)
    return "".join(parts)


def weekly_html(d):
    """Weekly health briefing section (roadmap item 11, steps 1-2, plus
    item 31 step 1 wkprev1): this week's per-node avg/max load & memory,
    outage counts & durations, exit-quality avg/max latency & failure
    counts, top-3 scanning IPs, this week's event tally, a 'this week vs
    last week' comparison block plus a last-week recap. Data comes from
    the collector's weekly.json; missing data renders an honest empty
    state, never invented numbers. wkprev1: a week selector on top
    (本周 + each archived week, newest first) renders every week's full
    briefing at once; the browser shows one at a time (pure client-side
    toggle, state.wkSel persisted — see applyWkSel). One archived week
    only: no selector, the briefing reads exactly as before."""
    w = d.get("weekly")
    head = ('<section class="panel"><div class="ptitle">📊 每周健康简报</div>'
            '<div class="hint">每周汇总一次：各机平均/最高负载与内存、掉线次数与时长、'
            '出口质量均值与不通次数、扫描最多的 IP、本周总流量。主人一周看一次就够，'
            '不用天天盯曲线。周期按自然周（周一）算。</div>')
    if not isinstance(w, dict) or not isinstance(w.get("week"), dict):
        return (head + '<div class="hint">暂无简报数据——采集器正在汇总本周数据，下一趟采集（每分钟）就有。</div></section>')
    weeks = [x for x in (w.get("weeks") or [])
             if isinstance(x, dict) and isinstance(x.get("week"), dict)]
    weeks.sort(key=lambda x: _epoch(x["week"].get("start")), reverse=True)
    cur_prev = w.get("prev") if isinstance(w.get("prev"), dict) else None
    if cur_prev is None and weeks:
        cur_prev = weeks[0]
    briefings = [(w, cur_prev, True)]
    for i, wk in enumerate(weeks):
        briefings.append((wk, weeks[i + 1] if i + 1 < len(weeks) else None, False))
    parts = [head]
    if len(briefings) > 1:
        btns = ['<div class="wksel"><span class="wksel-lab">选一周看完整简报：</span>']
        for i, (wk, _p, cur) in enumerate(briefings):
            wkw = wk.get("week") if isinstance(wk.get("week"), dict) else {}
            lab = wkw.get("label") or ""
            txt = ("本周 · " + str(lab)) if cur else str(lab or "该周")
            btns.append('<button type="button" class="wkbtn' + (' on' if i == 0 else '')
                        + '" data-wk="' + str(i) + '" onclick="setWkSel(' + str(i) + ')">'
                        + _esc(txt) + '</button>')
        btns.append('</div>')
        parts.append("".join(btns))
    for i, (wk, prev_wk, cur) in enumerate(briefings):
        parts.append('<div class="wkbrief' + (' on' if i == 0 else '') + '" data-wk="' + str(i) + '">'
                     + _weekly_briefing(d, wk, prev_wk, cur) + '</div>')
    parts.append('</section>')
    return "".join(parts)


def _pause_week_split(d):
    """trendpause1: split this week's daxueba stops into 空闲暂停类 vs
    真异常 for the trend deterioration ranking, with the exact same
    narrow rule + 6h guardrail as _incident_buckets/_pause_event_keys
    (pauseclass1/pausefold1) and the same _ev_pair pairing over ALL
    kept events — the ranking can never disagree with the incident
    ledger about what counts as pause. Window = weekly.week.start to
    now; a paired stop counts toward the week its down started in,
    its minutes are clipped to the window (a stop that began last
    week contributes only its in-window minutes, not a count). A
    currently-open stop is pause-class only while span and heartbeat
    age are both <=6h and the node is abnormal now; past that, or a
    non-heartbeat down, or a heartbeat stop recovered after >6h /
    without 心跳恢复, is a true incident. Evidence gate: if the
    event-derived stop count does not reconcile with the weekly
    outages aggregate (events trimmed, pairing drift), the split is
    refused (ok=False) and the caller keeps the old ranking sentence
    with a 暂停分账证据不足 note — never a fake split."""
    w = d.get("weekly") if isinstance(d, dict) and isinstance(d.get("weekly"), dict) else {}
    wk = w.get("week") if isinstance(w.get("week"), dict) else {}
    start = _epoch(wk.get("start"))
    now = _epoch(d.get("generated_at")) or int(time.time())
    outs = w.get("outages") if isinstance(w.get("outages"), dict) else {}
    out = outs.get("daxueba") if isinstance(outs.get("daxueba"), dict) else {}
    wk_count = out.get("count") if isinstance(out.get("count"), int) \
        and not isinstance(out.get("count"), bool) else None
    ev = d.get("events") if isinstance(d, dict) else None
    ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0] \
        if isinstance(ev, list) else []
    ev.sort(key=lambda e: _epoch(e.get("ts")))
    res = {"ok": False, "pause_n": 0, "pause_mins": 0,
           "true_n": 0, "true_mins": 0, "open_pause": False}
    if not start or not ev or wk_count is None:
        return res
    pair_up_ts, _paired_up, open_down = _ev_pair(ev)
    up_text = {}
    for e in ev:
        if e.get("kind") == "up" and not e.get("planned"):
            up_text[(e.get("node"), _epoch(e.get("ts")))] = str(e.get("text") or "")
    pause_s = true_s = 0
    for di, up_ts in pair_up_ts.items():
        e = ev[di]
        if e.get("node") != "daxueba":
            continue
        ts = _epoch(e.get("ts"))
        lo, hi = max(ts, start), min(up_ts, now)
        if hi <= lo:
            continue
        wgt = max(1, _epoch(e.get("count")))
        is_pause = (_is_pause_down(e) and up_ts - ts <= _PAUSE_MAX_S
                    and "心跳恢复" in up_text.get(("daxueba", up_ts), ""))
        if is_pause:
            pause_s += hi - lo
            if ts >= start:
                res["pause_n"] += wgt
        else:
            true_s += hi - lo
            if ts >= start:
                res["true_n"] += wgt
    di = open_down.get("daxueba")
    if di is not None:
        e = ev[di]
        ts = _epoch(e.get("ts"))
        lo = max(ts, start)
        if now > lo and _node_now_abnormal(d, "daxueba") is not False:
            hb = d.get("daxueba") if isinstance(d.get("daxueba"), dict) else {}
            hb_age = _epoch(hb.get("age_s"))
            is_pause = (_is_pause_down(e) and now - ts <= _PAUSE_MAX_S
                        and hb_age <= _PAUSE_MAX_S
                        and _node_now_abnormal(d, "daxueba") is True)
            wgt = max(1, _epoch(e.get("count")))
            if is_pause:
                pause_s += now - lo
                res["open_pause"] = True
                if ts >= start:
                    res["pause_n"] += wgt
            else:
                true_s += now - lo
                if ts >= start:
                    res["true_n"] += wgt
    res["pause_mins"] = int(round(pause_s / 60))
    res["true_mins"] = int(round(true_s / 60))
    if res["pause_n"] + res["true_n"] != wk_count:
        return res
    res["ok"] = True
    return res




def _trend_rank_items(d):
    """trendrank1: deterioration ranking items (severity, text, jump).
    Only existing weekly aggregates + 24h history + current snapshot;
    every sentence carries its caliber （本周/近24小时/现在）. Sample
    floors guard each judgement — too few samples, no sentence.
    jump = (scale, region-id) the row click lands on as evidence."""
    items = []
    calm = []
    evaluated = 0
    w = d.get("weekly") if isinstance(d.get("weekly"), dict) else {}
    prev = w.get("prev") if isinstance(w.get("prev"), dict) else {}
    nodes = w.get("nodes") if isinstance(w.get("nodes"), dict) else {}
    pnodes = prev.get("nodes") if isinstance(prev.get("nodes"), dict) else {}
    outs = w.get("outages") if isinstance(w.get("outages"), dict) else {}
    wk_samples = _epoch(w.get("samples"))
    # trendpause1: daxueba weekly stops split pause-class vs true, same
    # ledger as the incident card; calm=True only when every stop this
    # week is pause-class, so its missing/outage rows leave the ranking.
    merged_keys = set()  # trendledger1: keys whose outage row merged above
    split = _pause_week_split(d)
    # wkstory1: ranking outage rows are single-machine counts; the
    # tail reconciles them against the cluster true total from the
    # same ledger as the briefing — only when the places sum to it.
    _led = _wk_outage_ledger(w, prev if prev.get("week") else None, True, d,
                             split=split)
    def _wk_tail(key, count):
        if _led["mode"] != "split" or not _led["recon"]:
            return ""
        others = [(k, c) for k, c, _m in _led["places"] if k != key and c]
        if _led["adj_c"] == count:
            return f"；全集群真掉线 {_led['adj_c']} 次，全是这一处"
        if sum(c for _k, c in others) + count != _led["adj_c"]:
            return ""
        rest = "、".join(f"{_WK_PLACE_LABELS[k]} {c} 次" for k, c in others)
        return (f"；全集群真掉线 {_led['adj_c']} 次，其余 "
                f"{_led['adj_c'] - count} 次：{rest}")
    dx_calm = bool(split["ok"] and split["pause_n"] > 0
                   and split["true_n"] == 0)
    for key in ("entry", "exit", "bingkuai", "daxueba"):
        label = _WEEK_NODE_LABELS.get(key, key)
        node = nodes.get(key) if isinstance(nodes.get(key), dict) else {}
        samples = _epoch(node.get("samples"))
        missing = _epoch(node.get("missing"))
        if key == "daxueba" and wk_samples >= 50 and samples + missing >= 50 \
                and split["ok"] and (dx_calm or split["true_n"] > 0):
            # trendpause1: missing + outage are ONE judged sentence for
            # daxueba once the split reconciles — calm line when all
            # pause-class, one true-incident row (missing as a bracket
            # note, it includes pause spans) when any true stop exists.
            evaluated += 1
            rate = 100.0 * missing / (samples + missing)
            out_dx = outs.get(key) if isinstance(outs.get(key), dict) else {}
            if dx_calm:
                calm_mins = out_dx.get("mins") if isinstance(
                    out_dx.get("mins"), int) else split["pause_mins"]
                calm.append((
                    f"🟡 {label} 本周停跳 {split['pause_n']} 次共 "
                    f"{_mins_txt(calm_mins)}，全是空闲暂停类"
                    f"（缺采 {missing} 个点含暂停时段），不用盯", 1))
            else:
                pause_txt = (f"（另有空闲暂停类 {split['pause_n']} 次共 "
                             f"{_mins_txt(split['pause_mins'])} 不用管；"
                             f"缺采 {missing} 个点含暂停时段）"
                             if split["pause_n"] else
                             f"（缺采 {missing} 个点）")
                sev = 40 + min(30, split["true_mins"] / 20) \
                    + min(10, split["true_n"])
                items.append((sev,
                              f"{label} 本周真掉线 {split['true_n']} 次（单机）、共 "
                              f"{_mins_txt(split['true_mins'])}{pause_txt}"
                              + _wk_tail(key, split["true_n"]),
                              ("weekly", "region-weekly")))
        elif wk_samples >= 50 and samples + missing >= 50:
            evaluated += 1
            rate = 100.0 * missing / (samples + missing)
            if missing >= 10 or rate >= 2:
                # trendledger1: precompute the outage row so a missing
                # row + outage row for the same machine can merge into
                # one judged sentence when the outage minutes explain
                # the bulk of the missing samples (mins/5 sample
                # equivalents >= half of missing). daxueba keeps its
                # trendpause1 branch untouched (never merged here).
                _out_pre = outs.get(key) if isinstance(outs.get(key), dict) else {}
                _merge = (key != "daxueba" and wk_samples >= 50
                          and _epoch(_out_pre.get("count")) >= 5
                          and _epoch(_out_pre.get("mins")) > 0
                          and _epoch(_out_pre.get("mins")) / 5 >= missing * 0.5)
                pnode = pnodes.get(key) if isinstance(pnodes.get(key), dict) else {}
                ps, pm = _epoch(pnode.get("samples")), _epoch(pnode.get("missing"))
                cmp_txt = ""
                if ps + pm >= 50:
                    prate = 100.0 * pm / (ps + pm)
                    if rate >= prate + 1:
                        cmp_txt = f"，比上周缺采率 {prate:.1f}% 更差"
                    elif rate <= prate - 1:
                        cmp_txt = f"，但比上周缺采率 {prate:.1f}% 已好转"
                    else:
                        cmp_txt = f"，与上周缺采率 {prate:.1f}% 差不多"
                sev = 40 + min(40, missing / 5) + rate
                # trendpause1: a calm (all-pause) daxueba does not take
                # part in 各机里先盯它; an unreconciled split keeps the
                # old sentence plus an honest evidence note.
                _max_keys = [k for k in nodes
                             if not (dx_calm and k == "daxueba")]
                _insuf = ("（暂停分账证据不足）"
                          if key == "daxueba" and not split["ok"] else "")
                _is_max = missing == max(
                    _epoch((nodes.get(k) or {}).get("missing")) for k in _max_keys)
                if _merge:
                    # one row, all numbers kept, severity = higher of
                    # the two rows; evaluated counted once above so
                    # the "其余 N 项" rest count stays honest.
                    _osev = 30 + min(30, _epoch(_out_pre.get("mins")) / 20)
                    items.append((max(sev, _osev),
                                  f"{label} 本周掉线 {_epoch(_out_pre.get('count'))} 次（单机）、"
                                  f"共 {_mins_txt(_out_pre.get('mins'))}"
                                  f"（缺采 {missing} 次占 {rate:.1f}%{cmp_txt}）"
                                  + ("——各机里先盯它" if _is_max else "")
                                  + _wk_tail(key, _epoch(_out_pre.get("count"))),
                                  ("weekly", "region-weekly")))
                    merged_keys.add(key)
                else:
                    items.append((sev, f"{label} 本周缺采 {missing} 次（占 {rate:.1f}%）{cmp_txt}——各机里先盯它{_insuf}"
                                  if _is_max
                                  else f"{label} 本周缺采 {missing} 次（占 {rate:.1f}%）{cmp_txt}{_insuf}",
                                  ("weekly", "region-weekly")))
        out = outs.get(key) if isinstance(outs.get(key), dict) else {}
        if wk_samples >= 50 and _epoch(out.get("count")) >= 5 \
                and key not in merged_keys and not (
                key == "daxueba" and split["ok"] and samples + missing >= 50
                and (dx_calm or split["true_n"] > 0)):
            # trendpause1: daxueba outage row is folded into the split
            # sentence above; other machines keep the original row.
            evaluated += 1
            _insuf = ("（暂停分账证据不足）"
                      if key == "daxueba" and not split["ok"] else "")
            items.append((30 + min(30, _epoch(out.get("mins")) / 20),
                          f"{label} 本周掉线 {_epoch(out.get('count'))} 次（单机）、共 {_mins_txt(out.get('mins'))}{_insuf}"
                          + _wk_tail(key, _epoch(out.get("count"))),
                          ("weekly", "region-weekly")))
        avg_mem, pavg = node.get("avg_mem"), (pnodes.get(key) or {}).get("avg_mem") \
            if isinstance(pnodes.get(key), dict) else None
        if isinstance(avg_mem, (int, float)) and isinstance(pavg, (int, float)) \
                and samples >= 50 and avg_mem - pavg >= 5:
            evaluated += 1
            items.append((25 + (avg_mem - pavg),
                          f"{label} 本周平均内存 {avg_mem:.0f}%，比上周 {pavg:.0f}% 高了 {avg_mem - pavg:.0f} 个百分点",
                          ("weekly", "region-weekly")))
    bb = w.get("baobei") if isinstance(w.get("baobei"), dict) else {}
    if wk_samples >= 50 and _epoch(bb.get("samples")) >= 50:
        evaluated += 1
        if _epoch(bb.get("down_points")) >= 10:
            items.append((35, f"💎大宝贝💎 本周端口不全 {_epoch(bb.get('down_points'))} 个采样点",
                          ("weekly", "region-weekly")))
    quality = w.get("quality") if isinstance(w.get("quality"), dict) else {}
    pquality = prev.get("quality") if isinstance(prev.get("quality"), dict) else {}
    qok = [(name, quality[name]) for name in _QUALITY_ORDER
           if isinstance(quality.get(name), dict)
           and _epoch(quality[name].get("samples")) >= 50
           and isinstance(quality[name].get("avg_ms"), (int, float))]
    if qok:
        evaluated += 1
        name, qv = max(qok, key=lambda t: t[1]["avg_ms"])
        fails = "、".join(f"{_QUALITY_LABELS[n]} 不通 {_epoch(v.get('fails'))} 次"
                          for n, v in qok if _epoch(v.get("fails")))
        pq = pquality.get(name) if isinstance(pquality.get(name), dict) else {}
        cmp_txt = ""
        if isinstance(pq.get("avg_ms"), (int, float)) and pq["avg_ms"] > 0:
            delta = 100.0 * (qv["avg_ms"] - pq["avg_ms"]) / pq["avg_ms"]
            if delta >= 15:
                cmp_txt = f"，比上周平均 {pq['avg_ms']:.0f}ms 慢了 {delta:.0f}%"
            elif delta <= -15:
                cmp_txt = f"，比上周平均 {pq['avg_ms']:.0f}ms 快了 {-delta:.0f}%"
        items.append((45 + min(25, qv["avg_ms"] / 40),
                      f"出口质量本周 {_QUALITY_LABELS[name]} 最慢，平均 {qv['avg_ms']:.0f}ms{cmp_txt}"
                      + (f"；{fails}" if fails else ""),
                      ("weekly", "region-weekly")))
    for key, label, field in (("entry", "❤️大甜心 · 入口机", "disk_used_pct"),
                              ("exit", "❤️大甜心 · 出口机", "disk_used_pct"),
                              ("bingkuai", "🧊大冰块❄️", "disk_used_pct"),
                              ("daxueba", "🎓运营机📚", "data_disk_used_pct")):
        cur = d.get(key) if isinstance(d.get(key), dict) else {}
        disk = cur.get(field)
        if isinstance(disk, (int, float)):
            evaluated += 1
            story = _disk_story(d, key)
            if disk >= 80 or (story and story["urgent"]):
                # diskwarn1: forecast sentence, severity by ETA so a
                # disk about to fill outranks slower deterioration
                if story and story["urgent"]:
                    sev = 90 - min(3.0, story["eta"] or 0.0)
                else:
                    sev = 55 + (disk - 80)
                items.append((sev,
                              f"{label} " + (story["text"] if story else
                                             f"现在磁盘 {disk:.0f}%，偏高要留意"),
                              ("24h", "region-history")))
    hist = [x for x in (d.get("history") or []) if isinstance(x, dict)]
    # spikecalm1: isolated spikes are judged "not sustained overload" —
    # they leave the ranking and merge into one calm line (counts and
    # medians kept, same order); sustained stays a ranked row verbatim.
    _short = {"entry": "入口机", "exit": "出口机",
              "bingkuai": "大冰块", "daxueba": "运营机"}
    spike_calm = []
    for key in ("entry", "exit", "bingkuai", "daxueba"):
        have = []
        for x in hist:
            node = x.get(key) if isinstance(x.get(key), dict) else {}
            if key == "bingkuai" and node.get("r") != 1:
                continue  # bkreal1: host-era samples never judge 大冰块
            if isinstance(node.get("l"), (int, float)):
                have.append(node["l"])
        if len(have) >= 20:
            evaluated += 1
            kind, n, med, _rm = _load_spike_kind(have)
            if kind == "isolated":
                spike_calm.append((_short[key], n, med))
            elif kind == "sustained":
                note = _load_spike_note(have)
                items.append((28, f"{_WEEK_NODE_LABELS.get(key, key)} 近24小时负载{note.strip(' ·')}",
                              ("24h", "region-history")))
    if spike_calm:
        names = "、".join(t[0] for t in spike_calm)
        if len(spike_calm) == 1:
            _nm, _n, _med = spike_calm[0]
            calm.append((f"🟡 {_nm}近24小时只有孤立负载尖峰"
                         f"（{_n} 个采样超过 5，平常中位 {_med:.2f}），"
                         f"不是持续过载，不用盯", 1))
        else:
            counts = "/".join(str(t[1]) for t in spike_calm)
            meds = "/".join(f"{t[2]:.2f}" for t in spike_calm)
            calm.append((f"🟡 {names}近24小时只有孤立负载尖峰"
                         f"（超过 5 的采样分别 {counts} 个，"
                         f"平常中位分别 {meds}），不是持续过载，不用盯",
                         len(spike_calm)))
    items.sort(key=lambda t: -t[0])
    return items, evaluated, wk_samples, calm


def trend_rank_html(d):
    """trendrank1: '变差排行' conclusion card at the top of the trends
    view — which machine/target is getting worse, one judged sentence
    each by severity; the chart wall below stays as evidence and a row
    click jumps to it. Insufficient samples say so, never invent."""
    items, evaluated, wk_samples, calm = _trend_rank_items(d)
    if wk_samples < 50 and not items and not calm:  # spikecalm1: calm-only still renders
        return ('<div class="rankcard"><div class="rankhead">📉 变差排行 · '
                '样本还太少（本周采样不足 50 个点），先不下判断</div>'
                '<div class="ranknote">攒够采样后这里会按严重度排哪台/哪个目标在变差；'
                '下方图墙照常看。</div></div>')
    if items:
        _who = items[0][1].split("——")[0]
        for _sep in (" 本周", " 现在", " 近24小时", " 宿主机磁盘", " /data 磁盘", " 磁盘"):
            _who = _who.split(_sep)[0]
        head = f"📉 变差排行 · 先盯{_who}，其余按严重度排"
    else:
        head = "📉 变差排行 · 本周没有明显变差的"
    out = ['<div class="rankcard">', f'<div class="rankhead">{_esc(head)}</div>']
    for sev, text, (scale, region) in items[:5]:
        cls = "rankrow rankbad" if sev >= 55 else "rankrow"
        out.append(
            f'<button type="button" class="{cls}" '
            f'onclick="trendRankJump(\'{scale}\',\'{region}\')">'
            f'<span class="rankwhat">{_esc(text)}</span>'
            f'<span class="rankgo">看证据 ›</span></button>')
    for line, _w in calm:
        # trendpause1/spikecalm1: calm lines sit under the ranking,
        # above the caliber note — visible, but never ranked rows.
        out.append(f'<div class="ranknote">{_esc(line)}</div>')
    # spikecalm1: a merged calm line covers several evaluated items;
    # rest subtracts covered weight, not line count.
    rest = max(0, evaluated - len(items[:5]) - sum(w for _l, w in calm))
    note = (f"其余 {rest} 项与平常差不多，不用盯。" if rest
            else "已评估的项都在上面。")
    note += "口径：本周 = weekly 聚合、近24小时 = history 采样、现在 = 当前快照；点一行跳对应证据图。"
    out.append(f'<div class="ranknote">{_esc(note)}</div></div>')
    return "\n".join(out)


def _traffic_hours(hist):
    """Roadmap item 27 step 1 (traffichour1): aggregate traffic samples by
    hour of day (CST) — answers 'which hours is the VPN actually busy'.
    Returns {"entry": [...24...], "exit": [...], "points": n, "days": k,
    "first_ts": ..., "last_ts": ...}; each bucket is None (no samples that
    hour) or {"avg": mean in+out B/s, "max": peak in+out B/s, "n": count}.
    Samples without a `t` key (recorded before traffic1) are skipped,
    never counted as zero traffic."""
    buckets = {"entry": [[] for _ in range(24)], "exit": [[] for _ in range(24)]}
    days = set()
    first_ts = None
    last_ts = None
    n = 0
    if isinstance(hist, list):
        for s in hist:
            if not isinstance(s, dict):
                continue
            ts = _epoch(s.get("ts"))
            if ts <= 0:
                continue
            t = s.get("t")
            if not isinstance(t, dict):
                continue
            dt = datetime.fromtimestamp(ts, TZ_CST)
            hit = False
            for key in ("entry", "exit"):
                tv = t.get(key)
                if not isinstance(tv, dict):
                    continue
                rin = _num(tv.get("in"))
                rout = _num(tv.get("out"))
                if rin is None and rout is None:
                    continue
                buckets[key][dt.hour].append((rin or 0) + (rout or 0))
                hit = True
            if hit:
                n += 1
                days.add(dt.date())
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)
    out = {"points": n, "days": len(days), "first_ts": first_ts, "last_ts": last_ts}
    for key in ("entry", "exit"):
        row = []
        for vals in buckets[key]:
            if not vals:
                row.append(None)
            else:
                row.append({"avg": sum(vals) / len(vals), "max": max(vals), "n": len(vals)})
        out[key] = row
    return out


def _fmt_compact_rate(bps):
    """Compact cell value: '397K' / '2.4M' / '850' (unit spelled out in the
    section hint/legend, full rate stays in the title tooltip). None -> '—'.
    Never raises."""
    v = _num(bps)
    if v is None:
        return "—"
    if v >= 1024 * 1024:
        return "%.1fM" % (v / (1024 * 1024))
    if v >= 1000:  # threshold 1000 (not 1024) so 1000 B/s reads "1.0K",
        k = v / 1024  # divisor stays 1024 to match _fmt_rate's KB/s
        return ("%dK" % round(k)) if k >= 100 else ("%.1fK" % k)
    return "%d" % round(v)


def _heat_lv(vals, v):
    """Map a value to heat level 0..4 by its position between the row's own
    min and max (vals: sorted list of the row's present averages). The old
    linear alpha ramp compressed most cells into one flat teal; min-max
    steps always span the full scale when the row really varies, while
    equal values always share a level (no fake contrast from ranking
    ties). Flat rows (max/min spread < 15%) all sit at level 2, and
    single-value rows sit at 2 as well."""
    if not vals:
        return 2
    mn, mx = vals[0], vals[-1]
    if mx <= 0 or (mx - mn) / mx < 0.15:
        return 2
    t = (v - mn) / (mx - mn)
    if t < 0.2:
        return 0
    if t < 0.4:
        return 1
    if t < 0.6:
        return 2
    if t < 0.8:
        return 3
    return 4


def _heat_cell(text, val, title, lv=None, peak=False, fail=False, part=False, empty=False):
    """One heatmap cell, two lines: label (hour / weekday) + value.
    lv: 0..4 fill level (None -> no level class: all-fail red or dashed
    empty). peak -> magenta outline, the ONLY outline in the grid;
    part -> red dot marker (qhfailpart, CSS ::after) so a partly-failed
    cell can no longer be mistaken for the peak; fail -> solid red
    (qhfail, class exactly 'thcell qhfail'); empty -> dashed, value '—'."""
    cls = "thcell"
    if empty:
        cls += " thempty"
    elif fail:
        cls += " qhfail"
    else:
        if lv is not None:
            cls += " lv%d" % lv
        if peak:
            cls += " thpeak"
        if part:
            cls += " qhfailpart"
    return ('<div class="' + cls + '" title="' + _esc(title) + '">'
            '<span class="thh">' + _esc(text) + '</span>'
            '<span class="thv">' + _esc(val) + '</span></div>')


def _heat_legend(low, high, note):
    """Scale legend shared by the three heatmap blocks: five stepped chips
    (same .lv0..lv4 fills as the cells) + low/high labels + one note
    (units, red-dot meaning). Makes the stepped scale self-explanatory."""
    chips = "".join('<i class="lv%d"></i>' % i for i in range(5))
    return ('<div class="thlegend"><span>' + _esc(low) + '</span>' + chips
            + '<span>' + _esc(high) + '</span>'
            + (('<em>' + _esc(note) + '</em>') if note else '') + '</div>')


def traffic_hours_html(d):
    """Traffic-by-hour heatmap section (roadmap item 27, step 1): one row
    per machine, 24 cells (one per CST hour), each cell two lines (hour +
    compact mean rate); fill is a five-step scale by position between the row's own min and max within
    the row (heat3 — the old linear alpha ramp read as one flat teal),
    peak hour outlined in magenta (the only outline in the grid).
    Server-rendered from the full history (not the slimmed 24h slice),
    refreshed by the 60 s frag like the other overview sections.
    No traffic samples yet -> honest empty state, never a fake flat grid."""
    head = ('<section class="panel"><h2>流量时段热力图</h2>'
            '<div class="hint">一天里哪个时段 VPN 最忙？每格是一小时（北京时间），悬停看'
            '平均/最高流量。按最近 14 天的采样平均，每个采样点是 5 分钟均值。</div>')
    agg = _traffic_hours(d.get("history"))
    if not agg["points"]:
        return (head + '<div class="hint">暂无流量采样——采集器每 5 分钟记一次流量，攒够点就画出来。</div></section>')
    parts = [head]
    cov = ('按 ' + str(agg["days"]) + ' 天、' + str(agg["points"]) + ' 个流量采样点平均'
           + ('（' + fmt_dt(agg["first_ts"])[:5] + ' – ' + fmt_dt(agg["last_ts"])[:5] + '）' if agg["first_ts"] else ''))
    parts.append('<div class="hint">' + cov + ' · 0 点是午夜。</div>')
    parts.append(_heat_legend("闲", "忙", "格内小字是平均流量（K=KB/s，M=MB/s）"))
    for key, label in (("entry", "🏠 入口机"), ("exit", "🚪 出口机")):
        row = agg[key]
        have = [b for b in row if b is not None]
        mx = max((b["avg"] for b in have), default=0)
        vals = sorted(b["avg"] for b in have)
        peak = None
        if mx > 0:
            peak = max(range(24), key=lambda h: (row[h] or {"avg": -1})["avg"])
        cells = []
        for h in range(24):
            b = row[h]
            if b is None:
                cells.append(_heat_cell(str(h), "—", str(h) + " 时 · 暂无采样", empty=True))
                continue
            title = (str(h) + ' 时 · 平均 ' + _fmt_rate(b["avg"]) + ' · 最高 ' + _fmt_rate(b["max"])
                     + '（' + str(b["n"]) + ' 个采样点）')
            cells.append(_heat_cell(str(h), _fmt_compact_rate(b["avg"]), title,
                                    lv=_heat_lv(vals, b["avg"]), peak=(h == peak)))
        parts.append('<div class="thlab">' + label + '</div>')
        parts.append('<div class="thgrid">' + "".join(cells) + '</div>')
        if peak is not None:
            pb = row[peak]
            parts.append('<div class="thsum">最忙时段 ' + str(peak) + ' 时 · 平均 ' + _esc(_fmt_rate(pb["avg"])) + ' · 最高 ' + _esc(_fmt_rate(pb["max"])) + '</div>')
        else:
            parts.append('<div class="thsum">最近 ' + str(agg["days"]) + ' 天各时段流量都很低（平均不到 1 KB/s）。</div>')
    parts.append('</section>')
    return "".join(parts)


def _quality_hours(hist):
    """Roadmap item 28 step 1 (qualhour1): aggregate exit-quality samples
    by hour of day (CST) — answers 'which hours is YouTube slow, when
    does X fail'. Returns {"google": [...24...], ..., "points": n,
    "days": k, "first_ts": ..., "last_ts": ...}; each bucket is None (no
    samples that hour) or {"avg": mean ms of successful probes, "max":
    peak ms, "n": successful count, "fails": failed count}.
    Samples without a `q` key (recorded before qual1) are skipped;
    a target value of None means probed but unreachable, never zero.
    A target key missing from a sample's `q` is skipped, not counted
    as a failure (only keys actually present can fail)."""
    buckets = {name: [[] for _ in range(24)] for name in _QUALITY_LABELS}
    fails = {name: [0] * 24 for name in _QUALITY_LABELS}
    days = set()
    first_ts = None
    last_ts = None
    n = 0
    if isinstance(hist, list):
        for s in hist:
            if not isinstance(s, dict):
                continue
            ts = _epoch(s.get("ts"))
            if ts <= 0:
                continue
            q = s.get("q")
            if not isinstance(q, dict):
                continue
            dt = datetime.fromtimestamp(ts, TZ_CST)
            hit = False
            for name in _QUALITY_LABELS:
                if name not in q:
                    continue
                v = q[name]
                if v is None:
                    fails[name][dt.hour] += 1
                    hit = True
                else:
                    ms = _num(v)
                    if ms is not None:
                        buckets[name][dt.hour].append(ms)
                        hit = True
            if hit:
                n += 1
                days.add(dt.date())
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)
    out = {"points": n, "days": len(days), "first_ts": first_ts, "last_ts": last_ts}
    for name in _QUALITY_LABELS:
        row = []
        for h in range(24):
            vals = buckets[name][h]
            f = fails[name][h]
            if not vals and not f:
                row.append(None)
            else:
                sv = sorted(vals)
                med = None
                if sv:
                    med = (sv[len(sv) // 2] if len(sv) % 2
                           else (sv[len(sv) // 2 - 1] + sv[len(sv) // 2]) / 2)
                row.append({"avg": (sum(vals) / len(vals)) if vals else None,
                            "med": med,
                            "max": max(vals) if vals else None,
                            "n": len(vals), "fails": f})
        out[name] = row
    return out



def _quality_hour_story(d, agg):
    """qualhourstory1: (head, lines, warn) narrative for the quality
    hour section, or None when there are no samples at all (the
    honest empty state stays). One source: the same _quality_hours
    aggregation the heatmap draws (same history, same CST buckets).
    Each target's hour value is normalized by that target's median
    hour (YouTube lives at 600 ms, X at 300 ms — raw numbers are
    not comparable across rows), then averaged into an hour index.
    Busy = index >= 1.10, circular windows merged; mean and median
    indices both computed and the median wins if their busy windows
    differ, so a few spikes cannot invent a rush hour. Current
    values are judged against THIS hour's usual average with
    _quality_judge's thresholds, worded 这个时段平常 to stay distinct
    from the overview tile's 24h-median baseline. Under 3 days of
    samples the story says so instead of judging."""
    if not agg or not agg.get("points"):
        return None
    if agg.get("days", 0) < 3:
        return ("采样还不够分时段",
                ["出口质量采样只有 " + str(agg.get("days", 0))
                 + " 天——攒够 3 天再判断每天几点最堵，现在先看下面的热力图。"],
                False)

    def hour_index(key):
        per_hour = [[] for _ in range(24)]
        for name in _QUALITY_ORDER:
            row = agg.get(name) or []
            vals = [b[key] for b in row
                    if b is not None and b.get(key) is not None]
            if len(vals) < 12:
                continue
            sv = sorted(vals)
            base = (sv[len(sv) // 2] if len(sv) % 2
                    else (sv[len(sv) // 2 - 1] + sv[len(sv) // 2]) / 2)
            if not base:
                continue
            for h in range(24):
                b = row[h] if h < len(row) else None
                if b is not None and b.get(key) is not None:
                    per_hour[h].append(b[key] / base)
        return [(sum(v) / len(v)) if v else None for v in per_hour]

    def busy_windows(idx):
        busy = [h for h in range(24) if idx[h] is not None and idx[h] >= 1.10]
        if not busy:
            return []
        wins = []
        start = prev = busy[0]
        for h in busy[1:]:
            if h == prev + 1:
                prev = h
            else:
                wins.append((start, prev))
                start = prev = h
        wins.append((start, prev))
        if len(wins) > 1 and wins[0][0] == 0 and wins[-1][1] == 23:
            wins = [(wins[-1][0], wins[0][1] + 24)] + wins[1:-1]
        return wins

    idx_avg = hour_index("avg")
    idx_med = hour_index("med")
    wins_avg = busy_windows(idx_avg)
    wins_med = busy_windows(idx_med)
    if wins_avg != wins_med:
        idx, wins = idx_med, wins_med
    else:
        idx, wins = idx_avg, wins_avg
    if all(v is None for v in idx):
        return ("采样还不够分时段",
                ["各时段采样太散，还算不出每天几点最堵，先看下面的热力图。"],
                False)

    def win_hours(w):
        return [h % 24 for h in range(w[0], w[1] + 1)]

    def win_text(w):
        hs = win_hours(w)
        if len(hs) == 1:
            return str(hs[0]) + " 时"
        return str(hs[0]) + "–" + str(hs[-1]) + " 时"

    def win_index(w):
        vs = [idx[h] for h in win_hours(w) if idx[h] is not None]
        return sum(vs) / len(vs) if vs else 0

    def cheng(ratio):
        n = max(1, round((ratio - 1) * 10))
        return "约" + "一二三四五六七八九"[n - 1] + "成" if n <= 9 else "一倍以上"

    now = _epoch(d.get("generated_at")) or int(time.time())
    now_h = datetime.fromtimestamp(now, TZ_CST).hour
    now_idx = idx[now_h]
    lines = []
    warn = False
    if wins:
        main = max(wins, key=win_index)
        peak_h = max(win_hours(main), key=lambda h: idx[h] or 0)
        # most-obvious target at the peak hour, by its own normalization
        best = None
        for name in _QUALITY_ORDER:
            row = agg.get(name) or []
            vals = [b["avg"] for b in row
                    if b is not None and b.get("avg") is not None]
            b = row[peak_h] if peak_h < len(row) else None
            if len(vals) < 12 or b is None or b.get("avg") is None:
                continue
            sv = sorted(vals)
            base = (sv[len(sv) // 2] if len(sv) % 2
                    else (sv[len(sv) // 2 - 1] + sv[len(sv) // 2]) / 2)
            if base and (best is None or b["avg"] / base > best[0]):
                best = (b["avg"] / base, name, b["avg"])
        head = ("每天 " + win_text(main) + " 最堵（四目标平均比各自平常慢"
                + cheng(win_index(main))
                + ("，" + _QUALITY_LABELS[best[1]] + " " + str(peak_h)
                   + " 时平均 " + str(int(round(best[2]))) + " ms 最明显"
                   if best else "") + "）")
        others = [w for w in wins if w is not main]
        if others:
            lines.append("次堵的是 " + "、".join(win_text(w) for w in others)
                         + "（也比平常慢一成以上）。")
    else:
        head = "典型一天各时段差别不大，没有固定堵的时段"
    # smoothest consecutive 2 hours
    smooth = None
    for h in range(24):
        a, b = idx[h], idx[(h + 1) % 24]
        if a is not None and b is not None:
            v = (a + b) / 2
            if smooth is None or v < smooth[0]:
                smooth = (v, h)
    if smooth and smooth[0] <= 0.97:
        lines.append("最顺的是 " + str(smooth[1]) + "–"
                     + str((smooth[1] + 1) % 24) + " 时。")
    # is now in the busy window, and is the current slowdown normal
    # for this hour?
    if now_idx is None:
        lines.append("现在 " + str(now_h) + " 时这个时段采样不足，堵不堵暂不判断。")
    elif now_idx >= 1.10:
        lines.append("现在 " + str(now_h) + " 时正处在堵的时段，慢一些是这个时段的常态。")
        warn = True
    elif now_idx <= 0.97:
        lines.append("现在 " + str(now_h) + " 时在最顺的时段里。")
    else:
        lines.append("现在 " + str(now_h) + " 时不在堵的时段。")
    q = _quality(d)
    if q:
        slow, down, judged = [], [], 0
        for name in _QUALITY_ORDER:
            v = q.get(name)
            if not isinstance(v, dict):
                continue
            if not v.get("ok"):
                down.append(_QUALITY_LABELS[name])
                continue
            row = agg.get(name) or []
            b = row[now_h] if now_h < len(row) else None
            if b is None or b.get("avg") is None or b.get("n", 0) < 12:
                continue
            judge, _cls, ratio = _quality_judge(v.get("ms"), b["avg"])
            if judge:
                judged += 1
                if ratio is not None and ratio > 1.25:
                    slow.append(_QUALITY_LABELS[name] + " "
                                + str(int(round(v["ms"]))) + " ms "
                                + judge.replace("平常", "这个时段平常")
                                + "（这个时段平常约 "
                                + str(int(round(b["avg"]))) + " ms）")
        if down:
            lines.append("当前 " + "、".join(down) + " 不通。")
            warn = True
        if slow:
            lines.append("当前 " + "；".join(slow) + "。")
        elif judged and not down:
            lines.append("当前四目标没有比这个时段平常慢的。")
    # fails concentrated in one hour
    fail_by_hour = [0] * 24
    for name in _QUALITY_ORDER:
        for h, b in enumerate(agg.get(name) or []):
            if b is not None:
                fail_by_hour[h] += b.get("fails", 0)
    fh = max(range(24), key=lambda h: fail_by_hour[h])
    if fail_by_hour[fh] >= 3:
        lines.append("不通最集中在 " + str(fh) + " 时（共 "
                     + str(fail_by_hour[fh]) + " 次）。")
        warn = True
    return head, lines, warn


def _quality_spike_story(hist, agg, now):
    """qualspike1: one narrative line for the quality hour card, or
    None when the hour story already says sampling is too thin
    (<3 days). Same full history and same agg window as the heatmap
    (days read from agg, never hard-coded). A hot sample is any
    target at >=3x its own full-window median (above _quality_judge's
    2.5x 比平常慢很多 line, so spikes stay rare and real); a target
    with <100 successful samples does not vote, and if no target can
    vote the line says so instead of judging. Hot samples <=15 min
    apart merge into one episode: n=1 is a single point (one probe
    shot up, the next was back — wording never calls it sustained),
    n>=2 is sustained and is named with start, hot-sample span and
    peak. Fails (None) never enter the count: 不通集中 is the hour
    story's line, counting them here too would double-report. No
    cause is guessed for single points."""
    if not agg or not agg.get("points") or agg.get("days", 0) < 3:
        return None
    days = agg.get("days", 0)
    vals = {name: [] for name in _QUALITY_ORDER}
    samples = []
    if isinstance(hist, list):
        for s in hist:
            if not isinstance(s, dict):
                continue
            ts = _epoch(s.get("ts"))
            q = s.get("q")
            if ts <= 0 or not isinstance(q, dict):
                continue
            row = {}
            for name in _QUALITY_ORDER:
                if name not in q or q[name] is None:
                    continue
                ms = _num(q[name])
                if ms is not None and ms > 0:
                    row[name] = ms
                    vals[name].append(ms)
            if row:
                samples.append((ts, row))
    med = {}
    for name in _QUALITY_ORDER:
        v = sorted(vals[name])
        if len(v) >= 100:
            m = (v[len(v) // 2] if len(v) % 2
                 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2)
            if m > 0:
                med[name] = m
    if not med:
        return ("⚡ 尖峰还判断不了：每个目标的成功采样都不到 100 个，"
                "攒够再分单点和真堵。")
    samples.sort(key=lambda x: x[0])
    eps = []
    for ts, row in samples:
        hot = {n: ms for n, ms in row.items()
               if n in med and ms >= 3 * med[n]}
        if not hot:
            continue
        if eps and ts - eps[-1]["last"] <= 900:
            e = eps[-1]
            e["last"] = ts
            e["n"] += 1
            for n, ms in hot.items():
                if ms > e["peak"].get(n, 0):
                    e["peak"][n] = ms
        else:
            eps.append({"start": ts, "last": ts, "n": 1, "peak": dict(hot)})
    if not eps:
        return ("⚡ 近 " + str(days) + " 天没有尖峰：最高也没到平常"
                "（全窗中位）的 3 倍。")

    def stamp(ts):
        return datetime.fromtimestamp(ts, TZ_CST).strftime("%m-%d %H:%M")

    def peak_text(e):
        name, ms = max(e["peak"].items(), key=lambda kv: kv[1])
        return _QUALITY_LABELS[name] + " 最高 " + str(int(round(ms))) + " ms"

    singles = [e for e in eps if e["n"] == 1]
    sustained = [e for e in eps if e["n"] >= 2]
    parts = ["⚡ 近 " + str(days) + " 天尖峰 " + str(len(eps)) + " 起"]
    if singles and sustained:
        parts.append(str(len(singles)) + " 起是单点（一次采样冲高、"
                     "下一点就恢复），真正持续的只有 "
                     + str(len(sustained)) + " 起")
    elif singles:
        parts.append("全是单点（一次采样冲高、下一点就恢复，"
                     "没有连着堵的）")
    else:
        parts.append("全是连着多个采样点的真堵")
    if sustained:
        named = []
        for e in sustained[-3:]:
            span = int(round((e["last"] - e["start"]) / 60))
            named.append(stamp(e["start"]) + " 起热采样跨约 "
                         + str(span) + " 分钟（连续 " + str(e["n"])
                         + " 个采样点，" + peak_text(e) + "）")
        tail = ("（共 " + str(len(sustained)) + " 起，只列最近 3 起）"
                if len(sustained) > 3 else "")
        parts.append("持续的：" + "、".join(named) + tail)
    if singles:
        last = singles[-1]
        parts.append("最近一次单点在 " + stamp(last["start"])
                     + "（" + peak_text(last) + "）")
    now = _epoch(now) or int(time.time())
    recent = [e for e in eps if e["last"] >= now - 86400]
    if recent:
        parts.append("近 24 小时有 " + str(len(recent)) + " 起")
    else:
        parts.append("近 24 小时没有尖峰")
    return "：".join(parts[:2]) + "；" + "；".join(parts[2:]) + "。"


def quality_hours_html(d):
    """Exit-quality-by-hour heatmap section (roadmap item 28, step 1):
    one row per probe target, 24 cells (one per CST hour), each cell two
    lines (hour + mean ms); fill is a five-step scale by position between the row's own min and max
    within the row (heat3); slowest hour outlined in magenta (the only
    outline in the grid); an hour where every probe failed is solid red,
    an hour with some failures gets a red dot marker (qhfailpart) and the
    fail count in its tooltip. Server-rendered from the full history (not
    the slimmed 24h slice), refreshed by the 60 s frag like the other
    overview sections. No quality samples yet -> honest empty state,
    never a fake flat grid."""
    head = ('<section class="panel"><h2>出口质量时段热力图</h2>'
            '<div class="hint">晚上去 YouTube 卡不卡、几点最慢？每格是一小时（北京时间），悬停看'
            '平均/最高延迟与不通次数。按最近 14 天的采样平均，每个采样点是 5 分钟一探。</div>')
    agg = _quality_hours(d.get("history"))
    if not agg["points"]:
        return (head + '<div class="hint">暂无出口质量采样——采集器每 5 分钟探一次，攒够点就画出来。</div></section>')
    parts = [head]
    cov = ('按 ' + str(agg["days"]) + ' 天、' + str(agg["points"]) + ' 个质量采样点平均'
           + ('（' + fmt_dt(agg["first_ts"])[:5] + ' – ' + fmt_dt(agg["last_ts"])[:5] + '）' if agg["first_ts"] else ''))
    parts.append('<div class="hint">' + cov + ' · 0 点是午夜。</div>')
    # qualhourstory1：时段叙事卡置顶先答几点最堵/现在堵不堵/慢得正不
    # 正常，热力图与每行最慢时段小字退为证据、一字不动。
    story = _quality_hour_story(d, agg)
    if story:
        shead, slines, swarn = story
        # qualspike1：时段叙事答完典型一天，再答极端事件——尖峰先分
        # 单点/持续，热力图最高值退为证据。
        spike = _quality_spike_story(d.get("history"), agg,
                                     d.get("generated_at"))
        if spike:
            slines = list(slines) + [spike]
        parts.append('<div class="qhcard' + (" qhwarn" if swarn else "")
                     + '"><div class="qhhead">' + _esc(shead) + "</div>"
                     + "".join('<div class="qhline">' + _esc(x) + "</div>"
                               for x in slines) + "</div>")
    parts.append(_heat_legend("快", "慢", "格内小字是平均延迟（毫秒）；红点表示该时段有不通"))
    for name in _QUALITY_LABELS:
        label = _QUALITY_LABELS[name]
        row = agg[name]
        have = [b for b in row if b is not None and b["avg"] is not None]
        mx = max((b["avg"] for b in have), default=0)
        vals = sorted(b["avg"] for b in have)
        slowest = None
        if mx > 0:
            slowest = max(range(24), key=lambda h: (row[h]["avg"] if (row[h] and row[h]["avg"] is not None) else -1))
        cells = []
        for h in range(24):
            b = row[h]
            if b is None:
                cells.append(_heat_cell(str(h), "—", str(h) + " 时 · 暂无采样", empty=True))
                continue
            if b["avg"] is None:
                title = (str(h) + ' 时 · 全不通（' + str(b["fails"]) + ' 个采样点）')
                cells.append(_heat_cell(str(h), "不通", title, fail=True))
                continue
            title = (str(h) + ' 时 · 平均 ' + str(int(round(b["avg"]))) + ' ms · 最高 ' + str(int(round(b["max"]))) + ' ms'
                     + '（' + str(b["n"]) + ' 个采样点'
                     + ('，不通 ' + str(b["fails"]) + ' 次' if b["fails"] else '') + '）')
            cells.append(_heat_cell(str(h), str(int(round(b["avg"]))), title,
                                    lv=_heat_lv(vals, b["avg"]),
                                    peak=(h == slowest), part=bool(b["fails"])))
        parts.append('<div class="thlab">' + _esc(label) + '</div>')
        parts.append('<div class="thgrid">' + "".join(cells) + '</div>')
        if slowest is not None:
            sb = row[slowest]
            total_fails = sum(b["fails"] for b in row if b is not None)
            parts.append('<div class="thsum">最慢时段 ' + str(slowest) + ' 时 · 平均 ' + str(int(round(sb["avg"]))) + ' ms · 最高 ' + str(int(round(sb["max"]))) + ' ms'
                         + (' · 不通 ' + str(total_fails) + ' 次' if total_fails else '') + '</div>')
        else:
            parts.append('<div class="thsum">最近 ' + str(agg["days"]) + ' 天 ' + _esc(label) + ' 各时段均未通，暂无延迟可画。</div>')
    parts.append('</section>')
    return "".join(parts)


_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
# chartread1: 格子里直接写全名"周一"——单字"一"只有一画，看着像缺数的"—"。


def _weekday_traffic(hist):
    """Roadmap item 30 step 1 (weekday1): aggregate traffic samples by
    weekday (CST, Mon=0..Sun=6) — answers 'which day of the week is the
    VPN busiest'. Returns {"entry": [...7...], "exit": [...], "points": n,
    "days": k, "first_ts": ..., "last_ts": ...}; each bucket is None (no
    samples that weekday) or {"avg": mean in+out B/s, "max": peak, "n": count}.
    Samples without a `t` key (recorded before traffic1) are skipped,
    never counted as zero traffic."""
    buckets = {"entry": [[] for _ in range(7)], "exit": [[] for _ in range(7)]}
    days = set()
    first_ts = None
    last_ts = None
    n = 0
    if isinstance(hist, list):
        for s in hist:
            if not isinstance(s, dict):
                continue
            ts = _epoch(s.get("ts"))
            if ts <= 0:
                continue
            t = s.get("t")
            if not isinstance(t, dict):
                continue
            dt = datetime.fromtimestamp(ts, TZ_CST)
            hit = False
            for key in ("entry", "exit"):
                tv = t.get(key)
                if not isinstance(tv, dict):
                    continue
                rin = _num(tv.get("in"))
                rout = _num(tv.get("out"))
                if rin is None and rout is None:
                    continue
                buckets[key][dt.weekday()].append((rin or 0) + (rout or 0))
                hit = True
            if hit:
                n += 1
                days.add(dt.date())
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)
    out = {"points": n, "days": len(days), "first_ts": first_ts, "last_ts": last_ts}
    for key in ("entry", "exit"):
        row = []
        for vals in buckets[key]:
            if not vals:
                row.append(None)
            else:
                row.append({"avg": sum(vals) / len(vals), "max": max(vals), "n": len(vals)})
        out[key] = row
    # distinct weekdays (Mon..Sun) that have at least one bucket — drives
    # the "缺的天留空" note; `days` above counts distinct dates instead.
    out["wdays"] = sum(1 for w in range(7)
                       if out["entry"][w] is not None or out["exit"][w] is not None)
    return out


def _weekday_quality(hist):
    """Roadmap item 30 step 1 (weekday1): aggregate exit-quality samples
    by weekday (CST, Mon=0..Sun=6) — answers 'which day is YouTube
    slowest, which day does X fail'. Returns {target: [...7...],
    "points": n, "days": k, "first_ts": ..., "last_ts": ...}; each bucket
    is None (no samples that weekday) or {"avg": mean ms of successful
    probes, "max": peak ms, "n": successful count, "fails": failed count}.
    Samples without a `q` key are skipped; a target value of None means
    probed but unreachable, never zero. A target key missing from a
    sample's `q` is skipped, not counted as a failure."""
    buckets = {name: [[] for _ in range(7)] for name in _QUALITY_LABELS}
    fails = {name: [0] * 7 for name in _QUALITY_LABELS}
    days = set()
    first_ts = None
    last_ts = None
    n = 0
    if isinstance(hist, list):
        for s in hist:
            if not isinstance(s, dict):
                continue
            ts = _epoch(s.get("ts"))
            if ts <= 0:
                continue
            q = s.get("q")
            if not isinstance(q, dict):
                continue
            dt = datetime.fromtimestamp(ts, TZ_CST)
            hit = False
            for name in _QUALITY_LABELS:
                if name not in q:
                    continue
                v = q[name]
                if v is None:
                    fails[name][dt.weekday()] += 1
                    hit = True
                else:
                    ms = _num(v)
                    if ms is not None:
                        buckets[name][dt.weekday()].append(ms)
                        hit = True
            if hit:
                n += 1
                days.add(dt.date())
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)
    out = {"points": n, "days": len(days), "first_ts": first_ts, "last_ts": last_ts}
    for name in _QUALITY_LABELS:
        row = []
        for w in range(7):
            vals = buckets[name][w]
            f = fails[name][w]
            if not vals and not f:
                row.append(None)
            else:
                sv = sorted(vals)
                med = None
                if sv:
                    med = (sv[len(sv) // 2] if len(sv) % 2
                           else (sv[len(sv) // 2 - 1] + sv[len(sv) // 2]) / 2)
                row.append({"avg": (sum(vals) / len(vals)) if vals else None,
                            "med": med,
                            "max": max(vals) if vals else None,
                            "n": len(vals), "fails": f})
        out[name] = row
    out["wdays"] = sum(1 for w in range(7)
                       if any(out[name][w] is not None for name in _QUALITY_LABELS))
    return out


def weekday_html(d):
    """Weekday-pattern section (roadmap item 30, step 1): traffic rows
    (one per machine) and quality rows (one per probe target), 7 cells
    each (Mon..Sun, CST), each cell two lines (weekday + compact mean);
    fill is a five-step scale by position between the row's own min and max within the row (heat3);
    busiest/slowest weekday outlined in magenta (the only outline);
    a weekday with no samples yet is a dashed empty cell, never
    a fake zero. Server-rendered from the full history (not the slimmed
    24h slice), refreshed by the 60 s frag like the other overview
    sections. No samples at all -> honest empty state, never a fake grid."""
    head = ('<section class="panel"><h2>一周规律</h2>'
            '<div class="hint">周一到周日哪天最忙、哪天最慢？每格是一天（北京时间），悬停看'
            '平均/最高。按最近 14 天的采样平均，每个采样点是 5 分钟均值/一探。</div>')
    tagg = _weekday_traffic(d.get("history"))
    qagg = _weekday_quality(d.get("history"))
    if not tagg["points"] and not qagg["points"]:
        return (head + '<div class="hint">暂无一周规律采样——采集器每 5 分钟记一次流量、探一次出口质量，攒够点就画出来。</div></section>')
    parts = [head]
    days = max(tagg["days"], qagg["days"])
    pts = []
    if tagg["points"]:
        pts.append(str(tagg["points"]) + " 个流量采样点")
    if qagg["points"]:
        pts.append(str(qagg["points"]) + " 个质量采样点")
    first_ts = tagg["first_ts"] or qagg["first_ts"]
    last_ts = tagg["last_ts"] or qagg["last_ts"]
    cov = ("按 " + str(days) + " 天、" + "、".join(pts) + "平均"
           + ("（" + fmt_dt(first_ts)[:5] + " – " + fmt_dt(last_ts)[:5] + "）" if first_ts else ""))
    wdays = max(tagg["wdays"], qagg["wdays"])
    if wdays < 7:
        cov += " · 已覆盖 " + str(wdays) + " 个星期几，缺的天留空"
    parts.append('<div class="hint">' + cov + " · 一格是一天。</div>")
    parts.append(_heat_legend("闲/快", "忙/慢", "格内小字是平均值（流量 K=KB/s，M=MB/s；延迟为毫秒）；红点表示当天有不通"))
    if tagg["points"]:
        for key, label in (("entry", "🏠 入口机"), ("exit", "🚪 出口机")):
            row = tagg[key]
            have = [b for b in row if b is not None]
            mx = max((b["avg"] for b in have), default=0)
            vals = sorted(b["avg"] for b in have)
            peak = None
            if mx > 0:
                peak = max(range(7), key=lambda w: (row[w] or {"avg": -1})["avg"])
            cells = []
            for w in range(7):
                b = row[w]
                if b is None:
                    cells.append(_heat_cell(_WEEKDAY_NAMES[w], "—", _WEEKDAY_NAMES[w] + " · 暂无采样", empty=True))
                    continue
                title = (_WEEKDAY_NAMES[w] + ' · 平均 ' + _fmt_rate(b["avg"]) + ' · 最高 ' + _fmt_rate(b["max"])
                         + '（' + str(b["n"]) + ' 个采样点）')
                cells.append(_heat_cell(_WEEKDAY_NAMES[w], _fmt_compact_rate(b["avg"]), title,
                                        lv=_heat_lv(vals, b["avg"]), peak=(w == peak)))
            parts.append('<div class="thlab">' + label + '</div>')
            parts.append('<div class="wdgrid">' + "".join(cells) + '</div>')
            if peak is not None:
                pb = row[peak]
                parts.append('<div class="thsum">最忙一天 ' + _WEEKDAY_NAMES[peak] + ' · 平均 ' + _esc(_fmt_rate(pb["avg"])) + ' · 最高 ' + _esc(_fmt_rate(pb["max"])) + '</div>')
            else:
                parts.append('<div class="thsum">最近 ' + str(tagg["days"]) + ' 天各天流量都很低（平均不到 1 KB/s）。</div>')
    else:
        parts.append('<div class="hint">暂无流量采样——采集器每 5 分钟记一次流量，攒够点就画出来。</div>')
    if qagg["points"]:
        for name in _QUALITY_LABELS:
            label = _QUALITY_LABELS[name]
            row = qagg[name]
            have = [b for b in row if b is not None and b["avg"] is not None]
            mx = max((b["avg"] for b in have), default=0)
            vals = sorted(b["avg"] for b in have)
            slowest = None
            if mx > 0:
                slowest = max(range(7), key=lambda w: (row[w]["avg"] if (row[w] and row[w]["avg"] is not None) else -1))
            cells = []
            for w in range(7):
                b = row[w]
                if b is None:
                    cells.append(_heat_cell(_WEEKDAY_NAMES[w], "—", _WEEKDAY_NAMES[w] + " · 暂无采样", empty=True))
                    continue
                if b["avg"] is None:
                    title = (_WEEKDAY_NAMES[w] + ' · 全不通（' + str(b["fails"]) + ' 个采样点）')
                    cells.append(_heat_cell(_WEEKDAY_NAMES[w], "不通", title, fail=True))
                    continue
                title = (_WEEKDAY_NAMES[w] + ' · 平均 ' + str(int(round(b["avg"]))) + ' ms · 最高 ' + str(int(round(b["max"]))) + ' ms'
                         + '（' + str(b["n"]) + ' 个采样点'
                         + ('，不通 ' + str(b["fails"]) + ' 次' if b["fails"] else '') + '）')
                cells.append(_heat_cell(_WEEKDAY_NAMES[w], str(int(round(b["avg"]))), title,
                                        lv=_heat_lv(vals, b["avg"]),
                                        peak=(w == slowest), part=bool(b["fails"])))
            parts.append('<div class="thlab">' + _esc(label) + '</div>')
            parts.append('<div class="wdgrid">' + "".join(cells) + '</div>')
            if slowest is not None:
                sb = row[slowest]
                total_fails = sum(b["fails"] for b in row if b is not None)
                parts.append('<div class="thsum">最慢一天 ' + _WEEKDAY_NAMES[slowest] + ' · 平均 ' + str(int(round(sb["avg"]))) + ' ms · 最高 ' + str(int(round(sb["max"]))) + ' ms'
                             + (' · 不通 ' + str(total_fails) + ' 次' if total_fails else '') + '</div>')
            else:
                parts.append('<div class="thsum">最近 ' + str(qagg["days"]) + ' 天 ' + _esc(label) + ' 各天均未通，暂无延迟可画。</div>')
    else:
        parts.append('<div class="hint">暂无出口质量采样——采集器每 5 分钟探一次，攒够点就画出来。</div>')
    parts.append('</section>')
    return "".join(parts)


_ACC_DOORS = [("all", "全部"), ("http", "HTTP门"), ("tls", "TLS门")]
_ACC_UAS = ["all", "手机浏览器", "桌面浏览器", "curl", "脚本", "其他", "未知"]




def _acc_filter_buttons():
    # 与 _ev_filter_buttons 同款写法：3.11 下 f-string {} 内禁反斜杠。
    door_btns = []
    for key, label in _ACC_DOORS:
        on = ' class="on"' if key == "all" else ""
        door_btns.append('<button type="button" data-acc-door="' + key + '"' + on +
                         " onclick=\"setAccDoor('" + key + "')\">" + label + "</button>")
    ua_btns = []
    for key in _ACC_UAS:
        on = ' class="on"' if key == "all" else ""
        ua_btns.append('<button type="button" data-acc-ua="' + _esc(key) + '"' + on +
                       " onclick=\"setAccUa('" + _esc(key) + "')\">" + _esc(key) + "</button>")
    return ('<div class="accfilter"><span class="accflab">门：</span><span class="evfilter">' +
            "".join(door_btns) + '</span><span class="accflab">终端：</span><span class="evfilter">' +
            "".join(ua_btns) + "</span></div>")


def _acc_groups(rows):
    """Group access rows by identical (door, ua, ip) for the access section
    (acclog2): the log is dominated by identical repeats (e.g. curl from
    localhost on every patrol check), so each group renders as one row
    with a xN badge and a first-latest time span. Groups keep the
    newest-first order of their latest entry; no data is dropped from
    access.json -- grouping is presentation only."""
    groups = []
    by_key = {}
    for e in rows:
        key = (e.get("door") or "?", e.get("ua") or "?", e.get("ip") or "?")
        g = by_key.get(key)
        ts = e.get("ts") or 0
        if g is None:
            g = {"door": key[0], "ua": key[1], "ip": key[2], "n": 0,
                 "latest": ts, "first": ts}
            by_key[key] = g
            groups.append(g)
        g["n"] += 1
        if ts > g["latest"]:
            g["latest"] = ts
        if ts < g["first"]:
            g["first"] = ts
    return groups


def _acc_meta_text(total, shown, groups):
    """Meta line for the access section; the JS applyAccFilter() rewrite
    uses the same wording (keep both in sync): the grouped form only
    when grouping actually collapsed something, otherwise the plain form."""
    if groups < shown:
        return ("最近 " + str(shown) + " 条已归并为 " + str(groups) +
                " 组（共 " + str(total) + " 条）。")
    return "最近 " + str(shown) + " 条（共 " + str(total) + " 条）。"



def _access_story(d):
    """accstory1: (head, lines, warn) narrative for the access section,
    or None when there are no entries (the honest empty state stays).
    Classification uses only stored fields: ip 本机 = self-check;
    204.202.x.x = via the 大甜心 exit (browser or not, source named,
    never 'the master himself'); anything else non-local = stranger
    successful open, named by time/terminal/IP-prefix/door without
    an intrusion verdict. The scan line reuses the rejects payload
    and the scanbar's own numbers (suspects + burst sum), so the two
    places can never disagree; stale/missing rejects omit the line
    instead of faking calm."""
    a = d.get("access")
    entries = [e for e in (a.get("entries") if isinstance(a, dict) else [])
               if isinstance(e, dict) and _epoch(e.get("ts"))]
    if not entries:
        return None
    now = _epoch(d.get("generated_at")) or max(_epoch(e["ts"]) for e in entries)

    def kind(e):
        ip = str(e.get("ip") or "")
        if ip == "本机":
            return "self"
        if ip.startswith("204.202."):
            return "exit"
        return "stranger"

    def is_browser(e):
        return "浏览器" in str(e.get("ua") or "")

    recent = [e for e in entries if now - _epoch(e["ts"]) <= 86400]
    r_self = [e for e in recent if kind(e) == "self"]
    r_brow = [e for e in recent if is_browser(e)]
    r_str = [e for e in recent if kind(e) == "stranger"]
    strangers = sorted((e for e in entries if kind(e) == "stranger"),
                       key=lambda e: _epoch(e["ts"]), reverse=True)
    browsers = [e for e in entries if is_browser(e)]
    lines = []
    if not recent:
        lines.append("近 24 小时没有页面打开记录。")
    elif r_str:
        lines.append("近 24 小时打开 " + str(len(recent)) + " 次，其中陌生来源 "
                     + str(len(r_str)) + " 次、本机自查 " + str(len(r_self))
                     + " 次" + ("、浏览器 " + str(len(r_brow)) + " 次" if r_brow
                                 else "，没有浏览器访问") + "。")
    elif r_brow:
        lines.append("近 24 小时打开 " + str(len(recent)) + " 次：浏览器 "
                     + str(len(r_brow)) + " 次、本机自查 " + str(len(r_self))
                     + " 次，没有陌生来源。")
    else:
        lines.append("近 24 小时面板只被本机自查打开 " + str(len(r_self))
                     + " 次，没有浏览器访问，也没有陌生来源。")
    if browsers:
        last = max(browsers, key=lambda e: _epoch(e["ts"]))
        src_txt = ("经大甜心出口" if kind(last) == "exit"
                   else str(last.get("ip") or "?"))
        lines.append("最近一次浏览器访问：" + fmt_dt(last["ts"]) + " · "
                     + str(last.get("ua") or "浏览器") + "（" + src_txt + "）。")
    else:
        lines.append("保留的 " + str(len(entries)) + " 条记录里没有浏览器访问。")
    if strangers:
        named = []
        for e in strangers[:3]:
            door = ("TLS门" if e.get("door") == "tls"
                    else "HTTP门" if e.get("door") == "http" else "？门")
            named.append(fmt_dt(e["ts"]) + " " + str(e.get("ua") or "?")
                         + "·" + str(e.get("ip") or "?") + "·" + door)
        more = ("，另有 " + str(len(strangers) - 3) + " 次"
                if len(strangers) > 3 else "")
        lines.append("保留记录里有 " + str(len(strangers))
                     + " 次陌生来源成功打开：" + "；".join(named) + more
                     + "——只记 IP 前两段，可能是自己换网络打开过，留意即可。")
    else:
        lines.append("保留的 " + str(len(entries))
                     + " 条记录里没有陌生来源成功打开。")
    rj = _rejects_fresh(d)
    if rj is not None:
        sus = [s for s in (rj.get("suspects") or []) if isinstance(s, dict)]
        win = str(rj.get("window_min") or 30)
        if sus:
            bursts = [s.get("burst") for s in sus]
            total_burst = (str(sum(bursts))
                           if all(isinstance(b, int) for b in bursts) else "?")
            lines.append("近 " + win + " 分钟另有 " + str(len(sus))
                         + " 个来源疑似扫描撞节点门，"
                         + str(rj.get("burst_min") or 5) + " 分钟内被拒共 "
                         + total_burst + " 次——没进来，不用处理"
                         "（逐 IP 明细在日志区扫描条）。")
        elif isinstance(rj.get("total_rejected"), int):
            lines.append("近 " + win + " 分钟无疑似扫描（入站拒绝共 "
                         + str(rj["total_rejected"]) + " 条，都被挡在门外）。")
    if r_str:
        head = ("👀 近 24 小时有 " + str(len(r_str))
                + " 次陌生来源成功打开面板，留意")
    elif strangers:
        head = "👣 最近没陌生人进来；保留记录里有旧的陌生打开，留意"
    elif r_brow:
        head = "👣 最近来过的是浏览器，没有陌生来源"
    else:
        head = "👣 最近只有本机自查，没人真来过"
    return head, lines, bool(strangers)


def access_html(d):
    """Panel access audit section (roadmap item 14, access1 + access2 +
    acclog2): who opened the panel, when, through which door, from what
    kind of client. Only page opens are logged (feed/frag/api polls are
    not); IP is stored truncated to its first two segments, UA only as a
    coarse class. Latest 20 entries, newest first; missing data renders
    an honest empty state, never invented rows. access2: filter buttons
    (by door / by terminal class, setAccDoor / setAccUa in JS, choice
    persisted); each row carries data-door / data-ua so the filter is
    pure client-side show/hide, and #accMeta carries data-total so the
    JS count line can say '找到 N 条（共 M 条）' when filtering. acclog2:
    identical (door, ua, ip) repeats collapse into one row -- xN badge +
    first-latest time span -- so a run of identical curl/本机 rows stops
    eating the whole section; a single entry still shows its own time.
    Rows carry data-count so the JS meta line counts entries, not rows."""
    a = d.get("access")
    head = ('<section class="panel"><div class="ptitle">访问记录</div>'
            '<div class="hint">谁在什么时间打开过面板：只记页面打开，不记每 3 秒的留言刷新与接口调用；'
            'IP 只记前两段，终端只分大类。HTTP门是 25884，TLS门是 25886。</div>')
    entries = a.get("entries") if isinstance(a, dict) else None
    if not entries:
        return (head + '<div class="hint">暂无访问记录——还没有人打开过面板。</div></section>')
    rows = sorted(entries, key=lambda e: e.get("ts") or 0, reverse=True)[:20]
    groups = _acc_groups(rows)
    # accstory1：叙事卡置顶先答谁来过/进来没有/要不要管，归并行与筛选
    # 退为证据；logs3 的全自查 hint 已被叙事句吸收，不再复读。
    story = _access_story(d)
    story_html = ""
    if story:
        shead, slines, swarn = story
        story_html = ('<div class="acccard' + (" accwarn" if swarn else "")
                      + '"><div class="acchead">' + _esc(shead) + "</div>"
                      + "".join('<div class="accline">' + _esc(x) + "</div>"
                                for x in slines) + "</div>")
    parts = [head + story_html + _acc_filter_buttons() +
             '<div class="hint" id="accMeta" data-total="' + str(len(entries)) + '">' +
             _acc_meta_text(len(entries), len(rows), len(groups)) + '</div>']
    for g in groups:
        door = "TLS门" if g["door"] == "tls" else ("HTTP门" if g["door"] == "http" else "？门")
        dcode = g["door"] if g["door"] in ("http", "tls") else "?"
        badge = '<span class="acccnt">×' + str(g["n"]) + '</span>' if g["n"] > 1 else ""
        if g["n"] > 1:
            when = "最近 " + fmt_dt(g["latest"]) + " · 首次 " + fmt_dt(g["first"])
        else:
            when = fmt_dt(g["latest"])
        # logs3：本机自查行变淡、真实访客行加强调左框（访客 = ip 不是「本机」）
        row_cls = "self" if g["ip"] == "本机" else "visitor"
        parts.append('<div class="accrow ' + row_cls + '" data-door="' + dcode + '" data-ua="' + _esc(g["ua"]) +
                     '" data-count="' + str(g["n"]) + '">' + badge +
                     '<span class="accwho">' + _esc(g["ua"]) + ' · ' + _esc(g["ip"]) + '</span>'
                     '<span class="accdoor">' + door + '</span>'
                     '<span class="accwhen">' + when + '</span></div>')
    parts.append('</section>')
    return "".join(parts)


def diag_html(d):
    """One-click diagnostic report section (roadmap item 3, step 1): the
    current node status, live alerts, recent events and a 24 h trend
    summary assembled into plain text the master can copy straight to
    Muse/Cue. diaglog2: the report now reads as a structured HTML view
    (section headings + per-line status bars, parsed from the report's
    own lines so it can never drift from the text); the plain text
    itself is untouched and stays in hidden readonly textareas as the
    copy/download source (copyDiag / diagDownload in JS). The
    <details> carries data-mid="diag" so replaceRegion() keeps its open
    state across 60 s frag refreshes."""
    rep = _diag_report(d)
    rep_abn = _diag_report_abnormal(d)
    if rep_abn is None:
        # diag20: 当前无异常机——开关禁用，不给一个点开是空的筛选
        toggle = ('<button type="button" class="diagbtn" id="diagAbnBtn" disabled'
                  ' onclick="toggleDiagAbn()">🔍 只看异常</button>'
                  '<span class="diagabn-note" id="diagAbnNote">当前无异常可筛</span>')
        alt_view = ""
        alt_ta = ""
    else:
        toggle = ('<button type="button" class="diagbtn" id="diagAbnBtn"'
                  ' onclick="toggleDiagAbn()">🔍 只看异常</button>'
                  '<span class="diagabn-note" id="diagAbnNote"></span>')
        alt_view = _diag_view_html(rep_abn, "diagViewAlt", hidden=True)
        alt_ta = (f'<textarea class="diagtext" id="diagTextAlt" readonly rows="18"'
                  f' hidden>{_esc(rep_abn)}</textarea>')
    return ('<section class="panel"><div class="ptitle">一键诊断报告</div>'
            '<div class="hint">当前集群状态、最近事件与 24 小时趋势摘要拼成的一份纯文本——'
            '复制就能发给 Muse / Cue 排查，不用再截图拼凑。报告随每次刷新重新生成。</div>'
            '<div class="diagctl"><button type="button" class="diagbtn" onclick="copyDiag()">复制报告</button>'
            '<button type="button" class="diagbtn" onclick="diagDownload()">⬇ 下载 .txt</button>'
            + toggle + '</div>'
            '<details data-mid="diag"><summary>查看诊断报告</summary>'
            + _diag_view_html(rep, "diagView") + alt_view
            + f'<textarea class="diagtext" id="diagText" readonly rows="18" hidden data-mode="full">{_esc(rep)}</textarea>'
            + alt_ta +
            '</details></section>')




CSS = """@layer components {

/* ================= 第 2 层 · 基础 ================= */
* { box-sizing:border-box; margin:0; padding:0; }
html { -webkit-text-size-adjust:100%; }
body { font-family:"Inter","PingFang SC","Microsoft YaHei","Noto Sans SC",system-ui,-apple-system,sans-serif; color:var(--ink); font-size:var(--fs-md); line-height:1.55; min-height:100vh; }
/* 背景质感（2026-12-06 12:05 主人令去绿）——顶部一道淡淡的墨色辉光
 * （.09）+ 全页 28px 点阵（墨色 4.5%，纸面颗粒，不抢数据）+ 顶部强调
 * 发丝线；标尺竖线 /
 * 蓝图网格 / HUD 网格 / 光斑仍不回归。 */
.bg { position:fixed; inset:0; z-index:-3; overflow:hidden; }
.bg::before { left:0; right:0; top:0; }
.bg::after {
  background-image:radial-gradient(rgba(var(--ink-rgb),.045) 1px, transparent 1.3px); background-size:28px 28px; }
.orb { display:none; }

/* ================= 第 3 层 · 布局骨架：App Shell =================
 * gen9 结构重组（借鉴：Vercel 顶栏导航 + Grafana 控制台 + Linear 分组导航
 * + Raycast 命令面板）——左轨整段删除：粘性顶栏 .topnav（品牌 + 视图 tabs
 * + 全局搜索 + 主题/刷新，同栏置顶，z-index 复用旧轨层级）；.app 不再
 * flex，.col 与轨宽边距删除，内容列放宽 1140→1280px；视图头行 .viewbar
 * 瘦身为视图名 + 新鲜度 + 自动刷新（搜索与主题/刷新已上顶栏）；侧轨状态
 * 卡改顶栏状态 pill（.navstat，≤1360px 隐藏）；导航是切视图，不是跳锚点，
 * 视图进地址栏 #/（见 JS setView）；手机端顶栏 tabs 隐藏、底部 9 视图横向
 * 滚动条接管导航（gen8 原样），搜索在顶栏内换行铺满。旧 .rail / .railnav /
 * .rgroup / .railfoot / .rail-toggle / .col 规则已整段删除；视图切换保状态
 * （见 JS setView + state.perView）。 */
.app { }
.maincol { min-width:0; display:flex; flex-direction:column; }
/* gen10: 左图标轨（Linear 式）——sticky 全高，图标+短标签纵排，分组横分隔线，
 * 激活态药丸底 + 左缘竖条；手机端整轨隐藏、底栏接管。 */
.iconrail { display:flex; flex-direction:column; align-items:stretch; }
.iconrail::-webkit-scrollbar { display:none; }
.iconrail .rlogo { flex:none; }
.iconrail button { position:relative; display:flex; border:none; background:transparent; cursor:pointer; font-family:inherit; }
.iconrail button .ni { display:grid; place-items:center; }
.iconrail button .ni svg { }
.iconrail button:hover { }
.iconrail button.on { }
.iconrail .rsep { flex:none; height:1px; }
.iconrail .bdg { top:4px; right:8px; font-size:12px; font-weight:800; border-radius:var(--r-md); padding:0 6px; line-height:16px; }
/* gen9: 视图头行瘦身——搜索与主题/刷新已上顶栏，头行只剩视图名 + 新鲜度 + 自动刷新。 */
.viewbar { display:flex; align-items:center; gap:var(--space-3); padding:2px 0 0; margin-bottom:var(--space-4); }
.viewbar .vtitle { font-size:var(--fs-lg); font-weight:800; letter-spacing:-.02em; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-width:0; }
.viewbar .fresh { margin-left:auto; display:flex; align-items:center; gap:10px; }
/* gen9: 粘性顶栏（Vercel 式）——品牌 + 视图 tabs + 搜索 + 主题/刷新同栏置顶；
 * tabs 文字式（图标只留底部栏），组间 1px 分隔线（监控/洞察/协作/资料），选中态
 * 下划线 + tint；搜索框 flex 收缩（窄屏仍可用）；状态 pill 只在 ≥1360px 显示。 */
.topnav { position:sticky; z-index:var(--z-topnav); display:flex; flex-direction:column; }
.cmdrow { display:flex; align-items:center; gap:18px; }
/* gen10: 视图栏并入顶栏第二层——标题/新鲜度/自动刷新滚动常驻，内容区不再重复占行。 */
.topnav .viewbar { padding:0 24px 10px; margin:0; }
.brand { display:flex; align-items:center; gap:10px; flex:none; }
.logo { width:38px; height:38px; border-radius:var(--r-md); display:grid; place-items:center; font-size:20px; flex:none;
  background:var(--accent); color:var(--on-accent); box-shadow:0 2px 10px rgba(var(--accent-rgb),.30); }
.brand .bt { font-size:17px; font-weight:700; letter-spacing:.02em; }
.brand .bs { font-size:12px; color:var(--dim); }
.topnav .gsearch { min-width:170px; }
.topnav .gsearch input { }
.topnav .gsearch .gclear { }
.topnav .navstat { flex:none; display:flex; align-items:center; gap:7px; white-space:nowrap; }
@media (max-width:1360px) { .topnav .navstat { display:none; } }
/* gen8 fix (same run): 主题切换 + 手动刷新放 viewbar 右端——gen9 起改放顶栏右端，
 * 桌面与手机两端都可见（顶栏常驻置顶），按钮回这里才算可达。 */
.railctl { display:flex; margin-left:0; }
.railctl .themebtn { flex:0 0 auto; min-width:44px; padding:8px 10px; }
.railctl .btn.primary { justify-content:center; white-space:nowrap; }
.views { min-width:0; }
.views > .view, .views > .viewbar, .views > footer { margin-left:auto; margin-right:auto; }
/* 视图显隐：一次只显示一个 .view（.on 由 setView 同步 data-view 与类名）。 */
.view { display:none; }
#viewRoot[data-view="overview"] #view-overview, #viewRoot[data-view="relay"] #view-relay,
#viewRoot[data-view="machines"] #view-machines, #viewRoot[data-view="tasks"] #view-tasks,
#viewRoot[data-view="activity"] #view-activity, #viewRoot[data-view="trends"] #view-trends,
#viewRoot[data-view="files"] #view-files { display:block; }
/* alertonce1: 同一异常只喊一次——总览的判断+已知晓在结论区「需要你处理」，
   横幅只在别的视图作哨兵出现，总览不再三处复读同一件事。 */
#viewRoot[data-view="overview"] #region-alerts { display:none; }
.vrow.vacked { color:var(--dim); }
.vrow.vdue { font-weight:700; }
.vrow.vacksel { justify-content:flex-end; }
/* 滑切入场：只有当前视图在动，其余 display:none，260ms 后摘类。 */
/* gen9: 侧轨折叠整段删除——没有侧轨可折叠（见第 3 层注释）。 */
/* 底部视图栏：只在手机端出现，桌面端 display:none。 */
.bottombar { display:none;
  height:calc(56px + env(safe-area-inset-bottom, 0px)); padding-bottom:env(safe-area-inset-bottom, 0px); -webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px); border-top:1px solid var(--line); }
/* gen8: 手机底栏改 9 视图横向滚动条（更多动作表删除）——每筹固定宽，可横滑翻完 9 个视图。 */
.bbar-btn { flex:0 0 auto; min-width:64px; display:flex; flex-direction:column; align-items:center; justify-content:center; gap:2px;
  background:transparent; border:none; color:var(--dim); font-size:12px; cursor:pointer; padding:6px 2px 4px; position:relative; }
.bbar-btn .ni { width:21px; height:21px; display:grid; place-items:center; }
.bbar-btn .ni svg { width:20px; height:20px; }
.bbar-btn.on { box-shadow:inset 0 2px 0 var(--accent); }
.bbar-btn .bdg { position:absolute; top:2px; right:calc(50% - 24px); background:var(--warn); color:var(--on-warn);
  font-size:12px; font-weight:800; border-radius:var(--r-md); padding:0 6px; line-height:16px; }

/* ================= 第 4 层 · 总览 Bento 网格驾驶舱 =================
 * 借鉴：Grafana dashboard 主副屏 + Linear 主页 bento + Notion 信息重组——
 * gen9 重排：Bento 改三行控制台——状态条置顶通栏，.b-row2（机器 / 质量
 * 两列，舰队健康一眼扫完）+ .b-row3（趋势 / 事件 / 待办三列，信号一眼
 * 扫完）；窄屏各回单列；点格子跳对应视图。 */
/* gen10: 总览改 Grafana 12 列仪表网格——状态通栏 12，机器 5 + 趋势 7 并排
 * （曲线拿到宽幅），质量/事件/待办各 4 收尾行；窄屏全回单列。 */
/* verdict1: 总览结论区——判断句打头，需要处理/最近变化双栏，数字瓷砖退后。 */
.verdict { border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:var(--r-md); padding:14px 16px; margin-bottom:14px; background:var(--glass); }
.verdict.v-warn { border-left-color:var(--warn); }
.verdict.v-bad { border-left-color:var(--bad); }
.vhead { font-size:20px; font-weight:800; letter-spacing:-.01em; line-height:1.35; }
.vsub { color:var(--dim); font-size:13px; margin-top:2px; }
.vcols { display:grid; grid-template-columns:1fr 1fr; gap:6px 22px; margin-top:12px; }
@media (max-width:720px) { .vcols { grid-template-columns:1fr; } }
.vlab { font-size:12px; font-weight:700; color:var(--dim); letter-spacing:.06em; margin-bottom:6px; }
.vrow { display:flex; gap:8px; align-items:baseline; font-size:13.5px; line-height:1.5; padding:3px 0; border-top:1px solid var(--line2); }
.vrow:first-of-type { border-top:none; }
.vtag { flex:none; font-size:12px; font-weight:800; border-radius:6px; padding:1px 6px; background:rgba(var(--warn-rgb),.18); color:var(--warn-soft); }
.vtag.crit { background:rgba(var(--bad-rgb),.18); color:var(--bad-soft); }
.vtag.wait { background:rgba(var(--accent-rgb),.12); color:var(--ink); }
.vtime { flex:none; white-space:nowrap; color:var(--dim); font-size:12px; font-variant-numeric:tabular-nums; }
.vempty { color:var(--dim); }
/* actloop1: 等拍板停滞行+最近闭环（无新颜色） */
.vprog { display:block; font-size:12px; color:var(--dim); line-height:1.45; }
.vstory { font-size:13.5px; line-height:1.55; padding:2px 0 6px; }
.vtag.done { background:rgba(var(--ok-rgb),.14); color:var(--ok-soft); }
/* waitfold1: 等拍板行一行摘要可展开，急的展开、不急的一行 */
.vwait > summary { cursor:pointer; list-style:none; }
.vwait > summary::-webkit-details-marker { display:none; }
.vwaitlab { color:var(--dim); font-size:12px; white-space:nowrap; }
.vwaitbody { font-size:13px; line-height:1.5; padding:2px 0 6px 42px; }
.vhandled { color:var(--dim); }
.nextprog { display:block; font-size:12px; color:var(--dim); line-height:1.45; }
/* anom1: 异常驱动一屏——五机状态带+质量一行是健康证明，异常格顶到结论下，
 * 其余证据折成一行；颜色沿用既有令牌，不新增色。 */
.ovstrip { border:1px solid var(--line); border-radius:var(--r-md); padding:10px 14px; margin-bottom:14px; background:var(--glass); }
.ovchips { display:flex; flex-wrap:wrap; gap:6px 16px; }
.ovmchip { display:inline-flex; flex:none; align-items:center; gap:6px; font-size:13px; font-weight:600; white-space:nowrap; }
.ovq { margin-top:7px; font-size:13px; color:var(--dim); line-height:1.5; }
.ovnext { border:1px solid var(--line); border-radius:var(--r-md); padding:10px 14px; margin-bottom:14px; background:var(--glass); font-size:13.5px; line-height:1.55; cursor:pointer; }
.ov-anom-h { font-size:13.5px; font-weight:700; color:var(--warn-soft); margin:2px 0 8px; }
.bento.ov-grid { margin-top:12px; }
details.evidence.ov-evidence { margin-top:0; }
.btile[data-anom="1"] { border-color:rgba(var(--warn-rgb),.55); }
.bento { display:grid; grid-template-columns:repeat(12,minmax(0,1fr)); gap:16px; margin-top:16px; align-items:start; }
.bento > * { min-width:0; }
.b-status { grid-column:span 12; }
.b-machines { grid-column:span 5; }
.b-trend { grid-column:span 7; }
.b-quality, .b-events, .b-tasks { grid-column:span 4; }
.btile { background:var(--glass); border:1px solid var(--line); border-radius:var(--radius);
  padding:20px; cursor:pointer; transition:border-color var(--motion-switch), box-shadow var(--motion-switch); min-width:0; box-shadow:var(--shadow-card); }
.btile:hover { border-color:rgba(var(--accent-rgb),.55); box-shadow:var(--shadow-pop); }
.btile:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.bt-h { display:flex; align-items:baseline; gap:8px; margin-bottom:10px; }
.bt-h h3 { font-size:14px; font-weight:700; }
.bt-h .go { margin-left:auto; color:var(--dim); font-size:12.5px; white-space:nowrap; }
/* gen7: 状态格通栏成状态条——四瓷砖在格内改四横排（Grafana 状态行），
 * 通栏 1140px 下每格约 265px 不再挤爆；2×2 的旧边框逻辑删除，边框由
 * 通用 .tile + .tile（左线）与 ≤1100px 媒体查询（2×2 回退）接管。 */
.b-status .tiles { grid-template-columns:repeat(4, 1fr); }
/* gen7: 视图内部行列重组——趋势视图两张时段热力图并排；行内文字与数据
 * 一字未改；≤1023px 各回单列。任务两栏已由 tasks6 改为分区 masonry。
 * heatpair1: 网格默认拉伸把左卡（流量，2 机）撑到与右卡（出口质量，
 * 4 目标）同高 607px，左卡内容底距卡底 210px 死空；改 align-items:start
 * 后每卡只按自身内容高，左卡缩到约 397px，死空出卡；右卡定对高不变，
 * 下一区位置不动；单列时本就各按内容高，无变化。 */
.trend-pair { display:grid; grid-template-columns:1fr 1fr; gap:16px; align-items:start; }
/* tasks6: 任务视图两栏失衡收尾——定时任务列 1780px、待办列 2038px，左列
 * 底下 258px 死空。改两组各成通栏分区、组内双列 masonry 自动配平
 * （columns:2 + break-inside:avoid），分组头改通栏分区题；卡片文字与
 * 数据一字未改；≤1023px 各回单列。 */
.tsec + .tsec { margin-top:18px; }
.tgrid { columns:2; column-gap:28px; }
.tgrid .trow { break-inside:avoid; margin:0 0 10px; }
.b-status .hier { margin-top:12px; }
.b-status .exportbar { margin-top:12px; }
.bm-row { display:flex; align-items:center; gap:9px; padding:7px 2px; border-top:1px solid var(--line2); font-size:13.5px; }
.bm-row:first-of-type { border-top:none; }
.bm-row .cname { font-size:14px; }
.bm-row .oneline { margin-left:auto; text-align:right; font-size:12.5px; color:var(--dim); }
/* shell1 fix: bento 行里的长名字（待办标题）省略号截断，状态徽章不被挤出格外 */
.btile .bm-row .cname { min-width:0; overflow:hidden; text-overflow:ellipsis; }
.btile .bm-row .oneline { flex-shrink:0; }
/* machines5: 五台机器格标题/副行重排——机器名独占一行不再截断，状态改副行缩进对齐名首；待办格仍走一行式 .oneline，不受影响。 */
/* todofirst1: 待办格等拍板行两行式——名字一行、等什么一行（长状态一行式会把名字挤没，同 machines5 教训）；普通行仍一行式。 */
.b-tasks .bm-row.bt-wait { display:block; padding:8px 2px; }
.b-tasks .bm-top { display:flex; align-items:center; gap:9px; }
.b-tasks .bm-top .cname { font-size:14px; font-weight:600; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.b-tasks .bm-sub { margin:3px 0 0 19px; font-size:12.5px; color:var(--dim); line-height:1.5; }
.b-machines .bm-row { display:block; padding:8px 2px; }
.b-machines .bm-top { display:flex; align-items:center; gap:9px; }
.b-machines .bm-top .cname { font-size:14px; font-weight:600; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.b-machines .bm-sub { margin:3px 0 0 19px; font-size:12.5px; color:var(--dim); line-height:1.5; }
.bq-grid { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
.bq-cell { border:1px solid var(--line); border-radius:var(--r-sm); padding:9px 11px; background:rgba(var(--ink-rgb),.02); }
.bq-cell .qn { font-size:12.5px; color:var(--dim); }
.bq-cell .qv { font-size:17px; font-weight:700; font-variant-numeric:tabular-nums; margin-top:1px; }
.bq-cell .qv small { font-size:12px; color:var(--dim); font-weight:600; }
.bq-note { color:var(--dim); font-size:12.5px; margin-top:9px; line-height:1.5; }
/* qualjudge1: 出口质量判断句——格顶总判断 + 每格与平常基线的对比小字。 */
.bq-verdict { font-size:13.5px; font-weight:600; line-height:1.5; margin:2px 0 9px; }
.bq-cell .qj { font-size:12px; color:var(--dim); line-height:1.45; margin-top:2px; }
.bq-cell .qj.qj-slow { color:var(--warn-soft); font-weight:600; }
.bq-cell .qj.qj-down { color:var(--bad-soft); font-weight:700; }
.bt-spark .spark { width:100%; height:auto; }
/* btrend1: 总览关键趋势格重做成 Grafana 统计面板——大数字当前值 +
 * 通高曲线 + 极值脚行；只作用于 .b-trend 格内，其余 Bento 格不动。
 * 借鉴 Grafana stat/time-series 面板：数字是标题、曲线填满面板。 */
.b-trend { display:flex; flex-direction:column; }
.b-trend .bt-h { margin-bottom:8px; }
.bt-big { display:flex; align-items:baseline; gap:10px; margin:2px 0 10px; }
.bt-big-v { font-size:34px; font-weight:700; font-variant-numeric:tabular-nums; line-height:1; }
.bt-big-l { color:var(--dim); font-size:12.5px; }
.b-trend .bt-spark { flex:1; display:flex; align-items:center; }
.bt-foot { color:var(--dim); font-size:12.5px; margin-top:10px; line-height:1.5; }
/* loadjudge1: 关键趋势忙不忙判断句——大数字下结论行，忙时琥珀、排队红。 */
.bt-load-verdict { font-size:13.5px; font-weight:600; line-height:1.5; margin:-4px 0 8px; }
.bt-load-verdict.lv-busy { color:var(--warn-soft); }
.bt-load-verdict.lv-over { color:var(--bad-soft); }
.b-trend .bt-empty { margin-top:auto; margin-bottom:auto; }
.be-row { display:flex; gap:9px; padding:7px 2px; border-top:1px solid var(--line2); font-size:13.5px; line-height:1.45; }
.be-row:first-of-type { border-top:none; }
.be-row .evtime { color:var(--dim); font-size:12.5px; white-space:nowrap; font-variant-numeric:tabular-nums; }
.bt-empty { color:var(--dim); font-size:13px; line-height:1.55; }

/* ================= 第 5 层 · 组件 =================
 * gen2 / topo3 / relay2 时代的组件规则原样承接（卡片、瓷砖、拓扑、
 * 图表、事件、日志、简报、传话筒……）：换的是骨架不是皮，组件视觉
 * 语言不动；下层是视图层与响应式，旧的平铺骨架规则已全部删除。 */
/* ================= 第 1 层 · 设计令牌 =================
 * gen6 视觉体系第六代的令牌层（森林苔藓风 Forest Moss 的取值已于
 * 2026-12-06 12:05 按主人令去绿：浅底纯白 var(--c-fff) / 深底近黑 var(--c-0a0a0a)、
 * 强调改墨色、图表改单色灰 + 蜂蜜 / 树皮；语义 ok 绿是状态色、未动）；
 * shell1 的间距 / 字阶 /
 * 圆角档 / 层级 / 壳尺寸 token 体系保留，只换取值。 */
:root { --ink:#EDEDED; --dim:#A3A3A3; --dim2:#737373; --glass:rgba(255,255,255,.04); --glass2:rgba(255,255,255,.07);
  --line:rgba(255,255,255,.13); --line2:rgba(255,255,255,.07); --evrail:rgba(255,255,255,.30); --ok:#4ADE80; --bad:#F87171; --warn:#FBBF24;
  --accent:var(--c-f5f5f5); --accent2:var(--c-e9b44c); --radius:14px; --ease:cubic-bezier(.22,1,.36,1);
  --surface-hi:rgba(255,255,255,.08); --cyan:var(--accent); --magenta:var(--accent2);
  --mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
  --serif:Georgia,"Times New Roman","Songti SC","STSong",serif;
  /* shell1: 令牌层补齐——间距 4pt 标尺 / 字阶 / 圆角档 / 层级 z / 壳尺寸。
   * 旧 token 全部保留（组件层仍在引用），新壳/新视图只用新 token 写尺寸。 */
  --bg:var(--c-0a0a0a); --surface:var(--c-111111); --card:#141414; --border:#262626;
  --space-1:4px; --space-2:8px; --space-3:12px; --space-4:16px; --space-5:24px; --space-6:32px;
  --fs-xs:11px; --fs-sm:12px; --fs-md:14px; --fs-lg:20px; --fs-2xl:36px;
  --r-sm:10px; --r-md:14px; --r-lg:18px; --r-pill:999px;
  --z-topnav:30; --z-bottombar:40; --z-toast:60;
  --topnav-h:104px;
  /* shell2: 主题切换新增令牌——--*-rgb 三元组供 rgba(var(--X-rgb),alpha)
   * 用（带透明度的 tint 按主题换底色）；--on-* 是强调/状态底上的文字色；
   * --*-soft 是深色底上的浅 tint 文字（浅色底上改深色字）；--text 补齐
   * 旧版漏定义（.tgroup/.trow .st 引用了未定义的 --text，靠继承兜底）。 */
  --text:var(--ink);
  --on-accent:var(--c-0a0a0a); --on-accent-rgb:10,10,10; --on-warn:var(--c-111111);
  --on-tint:var(--c-f5f5f5); --on-fail:var(--c-fff); --switch-knob:var(--c-0a0a0a);
  --accent-hi:var(--c-fff); --accent-soft:#E5E5E5; --accent-soft2:var(--c-f5f5f5);
  --ok-soft:#86EFAC; --bad-soft:#FCA5A5; --bad-softer:#FECACA;
  --warn-soft:#FDE68A; --warn-mid:#FCD34D; --mut:#737373; --muse:var(--c-f5f5f5); --xiaofeiyu:#F9A8D4;
  --ink-soft:#D4D4D4; --ink-softer:#EDEDED;
  --toast-bg:var(--c-f5f5f5); --toast-fg:var(--c-0a0a0a);
  --lv4-bg:rgba(245,245,245,.85); --fail-bg:#F87171;
  --accent-rgb:245,245,245; --ok-rgb:74,222,128; --bad-rgb:248,113,113;
  --warn-rgb:251,191,36; --xiaofeiyu-rgb:249,168,212; --dim-rgb:163,163,163; --ink-rgb:237,237,237;
  --bg-rgb:10,10,10; --surface-rgb:17,17,17; --surface2-rgb:20,20,20;
  /* 图表五色谱（单色灰 + 蜂蜜 / 树皮；2026-12-06 12:05 主人令去绿）+ 柔和阴影。 */
  --c1:var(--c-f5f5f5); --c2:#A3A3A3; --c3:#D4D4D4; --c4:var(--c-e9b44c); --c5:#C08A5E;
  --c1-rgb:245,245,245; --c2-rgb:163,163,163; --c3-rgb:212,212,212; --c4-rgb:233,180,76; --c5-rgb:192,138,94;
  --shadow-card:0 1px 2px rgba(0,0,0,.35);
  --shadow-pop:0 12px 32px -8px rgba(0,0,0,.65); }

/* 浅色令牌（2026-12-06 12:05 主人令去绿）——纯白底 var(--c-fff) / 近白面 /
 * 中灰边框 / 墨色字；强调色改墨色 var(--c-111111)（白字 AA 通过）；状态色
 * （绿 #2E7D32 / 红 var(--c-c0392b) / 琥珀 var(--c-b45309)）是语义色、未动。深色令牌
 * （:root）同步改近黑 var(--c-0a0a0a)。
 * 默认浅色：服务端渲染 <html data-theme="light">，无持久化记录时首次打开
 * 即浅色；head 内联脚本只在存过深色时才改写。 */
[data-theme="light"] { --ink:var(--c-111111); --dim:#666666; --dim2:#8A8A8A; --glass2:rgba(0,0,0,.06); --evrail:rgba(0,0,0,.30); --ok:#2E7D32; --bad:var(--c-c0392b); --warn:var(--c-b45309);
  --surface-hi:rgba(0,0,0,.05);
  --text:var(--ink); --on-accent-rgb:255,255,255; --on-warn:var(--c-fff);
  --on-tint:var(--c-111111); --on-fail:var(--c-fff); --switch-knob:var(--c-fff);
  --accent-hi:var(--c-000);
  --ok-soft:#1B5E20; --bad-soft:#7B241C; --bad-softer:#641E16;
  --warn-soft:#92400E; --warn-mid:var(--c-b45309); --mut:#8A8A8A; --muse:var(--c-111111); --xiaofeiyu:#BE185D;
  --ink-soft:#404040; --ink-softer:var(--c-111111);
  --toast-bg:var(--c-111111); --toast-fg:var(--c-fff);
  --lv4-bg:var(--c-111111); --fail-bg:var(--c-c0392b); --ok-rgb:46,125,50; --bad-rgb:192,57,43;
  --warn-rgb:180,83,9; --xiaofeiyu-rgb:190,24,93; --dim-rgb:102,102,102; --ink-rgb:17,17,17;
  --shadow-card:0 1px 3px rgba(0,0,0,.08);
  --shadow-pop:0 12px 32px -8px rgba(0,0,0,.18); }
/* gen2: 极光球已删（见 .bg 注释）。 */
/* gen2: 漂移光斑已删（见 .bg 注释）。 */
.fresh { margin-left:auto; display:flex; align-items:center; gap:8px; flex:none; }
.pill { font-size:12.5px; color:var(--dim); border:1px solid var(--line); background:var(--glass);
  border-radius:var(--r-pill); padding:6px 11px; display:flex; align-items:center; gap:7px; white-space:nowrap; }
.pill .pulse { width:8px; height:8px; border-radius:50%; background:var(--ok); flex:none; }
.pill.stale { color:var(--on-warn); background:var(--warn); border-color:transparent; font-weight:600; }
.pill.stale .pulse { background:var(--on-warn); }
.btn { cursor:pointer; font-size:14px; min-height:40px; padding:8px 16px; color:var(--ink); border:1px solid var(--line); transition:all var(--motion-micro); user-select:none;
  display:inline-flex; align-items:center; gap:6px; }
.btn:active { transform:scale(.98); }
.btn:hover { border-color:rgba(var(--ink-rgb),.40); background:var(--surface-hi); }
.btn.primary:hover { border-color:transparent; }
.btn.primary { border-color:transparent; font-weight:700; }
.btn.spin .ric { display:inline-block; animation:spin 0.9s linear infinite; }
/* shell2: 顶栏主题切换按钮——图标按钮，与搜索/刷新同排；只换图标（🌙/☀️），不换文字。 */
.themebtn { min-width:40px; padding:8px 11px; font-size:17px; justify-content:center; }
.exportbar { display:flex; align-items:center; gap:12px; margin:14px 0 4px; flex-wrap:wrap; }
.exportnote { color:var(--dim); font-size:13px; text-wrap:balance; }
/* ---------- 节点依赖关系拓扑图 topo3（2026-12-04 13:44，gen2 体系内整区重做） ----------
 * 总览区一张静态拓扑：入口机居中连四机、出口机再连外网四目标；
 * Linear 式克制表达：节点/目标改中性深色卡 + 1px 发丝边，状态只由角落小圆点
 * 编码（正常绿/掉线红/需注意琥珀/未知灰），通边改 1.5px 淡绿（.45 不透明度），
 * 断边仍锐利红 1.5px，未知虚线灰；悬停描边改强调紫。 */
.topowrap { overflow-x:auto; margin-top:8px; }
.topo { display:block; min-width:640px; width:100%; height:auto; }
.topo .tnode { cursor:pointer; }
.topo .tnode rect { }
.topo .tnode .tn-name { fill:var(--ink); font-size:13px; font-weight:700; }
.topo .tnode .tn-sub { fill:var(--dim); font-size:12px; }
.topo .tnode .tn-dot { fill:var(--mut); }
.topo .tn-ok .tn-dot { fill:var(--ok); }
.topo .tn-bad .tn-dot { fill:var(--bad); }
.topo .tn-warn .tn-dot { fill:var(--warn); }
.topo .tnode.ttarget { cursor:default; }
.topo .tnode.ttarget text { fill:var(--ink); font-size:12px; }
.topo .ttarget.te-ok .tn-dot { fill:var(--ok); }
.topo .ttarget.te-bad .tn-dot { fill:var(--bad); }
.topo .ttarget.te-unknown .tn-dot { fill:var(--mut); }
.topo .tnode:hover rect { }
.topo .te-ok { stroke:var(--ok); stroke-opacity:.45; stroke-width:1.5; }
.topo .te-bad { stroke:var(--bad); stroke-width:1.5; }
.topo .te-unknown { stroke:var(--mut); stroke-width:1.5; stroke-dasharray:4 4; }
.topo .te-pause { stroke:var(--mut); stroke-width:1.5; stroke-dasharray:4 4; opacity:.75; }
.topo .telabel { fill:var(--dim); font-size:12px; paint-order:stroke; stroke-width:3px; }
.topolegend { display:flex; gap:16px; align-items:center; flex-wrap:wrap; color:var(--dim); font-size:12.5px; margin-top:6px; }
.topolegend i { display:inline-block; width:22px; height:3px; border-radius:var(--r-md); vertical-align:middle; margin-right:6px; }
.topolegend i.lg-ok { background:rgba(var(--ok-rgb),.45); }
.topolegend i.lg-bad { background:var(--bad); }
.topolegend i.lg-unknown { background:var(--mut); }
.topolegend i.lg-pause { background:repeating-linear-gradient(90deg, var(--mut) 0 4px, transparent 4px 8px); }
.topolegend .toponote { margin-left:auto; }
/* topo2: 窄屏纵向拓扑——桌面只显示 SVG，≤560px 只显示纵向 HTML 版（规则在下方的 560px 媒体查询里） */
.topomob { display:none; }
@keyframes spin { to { transform:rotate(360deg); } }
.switch { display:inline-flex; align-items:center; gap:7px; font-size:12.5px; color:var(--dim); cursor:pointer; user-select:none; }
.switch input { display:none; }
.switch .tr { width:36px; height:20px; border-radius:var(--r-md); background:rgba(var(--dim-rgb),.3); position:relative; flex:none; }
.switch .tr::after { content:""; position:absolute; width:16px; height:16px; border-radius:var(--r-md); background:var(--switch-knob); top:2px; left:2px; }
.switch input:checked + .tr { background:var(--ok); }
.switch input:checked + .tr::after { left:18px; }
/* ---------- tiles ---------- */
/* gen2: 四格统计卡改成一条统一的主角指标带（Linear 式 metrics strip）——
 * 四格共用一个带边框的容器、格间只用 1px 发丝分隔，不再是四张各自带圆角/
 * 阴影/渐变的独立卡片；首屏一眼定格集群总状态。 */
.tiles { display:grid; grid-template-columns:repeat(4,1fr); gap:0; margin-top:6px;
  background:var(--glass); border:1px solid var(--line); border-radius:var(--radius); box-shadow:var(--shadow-card); overflow:hidden; }
.tile { background:transparent; border:none;
  border-radius:0; padding:18px; display:flex; gap:13px; align-items:flex-start;
  box-shadow:none; }
.tile + .tile { border-left:1px solid var(--line); }
.tic { width:46px; height:46px; border-radius:var(--r-md); flex:none; display:grid; place-items:center;
  /* topstrip3: 四卡图标改统一青色玻璃圆盘——颜色只编码状态（h-bad 红 / h-warn 琥珀），
     不再用四枚糖果渐变当装饰，与全页青色科幻体系一致。 */
  background:rgba(var(--accent-rgb),.10); border:1px solid rgba(var(--accent-rgb),.30); color:var(--accent-soft); }
.tic svg { width:23px; height:23px; }
.tbig { font-size:var(--fs-2xl); font-weight:700; line-height:1.1; letter-spacing:-.01em; font-variant-numeric:tabular-nums; }
.kv b, .fbcell b, .oneline, .pill, .tsmall { font-variant-numeric:tabular-nums; }
.tsmall { font-size:13.5px; color:var(--dim); font-weight:600; }
.tlabel { color:var(--dim); margin-top:2px; }
.tsub { font-size:12px; color:var(--dim); margin-top:4px; line-height:1.45; }
.hier { margin:13px 0 2px; display:flex; align-items:center; gap:6px; flex-wrap:wrap; font-size:12.5px; }
.hier .node { background:var(--glass); border:1px solid var(--line); border-radius:var(--r-md); padding:6px 12px; }
.hier .boss { border-color:rgba(var(--warn-rgb),.5); }
.hier .arrow { }
/* hierbar2: 层级链加「指挥链」标签——这串药丸之前没有名字，飘在四卡与导出条之间像一句没说完的话；
 * 标签用与 .tlabel 同款的 mono 小字 + 右竖线，与链分开。 */
.hierlabel { color:var(--dim); font-family:var(--mono); font-size:12px; letter-spacing:2px; white-space:nowrap;
  border-right:1px solid var(--line); padding-right:10px; margin-right:2px; }
/* ---------- machine cards ---------- */
/* gen9: 节点视图主从详情（master-detail）——左列机器列表（5 行紧凑条，点行切
 * 详情，nodecard1 的两行式行头原样保留：名字行 + 状态行）+ 右侧详情窗（选中
 * 机器的完整状态，仍是 cards3 的左/底/右三分区）；选中行与详情窗同状态色；
 * 列表 sticky 在顶栏下方，窄屏上下叠。旧 .grid 三列卡片网格与 machgrid1
 * 孤儿规则随之删除——没有网格就没有孤儿行。 */
.md { display:grid; grid-template-columns:300px minmax(0,1fr); gap:16px; margin-top:16px; align-items:start; }
.md-list { display:flex; flex-direction:column; gap:8px; position:sticky; top:calc(var(--topnav-h) + 16px); }
.md-row { display:flex; align-items:center; flex-wrap:wrap; gap:9px; row-gap:4px; width:100%;
  text-align:left; cursor:pointer; background:var(--glass); border:1px solid var(--line); border-radius:var(--radius);
  color:var(--ink); font-family:inherit; box-shadow:var(--shadow-card); }
.md-row:hover { border-color:rgba(var(--ink-rgb),.18); }
.md-row.on { border-color:rgba(var(--accent-rgb),.55); }
.md-row.st-bad.on { border-color:rgba(var(--bad-rgb),.55); }
.md-row.st-warn.on { border-color:rgba(var(--warn-rgb),.55); }
.md-detail { min-width:0; }
.md-pane { display:none; background:var(--glass); border:1px solid var(--line);
  border-radius:var(--radius); overflow:hidden; box-shadow:var(--shadow-card);
  position:relative; transition:border-color var(--motion-switch); }
.md-pane.on { display:block; }
.md-pane:hover { border-color:rgba(var(--ink-rgb),.18); }
.md-pane::before { content:""; position:absolute; top:0; left:0; right:0; height:2px;
  background:transparent; opacity:.8; pointer-events:none; }
.md-phead { display:flex; align-items:center; flex-wrap:wrap; gap:9px; padding:15px 16px; }
.md-phead .oneline { margin-left:auto; text-align:right; }
/* drill1: 机器钻取区——详情窗底部「这台机器的全部」：最近事件内嵌 + 跳已筛选视图 */
.md-drill { margin-top:14px; padding-top:12px; border-top:1px dashed var(--line); }
.drill-head { display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px; }
.drill-title { font-size:13.5px; font-weight:700; }
.drill-jumps { margin-left:auto; display:flex; gap:6px; flex-wrap:wrap; }
.drill-btn { font:inherit; font-size:12px; color:var(--ink); background:var(--glass);
  border:1px solid var(--line); border-radius:var(--r-pill); padding:4px 11px; cursor:pointer; }
.drill-btn:hover { border-color:rgba(var(--accent-rgb),.55); }
.drill-ev { display:flex; gap:10px; font-size:12.5px; line-height:1.55; padding:3px 0; }
.drill-t { color:var(--dim); flex:none; font-variant-numeric:tabular-nums; }
.drill-x { color:var(--dim); }
.drill-none { color:var(--dim); }
.drill-log { font-size:12.5px; color:var(--dim); margin-top:6px; }
/* gen9: 旧 .card 规则整段删除——卡片本体改 .md-pane（上见 .md 段），行头改
 * .md-row（按钮，非 details summary）。 */
.dot { width:10px; height:10px; border-radius:50%; background:var(--mut); flex:none; }
.dot.ok { background:var(--ok); box-shadow:0 0 8px rgba(var(--ok-rgb),.55); }
.dot.bad { background:var(--bad); box-shadow:0 0 8px rgba(var(--bad-rgb),.55); }
.dot.warn { background:var(--warn); box-shadow:0 0 8px rgba(var(--warn-rgb),.55); }
.cname { font-size:16px; font-weight:700; white-space:nowrap; }
.oneline { margin-left:auto; text-align:right; font-size:12.5px; color:var(--dim); line-height:1.45; text-wrap:pretty; }
.chev { color:var(--dim); transition:transform var(--motion-switch); flex:none; font-size:13px; }
/* nodecard1: 列表行头两行式——名字行（圆点+名字+›）与状态行（oneline）分开，
 * 状态行独占整行宽度，标题再也不会在「运行 2 天 22 小/时」这种地方断成孤字；
 * 原先只在 ≤560px 才有的重排现在是全宽度的基本布局；gen9 起行头是 .md-row。 */
.md-row .oneline { display:block; order:3; flex-basis:100%; margin:0; text-align:left; }
.md-row .chev { margin-left:auto; }
.cbody { position:relative; padding:2px 16px 15px; border-top:1px solid var(--line); overflow:hidden; }
.cinner { position:relative; max-width:100%; }
.md-pane[data-mid="bingkuai"] .cinner { max-width:100%; }
.role { color:var(--dim); font-size:12.5px; margin:10px 0 6px; }
.dayline { color:var(--dim); font-size:12.5px; margin:12px 0 2px; padding-top:9px; border-top:1px dashed var(--line); }
.spark7 { color:var(--dim); font-size:12.5px; margin:12px 0 2px; padding-top:9px; border-top:1px dashed var(--line); }
.spark7 .cap { margin-bottom:5px; }
.wkspark { color:var(--dim); font-size:12.5px; margin:6px 0 2px; }
.wkspark .cap { margin-bottom:4px; }
/* wkempty1（大胆重做第十五批）：每周简报空态火花线——采样不足/暂无采样/
 * 暂无数据时不再只剩一行纯文字，改与真实 560×72 火花线同几何的空态占位：
 * 同款 cap 行 + 与 SVG 同宽高比（560/96）的虚线框，框内只写原因、不画假曲线；
 * 五张卡在桌面与手机两端都对齐。 */
.wkemptybox { aspect-ratio:560/96; width:100%; display:flex; align-items:center; justify-content:center; border:1px dashed var(--line); border-radius:var(--r-md); background:rgba(var(--dim-rgb),.05); color:var(--dim); font-size:12px; line-height:1.5; text-align:center; padding:0 10px; box-sizing:border-box; }
.kv { display:flex; justify-content:space-between; gap:10px; font-size:13.5px; padding:3px 0; color:var(--dim); }
.kv b { color:var(--ink); font-weight:600; text-align:right; }
.bar { height:7px; border-radius:var(--r-md); background:rgba(var(--dim-rgb),.18); overflow:hidden; margin:2px 0 8px; }
.bar i { display:block; height:100%; border-radius:var(--r-md); background:var(--ok); transition:width calc(var(--motion-page-ms) * 2.8); }
.bar.hot i { background:linear-gradient(90deg,var(--warn),var(--bad)); }
.chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:9px; }
.chip { font-size:12px; padding:4px 10px; border-radius:var(--r-pill); border:1px solid var(--line); color:var(--dim); }
.chip.ok { color:var(--ok-soft); background:rgba(var(--ok-rgb),.13); border:1px solid rgba(var(--ok-rgb),.24); font-weight:500; }
.chip.bad { color:var(--bad-soft); background:rgba(var(--bad-rgb),.13); border:1px solid rgba(var(--bad-rgb),.25); font-weight:500; }
/* cards3: 节点卡片整块重做——展开的卡片占满整行成通栏详情面板（收起
 * 的仍在三列网格里排），展开态内部分两栏：左栏当前状态（kv + 内存/
 * 磁盘条），右栏 7 天走势 + 24 小时小结；服务/端口芯片组沉到底部通栏，
 * 服务实心丸、端口虚线框，各带小标题；卡片顶线按状态着色（正常青→
 * 绿/红/琥珀）；kv 行加细分隔线，读着像参数表。窄屏（<720px）退回
 * 单列，DOM 顺序与改前一致（状态 → 芯片 → 走势）。 */
.md-pane.st-ok::before { background:linear-gradient(90deg, transparent, rgba(var(--ok-rgb),.6), transparent); }
.md-pane.st-bad::before { background:linear-gradient(90deg, transparent, rgba(var(--bad-rgb),.65), transparent); }
.md-pane.st-warn::before { background:linear-gradient(90deg, transparent, rgba(var(--warn-rgb),.6), transparent); }
.clabel { font-size:12px; letter-spacing:2px; color:var(--dim); margin:12px 0 2px; }
.cfoot:empty { display:none; }
.cgroup { margin-top:2px; }
.cgroup .chips { margin-top:2px; }
.chips.ports .chip { border-style:dashed; background:transparent; }
.md-pane .kv { padding:6px 0; border-bottom:1px solid rgba(var(--dim-rgb),.10); }
@media (min-width:720px) {
  .md-pane.on .cinner { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); column-gap:28px; }
  .md-pane.on .cleft, .md-pane.on .cright, .md-pane.on .cfoot { min-width:0; }
  .md-pane.on .cleft { grid-column:1; grid-row:1; }
  .md-pane.on .cright { grid-column:2; grid-row:1; }
  .md-pane.on .cright .spark7 { margin-top:2px; padding-top:0; border-top:0; }
  .md-pane.on .cfoot:not(:empty) { grid-column:1 / -1; grid-row:2; border-top:1px dashed var(--line); margin-top:12px; padding-top:10px; display:flex; flex-wrap:wrap; gap:8px 32px; }
  .md-pane.on .cfoot .cgroup { margin-top:0; }
  .md-pane.on .cfoot .clabel { margin-top:0; }
  .md-pane.on .spark7 .spark { height:64px; }
}
/* ---------- panels (relay/tasks) ---------- */
section.panel { margin-top:16px; background:var(--glass);
  border:1px solid var(--line); border-radius:var(--radius); padding:22px; box-shadow:var(--shadow-card); }
section.panel h2 { font-size:16px; font-weight:800; margin-bottom:3px; }
.hint { color:var(--dim); font-size:var(--fs-sm); margin-bottom:10px; line-height:1.55; }
.hint.warn { color:var(--bad-soft); }
.hrange { display:inline-flex; gap:6px; margin-left:8px; vertical-align:middle; }
.hrange button { cursor:pointer; font-size:12px; padding:4px 11px; border-radius:var(--r-pill); color:var(--dim); background:var(--glass); border:1px solid var(--line); }
.hrange button.on { color:var(--on-tint); font-weight:700; background:rgba(var(--accent-rgb),.20); border-color:rgba(var(--accent-rgb),.45); }
.hctl { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin:6px 0 10px; }
.hmetric { display:inline-flex; gap:6px; flex-wrap:wrap; }
.hmetric button { cursor:pointer; font-size:12px; padding:4px 11px; border-radius:var(--r-pill); color:var(--dim); background:var(--glass); border:1px solid var(--line); }
.hmetric button.on { color:var(--on-tint); font-weight:700; background:rgba(var(--accent-rgb),.20); border-color:rgba(var(--accent-rgb),.45); }
.hexp { cursor:pointer; font-size:12px; padding:4px 12px; border-radius:var(--r-md); color:var(--ink); background:rgba(var(--ok-rgb),.14); border:1px solid rgba(var(--ok-rgb),.35); }
/* ovlay1: 叠加对比开关（按下态）+ 叠加图例（色点 + 机名 + 现在/最高） */
.hovl { cursor:pointer; font-size:12px; padding:4px 12px; border-radius:var(--r-md); color:var(--ink); background:rgba(var(--accent-rgb),.14); border:1px solid rgba(var(--accent-rgb),.35); }
.hovl.on { background:rgba(var(--accent-rgb),.38); border-color:rgba(var(--accent-rgb),.8); font-weight:700; }
.ovlegend { margin-top:8px; display:flex; flex-direction:column; gap:4px; }
.ovrow { display:flex; align-items:center; gap:8px; font-size:12.5px; color:var(--dim); }
.ovchip { flex:none; width:10px; height:10px; border-radius:50%; }
.ovname { flex:none; }
.ovval { margin-left:auto; font-variant-numeric:tabular-nums; text-align:right; min-width:0; } /* ovspike1: spike judgement wraps */
.diagctl { display:flex; gap:8px; flex-wrap:wrap; margin:6px 0 10px; }
.diagbtn { cursor:pointer; font-size:12px; padding:4px 12px; border-radius:var(--r-md); color:var(--ink); background:rgba(var(--accent-rgb),.14); border:1px solid rgba(var(--accent-rgb),.35); }
/* diag20: 只看异常开关的按下态与禁用态 + 状态小字 */
.diagbtn.on { background:rgba(var(--accent-rgb),.38); border-color:rgba(var(--accent-rgb),.8); font-weight:700; }
.diagbtn:disabled { opacity:.45; cursor:default; }
.diagabn-note { align-self:center; font-size:12px; color:var(--dim); }
textarea.diagtext { width:100%; min-height:280px; resize:vertical; border-radius:var(--r-md); border:1px solid var(--line); background:rgba(var(--surface-rgb),.6); color:var(--ink); font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace; font-size:12.5px; line-height:1.6; padding:12px 14px; }
/* diaglog2: 诊断报告的结构化阅读视图——章节标题 + 每行左侧状态色条，
 * 替代一整块等宽纯文本 textarea；框体与原 textarea 同高（max-height
 * 420px 内滚），卡片占位不变。复制/下载仍读隐藏的 textarea，文本一字未动。 */
.diagview { border:1px solid var(--line); border-radius:var(--r-md); background:rgba(var(--surface-rgb),.6); padding:12px 14px; max-height:420px; overflow:auto; }
.diagview .dvhead { font-size:12.5px; color:var(--dim); padding-bottom:8px; border-bottom:1px solid var(--line2); }
.diagview h3 { font-size:13px; font-weight:800; color:var(--accent); letter-spacing:1px; margin:14px 0 5px; }
.diagview h3:first-of-type { margin-top:10px; }
.dvrow { font-size:13px; line-height:1.55; padding:4px 0 4px 10px; border-left:3px solid transparent; border-radius:0 6px 6px 0; word-break:break-word; text-wrap:pretty; }
.dvrow.ok { border-left-color:rgba(var(--ok-rgb),.55); }
.dvrow.bad { border-left-color:var(--bad); background:rgba(var(--bad-rgb),.08); }
.dvrow.warn { border-left-color:var(--warn); background:rgba(var(--warn-rgb),.06); }
.dvrow.info { border-left-color:rgba(var(--accent-rgb),.45); }
.dvrow.sub { margin-left:16px; color:var(--dim); font-size:12.5px; }
.dvfoot { margin-top:10px; padding-top:8px; border-top:1px solid var(--line2); font-size:12px; color:var(--dim2); }
details[data-mid="diag"] summary { cursor:pointer; color:var(--dim); font-size:13px; margin-bottom:8px; }
/* ---------- 服务日志摘要（log1，路线图第 4 项第 1 步） ---------- */
.logsvc { margin-top:10px; border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); overflow:hidden; }
.logsvc summary { cursor:pointer; padding:10px 13px; font-size:13.5px; font-weight:700; list-style:none; }
.logsvc summary::-webkit-details-marker { display:none; }
.logsvc summary:hover { background:rgba(var(--accent-rgb),.06); }
/* diaglog2: 服务行三栏——服务名 / 状态徽标 / 操作钉右；徽标是带底色的
 * pill（正常绿 / 有报错红 / 读不到灰），重启按钮与不可重启说明钉右端。
 * 原生三角标记已关掉（块级 flex 子元素会把它顶到单独一行），行内
 * chevron 代替，展开时转 90°。 */
.logsum { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
.logchev { flex:none; color:var(--dim); transition:transform var(--motion-micro); }
.logsvc[open] .logchev { transform:rotate(90deg); }
.logname { flex:none; }
.logstat { flex:0 1 auto; min-width:0; font-size:12.5px; font-weight:700; padding:2px 10px; border-radius:var(--r-md); }
.logstat.st-ok { color:var(--ok-soft); background:rgba(var(--ok-rgb),.12); }
.logstat.st-warn { color:var(--bad-soft); background:rgba(var(--bad-rgb),.14); }
.logstat.st-unk { color:var(--dim); background:rgba(var(--dim-rgb),.14); }
.logact { margin-left:auto; flex:none; display:flex; align-items:center; gap:8px; }
.logact .svcbtn, .logact .svcnote, .logact .svcmsg { margin-left:0; }
/* svcrestart1：日志区 ↻ 重启按钮 + 结果提示 + sing-box 不可重启说明 */
.svcbtn { margin-left:8px; padding:3px 10px; font-size:12.5px; font-weight:700; color:var(--cyan); background:transparent; border:1px solid var(--cyan); border-radius:var(--r-md); cursor:pointer; vertical-align:1px; }
.svcbtn:hover { background:rgba(var(--accent-rgb),.12); }
.svcbtn:disabled { opacity:.55; cursor:wait; }
.svcmsg { margin-left:8px; font-size:12.5px; font-weight:400; color:var(--dim); }
.svcnote { margin-left:8px; font-size:12.5px; font-weight:400; color:var(--dim); }
.lognote { padding:2px 13px 12px; color:var(--dim); font-size:13px; line-height:1.55; }
.loglist { padding:4px 13px 12px; display:flex; flex-direction:column; gap:6px; }
.logline { display:flex; gap:9px; font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace; font-size:12px; line-height:1.5; color:var(--dim); background:rgba(var(--bad-rgb),.06); border-left:3px solid var(--bad); border-radius:var(--r-md); padding:7px 10px; word-break:break-word; }
/* logs3: 服务日志整区重做——状态总览行 + 瓦片网格 + 副行 */
.logov { display:flex; align-items:center; gap:8px; margin-top:10px; padding:10px 13px; font-size:13.5px; font-weight:700; border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); }
.logov-dot { flex:none; width:8px; height:8px; border-radius:50%; background:var(--ok); }
.logov-warn .logov-dot { background:var(--bad); }
.logov-unk .logov-dot { background:var(--dim); }
/* loglist1: 服务日志摘要改单列通栏——旧 2 列网格会把行高拉齐到最矮的展开卡，
 * 同行健康卡被撑出约 320px 死空；单列后每卡只按自身内容高，报错行得全宽。
 * 手机端本就是 1 列，视觉不变。 */
.loggrid { display:flex; flex-direction:column; gap:10px; margin-top:10px; }
.loggrid .logsvc { margin-top:0; }
/* logmas1: 服务日志桌面双列砌体——单列通栏时四张服务卡右侧约 55% 死空；
 * ≥1024px 改 columns:2 砌体（evgrid1/tasks6 先例），卡不拆、按自身高度排，
 * 一卡展开不拉齐同行健康卡（loglist1 网格死空的教训）；<1024px 与改前一致。 */
@media (min-width:1024px) {
  .loggrid { display:block; columns:2; column-gap:14px; }
  .loggrid .logsvc { break-inside:avoid; margin:0 0 10px; }
}
.logsub { display:block; margin-top:5px; padding-left:19px; color:var(--dim); font-size:12.5px; font-weight:400; line-height:1.5; }
.logtime { color:var(--bad); font-weight:700; white-space:nowrap; flex:none; }
.logtext { min-width:0; }
/* tasks3: 任务调度区整块重做——行改三行分层（标题行/描述行/状态行）；状态句不再是
 * flex:none 的整句大药丸（手机上 600px+ 宽、把整页撑到 819px、名字与描述被挤到每行
 * 一个字），改回带状态圆点的正文行、自由换行；分组头加数量徽标 */
.tgroup { font-size:14px; color:var(--text); font-weight:700; margin:16px 0 4px; display:flex; align-items:center; gap:8px; }
.tcount { font-size:12px; font-weight:700; color:var(--dim); background:rgba(var(--dim-rgb),.14); border-radius:var(--r-md); padding:2px 8px; }
.trow { display:flex; gap:10px; align-items:flex-start; border:1px solid var(--line); border-radius:var(--r-md); margin:8px 0; }
.trow .ic { font-size:18px; flex:none; margin-top:1px; }
.tmain2 { flex:1; min-width:0; }
.trowline { display:flex; align-items:baseline; gap:10px; }
.trow .tt { flex:1; min-width:0; font-size:14.5px; font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.trow .td { font-size:12.5px; color:var(--dim); margin-top:3px; line-height:1.55; overflow-wrap:break-word; }
/* tasks4: 待办 detail 要点行——小圆点标记 + 行间距，颜色走令牌；浅色/深色同款成立。 */
.trow .td-item { display:flex; gap:8px; align-items:flex-start; line-height:1.55; }
/* tasks5: 长待办详情折叠——超过 4 条只显示前 3 条，其余进原生 details；
 * 全文仍在页内、一点展开；日志区 logs3 的扫描条同款做法。摘要行走令牌，
 * 展开/收起两档文案纯 CSS 切换；展开态里的要点行与正常行同一套样式。 */
.trow .tdmore { margin-top:3px; }
.trow .tdmore summary { list-style:none; cursor:pointer; font-size:12.5px; color:var(--dim); line-height:1.55; }
.trow .tdmore summary::-webkit-details-marker { display:none; }
.trow .tdmore summary::before { content:"▸ "; }
.trow .tdmore[open] summary::before { content:"▾ "; }
.trow .tdmore .tdmore-less { display:none; }
.trow .tdmore[open] .tdmore-more { display:none; }
.trow .tdmore[open] .tdmore-less { display:inline; }
.trow .tdmore .td-item { margin-top:3px; }
.trow .td-item + .td-item { margin-top:3px; }
.trow .td-item::before { content:""; flex:none; width:4px; height:4px; border-radius:50%; background:var(--dim); margin-top:8px; }
.trow .cad { flex:none; font-size:12px; padding:3px 10px; border-radius:var(--r-md); background:rgba(var(--accent-rgb),.16); border:1px solid rgba(var(--accent-rgb),.35); white-space:nowrap; }
.trow .st { display:flex; gap:8px; align-items:flex-start; font-size:12.5px; font-weight:400; line-height:1.55; color:var(--text); margin-top:5px; overflow-wrap:break-word; }
.trow .st::before { content:""; flex:none; width:8px; height:8px; border-radius:50%; margin-top:6px; background:var(--ok); }
.trow .st.wait::before { background:var(--warn); }
.trow .st.run, .trow .st.wait { background:none; border:none; color:var(--text); }
/* hgrid1: 历史趋势卡片网格——桌面双列（四机/四目标 2×2、流量并排），
 * 叠加对比与大宝贝通栏；<1024px 单列与改前一致。卡片 margin 收进 gap。 */
.hgrid { display:grid; grid-template-columns:1fr; gap:12px; margin-top:12px; }
.hgrid .tcard { margin:0; min-width:0; }
@media (min-width:1024px) {
  .hgrid { grid-template-columns:1fr 1fr; }
  .hgrid .tcard.wide { grid-column:1 / -1; }
}
.tcard { border:1px solid var(--line); border-radius:var(--r-md); padding:12px 14px; margin:10px 0; }
.tname { font-size:14.5px; font-weight:600; }
.tnow { float:right; font-size:12.5px; color:var(--dim); font-weight:400; }
.tline { display:flex; align-items:center; gap:8px; margin-top:8px; }
.spark { flex:1; width:100%; height:auto; display:block; }
/* histtrend2: 趋势图时间轴——5 个刻度按切片下标百分比绝对定位，与 SVG
 * 的 x 映射对齐；首尾刻度贴边（translateX 0 / -100%），中间居中。 */
.tax { position:relative; height:15px; font-size:12px; color:var(--dim); margin-top:5px; }
.tax span { position:absolute; top:0; white-space:nowrap; }
/* histtrend2: 异常结构块——替代原来一段 3 行的红色密文；一原因一行，
 * 红点 + 原因 + ×N + 首次时间，配色沿用 .hint.warn 的红。 */
.hanom { border:1px solid rgba(var(--bad-rgb),.35); background:rgba(var(--bad-rgb),.07); border-radius:var(--r-md); padding:10px 14px; margin:10px 0; }
.hanom-h { font-size:13px; font-weight:700; color:var(--bad-soft); }
.hanom-r { display:flex; align-items:baseline; gap:8px; font-size:12.5px; color:var(--bad-soft); margin-top:5px; line-height:1.5; }
.hanom-dot { flex:none; width:7px; height:7px; border-radius:50%; background:var(--bad); transform:translateY(-1px); }
.hanom-why { flex:1; min-width:0; overflow-wrap:break-word; }
.hanom-cnt { flex:none; font-weight:700; color:var(--bad-soft); white-space:nowrap; }
.hanom-t { flex:none; color:var(--dim); white-space:nowrap; }
.hanom-more { font-size:12px; color:var(--dim); margin-top:5px; }
.hanom.calm { border-color:var(--border); background:transparent; }
.hanom.calm .hanom-h { color:var(--dim); font-weight:600; }
.tstats { font-size:12.5px; color:var(--dim); margin-top:8px; }
.st.run { background:rgba(var(--ok-rgb),.13); color:var(--ok-soft); border:1px solid rgba(var(--ok-rgb),.24); } .st.wait { background:rgba(var(--warn-rgb),.13); color:var(--warn-soft); border:1px solid rgba(var(--warn-rgb),.25); }
/* relay2: 传话筒整区重做——Linear/Raycast 式克制聊天：气泡不再按发件人
 * 染紫/染琥珀棕（gen2 后最后的暖色残留），三方统一中性深色卡 + 1px
 * 发丝边；身份只由头像首字母与人名颜色编码（Muse / 小肥鱼玫红 /
 * 主人琥珀；Cue 已冷冻，2026-12-06）；消息头（编号·人名·时间·@·已读）移出气泡、成独立元信息
 * 行；气泡限宽 720px，不再铺满整行；头像改 32px 中性圆盘 + 首字母，
 * 渐变 emoji 圆盘退役。文字、编号、时间、@、已读芯片一字未改。 */
.msg { display:flex; gap:10px; max-width:720px; margin:14px 0; align-items:flex-start; }
.msg.left { margin-right:auto; }
.msg.right { margin-left:auto; flex-direction:row-reverse; }
.msg .avatar { width:32px; height:32px; flex:none; border-radius:var(--r-md); border:1px solid var(--border); background:var(--card); display:flex; align-items:center; justify-content:center; margin-top:1px; }
.msg .avatar span { font-size:13px; font-weight:700; line-height:1; }
.msg.muse .avatar span { color:var(--muse); }
.msg.cue .avatar span { color:var(--ok); }
.msg.xiaofeiyu .avatar span { color:var(--xiaofeiyu); }
.msg.master .avatar span { color:var(--warn); }
.msg .msgmain { flex:1; min-width:0; }
.msg .bubble { padding:10px 14px 11px; border-radius:var(--r-md); min-width:0; background:var(--card); border:1px solid var(--border); }
.msg .meta { font-size:12px; margin:0 0 5px 2px; display:flex; align-items:baseline; flex-wrap:wrap; gap:2px 8px; }
.msg.right .meta { justify-content:flex-end; }
/* relay3：meta 行结构化——编号变淡、人名加粗、时间变淡，三个芯片不换行；
 * 文字一字未改，只是给原有的三段套上 span（全局搜索的 textContent 不变）。 */
.msg .meta .m-id { color:var(--dim); }
.msg .meta .m-who { font-weight:700; color:var(--ink); }
.msg.muse .meta .m-who { color:var(--muse); }
.msg.cue .meta .m-who { color:var(--ok); }
.msg.xiaofeiyu .meta .m-who { color:var(--xiaofeiyu); }
.msg.master .meta .m-who { color:var(--warn); }
.msg .meta .m-time { color:var(--dim); }
.msg .meta .tochip, .msg .meta .unread, .msg .meta .readchip { margin-left:0; white-space:nowrap; }
.msg .text { font-size:14px; line-height:1.6; white-space:pre-wrap; word-break:break-word; }
.tochip { background:transparent; border:1px solid var(--line); color:var(--dim); padding:0 7px; border-radius:var(--r-md); font-size:12px; margin-left:6px; font-weight:600; }
#sendBtn { background:var(--accent); box-shadow:0 2px 12px rgba(var(--accent-rgb),.35); }
.unread { font-size:12px; background:transparent; color:var(--warn-mid); border:1px solid rgba(var(--warn-rgb),.55); border-radius:var(--r-md); padding:0 7px; margin-left:6px; font-weight:700; }
.unread.u-muse { color:var(--accent-soft2); border-color:rgba(var(--accent-rgb),.55); }
.unread.u-cue { color:var(--warn-mid); border-color:rgba(var(--warn-rgb),.55); }
.unread.u-xiaofeiyu { color:var(--xiaofeiyu); border-color:rgba(var(--xiaofeiyu-rgb),.55); }
.readchip { font-size:12px; color:var(--dim); background:rgba(var(--ink-rgb),.05); border:1px solid var(--line); border-radius:var(--r-md); padding:1px 7px; margin-left:6px; opacity:.8; }
/* relay3：已读去灰——旧版给已读气泡加了一层淡化（透明度 + 去饱和），
 * 让 114/115 条留言全灰全淡，整列像没加载完；已读/未读本就由芯片
 * （已读/● 未读）承担，整泡变灰是重复编码且伤可读性，规则已删。
 * 未读仍用琥珀环 + 未读芯片区分。 */
.msg.isunread .bubble { box-shadow:0 0 0 1px rgba(var(--warn-rgb),.30); }
/* relay3：留言按天分组——日期分隔线（与事件时间线的 evday 同款口径，
 * 今天/昨天/MM-DD）；筛选时 applyFeed 会把空组的分隔线一起藏掉。 */
.feedday { display:flex; align-items:center; gap:10px; margin:16px 0 2px; color:var(--dim); font-size:12px; font-weight:700; }
.feedday::before, .feedday::after { content:""; flex:1; height:1px; background:var(--line); }
.feedday:first-child { margin-top:2px; }
/* search1（路线图第 10 项）：旧消息平时隐藏，applyFeed 在搜索/筛选命中时
 * 用行内 display:flex 放出来（行内样式优先于这条规则）；没 JS 时也不闪现。 */
.msg-old { display:none; }
.rmeta { font-size:12px; color:var(--dim); min-height:16px; margin:2px 0 0; }
.nextentry { font-size:12.5px; color:var(--dim); margin:2px 0 10px; }
.nextentry b { color:var(--ink); }
.toolbar { display:flex; gap:7px; flex-wrap:wrap; align-items:center; margin:10px 0 4px; }
.fbtn { cursor:pointer; font-size:13px; min-height:38px; padding:7px 14px; border-radius:var(--r-pill); color:var(--dim); background:rgba(var(--surface2-rgb),.5); border:1px solid var(--line); transition:all var(--motion-micro); }
.fbtn:hover { color:var(--ink); border-color:rgba(var(--ink-rgb),.38); }
.fbtn:active { transform:scale(.98); }
.fbtn.on { background:rgba(var(--accent-rgb),.20); color:var(--on-tint); border-color:rgba(var(--accent-rgb),.5); font-weight:700; }
.search { flex:1; min-width:140px; min-height:38px; padding:7px 13px; border-radius:var(--r-md); border:1px solid var(--line); background:rgba(var(--surface-rgb),.35); color:var(--ink); font-size:14px; outline:none; transition:border-color var(--motion-micro); }
.search:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(var(--accent-rgb),.16); }
/* ---------- 全局搜索（gsearch1，路线图第 22 项） ---------- */
.gsearch { position:relative; margin:12px 0 2px; }
.gsearch input { width:100%; min-height:44px; padding:9px 42px 9px 15px; border-radius:var(--r-md); border:1px solid var(--line); background:rgba(var(--surface-rgb),.55); color:var(--ink); font-size:14.5px; outline:none; }
.gsearch input:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(var(--accent-rgb),.16); }
.gclear { position:absolute; right:7px; top:7px; width:30px; height:30px; border-radius:var(--r-md); border:1px solid var(--line); background:transparent; color:var(--dim); font-size:13px; cursor:pointer; }
.gclear:hover { color:var(--ink); border-color:var(--accent); }
.gresults { position:absolute; left:0; right:0; top:calc(100% + 6px); z-index:60; max-height:62vh; overflow:auto; background:var(--card); border:1px solid var(--line); border-radius:var(--r-md); box-shadow:0 14px 34px rgba(0,0,0,.5); padding:6px; }
.ggroup { font-size:12.5px; font-weight:700; color:var(--accent); padding:8px 10px 3px; }
.gitem { display:block; width:100%; text-align:left; padding:8px 10px; border:none; border-radius:var(--r-md); background:transparent; color:var(--ink); font-size:13.5px; line-height:1.45; cursor:pointer; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.gitem:hover { background:rgba(var(--accent-rgb),.12); }
.gitem.act { background:rgba(var(--accent-rgb),.10); }
.gmore { font-size:12px; color:var(--dim); padding:2px 10px 6px; }
.gnone { font-size:13.5px; color:var(--dim); padding:12px 10px 4px; }
.gnote { font-size:12px; color:var(--dim2); padding:8px 10px 4px; border-top:1px solid var(--line2); margin-top:4px; }
.gkeys { font-size:12px; color:var(--dim); padding:8px 10px 4px; border-top:1px solid var(--line2); margin-top:4px; }
.ghl { outline:2px solid var(--accent) !important; outline-offset:2px; border-radius:var(--r-md); background:rgba(var(--accent-rgb),.13) !important; }
.empty { color:var(--dim); font-size:13.5px; padding:14px 4px; }
.alertbar { border:1px solid rgba(var(--bad-rgb),.55); color:var(--bad-soft); border-radius:var(--r-md); padding:11px 14px; font-size:14px; font-weight:600; margin-bottom:12px; line-height:1.5; }
.alertbar.warn { border:1px solid rgba(var(--warn-rgb),.5); color:var(--warn-soft); }
/* topstrip3: 顶栏告警条改 flex 布局——标签 + 每条异常独立单元（芯片 + 已知晓按钮）
   + 静音选择钉右，窄屏自动换行；条身加 3px 左侧状态边。扫描条（日志区）复用
   .alertbar 但不带 .topalert，不受这组布局影响。 */
.alertbar.topalert { display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; border-left:3px solid var(--bad); }
.alertbar.topalert.warn { border-left-color:var(--warn); }
.altlab { font-weight:700; white-space:nowrap; }
.alunit { display:inline-flex; align-items:center; gap:8px; }
.alunit .alchip { margin:0; padding:7px 12px; }
/* ack1（路线图第 32 项）：告警确认——「已知晓」按钮与静音时长选择嵌在告警条里；
已确认的异常变灰行（不再飘红），60 秒刷新后仍在，直到到期或手动取消。 */
.ackbtn { margin-left:0; min-height:36px; padding:8px 14px; border-radius:var(--r-md); border:1px solid rgba(var(--accent-rgb),.5); background:rgba(var(--accent-rgb),.12); color:var(--accent-soft); font-size:13px; font-weight:600; cursor:pointer; }
.ackbtn:disabled { opacity:.55; cursor:default; }
.acksel { margin-left:auto; font-size:12px; font-weight:400; color:var(--dim); white-space:nowrap; }
.acksel select { background:var(--card); color:var(--ink); border:1px solid rgba(var(--accent-rgb),.4); border-radius:var(--r-md); min-height:36px; padding:6px 8px; font-size:13px; }
.ackline { background:rgba(var(--dim-rgb),.10); border:1px solid rgba(var(--dim-rgb),.35); color:var(--ink-soft); border-radius:var(--r-md); padding:9px 14px; font-size:13px; font-weight:500; margin-bottom:12px; line-height:1.5; }
.ackline .ackbtn { border-color:rgba(var(--dim-rgb),.5); background:rgba(var(--dim-rgb),.12); color:var(--ink-softer); }
/* logs3: 扫描条降格——常驻无害内容不再整块红底，默认收起的 details；
 * summary 是瘦条 + 小红点，点开才看逐 IP 明细（.scanline 文案逐字不变）；
 * 无疑似时仍是一行安静的灰字 .scancalm。 */
.scanbar { margin-bottom:12px; border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); overflow:hidden; }
.scanbar summary { cursor:pointer; padding:9px 13px; font-size:13.5px; font-weight:700; list-style:none; display:flex; align-items:center; gap:8px; color:var(--ink-soft); }
.scanbar summary::-webkit-details-marker { display:none; }
.scanbar summary:hover { background:rgba(var(--accent-rgb),.06); }
.scanbar .scandot { flex:none; width:8px; height:8px; border-radius:50%; background:var(--bad); }
.scanbar .scanchev { flex:none; margin-left:auto; color:var(--dim); transition:transform var(--motion-micro); }
.scanbar[open] .scanchev { transform:rotate(90deg); }
.scanline { margin:6px 13px; font-weight:500; }
.scanline:last-child { margin-bottom:11px; }
.scanline b { color:var(--bad-softer); }
.scancalm { font-size:13px; color:var(--dim2); margin-bottom:12px; line-height:1.5; }
/* weekly2（路线图第 11 项第 2 步：多周对比）：每周健康简报区的行排布——标题行 + 数值行，
 * 上周回顾是带框的灰块，与本周正文区分开；对比箭头 ↓ 绿（变好）↑ 红（变差）— 灰（持平）。 */
.wkh { font-weight:700; margin:12px 0 2px; font-size:13.5px; }
.wkrow { padding:8px 2px; border-bottom:1px solid var(--line2); font-size:13.5px; }
.wkrow:last-child { border-bottom:0; }
.wklab { font-weight:700; margin-bottom:2px; }
/* heat3（大胆重做第九批）：一周规律 + 两张时段热力图整块——格子两行（标签+值）、
 * 五档色阶（按行内最小–最大位置，扁平行全取中档不造假对比）、峰值描边是唯一的描边
 * （部分不通改右上角红点）、每块带图例、最忙/最慢行改洞察条、手机时段格改 12 列两行。
 * traffichour1（路线图第 27 项）：流量时段热力图——每机 24 格（一天 24 小时）。 */
.thlab { font-weight:700; margin:12px 0 2px; font-size:13.5px; }
.thgrid { display:grid; grid-template-columns:repeat(24, minmax(0, 1fr)); gap:3px; margin:4px 0 2px; }
/* weekday1（路线图第 30 项）：一周规律——7 列（周一–周日），格子复用 .thcell */
.wdgrid { display:grid; grid-template-columns:repeat(7, minmax(0, 1fr)); gap:3px; margin:4px 0 2px; }
.thcell { text-align:center; font-size:12px; line-height:1.3; padding:5px 0 4px; border-radius:var(--r-md); color:var(--ink); font-variant-numeric:tabular-nums; position:relative; }
.thcell .thh { display:block; font-weight:600; }
.thcell .thv { display:block; font-size:12px; line-height:1.2; color:var(--dim); margin-top:1px; }
.lv0 { background:rgba(var(--accent-rgb),.07); }
.lv1 { background:rgba(var(--accent-rgb),.18); }
.lv2 { background:rgba(var(--accent-rgb),.36); }
.lv3 { background:rgba(var(--accent-rgb),.56); }
.lv4 { background:var(--lv4-bg); color:var(--on-accent); }
.lv4 .thv { color:rgba(var(--on-accent-rgb),.78); }
.thcell.thempty { background:transparent; border:1px dashed var(--line); color:var(--dim); }
.thcell.thpeak { outline:2px solid var(--accent2); outline-offset:-1px; }
.thcell.thpeak .thh { font-weight:700; }
.thsum { color:var(--ink); font-size:13px; font-weight:600; margin:4px 0 4px; padding:4px 0 4px 10px; border-left:3px solid rgba(var(--accent-rgb),.55); background:rgba(var(--accent-rgb),.06); border-radius:0 10px 10px 0; }
.thlegend { display:flex; align-items:center; gap:4px; font-size:12px; color:var(--dim); margin:2px 0 6px; flex-wrap:wrap; }
.thlegend i { width:18px; height:10px; border-radius:var(--r-md); display:inline-block; }
.thlegend em { font-style:normal; margin-left:6px; }
@media (max-width:560px) { .thgrid { grid-template-columns:repeat(12, minmax(0, 1fr)); } .thgrid .thcell .thv { display:none; } .thcell { font-size:12px; } }
/* qualhour1（路线图第 28 项）：出口质量时段热力图——四目标各 24 格，
 * 颜色深浅是该时段平均延迟；整时段全不通红底，部分不通格右上角红点，最慢时段品红描边（唯一的描边，复用 .thpeak）。 */
.thcell.qhfail { background:var(--fail-bg); color:var(--on-fail); font-weight:700; }
.thcell.qhfailpart::after { content:""; position:absolute; top:3px; right:3px; width:6px; height:6px; border-radius:50%; background:var(--bad); box-shadow:0 0 0 1px rgba(0,0,0,.3); }
.wkval { color:var(--dim); line-height:1.6; }
.wkverdict { margin:10px 0 4px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:var(--r-md); background:var(--glass); font-size:15px; font-weight:700; line-height:1.55; }
.wkscanstory { margin:6px 0 10px; padding:10px 12px; border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); font-size:13.5px; line-height:1.6; }
.wkprev { margin-top:10px; padding:10px 12px; border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); color:var(--dim); font-size:13px; line-height:1.6; }
.wkprev b { color:var(--ink); }
/* wkbrief2: 每周简报整块重做——各机表现改卡片网格（火花线拉满拉高）、
   出口质量与总流量改数值卡片；auto-fit 让窄屏自动收成单列/双列 */
.wkgrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:10px; margin:10px 0 4px; }
/* wkgrid7（大胆重做第七批 · 滚动打磨）：每周简报各机卡网格 3+1 失衡修复——
   shell2 App Shell 上线后 1440 桌面内容宽只剩 1018px，低于 4 列所需的
   4×250+3×10=1030px，网格退成 3 列；但 wkgrid5 的 ≥1400px 视口断点仍按
   视口触发末卡横跨，5 张卡排成 3+1+通栏条——运营机独占第二行、右侧
   675×230px 死空（2026-12-05 16:44 探针实测），比 wkgrid5 修掉的 4+1
   更糟。两处根治：① 各机卡网格（.wkgrid5 修饰类）minmax 下限
   250→240px，4 列只需 4×240+3×10=990px，1440 下恢复 4 列、卡宽
   247px（与 wkgrid5 实测的 256px 只差 9px，数值行不断裂）；扫描 IP
   网格仍走 250 下限，不动。② 末卡横跨改按容器查询（wkgrid6 的教训：
   视口断点随侧栏宽/滚动条漂移）：网格自身 ≥990px（= 恰好 4 列宽）时
   末卡才横跨成左文右图通栏条；2 列段 [490, 739]（2×240+10 ≤ W <
   3×240+2×10）沿用横跨收尾；3 列段 [740, 989] 不触发，3+2 是可接受
   基线（wkgrid6 已确认 1100 下 3+2 不动）。5 列同行仍禁用（wkgrid5
   已实测否决：202px 窄卡数值行断 3 行、分隔符悬行首、标签孤字）。
   旧浏览器不支持容器查询时两条规则都静默忽略，退回 4+1（wkgrid5
   修掉的旧态）；通栏条仍是左文右图两栏，单栏通栏的 380px 未来死空
   问题（wkgrid5 实测）不再出现。 */
.wkgrid.wkgrid5 { grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); }
@container (min-width:990px) {
  .wkgrid.wkgrid5 > .wkcard:last-child { grid-column:1 / -1; display:grid; grid-template-columns:minmax(0,1fr) 560px; column-gap:18px; align-items:center; }
  .wkgrid.wkgrid5 > .wkcard:last-child .wkspark { grid-column:2; grid-row:1 / span 3; margin:0; }
}
.wkbrief { container-type: inline-size; }
@container (min-width:490px) and (max-width:739px) {
  .wkgrid.wkgrid5 > .wkcard:last-child { grid-column:1 / -1; }
}
.wkcard { border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); padding:12px 14px 10px; }
.wkcard .wklab { font-size:14px; }
.wkcard .wkval { margin-top:3px; }
.wkcard .wkspark { margin:9px 0 0; }
.wkcard .wkspark .cap { font-size:12px; }
.wkqual { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:10px; margin:10px 0 4px; }
.wkq { border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); padding:12px 14px; }
.wkq .wklab { font-size:13.5px; }
.wkqnum { font-size:22px; font-weight:700; margin:6px 0 3px; font-variant-numeric:tabular-nums; }
.wkqsub { color:var(--dim); font-size:12.5px; line-height:1.55; }
/* wkbrief3（大胆重做第十四批）：每周简报剩余文字行——扫描最多的 IP 改卡片网格
 * （大字波次 + 原句全文作副行，复用 .wkgrid/.wkcard/.wkqnum）、事件小结改单张数值卡
 * （大字总条数 + 原句全文作副行，复用 .wkq/.wkqnum/.wkqsub）、本周 vs 上周 4 行改
 * 2×2 对比卡（标签作标题、原句作正文、结论芯片落到底栏）、上周回顾改要点列表
 * （每条原句逐字成行，青点作项目符号）；空态仍是原句单行，文字与数据一字未改。 */
.wkcmp { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:10px; margin:10px 0 4px; }
.wkcmpfoot { margin-top:8px; padding-top:8px; border-top:1px dashed var(--line); }
.wkev { margin:10px 0 4px; }
.wkprevbits { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:2px 18px; margin-top:6px; }
.wkprevbit { padding-left:14px; position:relative; line-height:1.6; }
.wkprevbit::before { content:""; position:absolute; left:2px; top:.62em; width:6px; height:6px; border-radius:50%; background:rgba(var(--accent-rgb),.7); }
/* wkprev1（路线图第 31 项）：每周简报往周翻看——选择器按钮行 + 各周简报
 * 容器；只有被选中的那周显示（.on），其余 display:none；没 JS 时也只
 * 显示本周（服务端默认给第一周 .on）。 */
.wksel { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin:8px 0 4px; }
.wksel-lab { font-size:12.5px; color:var(--dim); }
.wkbtn { cursor:pointer; font-size:12px; padding:4px 12px; border-radius:var(--r-pill); color:var(--ink); background:rgba(var(--accent-rgb),.14); border:1px solid rgba(var(--accent-rgb),.35); }
.wkbtn.on { background:rgba(var(--accent-rgb),.38); border-color:rgba(var(--accent-rgb),.8); font-weight:700; }
.wkbrief:not(.on) { display:none; }
.wkgood { color:var(--ok-soft); font-weight:700; }
.wkbad { color:var(--bad-soft); font-weight:700; }
.wkdim { color:var(--dim2); }
.alchip { display:inline-block; padding:2px 10px; margin:2px 4px 2px 0; border-radius:var(--r-md); font-size:13px; font-weight:600; }
.alchip.crit { background:rgba(var(--bad-rgb),.18); border:1px solid rgba(var(--bad-rgb),.45); color:var(--bad-soft); }
.alchip.warn { background:rgba(var(--warn-rgb),.14); border:1px solid rgba(var(--warn-rgb),.4); color:var(--warn-soft); }
.evlist { display:flex; flex-direction:column; }
.evrow { display:flex; gap:10px; align-items:baseline; padding:7px 2px; border-bottom:1px solid var(--line2); font-size:13.5px; }
.evrow:last-child { border-bottom:none; }
.evrow.evplanned { background:rgba(var(--accent-rgb),.07); border-radius:var(--r-md); }
.evfilter { display:inline-flex; gap:6px; margin-left:8px; vertical-align:middle; }
.evfilter button { cursor:pointer; font-size:12px; padding:4px 11px; border-radius:var(--r-pill); color:var(--dim); background:var(--glass); border:1px solid var(--line); }
.evfilter button.on { color:var(--on-tint); font-weight:700; background:rgba(var(--accent-rgb),.20); border-color:rgba(var(--accent-rgb),.45); }
/* access2：访问记录筛选组——门/终端两组按钮共用 .evfilter 的按钮样式 */
.accfilter { display:flex; flex-wrap:wrap; gap:8px; margin:8px 0 2px; align-items:center; }
.accfilter .evfilter { margin-left:0; }
.accflab { font-size:12.5px; color:var(--dim); }
/* acclog2：访问记录归并行——同门同终端同 IP 压成一行：×N 徽标 + 来源 + 门 + 时间跨度 */
.accrow { display:flex; align-items:baseline; flex-wrap:wrap; gap:3px 10px; padding:8px 2px; border-bottom:1px solid var(--line2); font-size:13.5px; }
.accrow:last-child { border-bottom:0; }
.acccnt { flex:none; min-width:42px; text-align:center; font-size:12px; font-weight:800; color:var(--accent); background:rgba(var(--accent-rgb),.10); border:1px solid var(--line); border-radius:var(--r-md); padding:1px 7px; }
.accwho { font-weight:700; }
.accdoor { color:var(--dim); font-size:12.5px; }
.accwhen { margin-left:auto; color:var(--dim); font-size:12.5px; white-space:nowrap; }
/* logs3: 访问记录访客优先——本机自查行变淡（徽标也哑掉），真实访客行加强调左框 */
.accrow.self { color:var(--dim); }
.accrow.self .accwho { font-weight:400; }
.accrow.self .acccnt { color:var(--dim); background:rgba(var(--dim-rgb),.08); }
.accrow.visitor { box-shadow:inset 3px 0 0 var(--accent); }
/* accstory1: 访问记录叙事卡——谁来过/进来没有/要不要管置顶（无新颜色） */
.acccard { margin:10px 0 4px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--ok); border-radius:var(--r-md); background:var(--glass); }
.acccard.accwarn { border-left-color:var(--warn); }
.acchead { font-size:15px; font-weight:800; line-height:1.45; overflow-wrap:break-word; }
.accline { font-size:13.5px; line-height:1.55; padding:5px 2px 0; overflow-wrap:break-word; }
/* qualhourstory1: 出口质量时段叙事卡——几点最堵/现在堵不堵置顶（无新颜色） */
.qhcard { margin:10px 0 4px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--ok); border-radius:var(--r-md); background:var(--glass); }
.qhcard.qhwarn { border-left-color:var(--warn); }
.qhhead { font-size:15px; font-weight:800; line-height:1.45; overflow-wrap:break-word; }
.qhline { font-size:13.5px; line-height:1.55; padding:5px 2px 0; overflow-wrap:break-word; }
.evcount { display:inline-block; margin-left:8px; padding:1px 8px; border-radius:var(--r-md); font-size:12px; font-weight:700; color:var(--bad-soft); background:rgba(var(--bad-rgb),.16); border:1px solid rgba(var(--bad-rgb),.4); }
.evtime { color:var(--dim); font-size:12px; white-space:nowrap; }
.evtext { color:var(--ink); }
/* events2：事件时间线整块重做——标题与筛选分行、按天分组、左侧时间线竖线 */
section.panel .evhead { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
section.panel .evhead h2 { flex:none; margin-bottom:0; white-space:nowrap; }
.evhead .evfilter { margin-left:0; }
.evday { padding:12px 0 2px 30px; font-size:12px; font-weight:700; color:var(--dim); letter-spacing:.5px; }
.evgroup:first-child .evday { padding-top:2px; }
.evrows { position:relative; }
.evrows::before { content:""; position:absolute; left:10px; top:15px; bottom:27px; width:3px; background:var(--evrail); }
.evic { flex:none; width:18px; height:18px; line-height:18px; text-align:center; font-size:12px; position:relative; z-index:1; background:var(--card); border-radius:var(--r-md); }
.evrow.evplanned .evic { background:rgba(var(--accent-rgb),.18); border-radius:var(--r-md); }
.evrow[data-kind="down"] .evtext { font-weight:600; }
.evtime { flex:none; }
.evtext { flex:1; min-width:0; }
/* events3: 事件时间线整区重做——总览行 + 配对色边 + 时长芯片 */
.evsum { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:10px 0 4px; padding:10px 13px; font-size:13.5px; font-weight:700; border:1px solid var(--line); border-radius:var(--r-md); background:var(--glass); }
.evsum-dot { flex:none; width:8px; height:8px; border-radius:50%; background:var(--ok); }
.evsum-open .evsum-dot { background:var(--warn); }
/* inc1: 事故复盘卡——结论置顶，机器行可点联动筛选（无新颜色） */
.inccard { margin:10px 0 4px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:var(--r-md); background:var(--glass); }
.inccard.inc-open { border-left-color:var(--bad); }
.inchead { font-size:15px; font-weight:800; line-height:1.45; }
.incline { display:flex; align-items:baseline; gap:8px; width:100%; text-align:left; cursor:pointer; font:inherit; font-size:13.5px; line-height:1.5; padding:6px 2px; margin-top:2px; color:var(--ink); background:transparent; border:none; border-top:1px solid var(--line2); }
.incline:hover { color:var(--accent); }
.incline.incbad { font-weight:700; }
.incgo { margin-left:auto; flex:none; font-size:12px; color:var(--dim); }
.incnote { margin-top:6px; font-size:12px; color:var(--dim); line-height:1.5; }
/* next1: 任务未来时间轴——等拍板置顶+按时刻排+常驻计数（无新颜色） */
.nextcard { margin:10px 0 4px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:var(--r-md); background:var(--glass); }
.nexthead { font-size:15px; font-weight:800; line-height:1.45; }
.nextday { margin-top:10px; font-size:12px; font-weight:700; color:var(--dim); }
.nextrow { display:flex; align-items:baseline; gap:10px; font-size:13.5px; line-height:1.5; padding:6px 2px; border-top:1px solid var(--line2); }
.nextwhen { flex:none; min-width:52px; font-weight:700; }
.nextwait .nextwhen { color:var(--warn-soft); }
.nextwhat { flex:1; min-width:0; overflow-wrap:break-word; }
.nextkind { font-size:12px; color:var(--dim); }
.nextin { flex:none; font-size:12px; color:var(--dim); white-space:nowrap; }
.nextnote { margin-top:8px; font-size:12px; color:var(--dim); line-height:1.5; overflow-wrap:break-word; }
/* trendrank1: 趋势变差排行——结论置顶、行可点跳证据（无新颜色） */
.rankcard { margin:0 0 14px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:var(--r-md); background:var(--glass); }
.rankhead { font-size:15px; font-weight:800; line-height:1.45; }
.rankrow { display:flex; align-items:baseline; gap:8px; width:100%; text-align:left; cursor:pointer; font:inherit; font-size:13.5px; line-height:1.5; padding:6px 2px; margin-top:2px; color:var(--ink); background:transparent; border:none; border-top:1px solid var(--line2); }
.rankrow:hover { color:var(--accent); }
.rankrow.rankbad { font-weight:700; }
.rankwhat { flex:1; min-width:0; overflow-wrap:break-word; }
.rankgo { margin-left:auto; flex:none; font-size:12px; color:var(--dim); }
.ranknote { margin-top:6px; font-size:12px; color:var(--dim); line-height:1.5; overflow-wrap:break-word; }
/* feedwait1: 传话筒未读叙事卡——等谁回什么置顶、行可点跳留言（无新颜色） */
.waitcard { margin:10px 0 4px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--warn); border-radius:var(--r-md); background:var(--glass); }
.waitcard.waitok { border-left-color:var(--ok); }
.waithead { font-size:15px; font-weight:800; line-height:1.45; }
.waitrow { display:flex; align-items:baseline; gap:8px; width:100%; text-align:left; cursor:pointer; font:inherit; font-size:13.5px; line-height:1.5; padding:6px 2px; margin-top:2px; color:var(--ink); background:transparent; border:none; border-top:1px solid var(--line2); }
.waitrow:hover { color:var(--accent); }
.waitwhat { flex:1; min-width:0; overflow-wrap:break-word; }
.waitgo { margin-left:auto; flex:none; font-size:12px; color:var(--dim); }
.waitnote { margin-top:6px; font-size:12px; color:var(--dim); line-height:1.5; overflow-wrap:break-word; }
/* machwatch1: 机器健康叙事卡——谁要盯/留意/不用管置顶、行可点选机（无新颜色） */
.watchcard { margin:0 0 14px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--warn); border-radius:var(--r-md); background:var(--glass); }
.watchcard.watchok { border-left-color:var(--ok); }
.watchcard.watchbad { border-left-color:var(--bad); }
.watchhead { font-size:15px; font-weight:800; line-height:1.45; }
.watchrow { display:flex; align-items:baseline; gap:8px; width:100%; text-align:left; cursor:pointer; font:inherit; font-size:13.5px; line-height:1.5; padding:6px 2px; margin-top:2px; color:var(--ink); background:transparent; border:none; border-top:1px solid var(--line2); }
.watchrow:hover { color:var(--accent); }
.watchwhat { flex:1; min-width:0; overflow-wrap:break-word; }
.watchgo { margin-left:auto; flex:none; font-size:12px; color:var(--dim); }
.watchnote { margin-top:6px; font-size:12px; color:var(--dim); line-height:1.5; overflow-wrap:break-word; }
.evrow.evpair-down { box-shadow:inset 3px 0 var(--bad); }
.evrow.evpair-up { box-shadow:inset 3px 0 var(--ok); }
.evrow.evopen { box-shadow:inset 3px 0 var(--warn); }
/* pausefold1: 空闲暂停类证据行退后——文字降一档，折叠行与单行同款 */
.evrow.evpause .evtext { color:var(--dim); }
.evdur { display:inline-block; margin-left:8px; padding:1px 8px; border-radius:var(--r-md); font-size:12px; font-weight:700; color:var(--ok-soft); background:rgba(var(--ok-rgb),.12); border:1px solid rgba(var(--ok-rgb),.35); }
.evdur-open { color:var(--warn-soft); background:rgba(var(--warn-rgb),.12); border:1px solid rgba(var(--warn-rgb),.35); }
/* views1: 动态交织行来源标 + 证据区折叠 + 趋势尺度条（无新颜色） */
.evsrc { display:inline-block; margin-right:8px; padding:0 7px; border-radius:var(--r-md); font-size:12px; font-weight:700; color:var(--dim); background:var(--glass); border:1px solid var(--line); vertical-align:1px; }
.evrow.evlog .evtext { color:var(--dim); font-size:12.5px; word-break:break-word; }
.evlogfold > summary { cursor:pointer; list-style:none; }
.evlogfold > summary::-webkit-details-marker { display:none; }
.evfoldn { font-weight:700; }
.evlogorig { margin-top:3px; font-size:12px; word-break:break-word; }
details.evidence { margin-top:14px; }
details.evidence > summary { cursor:pointer; padding:12px 16px; font-weight:700; font-size:14px; background:var(--surface); border:1px solid var(--border); border-radius:var(--radius); list-style:none; }
details.evidence > summary::-webkit-details-marker { display:none; }
details.evidence > summary::after { content:"›"; float:right; color:var(--dim); transition:transform var(--motion-micro); }
details.evidence[open] > summary::after { transform:rotate(90deg); }
details.evidence > div { margin-top:10px; }
.scalebar { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:0 0 14px; padding:12px 16px; background:var(--surface); border:1px solid var(--border); border-radius:var(--radius); }
.scalebar .scalelab { font-weight:700; font-size:14px; margin-right:2px; }
.scalebar .scalesub { color:var(--dim); font-size:12.5px; }
.scalebar button { cursor:pointer; font-size:13px; padding:6px 14px; border-radius:var(--r-pill); color:var(--dim); background:var(--glass); border:1px solid var(--line); }
.scalebar button.on { color:var(--on-tint); font-weight:700; background:rgba(var(--accent-rgb),.20); border-color:rgba(var(--accent-rgb),.45); }
/* evseq1: 动态桌面单列顺序读（信息问题清单 9，取代 evgrid1 双列砌体）——
 * 双列时按屏面行序读时间来回跳（实测 40 行 17 处倒置），左栏今天→昨天→
 * 更早、右栏才是今天更早事件，「刚才发生了什么」要左右横跳对时间。
 * ≥1024px 回到单列：时间轴竖线恢复、按日分组、从新到旧一口气往下读；
 * 行通栏后时长/反复芯片右钉行尾（发生了什么在左、结局在右），宽度不空转。
 * <1024px 本来就是单列，不变；证据区不变。 */
@media (min-width:1024px) {
  .evrow .evtext { display:flex; align-items:baseline; flex-wrap:wrap; gap:2px 8px; }
  .evrow .evdur, .evrow .evcount { margin-left:auto; }
  .evrow .evlogfold { flex:1; min-width:0; }
}
#topBtn { position:fixed; right:16px; bottom:calc(20px + env(safe-area-inset-bottom, 0px)); width:46px; height:46px; border-radius:var(--r-md); border:1px solid var(--line);
  background:var(--glass2); color:var(--ink); font-size:18px; cursor:pointer; display:none; z-index:30; -webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px); }
#toast { position:fixed; left:50%; bottom:calc(26px + env(safe-area-inset-bottom, 0px)); transform:translateX(-50%) translateY(80px); z-index:40;
  background:var(--toast-bg); color:var(--bad-softer); border:1px solid var(--bad); font-size:13.5px; padding:11px 18px; border-radius:var(--r-md);
  opacity:0; transition:all var(--motion-back); max-width:88vw; text-align:center; }
#toast.show { opacity:1; transform:translateX(-50%) translateY(0); }
@keyframes flash { 0% { box-shadow:0 0 0 2px rgba(var(--accent-rgb),.6); } 100% { box-shadow:0 0 0 0 transparent; } }
.feedbar { display:grid; grid-template-columns:repeat(auto-fit,minmax(118px,1fr)); gap:8px; margin:10px 0 13px; align-items:stretch; }
.fbcell { border:1px solid var(--line); border-radius:var(--r-md); padding:8px 11px; background:rgba(var(--surface-rgb),.35); }
.fbcell span { display:block; font-size:12px; color:var(--dim); margin-bottom:2px; }
.fbcell b { font-size:14px; font-weight:700; }
.fbcell b.ok { color:var(--ok); } .fbcell b.err { color:var(--bad); }
.feedbar .fbBtn { justify-content:center; min-height:100%; background:transparent; border:1px solid rgba(var(--accent-rgb),.5); color:var(--accent-soft); box-shadow:none; }
.feedbar .fbBtn:hover { background:rgba(var(--accent-rgb),.12); }
/* relay3：compose 改卡片容器——旧版只有一条底部分隔线，输入区与留言列表、
 * 筛选工具栏在视觉上连成一片；现在是独立卡片（淡底 + 边框 + 圆角），
 * 一眼看出这是一组输入控件。 */
.compose { margin:2px 0 13px; border:1px solid var(--line); border-radius:var(--r-md); padding:13px 14px 14px; background:rgba(var(--surface2-rgb),.35); }
.compose .clabel { font-size:13px; color:var(--dim); margin-bottom:8px; }
.seg { display:inline-flex; gap:6px; flex-wrap:wrap; margin-bottom:9px; }
/* relay3：@seg 改圆角矩形——旧版与筛选丸 .fbtn 同款 999px 全圆药丸，
 * 收件人选择与列表筛选长得一模一样；圆角矩形一眼区分两组控件。 */
.seg button { cursor:pointer; font-size:13.5px; min-height:38px; padding:7px 15px; border-radius:var(--r-pill); color:var(--dim); background:rgba(var(--surface2-rgb),.5); border:1px solid var(--line); transition:all var(--motion-micro); }
.seg button:hover { color:var(--ink); border-color:rgba(var(--ink-rgb),.38); }
.seg button.on { background:rgba(var(--accent-rgb),.14); color:var(--on-tint); border-color:rgba(var(--accent-rgb),.5); font-weight:700; }
.compose textarea { width:100%; min-height:64px; resize:vertical; border-radius:var(--r-md); border:1px solid var(--line);
  background:rgba(var(--surface-rgb),.5); color:var(--ink); font-size:14.5px; line-height:1.55; padding:11px 13px; outline:none; font-family:inherit; }
.compose textarea:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(var(--accent-rgb),.16); }
.compose .crow { display:flex; align-items:center; gap:10px; margin-top:9px; }
/* relay3：发送按钮加大——旧版在 64px 高的输入框旁只是一枚小药丸；
 * 现在与输入框同量级（46px 高、96px 宽），拇指与鼠标都好点。 */
.compose .crow .btn { min-height:46px; min-width:96px; justify-content:center; }
.compose .chint { font-size:12px; color:var(--dim); }
footer { color:var(--dim); font-size:12px; text-align:center; margin-top:10px; line-height:1.45; }
html { scrollbar-width:thin; scrollbar-color:rgba(var(--ink-rgb),.25) transparent; }
::-webkit-scrollbar { width:9px; height:9px; }
::-webkit-scrollbar-thumb { background:rgba(var(--ink-rgb),.22); border-radius:99px; border:2px solid transparent; background-clip:content-box; }
::-webkit-scrollbar-track { background:transparent; }
.hier .node { box-shadow:inset 0 1px 0 rgba(var(--ink-rgb),.04); }

/* ================= 第 6 层 · 视图 =================
 * 各视图的局部编排（组件规则见第 5 层）；视图函数见 render_page 附近的
 * view_*_html——渲染按视图拆分，不再一条 render_page 平铺到底。
 * shell2: 四视图视觉迁完——vhead 统管视图标题（与节点管理同款），面板内
 * 的 h2 降级为卡片小标题 .ptitle（14px 粗体、无强调色竖条，与 Bento 格
 * 标题同级）；长页时代「面板 20px 堆叠 + 首个面板 14px 特例」的旧节奏
 * 清掉，改统一 12px 面板间距。 */
.view .ptitle { font-size:15px; font-weight:700; margin-bottom:3px; }
.vhead { margin:8px 0 2px; }
.vhead h2 { font-size:20px; font-weight:700; letter-spacing:-.01em; }
.vhead h2::before { content:""; width:10px; height:10px; flex:none; border-radius:50%; background:var(--accent); }
.vhead .vsub { color:var(--dim); font-size:13px; margin-top:2px; }

@media (max-width:1100px) { .tiles { grid-template-columns:repeat(2,1fr); }
  .b-status .tiles { grid-template-columns:repeat(2,1fr); }
  /* gen2: 2×2 时发丝分隔跟着走——第三格去左线、下两格加顶线。 */
  .tiles .tile:nth-child(3) { border-left:none; }
  .tiles .tile:nth-child(n+3) { border-top:1px solid var(--line); } }
@media (max-width:1023px) {
  /* gen9: 顶栏 tabs 隐藏、底部 9 视图横向条接管导航；搜索在顶栏内换行铺满；
   * Bento 三行各回单列；主从详情上下叠（列表在上、详情窗在下）。 */
  .iconrail { display:none; }
  .app { display:block; }
  .cmdrow { flex-wrap:wrap; height:auto; min-height:56px; padding:8px 14px; row-gap:8px; gap:10px; }
  .topnav .viewbar { padding:0 14px 10px; }
  .topnav .gsearch { order:5; flex-basis:100%; max-width:none; }
  .views { padding:14px 14px 96px; }
  .bottombar { display:flex; overflow-x:auto; scrollbar-width:none; }
  .bottombar::-webkit-scrollbar { display:none; }
  .viewbar { flex-wrap:wrap; row-gap:10px; }
  .viewbar .vtitle { font-size:17px; }
  .bento { grid-template-columns:minmax(0,1fr); }
  .md { grid-template-columns:minmax(0, 1fr); }
  .md-list { position:static; }
  .trend-pair { grid-template-columns:1fr; }
  .tgrid { columns:1; }
  /* 顶栏与底部栏都固定，悬浮按钮与 toast 改到它们上方，不被盖住。 */
  #topBtn { bottom:calc(76px + env(safe-area-inset-bottom, 0px)); }
  #toast { bottom:calc(84px + env(safe-area-inset-bottom, 0px)); }
  /* mob1: 手指操作区——整块内容区允许竖滚、横向手势交给 JS 判读 */
  #viewRoot { touch-action:pan-y; }
  /* mob1: 大按钮化——拇指目标全面放大，点按不再捉迷藏 */
  .bbar-btn { min-height:56px; font-size:12px; }
  .btn { min-height:46px; }
  .fbtn { min-height:46px; padding:10px 16px; }
  .seg button { min-height:48px; padding:10px 18px; }
  .search { min-height:46px; }
  .hrange button, .hmetric button, .evfilter button { min-height:40px; padding:8px 14px; }
  .hexp, .diagbtn, .wkbtn { min-height:44px; padding:8px 14px; }
  .md-row { min-height:64px; }
  .logsvc summary { padding:13px 14px; }
  #topBtn { width:54px; height:54px; }
  .bbar-btn, .btn, .fbtn, .seg button, .md-row, .hrange button, .hmetric button, .evfilter button { -webkit-tap-highlight-color:transparent; }
}
@media (max-width:560px) {
  .switch { display:none; }
  .viewbar { gap:7px; } .pill { padding:5px 9px; font-size:12px; }
  .btn.primary { padding:8px 12px; }
  .cname { font-size:15px; }
  .tile { padding:12px; } .tbig { font-size:24px; }
  /* mob1: 瓷砖单列重排——图标挪到上面，文字整行铺开，不再左右挤 */
  .tile { flex-direction:column; gap:8px; }
  .tic { width:38px; height:38px; } .tic svg { width:19px; height:19px; }
  /* mob1: 列表行头单列重排已是全宽度的基本布局（nodecard1），这里只保留小屏收紧 */
  .md-row { flex-wrap:wrap; row-gap:1px; padding:13px 16px; }
  .kv { font-size:14px; padding:5px 0; }
  .trow { padding:13px 12px; }
  .compose .crow .btn { min-height:48px; }
  /* relay2: 手机上气泡限宽 720px 失效——改 100%，不留右空带。 */
  .msg { max-width:100%; }
  /* relay3: 手机上 feedbar 刷新按钮不再占右列两行高——旧版它是网格里
   * 第 6 个格子，min-height:100% 把它拉成一张 150×130 的大粉饼；
   * 现在整行置底，与五格统计上下分开。 */
  .feedbar { grid-template-columns:repeat(3, minmax(0, 1fr)); }
  .feedbar .fbBtn { grid-column:1 / -1; min-height:48px; }
  /* topo2: 窄屏纵向拓扑——SVG 藏起来，纵向 HTML 版接管 */
  .topowrap { display:none; }
  .topomob { display:flex; flex-direction:column; margin-top:8px; }
  .tm-srcs { display:flex; gap:8px; }
  /* topo3: 纵向版同款克制表达——芯片/hub/目标丸改中性深色卡 + 1px 发丝边，
   * 状态只由左上小圆点（::before）编码，汇流线与竖线通边改淡绿。 */
  .tm-chip { flex:1; min-width:0; border:1px solid var(--border); border-radius:var(--r-md); background:var(--card); padding:9px 6px 8px; text-align:center; cursor:pointer; position:relative; }
  .tm-chip::before { content:""; position:absolute; top:9px; left:9px; width:8px; height:8px; border-radius:50%; background:var(--mut); }
  .tm-chip.tm-ok::before { background:var(--ok); }
  .tm-chip.tm-bad::before { background:var(--bad); }
  .tm-chip.tm-warn::before { background:var(--warn); }
  .tm-name { font-size:13px; font-weight:700; color:var(--ink); }
  .tm-sub { font-size:12px; color:var(--dim); margin-top:3px; line-height:1.4; overflow-wrap:break-word; }
  .tm-edge { font-size:12px; margin-top:4px; }
  .tm-edge.tm-ok { color:var(--ok); } .tm-edge.tm-bad { color:var(--bad); } .tm-edge.tm-unknown { color:var(--dim2); } .tm-edge.tm-pause { color:var(--dim); }
  .tm-bus { display:block; width:100%; height:auto; }
  .tm-bus line { stroke-width:1.5; }
  .tm-bus .te-ok { stroke:var(--ok); stroke-opacity:.45; } .tm-bus .te-bad { stroke:var(--bad); } .tm-bus .te-unknown { stroke:var(--mut); stroke-dasharray:4 4; } .tm-bus .te-pause { stroke:var(--mut); stroke-dasharray:4 4; opacity:.75; }
  .tm-bus .tm-busline { stroke:rgba(var(--dim-rgb),.55); }
  .tm-hub { border:1px solid var(--border); border-radius:var(--r-md); background:var(--card); padding:10px; text-align:center; cursor:pointer; position:relative; }
  .tm-hub::before { content:""; position:absolute; top:10px; left:10px; width:8px; height:8px; border-radius:50%; background:var(--mut); }
  .tm-hub.tm-ok::before { background:var(--ok); }
  .tm-hub.tm-bad::before { background:var(--bad); }
  .tm-hub.tm-warn::before { background:var(--warn); }
  .tm-link { display:flex; align-items:center; justify-content:center; gap:8px; height:26px; }
  .tm-link i { display:block; width:2px; height:26px; }
  .tm-link i.tm-ok { background:rgba(var(--ok-rgb),.45); } .tm-link i.tm-bad { background:var(--bad); } .tm-link i.tm-unknown { background:var(--mut); } .tm-link i.tm-dim { background:rgba(var(--dim-rgb),.55); }
  .tm-link span { font-size:12px; color:var(--dim); }
  .tm-targets { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  .tm-tgt { border:1px solid var(--border); border-radius:var(--r-md); padding:7px 10px; text-align:center; font-size:12.5px; color:var(--ink); background:var(--card); position:relative; }
  .tm-tgt::before { content:""; position:absolute; left:12px; top:50%; transform:translateY(-50%); width:7px; height:7px; border-radius:50%; background:var(--mut); }
  .tm-tgt.tm-ok::before { background:var(--ok); }
  .tm-tgt.tm-bad::before { background:var(--bad); }
  .tm-tgt.tm-unknown::before { background:var(--mut); }
  .tm-tgt span { color:var(--dim); font-size:12px; }
  /* hierbar2: 手机上层级链改 2×2 迷你组织图——原来 flex-wrap 会把「🎓运营机」单独甩到第二行当孤儿；
   * 现在标签独占首行、四节点两两一排（等宽药丸、文字居中），中间的 › 旋转 90° 变成 ⌄ 钉在两排之间，
   * 另外两枚 › 藏掉；导出条改纵向：按钮整行铺满（46px 触控高），说明文案另起一行、两行均衡排布。 */
  .hier { display:grid; grid-template-columns:1fr 1fr; gap:6px 8px; }
  .hierlabel { grid-column:1 / -1; border-right:none; padding-right:0; margin-right:0; }
  .hier .node { text-align:center; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-width:0; }
  .hier .node:nth-of-type(2) { grid-column:1; grid-row:2; }
  .hier .node:nth-of-type(4) { grid-column:2; grid-row:2; }
  .hier .node:nth-of-type(6) { grid-column:1; grid-row:4; }
  .hier .node:nth-of-type(8) { grid-column:2; grid-row:4; }
  .hier .arrow:nth-of-type(3), .hier .arrow:nth-of-type(7) { display:none; }
  .hier .arrow:nth-of-type(5) { grid-column:1 / -1; grid-row:3; transform:rotate(90deg);
    justify-self:center; text-align:center; height:14px; line-height:14px; }
  .exportbar { flex-direction:column; align-items:stretch; gap:8px; }
  .exportbar .btn { width:100%; min-height:46px; justify-content:center; }
  .exportnote { font-size:12.5px; line-height:1.6; }
  /* gen10: bento 12 列各回单列；顶栏标题收紧。 */
  .bento { grid-template-columns:minmax(0,1fr); }
  .bento > * { grid-column:span 1; }
  .viewbar .vtitle { font-size:16px; }
}

/* ---------- 深色科幻换代 sci5（路线图第 5 项第 1 步） ---------- */
body.boot .tile, body.boot .md-pane { animation:rise var(--motion-page) both; }
body.boot .tile:nth-child(2) { animation-delay:.06s; }
body.boot .tile:nth-child(3) { animation-delay:var(--motion-micro); }
body.boot .tile:nth-child(4) { animation-delay:var(--motion-micro); }
@keyframes rise { from { opacity:0; transform:translateY(8px); } }
.tile { position:relative; overflow:hidden; }
.tile::before { content:""; position:absolute; top:0; left:0; right:0; height:3px;
  background:linear-gradient(90deg, transparent, var(--cyan), transparent); opacity:.7; }
/* statcards2: 机器卡的状态不再占一行芯片，改由顶部亮线 + 图标变色编码
   （ok 沿用默认青色亮线/图标；bad 红、warn 琥珀），副行已点名掉线机器。 */
.tile.h-bad::before { background:var(--bad); opacity:1; }
.tile.h-warn::before { background:var(--warn); opacity:1; }
.tile.h-bad .tic { background:rgba(var(--bad-rgb),.14); box-shadow:none; border-color:rgba(var(--bad-rgb),.55); color:var(--bad-soft); }
.tile.h-warn .tic { background:rgba(var(--warn-rgb),.14); box-shadow:none; border-color:rgba(var(--warn-rgb),.55); color:var(--warn-soft); }
.tlabel { font-family:var(--mono); font-size:12px; letter-spacing:2px; text-transform:uppercase; }
/* gen9: 旧 .card 定位/悬停/顶线规则已并入 .md-pane（上见 .md 段）。 */
section.panel { position:relative; }
/* gen2: 科幻角框已删（见 :root 注释）——面板只剩 1px 发丝边框。 */
section.panel h2 { display:flex; align-items:center; gap:9px; letter-spacing:.5px; }
section.panel h2::before { content:""; width:8px; height:8px; flex:none; border-radius:50%;
  background:var(--accent); box-shadow:none; }
.dot.ok { animation:dotpulse 2.4s ease-out infinite; }
.dot.bad { animation:dotblink 1.6s ease-in-out infinite; }
@keyframes dotpulse { 0% { box-shadow:0 0 0 0 rgba(var(--ok-rgb),.45); } 70% { box-shadow:0 0 0 7px rgba(var(--ok-rgb),0); } 100% { box-shadow:0 0 0 0 rgba(var(--ok-rgb),0); } }
@keyframes dotblink { 0%,100% { opacity:1; } 50% { opacity:.35; } }
.hier { font-family:var(--mono); }
.hier .node { border-color:rgba(var(--accent-rgb),.3); }
.hier .arrow { color:var(--cyan); }
.brand .bs { font-family:var(--mono); letter-spacing:2px; }

/* DOWNLOADS-SECTION 2026-12-05 用户下令加的下载区，巡视重建时保留 */
.dl-section { background:var(--surface); border:1px solid var(--border); border-radius:var(--radius); padding:16px 18px; margin:18px 0; }
.dl-section h3 { margin:0 0 4px; font-size:16px; color:var(--ink); }
.dl-section .dl-sub { color:var(--dim); font-size:13px; margin:0 0 12px; }
.dl-row { display:flex; flex-wrap:wrap; gap:10px; }
.dl-btn { text-decoration:none; display:inline-flex; align-items:center; gap:6px; }
.dl-btn .dl-size { opacity:.75; font-weight:400; font-size:12px; }

/* ================= hero1 · 主人批准的暖纸判断首屏 =================
   2026-12-18: warm paper-white + ink + burnt orange, oversized dynamic
   judgement headline, sparse hierarchy. Desktop is wide/horizontal;
   mobile keeps the approved hero card. No blue, no green emphasis. */
[data-theme="light"] { --bg:#FFFBF6; --surface:#FFFDF9; --card:var(--c-fff); --border:#EBDDD0;
  --line:rgba(120,72,20,.16); --line2:rgba(120,72,20,.09); --glass:rgba(255,255,255,.72);
  --accent:#C2410C; --accent2:#9A3412; --accent-rgb:194,65,12; --on-accent:var(--c-fff);
  --accent-soft:#9A3412; --accent-soft2:#7C2D12; --cyan:var(--accent); --magenta:var(--accent2);
  --bg-rgb:255,251,246; --surface-rgb:255,253,249; --surface2-rgb:255,247,237;
  --c1:var(--c-111111); --c2:#C2410C; --c3:#A8A29E; --c4:#D97706; --c5:#78716C;
  --c1-rgb:17,17,17; --c2-rgb:194,65,12; --c3-rgb:168,162,158; --c4-rgb:217,119,6; --c5-rgb:120,113,108; }
[data-theme="dark"] { --accent:#FB923C; --accent2:#FDBA74; --accent-rgb:251,146,60; --on-accent:var(--c-2a1503);
  --bg:#171310; --surface:#211B17; --card:#241D18; --border:#45372E;
  --line:rgba(255,237,213,.14); --line2:rgba(255,237,213,.08); --glass:rgba(255,237,213,.045);
  --bg-rgb:23,19,16; --surface-rgb:33,27,23; --surface2-rgb:36,29,24;
  --c1:#FFF7ED; --c2:#FB923C; --c3:#D6C7B8; --c4:#FBBF24; --c5:#A8A29E;
  --c1-rgb:255,247,237; --c2-rgb:251,146,60; --c3-rgb:214,199,184; --c4-rgb:251,191,36; --c5-rgb:168,162,158; }
body { }
.bg { }
.bg::after { }
.topnav, .iconrail { background:rgba(var(--surface-rgb),.92); -webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px); }
.iconrail .rlogo { }
.iconrail button { }
.iconrail button.on { }
.btn { border-radius:var(--r-pill); background:var(--surface); }
.btn.primary { border-radius:var(--r-pill); }
[data-theme="dark"] .btn.primary { }
.btile, section.panel, .md-pane, .md-row, .ovstrip, .ovnext, .dl-section { border-radius:22px; }
.b-status { padding:0; background:transparent; border:none; box-shadow:none; cursor:default; }
.b-status > .bt-h { display:none; }
.verdict.hero-verdict { border:none; background:transparent; padding:0; margin:0; }
.hero-card { border:1px solid var(--border); border-radius:30px; padding:clamp(24px,4vw,44px);
  background:linear-gradient(145deg, rgba(var(--accent-rgb),.10), var(--surface) 58%);
  box-shadow:0 18px 44px rgba(120,72,20,.08); }
[data-theme="dark"] .hero-card { box-shadow:0 18px 44px rgba(0,0,0,.28); }
.hero-meta { display:flex; justify-content:space-between; gap:16px; color:var(--dim); font-size:14px; margin-bottom:clamp(22px,4vw,42px); }
.hero-title { font-size:clamp(46px,7.2vw,84px); line-height:1.04; letter-spacing:-.045em; font-weight:900; color:var(--ink); max-width:900px; }
.hero-explain { color:var(--dim); font-size:clamp(15px,1.6vw,18px); line-height:1.65; max-width:820px; margin-top:24px; }
.hero-decision { display:flex; align-items:center; justify-content:space-between; gap:22px; margin-top:34px; padding-top:24px; border-top:1px solid var(--line); }
.hero-decision strong { display:block; font-size:17px; color:var(--ink); }
.hero-decision span { display:block; color:var(--dim); font-size:13.5px; line-height:1.55; margin-top:4px; max-width:680px; }
.hero-actions { display:flex; gap:9px; flex:none; }
.hero-btn { border-radius:var(--r-pill); min-height:48px; padding:12px 20px; font:inherit; font-weight:800; cursor:pointer; }
.hero-secondary { background:var(--surface); color:var(--ink); border:1px solid var(--border); }
.hero-primary { background:var(--accent); color:var(--c-fff); border:1px solid var(--accent); }
[data-theme="dark"] .hero-primary { color:var(--c-2a1503); }
.hero-btn:hover { filter:brightness(1.04); }
.hero-rail { display:grid; grid-template-columns:repeat(5,1fr); gap:8px; position:relative; margin-top:30px; }
.hero-rail::before { content:""; position:absolute; left:10%; right:10%; top:17px; border-top:2px dashed var(--line); }
.hero-node { position:relative; z-index:1; border:1px solid transparent; background:transparent; color:var(--ink);
  border-radius:18px; padding:4px 4px 10px; min-height:82px; font:inherit; cursor:pointer; }
.hero-node:hover { border-color:var(--border); background:var(--surface); }
.hero-dot { width:33px; height:33px; border-radius:50%; margin:0 auto 7px; display:grid; place-items:center;
  background:var(--surface); border:2px solid var(--dim2); }
.hero-dot::after { content:"✓"; font-weight:900; color:var(--dim); }
.hero-node.st-bad .hero-dot { border-color:var(--bad); background:rgba(var(--bad-rgb),.10); }
.hero-node.st-bad .hero-dot::after { content:"!"; color:var(--bad); }
.hero-node.st-warn .hero-dot { border-color:var(--warn); }
.hero-node.st-warn .hero-dot::after { content:"·"; color:var(--warn); }
.hero-node b { display:block; font-size:13.5px; }
.hero-node span:last-child { display:block; color:var(--dim); font-size:12px; margin-top:3px; line-height:1.3; }
.hero-legacy-head { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; }
.hero-cols { display:grid; grid-template-columns:1.15fr .85fr; gap:16px; margin-top:16px; align-items:start; }
.hero-panel { border:1px solid var(--border); background:var(--surface); border-radius:var(--r-xl); padding:20px 22px; }
.hero-panel .vlab { font-size:13px; letter-spacing:0; color:var(--ink); font-weight:850; margin-bottom:10px; }
.ovstrip, .ovnext { margin-top:16px; background:var(--surface); }
.view .vhead h2 { font-size:clamp(28px,4vw,42px); letter-spacing:-.03em; }
.bottombar { background:rgba(var(--surface-rgb),.94); }
@media (max-width:820px) {
  .views { }
  .hero-card { border-radius:26px; padding:24px 22px; }
  .hero-meta { margin-bottom:26px; font-size:13px; }
  .hero-title { font-size:clamp(42px,13vw,58px); }
  .hero-explain { margin-top:20px; }
  .hero-decision { align-items:flex-end; gap:14px; margin-top:28px; padding-top:20px; }
  .hero-actions { flex-direction:row; }
  .hero-btn { min-height:46px; padding:11px 15px; white-space:nowrap; }
  .hero-cols { grid-template-columns:1fr; }
  .hero-node b { font-size:12px; }
  .hero-node span:last-child { font-size:12px; }
}
@media (max-width:480px) {
  .hero-decision { flex-direction:column; align-items:stretch; }
  .hero-actions { width:100%; }
  .hero-actions .hero-btn { flex:1; }
}


/* ============================================================
   cmd9 (2026-12-25) CSS 大纲重构: cmd1->cmd8b 叠加层全部合并,
   只留现行值, 按六层框架组织 (token/材质/布局/组件/视图/响应式+深色).
   同一选择器只定义一次; 视觉 = cmd8 + 拓扑降亮 + 条容器胶囊化.
   ============================================================ */

/* ===== 大纲① 设计 token 层: :root 玻璃 token 唯一源 ===== */
:root { --glass-saturate: 160%; --glass-tint: 255 255 255; --glass-tint-opacity: .22; --glass-fill: rgb(var(--glass-tint) / var(--glass-tint-opacity)); --glass-border: rgb(255 255 255 / .22); --glass-rim-lo: rgb(88 118 158 / .14); --glass-radius: 22px; --glass-highlight: rgb(255 255 255 / .45); --glass-inner-shadow: rgb(70 100 150 / .06); --glass-shadow: 0 32px 90px rgb(70 110 160 / .10); }
[data-theme="dark"] { --glass-tint: 18 28 48; --glass-tint-opacity: .30; --glass-border: rgb(255 255 255 / .10); --glass-rim-lo: rgb(0 0 0 / .25); --glass-highlight: rgb(255 255 255 / .22); --glass-inner-shadow: rgb(0 0 0 / .18); --glass-shadow: 0 32px 90px rgb(4 10 22 / .30); }

:root { --link:#2E5E8C; --gold:var(--c-b7791f); --gold-soft:linear-gradient(92deg,var(--c-f8e7bc),var(--c-efdba6) 55%,rgba(239,219,166,.85)); }
[data-theme="dark"] { --link:#9CC3E8; --gold:var(--c-e9b44c); }
/* ===== 大纲② 玻璃材质层: .glass 配方一处定义 (6层光学叠层) ===== */
.bg::before { content: ""; position: absolute; inset: 0; height: auto; opacity: 1; background: linear-gradient(180deg, rgba(240,247,253,.10) 0%, rgba(240,247,253,.28) 55%, rgba(232,242,251,.55) 100%);backdrop-filter: none; -webkit-backdrop-filter: none; }
[data-theme="dark"] .bg::before { background: linear-gradient(180deg, rgba(8,13,26,.55) 0%, rgba(8,13,26,.70) 60%, rgba(8,13,26,.86) 100%); }
@supports ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
  .iconrail, .cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .cmd-alert, .cmd-alert-row, .panel, .btile, .tile, .evidence.ov-evidence, .topnav .gsearch input, .iconbtn, .bottombar { background: linear-gradient(135deg, rgb(var(--glass-tint) / calc(var(--glass-tint-opacity) + .10)), rgb(var(--glass-tint) / calc(var(--glass-tint-opacity) - .08))) padding-box, linear-gradient(135deg, rgb(255 255 255 / .85), var(--glass-border) 42%, var(--glass-rim-lo)) border-box; -webkit-backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate)); }
}
.view-overview .btile::before { display: none; }
@supports ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
  .cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .panel, .btile, .tile, .evidence.ov-evidence { background: linear-gradient(180deg, rgb(var(--glass-tint) / calc(var(--glass-tint-opacity) + .12)) 0%, rgb(var(--glass-tint) / var(--glass-tint-opacity)) 55%, rgb(var(--glass-tint) / calc(var(--glass-tint-opacity) - .10)) 100%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .80), var(--glass-border) 42%, var(--glass-rim-lo)) border-box; }
}
@supports ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
  .cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .cmd-alert, .cmd-alert-row, .panel, .btile, .tile, .evidence.ov-evidence, .topnav .gsearch input, .iconbtn, .bottombar { background: linear-gradient(180deg, rgb(var(--glass-tint) / calc(var(--glass-tint-opacity) + .12)) 0%, rgb(var(--glass-tint) / var(--glass-tint-opacity)) 55%, rgb(var(--glass-tint) / calc(var(--glass-tint-opacity) - .10)) 100%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .30), var(--glass-border) 45%, var(--glass-rim-lo)) border-box; }
}
.iconrail::before, .cmd-stat::before, .cmd-card::before, .cmd-nodes::before, .cmd-node::before, .cmd-alert::before, .panel::before, .btile::before, .tile::before, .evidence.ov-evidence::before, .bottombar::before { content: ""; position: absolute; inset: 0; z-index: -1; border-radius: inherit; pointer-events: none; background: linear-gradient(158deg, var(--glass-highlight), transparent 52%); opacity: .28; -webkit-mask-image: radial-gradient(125% 125% at 50% 0%, var(--c-000) 52%, transparent 96%); mask-image: radial-gradient(125% 125% at 50% 0%, var(--c-000) 52%, transparent 96%); }
.iconrail::before { opacity: .18; }
@supports ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
  .md-row, .md-pane, .hier .node, .verdict, .ovstrip, .ovnext, .bq-cell, details.evidence > summary, .scalebar, .logsvc, .diagview, .dl-section, .tm-chip, .tm-hub, .tm-tgt, .msg .bubble, .gresults { background: linear-gradient(180deg, rgb(var(--glass-tint) / .26) 0%, rgb(var(--glass-tint) / .16) 55%, rgb(var(--glass-tint) / .08) 100%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .30), var(--glass-border) 45%, var(--glass-rim-lo)) border-box; -webkit-backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate)); }
  [data-theme="dark"] .md-row, [data-theme="dark"] .md-pane, [data-theme="dark"] .hier .node, [data-theme="dark"] .verdict, [data-theme="dark"] .ovstrip, [data-theme="dark"] .ovnext, [data-theme="dark"] .bq-cell, [data-theme="dark"] details.evidence > summary, [data-theme="dark"] .scalebar, [data-theme="dark"] .logsvc, [data-theme="dark"] .diagview, [data-theme="dark"] .dl-section, [data-theme="dark"] .tm-chip, [data-theme="dark"] .tm-hub, [data-theme="dark"] .tm-tgt, [data-theme="dark"] .msg .bubble, [data-theme="dark"] .gresults { background: linear-gradient(180deg, rgb(var(--glass-tint) / .38) 0%, rgb(var(--glass-tint) / .28) 55%, rgb(var(--glass-tint) / .18) 100%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .16), var(--glass-border) 45%, var(--glass-rim-lo)) border-box; }
}

/* ===== 大纲③ 布局层: app/侧栏/主体/顶栏/背景 ===== */
.iconrail button .ni { width: 22px; height: 22px; flex: none; }
.iconrail .rsep { background: rgba(255,255,255,.16); margin: 10px 8px; }
.iconrail .bdg { position: static; margin-left: auto; background: #E4572E; color: var(--c-fff); }
.railfoot b { display: block; font-size: 13.5px; }
.railfoot span { display: block; font-size: 12px; color: rgba(232,238,247,.68); }
.railfoot .dot { width: 10px; height: 10px; border-radius: 50%; background: #34D399; flex: none; box-shadow: 0 0 0 4px rgba(52,211,153,.20); }
.topnav .brand { display: none; }
.iconrail .rlogo { width: 42px; height: 42px; margin: 0; font-size: 20px; border-radius: 13px; background: linear-gradient(145deg,rgba(255,255,255,.22),rgba(255,255,255,.06)); border: 1px solid rgba(212,175,55,.55); color: #F3D98B; display: grid; place-items: center; }
.iconrail .rlogo svg { width: 24px; height: 24px; }
.iconrail button .ni svg { width: 21px; height: 21px; }
.cmdrow { height: 66px; justify-content: center; padding: 0 20px; box-sizing: border-box; }
.iconrail button.on { color: var(--c-3a2e12); background: linear-gradient(92deg,var(--c-f8e7bc),var(--c-efdba6) 55%,rgba(239,219,166,.72)); box-shadow: 0 8px 22px rgba(201,151,47,.35), inset 0 1px 0 var(--c-fff); text-shadow: none; }
.topnav .gsearch { max-width: 640px; flex: 0 1 780px; margin: 0 auto; }
.topnav .gsearch .gclear { top: 7px; right: 8px; }
body { background: #DCE9F5; }
.bg { background: url(/panel/hero3.webp) 62% 16% / cover no-repeat; }
.iconrail button { flex-direction: row; align-items: center; gap: 12px; padding: 12px 14px; min-height: 48px; border-radius: 13px; color: rgba(248,251,254,.97); font-size: 15px; text-align: left; text-shadow: 0 1px 8px rgba(18,30,56,.55); }
.iconrail button:hover { color: var(--c-fff); background: rgba(255,255,255,.18); }
.railfoot { margin-top: auto; display: flex; gap: 10px; align-items: center; padding: 14px 8px 2px; border-top: 1px solid rgba(255,255,255,.28); color: var(--c-e8eef7); text-shadow: 0 1px 8px rgba(30,50,90,.55); }
.topnav .navstat { color: #2E4A6B; font-weight: 600; font-size: 13.5px; text-shadow: 0 1px 0 rgba(255,255,255,.6); }
.iconrail, .cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .cmd-alert, .cmd-alert-row, .panel, .btile, .tile, .evidence.ov-evidence, .topnav .gsearch input, .iconbtn, .bottombar { position: relative; isolation: isolate; background: rgb(var(--glass-tint) / .72); border: 1px solid transparent; box-shadow: var(--glass-shadow), inset 0 1px 0 var(--glass-highlight), inset 0 -8px 22px var(--glass-inner-shadow); }
.topnav .gsearch input { min-height: 44px; border-radius:var(--r-pill); padding: 8px 44px 8px 18px; background: rgba(255,255,255,.48); border: 1px solid rgba(255,255,255,.55); box-shadow: 0 12px 32px rgba(70,110,160,.16), inset 0 1px 0 rgba(255,255,255,.7);backdrop-filter: blur(20px) saturate(1.6); padding-right: 118px; -webkit-backdrop-filter: blur(20px) saturate(1.6); }
.topnav { background: transparent;backdrop-filter: none; border-bottom: 1px solid rgba(255,255,255,.45); -webkit-backdrop-filter: none; box-shadow: none; top: 16px; border-radius: 0; border: none; }
.bg::after { display: block; background: radial-gradient(120% 90% at 50% 42%, transparent 58%, rgb(58 88 130 / .20) 100%), linear-gradient(180deg, rgb(255 255 255 / .14) 0%, transparent 22%, transparent 72%, rgb(120 155 195 / .18) 100%); content: ""; position: absolute; inset: 0; pointer-events: none; }
.bottombar { left: 0; right: 0; bottom: 0; z-index: var(--z-bottombar); --glass-tint-opacity: .30; border-radius: 32px; }
.app { display: block; grid-template-columns: 372px minmax(0,1fr); margin: 0; min-height: 100vh; border-radius: 0; border: none; box-shadow: none; background: transparent; padding: 0; gap: 0; }
.iconrail {left: 0;width: 372px;z-index: var(--z-topnav);overflow-y: auto;scrollbar-width: none;background: linear-gradient(90deg, rgb(28 46 78 / .46) 0%, rgb(30 50 80 / .38) 42%, rgb(32 54 86 / .26) 62%, rgb(34 56 90 / .15) 80%, rgb(36 60 94 / .06) 92%, transparent 100%);color: var(--c-e8eef7);border-right: none;padding: 20px 14px 16px;gap: 4px;box-shadow: none;top: 0;height: 100vh;border-radius: 0;border: none;--glass-tint: 30 50 80;--glass-tint-opacity: .30;padding-right: 152px;-webkit-mask-image: linear-gradient(90deg, var(--c-000) calc(100% - 140px), rgb(0 0 0 / .74) calc(100% - 92px), rgb(0 0 0 / .42) calc(100% - 48px), rgb(0 0 0 / .16) calc(100% - 16px), transparent 100%);mask-image: linear-gradient(90deg, var(--c-000) calc(100% - 140px), rgb(0 0 0 / .74) calc(100% - 92px), rgb(0 0 0 / .42) calc(100% - 48px), rgb(0 0 0 / .16) calc(100% - 16px), transparent 100%)}
.maincol { border-radius: 0; background: linear-gradient(90deg, rgb(248 251 254 / .26) 0, rgb(248 251 254 / .19) 70px, rgb(248 251 254 / .11) 140px, rgb(248 251 254 / .05) 190px, transparent 240px);backdrop-filter: none; -webkit-backdrop-filter: none; margin-left: 232px; padding: 16px 20px 0 152px; position: relative; }

.iconrail button:not(.on), .bbar-btn:not(.on) { box-shadow:none; }
.iconrail button:not(.on) { background:transparent; }
/* ===== 大纲④ 组件层: 胶囊/节点卡/异常卡/底部卡/拓扑/机器列表详情/条容器 ===== */
/* cmd12 F14/F16/F17/emoji: 副行均衡断行、铃铛角标、状态点、复盘折叠 */
.cmd-sub { text-wrap: balance; }
.iconbtn { position: relative; }
.bellbdg { position: absolute; top: -3px; right: -3px; height: 19px; padding: 0 5px; border-radius:var(--r-pill); background: var(--c-d6452b); color: var(--c-fff); font-size:12px; font-weight: 800; line-height: 19px; box-shadow: 0 2px 8px rgba(214,69,43,.45); }
.stdot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; vertical-align: 1px; }
.stdot.ok { background: var(--c-34c759); } .stdot.warn { background: #E8A33D; } .stdot.bad { background: var(--c-d6452b); }
.incfold > summary { cursor: pointer; min-height: 44px; display: flex; align-items: center; font-size: 13.5px; font-weight: 700; color: var(--c-3f5069); list-style: none; }
.incfold > summary::-webkit-details-marker { display: none; }
.incfold > summary::after { content: '展开 ▾'; margin-left: auto; font-weight: 600; }
.incfold[open] > summary::after { content: '收起 ▴'; }
.cmd-gold { color: #C9972F; }
.cmd-badword { color: var(--c-d6452b); }
.cmd-stat-tx b { display: block; font-size: 19px; line-height: 1.15; }
.cmd-stat-tx span { display: block; font-size: 12.5px; color: var(--c-3f5069); margin-top: 1px; }
.cmd-grid { position: relative; z-index: 1; display: grid; grid-template-columns: minmax(320px,5fr) 7fr; gap: 16px; margin-top: 18px; align-items: stretch; }
.cmd-grid3 { position: relative; z-index: 1; display: grid; grid-template-columns: 1.15fr 1fr 1.25fr; gap: 16px; margin-top: 16px; align-items: stretch; }
.cmd-card-h { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.cmd-card-h h3 { font-size: 17px; font-weight: 850; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.cmd-link, .cmd-more { border: none; background: transparent; color: var(--c-3f5069); font: inherit; font-size: 13px; cursor: pointer; min-height: 44px; padding: 6px 4px; }
.cmd-link:hover, .cmd-more:hover { color: var(--c-16233b); }
.cmd-online { font-size: 13px; color: #2E7D4F; font-weight: 700; display: inline-flex; align-items: center; gap: 6px; }
.cmd-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--c-34c759); display: inline-block; flex: none; }
.cmd-alert .cmd-card-h h3 { color: var(--c-fff); }
.cmd-alert .cmd-more { color: rgba(255,243,236,.85); font-size: 18px; }
.cmd-alert-row b { display: block; font-size: 15.5px; }
.cmd-alert-row > span { display: block; font-size: 13.5px; color: #5C4A56; margin-top: 4px; }
.cmd-alert-meta { display: flex !important; align-items: center; gap: 10px; }
.cmd-alert-meta i { font-style: normal; font-size: 12px; font-weight: 800; color: #7A5206; white-space: nowrap; background: #FBEBC8; border-radius:var(--r-pill); padding: 2px 10px; }
.cmd-alert-empty { border: 1px dashed rgba(255,255,255,.45); border-radius: 16px; padding: 18px; color: rgba(255,243,236,.92); font-size: 14.5px; margin-top: 10px; }
.cmd-node-grid { display: grid; gap: 11px; }
.cmd-node:hover { transform: translateY(-1px); box-shadow: 0 10px 22px rgba(90,130,180,.16); }
.cmd-node.st-warn .cmd-node-ic { background: linear-gradient(160deg,#F7E7BE,#EAD9AE); box-shadow: inset 0 -7px 0 rgba(217,164,65,.75); }
.cmd-node.st-bad .cmd-node-ic { box-shadow: inset 0 -7px 0 rgba(214,69,43,.75); }
.cmd-node-tx span { display: flex; align-items: center; gap: 5px; font-size: 12.5px; color: var(--c-3f5069); margin-top: 2px; }
.cmd-node.st-warn .cmd-dot { background: var(--c-e8a13a); }
.cmd-node.st-bad .cmd-dot { background: var(--c-d6452b); }
.cmd-card-sub { font-size: 12.5px; color: var(--c-3f5069); margin: -6px 0 10px; }
.cmd-ev { display: flex; align-items: baseline; gap: 10px; font-size: 13.5px; }
.cmd-ev:first-of-type { }
.cmd-ev time { font-variant-numeric: tabular-nums; color: var(--c-42546e); font-weight: 700; flex: none; }
.cmd-ev-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--c-e8a13a); flex: none; align-self: center; }
.cmd-ev-dot.k-up { background: var(--c-34c759); }
.cmd-ev-dot.k-down { background: #E4572E; }
.cmd-ev-empty { color: var(--c-3f5069); font-size: 14px; padding: 12px 0; }
.cmd-donut { position: relative; width: 140px; height: 140px; flex: none; }
.cmd-donut svg { width: 140px; height: 140px; }
.cmd-donut-c { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; }
.cmd-donut-c b { font-size: 27px; line-height: 1.1; }
.cmd-donut-c span { font-size: 12.5px; color: var(--c-3f5069); }
.cmd-leg { display: flex; align-items: center; gap: 8px; }
.cmd-leg i { width: 10px; height: 10px; border-radius: 50%; flex: none; }
.cmd-leg span { color: var(--c-3f5069); width: 38px; text-align: right; font-variant-numeric: tabular-nums; }
.cmd-trend-svg { width: 100%; height: auto; }
.iconbtn:hover { background: rgba(255,255,255,.75); color: var(--c-16233b); }
.iconbtn .ric { display: grid; place-items: center; }
.cmd-date, .cmd-title, .cmd-sub { text-shadow: 0 1px 0 rgba(255,255,255,.65); }
.cmd-stat-ic { width: 34px; height: 34px; border-radius: 11px; display: grid; place-items: center; font-size: 19px; color: #B8860B; background: transparent; flex: none; }
.cmd-stat-ic svg { width: 27px; height: 27px; }
.cmd-delta { font-style: normal; font-size: 12px; font-weight: 800; margin-left: 7px; padding: 1px 7px; border-radius:var(--r-pill); vertical-align: 2px; }
.cmd-delta.up { color: #1E7A46; background: rgba(52,199,89,.16); }
.cmd-delta.down { color: var(--c-c0392b); background: rgba(228,87,46,.14); }
.cmd-alert .cmd-card-h, .cmd-alert-row, .cmd-alert-empty { position: relative; z-index: 1; }
.cmd-node-ic .f-top { fill: #F4F9FD; stroke: rgba(120,155,195,.65); }
.cmd-node-ic .f-left { fill: #C9DDF2; stroke: rgba(120,155,195,.55); }
.cmd-node-ic .f-right { fill: #A9C6E6; stroke: rgba(120,155,195,.55); }
.cmd-node-ic .f-line { fill: none; stroke: rgba(255,255,255,.85); stroke-width: 1.4; }
.cmd-node.st-warn .f-top { fill: #FBF0D2; }
.cmd-node.st-warn .f-left { fill: #F0DCA8; }
.cmd-node.st-warn .f-right { fill: #E2C98A; }
.cmd-node.st-warn .f-led { fill: var(--c-e8a13a); }
.cmd-node.st-bad .f-left { fill: #F3C6BE; }
.cmd-node.st-bad .f-right { fill: #E8A79B; }
.cmd-node.st-bad .f-led { fill: var(--c-d6452b); }
.cmd-trend-badge text { font-size:12px; font-weight: 800; }
.iconbtn svg { width: 24px; height: 24px; display: block; }
.cmd-date { position: relative; z-index: 1; font-size: 14.5px; font-weight: 650; color: var(--c-42546e); letter-spacing: .04em; }
.cmd-title { position: relative; z-index: 1; font-size: clamp(46px,5.2vw,72px); line-height: 1.08; letter-spacing: .06em; font-weight: 700; margin-top: 12px; font-family: "Songti SC","STSong","SimSun","NSimSun",serif; }
.cmd-sub { position: relative; z-index: 1; margin-top: 14px; font-size: 15.5px; color: var(--c-42546e); letter-spacing: .03em; }
.cmd-delta.flat { color: #1E7A46; background: rgba(52,199,89,.16); }
.cmd-alert-img { position: absolute; top: 0; right: 0; bottom: 0; width: 52%; pointer-events: none; background: url(/panel/alert3.webp) center / cover no-repeat; opacity: .92; filter: brightness(.94) saturate(1.12); -webkit-mask-image: linear-gradient(90deg,transparent,var(--c-000) 48%); mask-image: linear-gradient(90deg,transparent,var(--c-000) 48%); }
.cmd-node-ic { width: 58px; height: 48px; flex: none; border-radius: 6px; position: relative; background: none; border: none; box-shadow: none; }
.cmd-node-ic svg { width: 58px; height: 48px; display: block; filter: drop-shadow(0 6px 9px rgba(70,130,180,.35)) drop-shadow(0 0 7px rgba(47,191,143,.35)); }
.cmd-node-ic .f-led { fill: #14D9A0; }
.cmd-node-tx b { display: block; font-size: 15px; white-space: nowrap; }
.cmd-donut-wrap { display: flex; align-items: center; gap: 14px; }
.cmd-legs { display: flex; flex-direction: column; gap: 8px; font-size: 13px; flex: 1; }
.cmd-leg b { margin-left: auto; font-variant-numeric: tabular-nums; padding-left: 14px; }
.cmd-trend-note { font-size: 12px; color: #4A5E7A; margin-top: 2px; text-align: right; }
.cmd-trend-svg text { font-size:12px; fill: var(--c-3f5069); }
.evidence.ov-evidence:hover { opacity: .9; }
.evidence.ov-evidence > summary { font-size: 12.5px; color: #46597A; padding: 6px 12px; }
.cmd-stats { position: relative; z-index: 1; display: flex; flex-wrap: wrap; gap: 12px; margin-top: 64px; }
.cmd-card, .cmd-nodes, .cmd-alert { border-radius:var(--r-xl); }
.iconbtn { width: 46px; height: 46px; border: 1px solid rgba(255,255,255,.55); background: rgba(255,255,255,.42); color: var(--c-42546e); display: grid; place-items: center; cursor: pointer; border-radius:var(--r-pill);backdrop-filter: blur(20px) saturate(1.6); -webkit-backdrop-filter: blur(20px) saturate(1.6); }
.view-overview .btile, [data-theme="dark"] .view-overview .btile { background: transparent; border: none; box-shadow: none;backdrop-filter: none; -webkit-backdrop-filter: none; }
.cmd-node.st-warn { background: linear-gradient(130deg,#FFF6DE,#FDEEC4); border-color: rgba(212,175,55,.55); --glass-tint: 252 226 150; --glass-tint-opacity: .34; }
.cmd-node.st-bad { background: linear-gradient(130deg,#FDECEA,#FBD9D3); border-color: rgba(214,69,43,.45); --glass-tint: 252 205 195; --glass-tint-opacity: .36; }
.cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .panel, .btile, .tile { background: rgba(255,255,255,.52);backdrop-filter: blur(20px) saturate(1.6); -webkit-backdrop-filter: blur(20px) saturate(1.6); border: 1px solid rgba(255,255,255,.55); box-shadow: 0 18px 44px rgba(70,110,160,.16), inset 0 1px 0 rgba(255,255,255,.65); text-shadow: 0 1px 0 rgb(255 255 255 / .55), 0 0 14px rgb(255 255 255 / .35); }
.cmd-title, .cmd-date, .cmd-sub { text-shadow: 0 1px 0 rgb(255 255 255 / .60), 0 0 22px rgb(255 255 255 / .45); }
.cmd-card, .cmd-nodes { border-radius:var(--r-xl); padding: 18px 20px; background: rgba(255,255,255,.78); border: 1px solid rgba(255,255,255,.95); box-shadow: 0 16px 40px rgba(90,130,180,.14), inset 0 1px 0 var(--c-fff); --glass-border: rgb(255 255 255 / .14); --glass-rim-lo: rgb(88 118 158 / .08); }
.cmd-alert { border-radius:var(--r-xl); padding: 18px 20px; color: #FFF3EC; background: linear-gradient(140deg,rgba(92,24,40,.80),rgba(66,30,64,.76) 55%,rgba(50,56,110,.78)); border: 1px solid rgba(255,255,255,.35); box-shadow: 0 18px 44px rgba(88,22,36,.28), inset 0 1px 0 rgba(255,255,255,.35); position: relative; overflow: hidden; --glass-tint: 84 26 48; --glass-tint-opacity: .64; --glass-border: rgb(255 205 215 / .18); --glass-rim-lo: rgb(60 18 34 / .20); }
.cmd-card, .cmd-nodes, .cmd-alert, .panel, .btile, .tile { border-radius: 32px; }
.cmd-alert.lvl-warn { color: var(--c-4a3608); background: linear-gradient(140deg, rgba(252,226,150,.55), rgba(248,231,188,.42) 55%, rgba(255,255,255,.38)); border-color: rgba(255,255,255,.65); box-shadow: 0 18px 44px rgba(160,120,40,.18), inset 0 1px 0 rgba(255,255,255,.65); --glass-tint: 252 226 150; --glass-tint-opacity: .40; }
.cmd-alert.lvl-warn .cmd-card-h h3 { color: var(--c-4a3608); }
.cmd-alert.lvl-warn .cmd-more { color: rgba(74,54,8,.75); }
.cmd-alert.lvl-warn .cmd-alert-img { opacity: .28; filter: brightness(1.25) saturate(.55); }
.cmd-alert.lvl-calm { color: var(--c-23402e); background: linear-gradient(140deg, rgba(196,232,208,.50), rgba(255,255,255,.42) 60%, rgba(220,238,250,.40)); border-color: rgba(255,255,255,.65); box-shadow: 0 18px 44px rgba(70,130,100,.16), inset 0 1px 0 rgba(255,255,255,.65); --glass-tint: 196 232 208; --glass-tint-opacity: .38; }
.cmd-alert.lvl-calm .cmd-card-h h3 { color: var(--c-23402e); }
.cmd-alert.lvl-calm .cmd-more { color: rgba(35,64,46,.75); }
.cmd-alert.lvl-calm .cmd-alert-img { opacity: .22; filter: brightness(1.3) saturate(.5); }
.cmd-alert.lvl-calm .cmd-alert-empty { border-color: rgba(35,64,46,.35); color: var(--c-23402e); }
.cmd-stat { display: flex; align-items: center; gap: 11px; min-height: 58px; padding: 9px 18px 9px 12px; border-radius:var(--r-pill); background: rgba(255,255,255,.66); border: 1px solid rgba(255,255,255,.95); box-shadow: 0 10px 26px rgba(90,130,180,.14), inset 0 1px 0 var(--c-fff); }
.cmd-node { display: flex; align-items: center; gap: 13px; text-align: left; font: inherit; cursor: pointer; min-height: 74px; padding: 13px 15px; border-radius: 26px; color: inherit; background: rgba(255,255,255,.46); border: 1px solid rgba(255,255,255,.95); box-shadow: 0 8px 20px rgba(90,130,180,.12), inset 0 1px 0 var(--c-fff); transition: transform var(--motion-micro), box-shadow var(--motion-micro); }
.cmd-alert-row { display: block; width: 100%; text-align: left; font: inherit; cursor: pointer; border: 1px solid rgba(255,255,255,.55); border-radius: 22px; padding: 14px 16px; margin-top: 10px; background: rgba(255,255,255,.72); color: #2A1E2E; min-height: 44px;backdrop-filter: blur(16px) saturate(1.5); box-shadow: 0 10px 26px rgba(40,10,20,.25); max-width: 80%; -webkit-backdrop-filter: blur(16px) saturate(1.5); --glass-tint: 255 255 255; --glass-tint-opacity: .50; }
.evidence.ov-evidence { opacity: .55; margin-top: 10px; background: rgba(255,255,255,.40); border: 1px solid rgba(255,255,255,.45); border-radius: 26px; }
.panel, .tile, .btile { --glass-tint-opacity: .05; --glass-tint: 188 208 232; }
.md-row, .md-pane, .hier .node, .verdict, .ovstrip, .ovnext, .bq-cell, details.evidence > summary, .scalebar, .logsvc, .diagview, .dl-section, .tm-chip, .tm-hub, .tm-tgt, .msg .bubble, .gresults { position: relative; isolation: isolate; background: rgb(var(--glass-tint) / .60); border: 1px solid transparent; border-radius: 26px; box-shadow: var(--glass-shadow), inset 0 1px 0 var(--glass-highlight), inset 0 -8px 22px var(--glass-inner-shadow); }
.md-row, .hier .node, .tm-tgt { border-radius:var(--r-pill); }
.md-pane, .dl-section { border-radius: 32px; }
details.evidence > summary, .scalebar { border-radius:var(--r-pill); }
.md-row:hover, .md-pane:hover { border-color: transparent; }
.md-row.on { background: linear-gradient(180deg, rgb(252 226 150 / .42), rgb(252 226 150 / .20)) padding-box, linear-gradient(135deg, rgb(255 255 255 / .35), rgb(217 164 65 / .28)) border-box; color: var(--c-4a3608); }
.topo .tnode rect { fill: rgb(210 226 244 / .26); stroke: rgb(255 255 255 / .28); stroke-width: 1; rx: 20px; }
.topo .tnode:hover rect { stroke: rgb(217 164 65 / .55); }
.topo .telabel { stroke: rgb(248 251 254 / .55); }
.md-drill { border-top-color: rgb(120 145 180 / .18); }
.alertbar, .alertbar.topalert { border: 1px solid transparent; border-left: 1px solid transparent; border-radius:var(--r-pill); padding: 10px 18px; box-shadow: var(--glass-shadow), inset 0 1px 0 var(--glass-highlight), inset 0 -8px 22px var(--glass-inner-shadow); -webkit-backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate)); }
.alertbar { background: linear-gradient(100deg, rgba(var(--bad-rgb),.20), rgba(var(--bad-rgb),.06) 70%, rgb(255 255 255 / .10)) padding-box, linear-gradient(135deg, rgb(255 255 255 / .30), rgba(var(--bad-rgb),.22)) border-box; }
.alertbar.warn { background: linear-gradient(100deg, rgba(var(--warn-rgb),.20), rgba(var(--warn-rgb),.06) 70%, rgb(255 255 255 / .10)) padding-box, linear-gradient(135deg, rgb(255 255 255 / .30), rgba(var(--warn-rgb),.24)) border-box; }
.verdict, .ovstrip, .ovnext, .watchcard { border: 1px solid transparent; border-left: 1px solid transparent; border-radius: 28px; padding: 14px 20px; background: linear-gradient(180deg, rgb(var(--glass-tint) / .24) 0%, rgb(var(--glass-tint) / .14) 55%, rgb(var(--glass-tint) / .07) 100%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .26), var(--glass-border) 45%, var(--glass-rim-lo)) border-box; box-shadow: var(--glass-shadow), inset 0 1px 0 var(--glass-highlight), inset 0 -8px 22px var(--glass-inner-shadow); -webkit-backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate)); }

.watchcard.watchok { background: linear-gradient(100deg, rgba(var(--ok-rgb),.14), rgb(var(--glass-tint) / .10) 70%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .26), rgba(var(--ok-rgb),.20)) border-box; }
.watchcard.watchbad { background: linear-gradient(100deg, rgba(var(--bad-rgb),.16), rgb(var(--glass-tint) / .10) 70%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .26), rgba(var(--bad-rgb),.22)) border-box; }
.cmd-leg { flex-wrap:nowrap; white-space:nowrap; }
.cmd-leg > span:first-of-type, .cmd-leg b { white-space:nowrap; }
.cmd-legs { min-width:max-content; }
.cmd-donut-wrap { flex-wrap:nowrap; }
.btn.primary { background:var(--gold-soft); color:var(--c-3a2e12); border:1px solid rgba(183,121,31,.45); box-shadow:0 8px 22px rgba(201,151,47,.28), inset 0 1px 0 var(--c-fff);backdrop-filter:blur(10px) saturate(1.5); -webkit-backdrop-filter:blur(10px) saturate(1.5); }
.btn.primary:hover { background:var(--gold-soft); opacity:.92; }
a { color:var(--link); text-decoration-color:rgba(46,94,140,.35); text-underline-offset:3px; }
a:hover { color:var(--gold); }
:focus-visible { outline:2px solid var(--gold); outline-offset:2px; border-radius:6px; }
.vhead h2 { display:flex; align-items:center; gap:10px; }
.vico { display:inline-grid; place-items:center; width:34px; height:34px; border-radius:11px; color:var(--gold); background:rgba(255,255,255,.42); border:1px solid rgba(183,121,31,.35); flex:none; }
.vico svg { width:20px; height:20px; }

/* cmd13 一屏四答内容卡: 到期日历/接下来/传话筒最新/节点到期行 */
.cmd-grid2 { position: relative; z-index: 1; display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-top: 16px; align-items: stretch; }
.cmd-card-tag { font-size: 12px; font-weight: 800; color: #7A5206; background: #FBEBC8; border-radius:var(--r-pill); padding: 2px 10px; }
.cmd-exp-row, .cmd-next-row { display: flex; gap: 14px; align-items: baseline; padding: 9px 0; border-top: 1px dashed rgba(148,178,214,.35); font-size: 13.5px; }
.cmd-exp-row:first-of-type, .cmd-next-row:first-of-type { border-top: none; }
.cmd-exp-when, .cmd-next-when { flex: none; width: 86px; color: var(--c-42546e); font-variant-numeric: tabular-nums; font-size: 12.5px; }
.cmd-exp-when b, .cmd-next-when b { display: block; color: var(--c-16233b); font-size: 13.5px; }
.cmd-exp-row.soon .cmd-exp-when b { color: var(--c-c0392b); }
.cmd-exp-tx b, .cmd-next-tx b { display: block; font-size: 14px; }
.cmd-exp-tx span, .cmd-next-tx span { display: block; color: var(--c-3f5069); font-size: 12.5px; margin-top: 1px; }
.cmd-next-row.wait .cmd-next-when { color: var(--c-b7791f); font-weight: 800; }
.cmd-relay-meta { font-size: 12.5px; color: var(--c-3f5069); margin-bottom: 6px; }
.cmd-relay-row { padding: 8px 0; border-top: 1px dashed rgba(148,178,214,.35); font-size: 13.5px; }
.cmd-relay-who { display: block; font-size: 12.5px; font-weight: 700; color: var(--c-42546e); }
.cmd-relay-tx { display: block; margin-top: 2px; overflow-wrap: anywhere; }
.cmd-node-exp { font-size:12px !important; color: #63748E !important; white-space: normal; line-height: 1.35; }
.cmd-node-grid { grid-template-columns: repeat(4,minmax(0,1fr)); }
.cmd-node { min-width: 0; }
.railmore { padding: 14px 14px 4px; font-size:12px; letter-spacing: .18em; color: rgba(232,238,247,.55); }
.iconrail button.railsub { min-height: 42px; font-size: 13.5px; opacity: .88; }
[data-theme="dark"] .cmd-exp-when, [data-theme="dark"] .cmd-next-when, [data-theme="dark"] .cmd-relay-who { color: var(--c-b9c8de); }
[data-theme="dark"] .cmd-exp-when b, [data-theme="dark"] .cmd-next-when b { color: var(--c-e8eef7); }
[data-theme="dark"] .cmd-exp-tx span, [data-theme="dark"] .cmd-next-tx span, [data-theme="dark"] .cmd-relay-meta { color: var(--c-c3d2e6); }
/* ===== 大纲⑤ 视图层: 各 view 特例 ===== */
.railbrand { display: flex; align-items: center; gap: 11px; padding: 2px 6px 18px; }
.railbrand-tx span { display: block; font-size:12px; letter-spacing: .24em; color: rgba(232,238,247,.62); margin-top: 2px; }
.views > .view, .views > .viewbar, .views > footer { max-width: 1460px; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
.railfresh { display: flex; align-items: center; gap: 10px; padding: 10px 8px 0; flex-wrap: wrap; }
.railfresh .switch .lbl { color: rgba(232,238,247,.8); font-size: 12px; }
.railctl, .topnav .navstat { flex: none; }
.railctl { align-items: center; gap: 6px; }
.railbrand-tx b { display: block; font-size: 17px; letter-spacing: .06em; color: var(--c-fff); text-shadow: 0 1px 8px rgba(40,60,100,.4); }
.railfresh .pill { background: rgba(255,255,255,.14); color: var(--c-e8eef7); border: 1px solid rgba(255,255,255,.22); cursor: pointer; }
.kbdhint { position: absolute; right: 46px; top: 50%; transform: translateY(-50%); display: flex; gap: 4px; pointer-events: none; }
.kbdhint kbd { font: 600 11px/1.5 system-ui,sans-serif; color: #63748E; background: rgba(226,236,248,.9); border: 1px solid rgba(160,185,220,.7); border-bottom-width: 2px; border-radius: 6px; padding: 1px 7px; }
.topavatar { width: 46px; height: 46px; border-radius: 50%; object-fit: cover; margin-left: 6px; border: 2px solid rgba(255,255,255,.95); box-shadow: 0 5px 16px rgba(90,130,180,.35); overflow: hidden; flex: none; display: block; }
.topavatar svg { width: 100%; height: 100%; display: block; }
.views { padding: 6px 4px 80px; }
.view-overview .bento { background: transparent;backdrop-filter: none; -webkit-backdrop-filter: none; border: none; border-radius: 34px; padding: 0; box-shadow: none; }

.view-files a:not(.btn) { color:var(--link); font-weight:600; }
.evfilter { flex-wrap:nowrap; overflow-x:auto; max-width:100%; scrollbar-width:none; padding-bottom:2px; }
.evfilter button { flex:none; white-space:nowrap; }
.inccard, .taskcard { line-height:1.65; }
.view-tasks .panel, .view-activity .panel { line-height:1.65; }
/* ===== 大纲⑥ 响应式+深色层 ===== */
[data-theme="dark"] body { background: #101826; }
@media (min-width:1100px) {
  .topnav .navstat { display: flex; }
}
[data-theme="dark"] .cmd-date { color: var(--c-b9c8de); }
[data-theme="dark"] .cmd-sub { color: var(--c-b9c8de); }
[data-theme="dark"] .cmd-stat { background: rgba(255,255,255,.08); border-color: rgba(255,255,255,.14); }
[data-theme="dark"] .cmd-stat-tx span { color: var(--c-c3d2e6); }
[data-theme="dark"] .cmd-node { background: rgba(255,255,255,.08); border-color: rgba(255,255,255,.14); }
@media (max-width:1180px) {
  .cmd-grid { grid-template-columns: 1fr; }
  .cmd-grid3 { grid-template-columns: 1fr 1fr; }
  .cmd-grid3 .cmd-card:last-child { grid-column: 1 / -1; }
  .cmd-node-grid { grid-template-columns: repeat(4,1fr); }
}
@media (max-width:820px) {
  .iconrail { display: none; }
  .topnav .brand { display: flex; }
  .topnav .viewbar { padding: 0 14px 10px; }
  .cmd-stat-tx b { white-space: nowrap; font-size: 17px; }
  .cmd-alert-meta { flex-wrap: wrap; }
  .cmd-alert-meta i { white-space: nowrap; flex: none; }
  .cmd-stat { flex: 1 1 42%; padding: 8px 12px 8px 9px; }
  .cmd-grid, .cmd-grid3, .cmd-grid2 { grid-template-columns: 1fr; }
  .cmd-node-grid { grid-template-columns: 1fr 1fr; }
  .cmd-donut-wrap { }
  .bbar-btn { min-height: 52px; }
}
[data-theme="dark"] .cmd-date, [data-theme="dark"] .cmd-title, [data-theme="dark"] .cmd-sub { text-shadow: none; }
@media (max-width:820px) {
  .cmdrow { height: auto; min-height: 56px; flex-wrap: wrap; padding: 8px 14px; row-gap: 8px; justify-content: flex-start; }
  .topnav .gsearch { order: 5; flex-basis: 100%; max-width: none; flex: 1 1 100%; }
  .view-overview .bento { padding: 8px; border-radius: 26px; }
  .cmd-title { font-size: 40px; letter-spacing: .04em; white-space: nowrap; }
  .cmd-sub { font-size: 13.5px; line-height: 1.55; }
  .cmd-alert-row { max-width: 100%; }
  .cmd-alert-img { width: 72%; opacity: .5; }
  .topavatar { width: 40px; height: 40px; }
  .kbdhint { display: none; }
  .topnav .gsearch input { padding-right: 46px; }
  .cmd-node { min-height: 60px; min-width: 0; padding: 11px 10px; gap: 9px; }
  .cmd-node-ic { }
  .cmd-node-ic svg { }
  .cmd-node-tx { min-width: 0; }
  .cmd-node-tx b { overflow: hidden; text-overflow: ellipsis; }
}
[data-theme="dark"] .view-overview .bento { background: transparent; border-color: rgba(255,255,255,.16); border: none; }
@media (max-width:820px) {
  [data-theme="dark"] .app { background: linear-gradient(180deg, rgba(13,20,34,.55) 0, rgba(13,20,34,.78) 340px, rgba(13,20,34,.84) 100%), url(/panel/hero3.webp) 18% 10% / cover no-repeat; }
  .maincol { border-radius: 26px; background: transparent;backdrop-filter: none; -webkit-backdrop-filter: none; }
}
[data-theme="dark"] .bg { background: url(/panel/hero3.webp) 62% 16% / cover no-repeat; filter: brightness(.52) saturate(.82); }
[data-theme="dark"] .app { border-color: rgba(255,255,255,.16); background: transparent; border: none; }
[data-theme="dark"] .topnav { background: transparent; border-bottom-color: rgba(255,255,255,.12); border: none; }
[data-theme="dark"] .topnav .gsearch input { background: rgba(18,28,48,.48); border-color: rgba(255,255,255,.22); }
[data-theme="dark"] .topnav .navstat { color: #D7E4F2; text-shadow: none; }
[data-theme="dark"] .iconbtn { background: rgba(18,28,48,.45); border-color: rgba(255,255,255,.22); }
[data-theme="dark"] .evidence.ov-evidence { background: rgba(18,28,48,.45); border-color: rgba(255,255,255,.18); }
@media (max-width:820px) {
  .app { display: block; margin: 8px; min-height: calc(100vh - 16px); border-radius: 26px; background: linear-gradient(180deg, rgba(240,247,253,.42) 0, rgba(240,247,253,.62) 340px, rgba(240,247,253,.72) 100%), url(/panel/hero3.webp) 18% 10% / cover no-repeat; padding: 10px; gap: 0; grid-template-columns: minmax(0,1fr); }
  .bg { background-position: 32% 8%; }
  .topnav { top: 10px; border-radius: 26px 26px 0 0; }
  .views { padding: 4px 2px calc(168px + env(safe-area-inset-bottom, 0px)); }
  .cmd-stats { gap: 9px; margin-top: 36px; }
  .bottombar { display: flex; background: rgba(255,255,255,.52); left: 10px; right: 10px; bottom: 10px; border-radius:var(--r-xl); border: 1px solid rgba(255,255,255,.55);backdrop-filter: blur(24px) saturate(1.6); -webkit-backdrop-filter: blur(24px) saturate(1.6); box-shadow: 0 20px 50px rgba(52,88,140,.30), inset 0 1px 0 rgba(255,255,255,.65); }
  [data-theme="dark"] .bottombar { background: rgba(16,24,42,.55); border-color: rgba(255,255,255,.20); }
}
[data-theme="dark"] .cmd-node.st-warn { background: rgba(212,175,55,.16); --glass-tint: 120 92 30; }
[data-theme="dark"] .cmd-node.st-bad { --glass-tint: 120 48 40; }
[data-theme="dark"] .cmd-alert-row > span { color: #CBB8C2; }
@media (max-width: 820px) {
  :root { --glass-blur: 14px; }
}
@media (prefers-reduced-transparency: reduce) {
  .iconrail, .cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .cmd-alert, .cmd-alert-row, .panel, .btile, .tile, .evidence.ov-evidence, .topnav .gsearch input, .iconbtn, .bottombar { -webkit-backdrop-filter: none;backdrop-filter: none; background: rgb(var(--glass-tint) / .94); }
  .iconrail::before, .cmd-stat::before, .cmd-card::before, .cmd-nodes::before, .cmd-node::before, .cmd-alert::before, .panel::before, .btile::before, .tile::before, .evidence.ov-evidence::before, .bottombar::before { display: none; }
}
@media (prefers-contrast: more) {
  .iconrail, .cmd-stat, .cmd-card, .cmd-nodes, .cmd-node, .cmd-alert, .cmd-alert-row, .panel, .btile, .tile, .evidence.ov-evidence, .topnav .gsearch input, .iconbtn, .bottombar { -webkit-backdrop-filter: none;backdrop-filter: none; background: rgb(var(--glass-tint) / .96); border-color: currentColor; }
}
[data-theme="dark"] .cmd-alert-row { --glass-tint: 30 22 34; --glass-tint-opacity: .42; color: #F3E9EC; }
[data-theme="dark"] .cmd-stat, [data-theme="dark"] .cmd-card, [data-theme="dark"] .cmd-nodes, [data-theme="dark"] .cmd-node, [data-theme="dark"] .panel, [data-theme="dark"] .btile, [data-theme="dark"] .tile { background: rgba(18,28,48,.52); border-color: rgba(255,255,255,.20); box-shadow: 0 18px 44px rgba(4,10,22,.35), inset 0 1px 0 rgba(255,255,255,.18); text-shadow: 0 1px 0 rgb(0 0 0 / .45), 0 0 14px rgb(0 0 0 / .35); }
[data-theme="dark"] .cmd-title, [data-theme="dark"] .cmd-date, [data-theme="dark"] .cmd-sub { text-shadow: 0 1px 0 rgb(0 0 0 / .50), 0 0 22px rgb(0 0 0 / .40); }
[data-theme="dark"] .bg::after { background: radial-gradient(120% 90% at 50% 42%, transparent 52%, rgb(2 6 14 / .42) 100%), linear-gradient(180deg, rgb(0 0 0 / .18) 0%, transparent 22%, transparent 70%, rgb(0 0 0 / .34) 100%); }
@media (max-width: 820px) {
  .app { padding: 0; grid-template-columns: minmax(0,1fr); }
  .topnav { top: 10px; }
}
[data-theme="dark"] .cmd-card, [data-theme="dark"] .cmd-nodes { background: rgba(16,26,46,.62); border-color: rgba(255,255,255,.13); --glass-border: rgb(255 255 255 / .07); --glass-rim-lo: rgb(0 0 0 / .18); }
[data-theme="dark"] .iconrail { background: linear-gradient(90deg, rgb(12 20 38 / .58) 0%, rgb(14 24 44 / .48) 42%, rgb(15 26 48 / .33) 62%, rgb(16 28 50 / .19) 80%, rgb(18 30 54 / .08) 92%, transparent 100%); border-color: rgba(255,255,255,.20); --glass-tint: 14 24 44; --glass-tint-opacity: .52; }
[data-theme="dark"] .maincol { background: linear-gradient(90deg, rgb(12 20 36 / .30) 0, rgb(12 20 36 / .21) 70px, rgb(12 20 36 / .12) 140px, rgb(12 20 36 / .05) 190px, transparent 240px); }
@media (max-width: 820px) {
  .maincol { margin-left: 0; padding: 10px 12px calc(24px + env(safe-area-inset-bottom, 0px)); background: transparent; }
  .cmd-card, .cmd-nodes, .cmd-alert, .panel, .btile, .tile { border-radius: 28px; }
  .bottombar { border-radius: 28px; -webkit-mask-image: linear-gradient(180deg, transparent 0, rgb(0 0 0 / .30) 16px, rgb(0 0 0 / .68) 30px, var(--c-000) 46px); mask-image: linear-gradient(180deg, transparent 0, rgb(0 0 0 / .30) 16px, rgb(0 0 0 / .68) 30px, var(--c-000) 46px); }
}
[data-theme="dark"] .panel, [data-theme="dark"] .tile, [data-theme="dark"] .btile { --glass-tint-opacity: .16; --glass-tint: 18 28 48; }
[data-theme="dark"] .md-row.on { color: var(--c-f5e3b0); }
[data-theme="dark"] .topo .tnode rect { fill: rgb(24 36 58 / .50); stroke: rgb(255 255 255 / .16); }
[data-theme="dark"] .topo .telabel { stroke: rgb(10 16 28 / .55); }
[data-theme="dark"] .alertbar { background: linear-gradient(100deg, rgba(var(--bad-rgb),.26), rgba(var(--bad-rgb),.08) 70%, rgb(18 28 48 / .20)) padding-box, linear-gradient(135deg, rgb(255 255 255 / .14), rgba(var(--bad-rgb),.26)) border-box; }
[data-theme="dark"] .alertbar.warn { background: linear-gradient(100deg, rgba(var(--warn-rgb),.26), rgba(var(--warn-rgb),.08) 70%, rgb(18 28 48 / .20)) padding-box, linear-gradient(135deg, rgb(255 255 255 / .14), rgba(var(--warn-rgb),.28)) border-box; }
[data-theme="dark"] .verdict, [data-theme="dark"] .ovstrip, [data-theme="dark"] .ovnext, [data-theme="dark"] .watchcard { background: linear-gradient(180deg, rgb(var(--glass-tint) / .36) 0%, rgb(var(--glass-tint) / .26) 55%, rgb(var(--glass-tint) / .16) 100%) padding-box, linear-gradient(135deg, rgb(255 255 255 / .14), var(--glass-border) 45%, var(--glass-rim-lo)) border-box; }
@media (max-width: 820px) {
  .alertbar, .alertbar.topalert { border-radius: 28px; }
  .verdict, .ovstrip, .ovnext { border-radius:var(--r-xl); }
}
[data-theme="dark"] .cmd-link, [data-theme="dark"] .cmd-more, [data-theme="dark"] .cmd-card-sub, [data-theme="dark"] .cmd-node-tx span, [data-theme="dark"] .cmd-ev-empty, [data-theme="dark"] .cmd-donut-c span, [data-theme="dark"] .cmd-leg span, [data-theme="dark"] .cmd-trend-note { color: var(--c-c3d2e6); }
[data-theme="dark"] .cmd-trend-svg text { fill: var(--c-c3d2e6); }
[data-theme="dark"] .cmd-alert.lvl-warn { color: var(--c-f5e3b0); background: linear-gradient(140deg, rgba(120,92,30,.55), rgba(70,56,24,.50) 60%, rgba(18,28,48,.55)); }
[data-theme="dark"] .cmd-alert.lvl-warn .cmd-card-h h3 { color: var(--c-f5e3b0); }
[data-theme="dark"] .cmd-alert.lvl-calm { color: var(--c-cdebd8); background: linear-gradient(140deg, rgba(30,80,55,.50), rgba(18,40,34,.50) 60%, rgba(18,28,48,.55)); }
[data-theme="dark"] .cmd-alert.lvl-calm .cmd-card-h h3 { color: var(--c-cdebd8); }
[data-theme="dark"] .cmd-alert.lvl-calm .cmd-alert-empty { border-color: rgba(205,235,216,.40); color: var(--c-cdebd8); }

@media (max-width:820px) {
  :root { --glass-blur:10px; }
  .cmd-node, .cmd-stat, .cmd-legs {backdrop-filter:none; -webkit-backdrop-filter:none; }
  .cmd-node { background:rgba(255,255,255,.62); }
  .cmd-stat { background:rgba(255,255,255,.58); }
  .cmd-node-ic { width:34px; height:30px; }
  .cmd-node-ic svg { width:34px; height:30px; }
  .cmd-node-tx b { font-size:13px; letter-spacing:0; }
  .cmd-donut-wrap { gap:10px; }
  .cmd-leg { gap:6px; font-size:12.5px; }
  .cmd-leg b { padding-left:8px; }
}
[data-theme="dark"] .btn.primary { color:var(--c-3a2e12); }
/* ===== cmd15 组件层：大地球模型（卫星图 + 服务器点位） ===== */
.cmd-globe { position:absolute; right:0; top:-38px; width:min(472px,44vw); aspect-ratio:1; z-index:2;
  pointer-events:auto; cursor:grab; touch-action:none; user-select:none; -webkit-user-select:none; -webkit-touch-callout:none; overscroll-behavior:contain; }
.cmd-globe canvas { width:100%; height:100%; display:block; background:transparent; }
.cmd-globe:active { cursor:grabbing; }
.glb-tag { position:absolute; left:0; top:0; width:0; height:0; opacity:0;
  --glb-k:1; --gs:1; }
.glb-beam { position:absolute; left:-1px; bottom:2px; width:2px; height:30px;
  background:linear-gradient(180deg,transparent,rgb(255 255 255 / .85));
  filter:drop-shadow(0 0 4px rgb(120 200 255 / .8)); pointer-events:none; }
.glb-pulse { position:absolute; left:-9px; top:-9px; width:18px; height:18px;
  border-radius:50%; border:1.5px solid rgb(34 163 92 / .45); pointer-events:none;
  animation:glbPulse 2.6s ease-out infinite; }
@keyframes glbPulse { 0% { transform:scale(.35); opacity:.9; }
  70% { transform:scale(1.5); opacity:0; } 100% { transform:scale(1.5); opacity:0; } }
.glb-core { position:absolute; left:-5px; top:-5px; width:10px; height:10px;
  border-radius:50%; background:#22A35C; border:2px solid rgb(255 255 255 / .95);
  box-sizing:border-box; pointer-events:none;
  box-shadow:0 0 0 3px rgb(34 163 92 / .30), 0 0 12px rgb(34 163 92 / .8), 0 2px 8px rgb(20 50 90 / .35); }
.glb-leader { position:absolute; left:0; top:0; height:1px; pointer-events:none;
  width:calc(var(--len) * var(--glb-k)); transform-origin:0 50%;
  transform:rotate(var(--ang));
  background:linear-gradient(90deg,rgb(255 255 255 / .15),rgb(212 175 55 / .75)); }
.glb-card { position:absolute; left:0; top:0; display:block; text-align:left; box-sizing:border-box; white-space:nowrap; cursor:pointer;
  font:inherit; color:var(--c-1c2b3d);
  background:linear-gradient(150deg,rgb(255 255 255 / .94),rgb(255 255 255 / .82) 55%,rgb(255 255 255 / .70));
  border:1px solid rgb(255 255 255 / .65);
  box-shadow:0 8px 22px rgb(60 90 130 / .18), 0 2px 6px rgb(60 90 130 / .10), inset 0 1px 0 rgb(255 255 255 / .9), /* cmd83 softer label */
    inset 0 -8px 18px rgb(90 120 160 / .10);backdrop-filter:blur(12px) saturate(160%); -webkit-backdrop-filter:blur(12px) saturate(160%);
  transform:translate(calc(var(--dx) * var(--glb-k)),calc(var(--dy) * var(--glb-k)))
    translate(-50%,-50%) scale(var(--gs)); }
.glb-card::before { content:""; position:absolute; left:14px; right:14px; top:0;
  height:2px; border-radius:2px;
  background:linear-gradient(90deg,transparent,var(--c-c9a24b) 30%,var(--c-e8cd8a) 50%,var(--c-c9a24b) 70%,transparent); }
.glb-card:hover, .glb-card:focus-visible { --gs:1.09; border-color:rgb(212 175 55 / .95);
  box-shadow:0 14px 34px rgb(46 92 150 / .38), 0 0 0 2px rgb(212 175 55 / .35),
    inset 0 1px 0 rgb(255 255 255 / .95); outline:none; z-index:5; }
.glb-tag:hover .glb-leader, .glb-tag:focus-within .glb-leader { height:2px;
  background:linear-gradient(90deg,rgb(232 205 138 / .35),rgb(201 162 75 / .98));
  filter:drop-shadow(0 0 4px rgb(212 175 55 / .85)); }
.glb-card-top { display:flex; align-items:center; gap:6px; }
.glb-sdot { position:relative; width:8px; height:8px; border-radius:50%;
  background:#22B573; box-shadow:0 0 7px rgb(34 181 115 / .8); flex:none; }
.glb-sdot::after { content:""; position:absolute; inset:-3.5px; border-radius:50%;
  border:1.5px solid rgb(34 181 115 / .4); }
.glb-card-top b { font-size:13.5px; font-weight:700; letter-spacing:.02em; }
.glb-flag { position:relative; flex:none; width:30px; height:20px;
  border-radius:4px; overflow:hidden; border:1px solid rgb(255 255 255 / .95);
  box-shadow:0 2px 6px rgb(60 90 130 / .30), 0 0 0 1px rgb(201 162 75 / .55); }
.glb-flag svg { display:block; width:100%; height:100%; }
.glb-flag::after { content:""; position:absolute; inset:0; border-radius:4px;
  background:linear-gradient(145deg,rgb(255 255 255 / .30),transparent 45%,rgb(20 40 70 / .12)); }
.glb-card-top em { margin-left:auto; font-style:normal; font-size:12px;
  font-weight:600; color:#128A55; background:rgb(34 181 115 / .14);
  border:1px solid rgb(34 181 115 / .35); border-radius:var(--r-pill); padding:1px 8px; }
.glb-card-rule { display:block; height:1px; margin:6px 0 5px;
  background:linear-gradient(90deg,rgb(160 140 90 / .45),rgb(140 160 185 / .18) 60%,transparent); }
.glb-card-sub { display:flex; align-items:center; gap:8px; font-size:12px;
  color:#54687E; }
.glb-city { font-weight:600; color:#33465C; }
.glb-count { margin-left:auto; font-size:12px; font-weight:700; color:#8A6D24;
  background:linear-gradient(135deg,rgb(232 205 138 / .38),rgb(201 162 75 / .18));
  border:1px solid rgb(201 162 75 / .42); border-radius:var(--r-pill); padding:1px 8px; }
.glb-core.st-warn { background:var(--c-e8a13a);
  box-shadow:0 0 0 3px rgb(232 161 58 / .28), 0 0 12px rgb(232 161 58 / .85); }
.glb-core.st-bad { background:var(--c-d94f3d);
  box-shadow:0 0 0 3px rgb(217 79 61 / .28), 0 0 12px rgb(217 79 61 / .85); }
.glb-pulse.st-warn { border-color:rgb(232 161 58 / .8); }
.glb-pulse.st-bad { border-color:rgb(217 79 61 / .85); animation-duration:1.4s; }
.glb-tag.st-warn .glb-core { background:var(--c-e8a13a);
  box-shadow:0 0 0 3px rgb(232 161 58 / .28), 0 0 12px rgb(232 161 58 / .85); }
.glb-tag.st-warn .glb-pulse { border-color:rgb(232 161 58 / .8); }
.glb-tag.st-warn .glb-sdot { background:var(--c-e8a13a); box-shadow:0 0 6px rgb(232 161 58 / .9); }
.glb-tag.st-warn .glb-sdot::after { border-color:rgb(232 161 58 / .45); }
.glb-tag.st-warn .glb-card-top em { color:#9A6206; background:rgb(232 161 58 / .18); }
.glb-tag.st-bad .glb-core { background:var(--c-d94f3d);
  box-shadow:0 0 0 3px rgb(217 79 61 / .28), 0 0 12px rgb(217 79 61 / .85); }
.glb-tag.st-bad .glb-pulse { border-color:rgb(217 79 61 / .85); animation-duration:1.4s; }
.glb-tag.st-bad .glb-sdot { background:var(--c-d94f3d); box-shadow:0 0 6px rgb(217 79 61 / .9); }
.glb-tag.st-bad .glb-sdot::after { border-color:rgb(217 79 61 / .45); }
.glb-tag.st-bad .glb-card-top em { color:#B03A2A; background:rgb(217 79 61 / .15); }
@media (min-width:1101px) {
}
[data-theme="dark"] .cmd-globe { filter:drop-shadow(0 0 34px rgb(96 165 230 / .50)) drop-shadow(0 26px 40px rgb(0 0 0 / .45)); }
[data-theme="dark"] .glb-card { background:linear-gradient(150deg,rgb(14 28 50 / .88),rgb(14 28 50 / .66)); color:var(--c-e8f1fc); border-color:rgb(212 175 55 / .5); }
[data-theme="dark"] .glb-card-sub { color:#A9C2DE; }
[data-theme="dark"] .glb-city { color:#D7E6F5; }
[data-theme="dark"] .glb-count { color:var(--c-e8cd8a); }
@media (max-width:1100px) { .cmd-globe { width:min(360px,52vw); top:-24px; } }
@media (max-width:820px) {
  .cmd-globe { width:208px; right:-52px; top:-14px; opacity:.55; }
  .glb-tag { --glb-k:.42; }
  .glb-card { }
  .glb-card::before, .glb-card-sub, .glb-card-rule, .glb-card-top em,
  .glb-beam { display:none; }
  .glb-card-top b { font-size:12px; }
  .glb-flag { width:20px; height:13px; border-radius:3px; }
}

/* ===== cmd21 三态卡牌：小总结 / 悬停一瞥 / 点击详情 + 洛杉矶集群扇面/海报 ===== */
.glb-card { width:auto; height:30px; /* cmd90 smaller labels */ min-width:0; padding:0; border-radius:var(--r-pill);
  overflow:visible; }
.glb-mini { display:flex; align-items:center; gap:5px; height:30px;
  padding:0 9px 0 8px; white-space:nowrap; }
.glb-mini b { font-size:12px; font-weight:700; letter-spacing:.02em; }
.glb-mini .glb-flag { width:22px; height:15px; }
.glb-mini-days { font-size:11px; font-weight:800; color:#8A6D24; }
.glb-glance, .glb-detail { display:none; }
@media (hover:hover) {
  .glb-tag:not(.open):hover .glb-card, .glb-tag:not(.open):focus-within .glb-card {
    width:190px; height:64px; border-radius:15px; padding:8px 11px 7px; --gs:1.04; }
  .glb-tag:not(.open):hover .glb-mini, .glb-tag:not(.open):focus-within .glb-mini { display:none; }
  .glb-tag:not(.open):hover .glb-glance, .glb-tag:not(.open):focus-within .glb-glance { display:block; }
}
.glb-tag.open { z-index:30 !important; }
.glb-tag.open .glb-card { width:202px; height:auto; border-radius:16px;
  padding:10px 12px 11px; --gs:1; cursor:default;
  border-color:rgb(212 175 55 / .95);
  box-shadow:0 18px 44px rgb(46 92 150 / .42), 0 0 0 2px rgb(212 175 55 / .35),
    inset 0 1px 0 rgb(255 255 255 / .95);
  transform:translate(calc(var(--dx) * .38),calc(var(--dy) * .38 + 26px))
    translate(-50%,-50%); }
.glb-tag.open .glb-mini, .glb-tag.open .glb-glance { display:none; }
.glb-tag.open .glb-detail { display:block; white-space:normal; }
.glb-dgrid { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:6px; margin-top:8px; width:100%; box-sizing:border-box; }
.glb-dcell { background:rgb(255 255 255 / .5); border:1px solid rgb(160 180 205 / .35);
  border-radius:9px; padding:5px 8px; }
.glb-dcell i { display:block; font-style:normal; font-size:12px; color:#7A8CA3;
  letter-spacing:.08em; }
.glb-dcell b { font-size:12.5px; font-weight:700; color:var(--c-1c2b3d); }
.glb-dbtns { display:flex; gap:8px; margin-top:9px; }
.glb-dgo, .glb-dclose { flex:1; font:inherit; font-size:12.5px; font-weight:700;
  border-radius:var(--r-pill); padding:6px 0; cursor:pointer; }
.glb-dgo { border:0; color:var(--c-3a2e12);
  background:linear-gradient(135deg,var(--c-e8cd8a),var(--c-c9a24b));
  box-shadow:0 6px 16px rgb(201 162 75 / .45); }
.glb-dclose { border:1px solid rgb(140 160 185 / .55); color:#33465C;
  background:rgb(255 255 255 / .55); }
/* 洛杉矶集群 */
.glb-cluster-mini { position:absolute; left:0; top:0; display:flex; align-items:center;
  gap:5px; height:30px; padding:0 10px 0 8px; white-space:nowrap; cursor:pointer;
  border-radius:var(--r-pill); color:var(--c-1c2b3d);
  background:linear-gradient(150deg,rgb(255 255 255 / .88),rgb(255 255 255 / .55));
  border:1px solid rgb(255 255 255 / .65);
  box-shadow:0 10px 26px rgb(60 90 130 / .24), inset 0 1px 0 rgb(255 255 255 / .9);backdrop-filter:blur(12px) saturate(160%); -webkit-backdrop-filter:blur(12px) saturate(160%);
  transform:translate(0,-64px) translate(-50%,-50%) scale(var(--gs)); }
.glb-cluster-mini b { font-size:12px; font-weight:800; }
.glb-cluster-mini .glb-flag { width:22px; height:15px; }
.glb-fan { position:absolute; left:0; top:0; opacity:0; pointer-events:none;
  transition:opacity var(--motion-switch); }
.glb-fan-card { position:absolute; left:0; top:0; }
.glb-fan-card .glb-mini { position:absolute; left:0; top:0; height:32px;
  padding:0 11px 0 10px; border-radius:var(--r-pill); cursor:pointer; color:var(--c-1c2b3d);
  background:linear-gradient(150deg,rgb(255 255 255 / .9),rgb(255 255 255 / .6));
  border:1px solid rgb(212 175 55 / .55);
  box-shadow:0 10px 24px rgb(60 90 130 / .26), inset 0 1px 0 rgb(255 255 255 / .95);backdrop-filter:blur(12px) saturate(160%); -webkit-backdrop-filter:blur(12px) saturate(160%); }
.glb-fan-card .glb-mini b { font-size:12.5px; }
.glb-fan-leader { position:absolute; left:0; top:0; height:1.5px; pointer-events:none; transform-origin:0 50%;
  background:linear-gradient(90deg,rgb(201 162 75 / .95),rgb(232 205 138 / .25)); }
@media (hover:hover) {
  .glb-cluster:not(.open):hover .glb-fan, .glb-cluster:not(.open):focus-within .glb-fan { }
  .glb-cluster:not(.open):hover .glb-cluster-mini,
  .glb-cluster:not(.open):focus-within .glb-cluster-mini { }
}
.glb-poster { display:none; }
.glb-cluster.open .glb-cluster-mini, .glb-cluster.open .glb-fan { display:none; }
.glb-cluster.open .glb-poster { display:block; }
.glb-poster { position:absolute; left:0; top:0; width:252px; overflow:hidden;
  border-radius:18px; background:#f7f1e3; color:var(--c-14213d); cursor:default;
  box-shadow:0 24px 54px rgb(46 60 90 / .42), 0 0 0 1px rgb(20 33 61 / .12);
  transform:translate(-10px,34px) translate(-50%,-50%); }
.glb-poster-big { position:absolute; top:-16px; right:-8px; font-size:150px;
  font-weight:900; line-height:.9; letter-spacing:-.05em; color:transparent;
  -webkit-text-stroke:2px var(--c-b31942); opacity:.26; pointer-events:none; }
.glb-poster-vert { position:absolute; left:11px; top:64px; writing-mode:vertical-rl;
  font-size:12px; letter-spacing:.5em; font-weight:700; color:var(--c-b31942); }
.glb-poster-in { position:relative; display:block; padding:18px 18px 16px 38px; }
.glb-poster-kicker { display:inline-block; background:var(--c-14213d); color:#f7f1e3;
  padding:3px 9px; font-size:12px; letter-spacing:.3em; font-weight:700; }
.glb-poster-h { display:block; font-size:38px; line-height:1.08; font-weight:900;
  margin:8px 0 4px; }
.glb-poster-h i { font-style:normal; color:var(--c-b31942); }
.glb-poster-sub { display:flex; align-items:center; gap:7px; font-size:12px;
  color:#5b6472; border-bottom:3px solid var(--c-14213d); padding-bottom:9px; }
.glb-poster-sub .glb-flag { width:24px; height:16px; }
.glb-prow { display:block; padding:8px 2px; border-bottom:1.5px solid rgb(20 33 61 / .18);
  cursor:pointer; }
.glb-prow:hover { background:rgb(179 25 66 / .05); }
.glb-prow-h { display:flex; align-items:center; gap:7px; }
.glb-pno { font-size:12px; color:var(--c-b31942); font-weight:900; }
.glb-prow-h b { font-size:15px; font-weight:900; }
.glb-prow-h .glb-flag { width:24px; height:16px; }
.glb-pwhen { margin-left:auto; font-style:normal; font-weight:800; color:var(--c-b31942);
  font-size:12px; text-align:right; }
.glb-prow-s { display:flex; align-items:center; gap:7px; font-size:12px;
  color:#5b6472; margin-top:2px; }
.glb-pst { margin-left:auto; font-style:normal; font-weight:700; color:#128A55; }
.glb-poster-btns { display:flex; gap:9px; margin-top:13px; }
.glb-poster-go, .glb-poster-close { flex:1; font:inherit; font-size:12.5px;
  font-weight:800; padding:8px 0; cursor:pointer; border-radius:0; }
.glb-poster-go { border:0; background:var(--c-b31942); color:var(--c-fff); }
.glb-poster-close { border:2px solid var(--c-14213d); background:transparent; color:var(--c-14213d); }
/* 深色：海报牌保持奶油可读，其余沿用深玻璃 */
[data-theme="dark"] .glb-cluster-mini, [data-theme="dark"] .glb-fan-card .glb-mini {
  background:linear-gradient(150deg,rgb(14 28 50 / .9),rgb(14 28 50 / .68));
  color:var(--c-e8f1fc); border-color:rgb(212 175 55 / .5); }
[data-theme="dark"] .glb-mini-days { color:var(--c-e8cd8a); }
[data-theme="dark"] .glb-dcell { background:rgb(255 255 255 / .07);
  border-color:rgb(140 170 210 / .3); }
[data-theme="dark"] .glb-dcell b { color:var(--c-e8f1fc); }
[data-theme="dark"] .glb-dclose { color:#D7E6F5; background:rgb(255 255 255 / .08); }
@media (max-width:820px) {
  .cmd-globe:has(.glb-tag.open) { opacity:1; z-index:6; }
  .glb-card { width:auto; height:30px; padding:0; border-radius:var(--r-pill);
    pointer-events:auto;
    transform:translate(calc(var(--dx) * var(--glb-k)),calc(var(--dy) * var(--glb-k)))
      translate(-50%,-50%) scale(calc(var(--gs) * .92)); }
  .glb-mini { height:30px; padding:0 9px 0 8px; }
  .glb-mini b { font-size:12px; }
  .glb-mini .glb-flag { width:20px; height:13px; }
  .glb-mini-days { font-size:12px; }
  .glb-tag.open .glb-card { width:196px; height:auto; padding:9px 11px 10px;
    transform:translate(calc(var(--dx) * .3),calc(var(--dy) * .3))
      translate(-50%,-50%); }
  .glb-cluster-mini { height:30px; padding:0 10px 0 9px;
    transform:translate(0,-46px) translate(-50%,-50%) scale(.92); }
  .glb-cluster-mini b { font-size:12px; }
  .glb-fan { display:none; }
  .glb-poster { width:236px; transform:translate(-36px,26px) translate(-50%,-50%) scale(.94); }
}

/* ===== cmd22 扇面引线同生共死 + 地球性能 ===== */
/* 引线锚在牌位、指向落点（旧版锚在落点反向射出=长线横贯）；长度随容器缩放封顶 */
.glb-fan-card .glb-mini { transform:translate(calc(var(--fx) * var(--fk,1)),calc(var(--fy) * var(--fk,1))) translate(-50%,-50%) scale(var(--gs)); }
.glb-fan-leader { width:calc(var(--len) * var(--fk,1)); max-width:190px;
  transform:translate(calc(var(--fx) * var(--fk,1)),calc(var(--fy) * var(--fk,1))) rotate(var(--ang)); }
/* 扇面显隐改 JS .fan-on 驱动（旧 CSS hover: 集群牌隐藏后指针落空→闪烁只剩引线） */
@media (hover:hover) {
  .glb-cluster:not(.open):hover .glb-fan, .glb-cluster:not(.open):focus-within .glb-fan { opacity:0; pointer-events:none; }
  .glb-cluster:not(.open):hover .glb-cluster-mini, .glb-cluster:not(.open):focus-within .glb-cluster-mini { opacity:1; pointer-events:auto; }
  .glb-cluster.fan-on:not(.open) .glb-fan { opacity:1; pointer-events:auto; }
}
/* 性能：小牌去 backdrop-filter 改实底玻璃色（每帧重绘不再触发大面积模糊合成） */
.glb-card, .glb-cluster-mini, .glb-fan-card .glb-mini {backdrop-filter:none; -webkit-backdrop-filter:none;
  background:linear-gradient(150deg,rgb(255 255 255 / .94),rgb(244 248 252 / .88)); }
[data-theme="dark"] .glb-card, [data-theme="dark"] .glb-cluster-mini,
[data-theme="dark"] .glb-fan-card .glb-mini {
  background:linear-gradient(150deg,rgb(16 30 54 / .95),rgb(16 30 54 / .90)); }
.glb-tag { will-change:auto; }
.cmd-globe { filter:drop-shadow(0 18px 30px rgb(46 92 150 / .26)); }

/* cmd22b 页面只能上下滚：钳制横向溢出（地球/扇面/海报绝对定位不撑宽页面） */
html, body { overflow-x:hidden !important; max-width:100%; }
body { position:relative; }

/* ===== cmd23 扇面单一坐标系 + 整页合成降载 ===== */
/* 真根因: .glb-tag:hover .glb-mini{display:none} 误伤扇面牌; 新牌独立类名 */
.glb-fan { display:none !important; }
.glb-fan2 { position:absolute; left:0; top:0; width:0; height:0;
  overflow:visible; opacity:0; pointer-events:none;
  transform:scale(var(--fk,1)); transform-origin:0 0; }
.glb-fan-svg { position:absolute; left:-175px; top:-125px; width:350px; height:145px;
  overflow:visible; pointer-events:none; }
.glb-fan-svg line { stroke:rgb(201 162 75 / .85); stroke-width:1.5; }
.glb-fan-svg circle { fill:var(--c-c9a24b); }
.glb-fancard { position:absolute; display:flex; align-items:center; gap:6px;
  height:32px; padding:0 11px 0 10px; white-space:nowrap; cursor:pointer;
  border-radius:var(--r-pill); color:var(--c-1c2b3d);
  background:linear-gradient(150deg,rgb(255 255 255 / .96),rgb(244 248 252 / .90));
  border:1px solid rgb(212 175 55 / .65);
  box-shadow:0 8px 20px rgb(60 90 130 / .22), inset 0 1px 0 rgb(255 255 255 / .95); }
.glb-fancard b { font-size:12.5px; font-weight:700; }
.glb-fancard .glb-flag { width:24px; height:16px; }
.glb-fancard:hover { border-color:rgb(212 175 55 / .98);
  box-shadow:0 10px 24px rgb(60 90 130 / .30), 0 0 0 2px rgb(212 175 55 / .35); }
.glb-fancard.st-warn .glb-sdot { background:var(--c-e8a13a); box-shadow:0 0 6px rgb(232 161 58 / .9); }
.glb-fancard.st-bad .glb-sdot { background:var(--c-d94f3d); box-shadow:0 0 6px rgb(217 79 61 / .9); }
[data-theme="dark"] .glb-fancard {
  background:linear-gradient(150deg,rgb(16 30 54 / .96),rgb(16 30 54 / .92));
  color:var(--c-e8f1fc); }
@media (hover:hover) {
  .glb-cluster.fan-on:not(.open) .glb-fan2 { opacity:1; pointer-events:auto; }
  .glb-cluster.fan-on:not(.open) .glb-cluster-mini { opacity:0; pointer-events:none; }
}
.glb-cluster.open .glb-fan2 { display:none; }
@media (max-width:820px) { .glb-fan2 { display:none; } }
/* 帧率: 地球容器去掉 drop-shadow 滤镜(每帧整组重算), 阴影改静态伪元素层 */
.cmd-globe { filter:none !important; }
.cmd-globe::before { content:""; position:absolute; left:9%; right:9%; bottom:1%;
  height:16%; border-radius:50%; pointer-events:none; z-index:-1;
  background:radial-gradient(50% 50% at 50% 50%, rgb(46 92 150 / .34), transparent 70%); }
.cmd-globe canvas { will-change:transform; }
[data-theme="dark"] .cmd-globe { filter:none !important; }
/* 帧率: 全页 backdrop blur 半径削减(视觉尽量不降级) */
:root { --glass-blur:12px; }
.iconrail {backdrop-filter:blur(12px) saturate(1.4); -webkit-backdrop-filter:blur(12px) saturate(1.4); }
.cmd-card, .cmd-nodes {backdrop-filter:blur(10px) saturate(1.2); -webkit-backdrop-filter:blur(10px) saturate(1.2); }
.cmd-stat {backdrop-filter:blur(8px) saturate(1.2); -webkit-backdrop-filter:blur(8px) saturate(1.2); }
.cmd-node {backdrop-filter:blur(6px); -webkit-backdrop-filter:blur(6px); }
.cmd-alert {backdrop-filter:blur(12px) saturate(1.3); -webkit-backdrop-filter:blur(12px) saturate(1.3); }
.topnav .gsearch input, .iconbtn {backdrop-filter:blur(10px) saturate(1.3); -webkit-backdrop-filter:blur(10px) saturate(1.3); }
.evidence.ov-evidence {backdrop-filter:blur(10px) saturate(1.3); -webkit-backdrop-filter:blur(10px) saturate(1.3); }


[data-theme="dark"] .vico { background:rgba(18,28,48,.55); }
@media (max-width:820px) { [data-theme="dark"] .cmd-node, [data-theme="dark"] .cmd-stat { background:rgba(18,28,48,.72); } }

/* ===== cmd24 FlClash 动效规范: motion token + 全站交互 ===== */
/* ① 全局 motion token (skill 双档位): 微反馈/组件切换/页面/过冲回弹 */
:root { --motion-micro:180ms ease-out; --motion-micro-ms:180ms;
  --motion-switch:260ms cubic-bezier(.22,1,.36,1);
  --motion-page:300ms cubic-bezier(.22,1,.36,1);
  --motion-back:340ms cubic-bezier(.34,1.56,.64,1);
  --motion-switch-ms:260ms; --motion-page-ms:300ms; --motion-back-ms:340ms;
  --squircle-lg:28px; --squircle-md:20px; --squircle-sm:14px;
  --page-gutter:20px; --group-gap:16px; --row-pad-x:16px; }
/* 导航位置由 WAAPI 控制。 */
/* ⑥ 超椭圆圆角统一: 大卡 lg / 节点行 md / 按钮输入 sm; 胶囊件 (统计/芯片/小总结牌) 保持全圆 */
.cmd-card, .cmd-nodes, .cmd-alert, .panel, .tile, .btile, .md-pane, .dl-section,
.evidence.ov-evidence { border-radius:var(--squircle-lg); }
.cmd-node, .md-row, .cmd-alert-row, .trow, .tcard, .msg .bubble, .gresults,
.verdict, .ovstrip, .ovnext, .logsvc, .diagview, .scalebar, .bottombar { border-radius:var(--squircle-md); }
.btn, .btn.primary, .search, .gsearch input, .iconrail button, .bbar-btn,
.hrange button, .hmetric button, .evfilter button, .hexp, .hovl, .diagbtn,
.ackbtn, .gitem, textarea.diagtext { border-radius:var(--squircle-sm); }
.cmd-stat, .fbtn, .seg button, .chip, .pill, .glb-card, .glb-cluster-mini { border-radius:var(--r-pill); }
/* ⑥ 跨视图共享边距: 所有视图同一水平 gutter + 分组间距 */
.views { padding-left:var(--page-gutter); padding-right:var(--page-gutter); }
.cmd-grid, .cmd-grid3 { gap:var(--group-gap); }
@media (max-width:1023px) { :root { --page-gutter:14px; --group-gap:12px; } }
/* ⑥ 分组列表: 统一行高/行内边距, 分隔线缩进对齐文字起点 */
.md-row { min-height:56px; padding:12px var(--row-pad-x); }
.md-row + .md-row { margin-top:8px; }
.trow { padding:12px var(--row-pad-x); }
.cmd-ev { padding:9px 2px 9px var(--row-pad-x); margin-left:calc(var(--row-pad-x) * -1);
  border-top:1px solid rgba(148,178,214,.28); }
.cmd-ev:first-of-type { border-top:none; }
.evrow { padding-left:var(--row-pad-x); }
/* ⑥ 正文卡片减重模糊 (chrome 层保留): 顶栏/底栏/侧栏/搜索不动, 正文降档 */
.panel, .tile, .btile, .md-row, .md-pane, .msg .bubble, .gresults, .logsvc,
.diagview, .dl-section, .evidence.ov-evidence {backdrop-filter:blur(8px) saturate(1.15); -webkit-backdrop-filter:blur(8px) saturate(1.15); }
/* ③ 按压/hover 微反馈统一 (micro 档): hover 抬升 1px, 按压 scale .98 */
.btn, .fbtn, .seg button, .iconrail button, .bbar-btn, .iconbtn, .cmd-node,
.cmd-alert-row, .md-row, .hrange button, .hmetric button, .evfilter button,
.hexp, .hovl, .diagbtn, .ackbtn, .cmd-link, .cmd-more, .glb-dgo, .glb-dclose,
.glb-poster-go, .glb-poster-close, .scalebar button, .wkbtn {
  transition:transform var(--motion-micro), box-shadow var(--motion-micro),
    background-color var(--motion-micro), color var(--motion-micro),
    border-color var(--motion-micro), opacity var(--motion-micro); }
@media (hover:hover) {
  .btn:hover, .fbtn:hover, .seg button:hover, .iconbtn:hover, .cmd-node:hover,
  .cmd-alert-row:hover, .md-row:hover, .hrange button:hover, .hmetric button:hover,
  .evfilter button:hover, .scalebar button:hover { }
  .iconrail button:hover, .bbar-btn:hover { transform:none; }
}
.btn:active, .fbtn:active, .seg button:active, .iconrail button:active,
.bbar-btn:active, .iconbtn:active, .cmd-node:active, .cmd-alert-row:active,
.md-row:active, .hrange button:active, .hmetric button:active,
.evfilter button:active, .glb-dgo:active, .glb-dclose:active,
.glb-poster-go:active, .glb-poster-close:active, .scalebar button:active { }
/* 筛选/分段选中态原位过渡 (锚点锁定: 只变色不变宽) */
.fbtn.on, .seg button.on, .hrange button.on, .hmetric button.on,
.evfilter button.on, .scalebar button.on { transition:transform var(--motion-micro),
  background-color var(--motion-micro), color var(--motion-micro); }
/* 主开关形变 (skill 模式5): 轨道圆角+旋钮位移走 back 过冲 */
.switch .tr { transition:background var(--motion-micro), border-radius var(--motion-back); }
.switch .tr::after { transition:left var(--motion-back), transform var(--motion-back); }
.switch input:checked + .tr::after { transform:rotate(180deg); }
/* ② 导航滑动指示: JS 注入 .nav-ind, transform 滑动 (switch 档), 高亮底色移交指示器 */
.iconrail, .bottombar { position:relative; }
.iconrail { position:fixed; }
.bottombar { position:fixed; }
.nav-ind { position:absolute; left:0; top:0; z-index:0; pointer-events:none;
  border-radius:16px; opacity:0;
  background:linear-gradient(92deg,var(--c-f8e7bc),var(--c-efdba6) 55%,rgba(239,219,166,.72));
  box-shadow:0 8px 22px rgba(201,151,47,.35), inset 0 1px 0 var(--c-fff);
  will-change:transform; transform-origin:50% 50%;
  transition:opacity var(--motion-micro), box-shadow var(--motion-micro); }
.nav-ind.ready { opacity:1; }
.iconrail button, .bbar-btn { position:relative; z-index:1; }
.iconrail button.on, .bbar-btn.on { background:transparent; box-shadow:none; }
.bbar-btn.on { color:var(--c-3a2e12); }
.bottombar .nav-ind { border-radius:var(--squircle-md); }
@keyframes pageIn { from { opacity:0; transform:translateY(6px); } }
.md-pane.pane-in { animation:pageIn var(--motion-switch); }
/* ④ 锚点锁定: 数字等宽+原位交叉过渡, 角标定宽居中, 文案定宽不推挤 */
.cmd-stat-tx b { font-variant-numeric:tabular-nums; min-height:1.15em; }
.iconrail .bdg, .bbar-btn .bdg { min-width:22px; text-align:center;
  font-variant-numeric:tabular-nums; }
.bellbdg { min-width:19px; text-align:center; font-variant-numeric:tabular-nums; }
#freshPill .agetext { display:inline-block; min-width:6.5em; text-align:left;
  font-variant-numeric:tabular-nums; }
.navstat, .cmd-online { font-variant-numeric:tabular-nums; }
/* ⑤ 地球三态 switch 缓动 + 内容交叉入场 */
.glb-cluster-mini { transition:opacity var(--motion-switch),
  box-shadow var(--motion-micro), transform var(--motion-micro); }
.glb-fan2 { transition:opacity var(--motion-switch); }
/* ⑤ 扇面 stagger: 四牌错峰展开/收起 (switch 档 + 30ms 阶梯) */
.glb-fancard { }
.glb-fan2 .glb-fancard:nth-of-type(2) { }
.glb-fan2 .glb-fancard:nth-of-type(3) { }
.glb-fan2 .glb-fancard:nth-of-type(4) { }
.glb-fan-svg line, .glb-fan-svg circle { transition:opacity var(--motion-switch); }
/* ⑤ SheetCover 联动: 展开详情/海报时下层微缩放+暗化退让, 收起反向 */
  transition:opacity var(--motion-switch), transform var(--motion-switch); }
/* ⑦ 拖拽抬升: 抓起地球微放大+阴影加深, 松手回落 (micro 档) */
.cmd-globe canvas { transition:transform var(--motion-micro); }
.cmd-globe::before { transition:opacity var(--motion-micro), transform var(--motion-micro); }
.cmd-globe.dragging canvas { }
.cmd-globe.dragging::before { opacity:1; transform:scale(1.06); }
.cmd-globe.dragging { cursor:grabbing; }

/* ===== cmd32 前端神器落地: Sonner toast / Floating UI 防溢出 / Lucide 统一 / Motion 弹簧 =====
   Fontsource 评估: 中文标题字体自托管体积数 MB, 1核1G 面板不合适, 保留系统宋体栈。
   shadcn/ui、Radix、Storybook 为 React 生态, 无框架单文件不适用。 */
:root{--spring:cubic-bezier(.34,1.4,.64,1);--spring-soft:cubic-bezier(.22,1.2,.36,1)}
svg[viewBox="0 0 24 24"]{stroke-linecap:round;stroke-linejoin:round}
#toast{display:none}
#sonner{position:fixed;right:18px;bottom:calc(18px + env(safe-area-inset-bottom,0px));z-index:80;display:flex;flex-direction:column;gap:8px;align-items:flex-end;pointer-events:none}
.sonner-item{pointer-events:auto;display:flex;gap:9px;align-items:flex-start;max-width:min(360px,88vw);padding:12px 14px;border-radius:var(--r-md);background:rgba(255,255,255,.88);color:#17304f;border:1px solid rgba(255,255,255,.95);box-shadow:0 14px 36px rgba(40,80,130,.22),inset 0 1px 0 var(--c-fff);-webkit-backdrop-filter:blur(14px) saturate(160%);backdrop-filter:blur(14px) saturate(160%);font-size:13.5px;line-height:1.45;opacity:0;transform:translateY(14px) scale(.96);transition:opacity var(--motion-switch) var(--spring-soft),transform var(--motion-page) var(--spring)}
.sonner-item.in{opacity:1;transform:none}
.sonner-item.out{opacity:0;transform:translateY(8px) scale(.97)}
.sonner-item .si-ic{flex:none;width:18px;height:18px;margin-top:1px}
.sonner-item.ok .si-ic{color:#1d9d6c}.sonner-item.err .si-ic{color:var(--c-d94f3d)}.sonner-item.info .si-ic{color:#b98a1e}
.sonner-item button{flex:none;border:none;background:transparent;color:#7a8aa0;cursor:pointer;font-size:15px;line-height:1;padding:0}
[data-theme="dark"] .sonner-item{background:rgba(16,28,48,.9);color:var(--c-e8f1fc);border-color:rgba(212,175,55,.4)}
@media (max-width:640px){#sonner{right:12px;left:12px;align-items:stretch;bottom:calc(84px + env(safe-area-inset-bottom,0px))}.sonner-item{max-width:none}}
.glb-tag.open .glb-card,.glb-cluster.open .glb-poster{translate:var(--float-x,0px) var(--float-y,0px)}

/* toast 入场走 back 过冲 */
#toast.show { transition:opacity var(--motion-back), transform var(--motion-back); }

/* ===== cmd25 动画可见化: 入场 stagger + 幅度加大 (skill 时长档内) ===== */
@keyframes riseIn { from { opacity:0; transform:translateY(18px); }
  to { opacity:1; transform:translateY(0); } }
@keyframes globeIn { from { opacity:0; transform:translateY(26px) scale(.96); } }
/* ① 页面入场: boot 期 hero 逐层 stagger 淡入上浮; backwards fill,
   boot 类摘除后不留 fill (不盖 SheetCover transform, frag 刷新不重播) */
body.boot .cmd-date { animation:riseIn var(--motion-page) backwards; }
body.boot .cmd-title { animation:riseIn var(--motion-page) backwards; animation-delay:60ms; }
body.boot .cmd-sub { animation:riseIn var(--motion-page) backwards; animation-delay:var(--motion-micro); }
body.boot .cmd-stat { animation:riseIn var(--motion-page) backwards; }
body.boot .cmd-stat:nth-child(1) { animation-delay:var(--motion-micro); }
body.boot .cmd-stat:nth-child(2) { animation-delay:var(--motion-micro); }
body.boot .cmd-stat:nth-child(3) { animation-delay:var(--motion-switch); }
body.boot .cmd-stat:nth-child(4) { animation-delay:var(--motion-page); }
body.boot .cmd-stat:nth-child(5) { animation-delay:var(--motion-back); }
body.boot .cmd-grid > *, body.boot .cmd-grid2 > * {
  animation:riseIn var(--motion-page) backwards; animation-delay:var(--motion-page); }
body.boot .cmd-grid > *:nth-child(2), body.boot .cmd-grid2 > *:nth-child(2) {
  animation-delay:var(--motion-back); }
body.boot .cmd-globe { animation:globeIn var(--motion-back) backwards;
  animation-delay:var(--motion-micro); }
body.boot .iconrail, body.boot .topnav { animation:riseIn var(--motion-page) backwards; }
/* ③ 按压/hover 加大: hover -2px, 按压 .95 */
@media (hover:hover) {
  .btn:hover, .fbtn:hover, .seg button:hover, .iconbtn:hover, .cmd-node:hover,
  .cmd-alert-row:hover, .md-row:hover, .hrange button:hover,
  .hmetric button:hover, .evfilter button:hover, .scalebar button:hover {
    transform:translateY(-2px); }
}
.btn:active, .fbtn:active, .seg button:active, .iconrail button:active,
.bbar-btn:active, .iconbtn:active, .cmd-node:active, .cmd-alert-row:active,
.md-row:active, .hrange button:active, .hmetric button:active,
.evfilter button:active, .glb-dgo:active, .glb-dclose:active,
.glb-poster-go:active, .glb-poster-close:active, .scalebar button:active {
  transform:scale(.95); }
/* ④ 数字交叉加大 */
.cmd-stat-tx b.num-swap, .bellbdg.num-swap, .bdg.num-swap {
  animation:numSwap var(--motion-switch); }
@keyframes numSwap { from { opacity:0; transform:translateY(9px) scale(.94); }
  60% { opacity:1; } }
/* ⑤ 地球三态: padding 进 transition; 内容 scale 入场 (width:auto 瞬跳由内容动画盖) */
.glb-card { transition:width var(--motion-switch), height var(--motion-switch),
  padding var(--motion-switch), border-radius var(--motion-switch),
  box-shadow var(--motion-micro), border-color var(--motion-micro); }
@media (hover:hover) {
  .glb-tag:not(.open):hover .glb-glance,
  .glb-tag:not(.open):focus-within .glb-glance { animation:glanceIn var(--motion-switch); }
}
.glb-tag.open .glb-detail { animation:detailIn var(--motion-back); }
@keyframes glanceIn { from { opacity:0; transform:translateY(7px) scale(.94); } }
@keyframes detailIn { from { opacity:0; transform:translateY(12px) scale(.92); }
  to { opacity:1; transform:translateY(0) scale(1); } }
.glb-dcell { animation:riseIn var(--motion-switch) backwards; }
.glb-dcell:nth-child(2) { animation-delay:40ms; }
.glb-dcell:nth-child(3) { animation-delay:80ms; }
.glb-dcell:nth-child(4) { animation-delay:var(--motion-micro); }
.glb-dcell:nth-child(5) { animation-delay:var(--motion-micro); }
.glb-dcell:nth-child(6) { animation-delay:var(--motion-micro); }
/* ⑤ 扇面 stagger 加大: 位移+缩放, 45ms 阶梯, back 缓动 */
.glb-fancard { opacity:0; transform:translate(-50%,-18%) scale(.78);
  transition:opacity var(--motion-back), transform var(--motion-back),
    box-shadow var(--motion-micro), border-color var(--motion-micro); }
.glb-cluster.fan-on:not(.open) .glb-fancard { opacity:1;
  transform:translate(-50%,-50%) scale(1); }
.glb-fan2 .glb-fancard:nth-of-type(1) { transition-delay:0ms,0ms,0ms,0ms; }
.glb-fan2 .glb-fancard:nth-of-type(2) { transition-delay:45ms,45ms,0ms,0ms; }
.glb-fan2 .glb-fancard:nth-of-type(3) { transition-delay:90ms,90ms,0ms,0ms; }
.glb-fan2 .glb-fancard:nth-of-type(4) { transition-delay:var(--motion-micro),var(--motion-micro),0ms,0ms; }
/* ⑤ 海报入场加大 + 行 stagger */
.glb-cluster.open .glb-poster { animation:posterIn var(--motion-back); }
@keyframes posterIn {
  from { opacity:0; transform:translate(-10px,52px) translate(-50%,-50%) scale(.9); }
  to { opacity:1; transform:translate(-10px,34px) translate(-50%,-50%) scale(1); } }
@media (max-width:820px) {
  @keyframes posterIn {
    from { opacity:0; transform:translate(-36px,42px) translate(-50%,-50%) scale(.84); }
    to { opacity:1; transform:translate(-36px,26px) translate(-50%,-50%) scale(.94); } }
}
.glb-cluster.open .glb-prow { animation:riseIn var(--motion-switch) backwards; }
.glb-cluster.open .glb-prow:nth-of-type(2) { animation-delay:50ms; }
.glb-cluster.open .glb-prow:nth-of-type(3) { animation-delay:100ms; }
.glb-cluster.open .glb-prow:nth-of-type(4) { animation-delay:var(--motion-micro); }
.glb-cluster.open .glb-prow:nth-of-type(5) { animation-delay:var(--motion-micro); }
/* ⑤ SheetCover 联动加大: 下层暗化 .72 + 缩 .99 */
  opacity:.72; transform:scale(.99); }
/* ⑦ 拖拽抬升加大 */
.cmd-globe.dragging canvas { transform:scale(1.03); }

/* ===== cmd26 侧栏切换动画 (skill 双模导航: 滑动指示+微反馈+方向感知) ===== */
/* ① 指示器: back 过冲滑动 (位置/高度插值), 移动中辉光加深+左金条伸展 */
.nav-ind::before { content:""; position:absolute; left:5px; top:50%;
  width:3px; height:44%; border-radius:3px; background:#C9972F;
  transform:translateY(-50%) scaleY(.45); opacity:.55;
  transition:transform var(--motion-back), opacity var(--motion-micro); }
.nav-ind.moving { box-shadow:0 12px 30px rgba(201,151,47,.55),
  inset 0 1px 0 var(--c-fff); }
.nav-ind.moving::before { transform:translateY(-50%) scaleY(1.25); opacity:1; }
.bottombar .nav-ind::before { left:50%; top:auto; bottom:4px; width:44%;
  height:3px; transform:translateX(-50%) scaleX(.45); }
.bottombar .nav-ind.moving::before { transform:translateX(-50%) scaleX(1.25); }
/* ② 图标微动: 选中放大+轻旋, 未选中回落 (micro 档) */
.iconrail button .ni, .bbar-btn .ni { display:grid; place-items:center;
  transition:transform var(--motion-micro), color var(--motion-micro),
    opacity var(--motion-micro); }
.iconrail button.on .ni { transform:scale(1.15) rotate(-4deg); }
.bbar-btn.on .ni { transform:scale(1.18) translateY(-2px) rotate(-4deg); }
@media (hover:hover) {
  .iconrail button:not(.on):hover .ni { transform:scale(1.1) rotate(3deg); }
  .bbar-btn:not(.on):hover .ni { transform:scale(1.1); }
}
/* ③ 标签交叉 + 选中项位移: 侧栏右移, 底栏上移; 颜色/字重同拍过渡 */
.iconrail button .rlabel, .bbar-btn .rlabel {
  transition:transform var(--motion-micro), color var(--motion-micro),
    opacity var(--motion-micro); }
.iconrail button { transition:transform var(--motion-switch),
    color var(--motion-micro), background-color var(--motion-micro),
    opacity var(--motion-micro); }
.iconrail button.on { transform:translateX(4px); font-weight:800; }
.iconrail button.on .rlabel { transform:translateX(2px); }
.iconrail button:not(.on) .rlabel { opacity:.92; }
@media (hover:hover) {
  .iconrail button.on:hover { transform:translateX(6px); }
  .iconrail button:not(.on):hover { transform:translateX(2px); }
}
.iconrail button.on:active { transform:translateX(4px) scale(.97); }
.bbar-btn { transition:transform var(--motion-switch),
    color var(--motion-micro), background-color var(--motion-micro),
    opacity var(--motion-micro); }
.bbar-btn.on { transform:translateY(-2px); font-weight:800; }
.bbar-btn.on .rlabel { transform:translateY(-1px); }
.bbar-btn.on:active { transform:translateY(-2px) scale(.95); }
#viewRoot { position:relative; }
/* 退场旧视图: 绝对定位叠放在新视图之上淡出, 不再 display 硬切 */
.view.view-leaving { display:block !important; position:absolute; z-index:6;
  pointer-events:none; margin:0; will-change:transform,opacity; }

}
/* ===== cmd30 GPT 层 · Muse / Observatory — shell, type and surfaces ===== */
:root {--on-accent:white;--line:var(--rule);--sky:#030d21;
 --ice:#9de2ff;--bad:#be394f;--warn:#996006;--ok:#008669;
}
[data-theme=dark] {--line:var(--rule);
 --bad:#ff92a3;--warn:#ffc974;--ok:#64dbc0;color-scheme:dark;
}
body{background:var(--bg);color:var(--ink);font:14px/1.6 "Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
body::before,body::after,.app::before,.app::after,.views::before,.views::after{display:none}
button,input,select,textarea{font-family:inherit}
button{cursor:pointer}
:focus-visible{outline:3px solid var(--focus);outline-offset:3px}
 width:100%;max-width:none;min-width:0;margin:0;padding:0;border:0;background:none;box-shadow:none;border-radius:0;overflow:visible;backdrop-filter:none}
.app{display:block;min-height:100vh}
.views{display:block;position:relative;padding-bottom:6px}
.mast{height:var(--bar);top:0;z-index:120;backdrop-filter:blur(18px)}
.mast-inner,.tools,.identity,.iconrail,.railctl,.syncbar,#freshPill{display:flex;align-items:center}
.mast-inner{height:100%;width:var(--frame);margin:auto;justify-content:space-between;gap:20px}
.identity{background:none;border:none;letter-spacing:-1.2px;gap:9px}
.identity svg{height:36px}
.iconrail{position:relative;inset:auto;flex-direction:row;justify-content:center;gap:3px;padding:0;margin:0;width:auto;height:auto;border:0;box-shadow:none;overflow:visible;background:none;backdrop-filter:none}
.iconrail button,.iconrail button.on,.iconrail button.railsub{position:relative;display:flex;align-items:center;justify-content:center;flex:none;gap:3px;padding:0 clamp(10px,1.12vw,20px);height:40px;min-height:0;width:auto;margin:0;border:none;background:none;box-shadow:none;border-radius:var(--r-sm);color:#aec0d9;opacity:1;font-weight:500;font-size:15px;line-height:1;transform:none;white-space:nowrap}
.iconrail button .rlabel,.iconrail button.on .rlabel{font-size:14px;transform:none;letter-spacing:.015em;opacity:1}
.iconrail button.on,.iconrail button:hover{color:white}
.iconrail button:hover:not(.on){background:#ffffff0c}
.nav-ind,.nav-ind.moving{background:linear-gradient(135deg,#a6d8ff33,#c1d4ff15);border:1px solid #c3e4ff35;box-shadow:inset 0 1px #ffffff20,0 4px 14px #0002;border-radius:12px}
.tools,.railctl{gap:9px;margin:0;flex:none}
.iconbtn,.gsearch input{height:39px;color:#eff6ff;background:#ffffff0c;border:1px solid #b2cefa30;box-shadow:inset 0 1px #fff1;border-radius:12px}
.iconbtn{padding:8px}
.iconbtn:hover{background:#ffffff24}
.gsearch{width:clamp(128px,13vw,230px);margin:0;flex:none;min-width:0;max-width:none;position:relative}
#gq{width:100%;padding:0 42px 0 15px;background:#ffffff0e;color:#f4f8ff;font-size:14px;border:1px solid #aacaff38;box-shadow:none}
#gq::placeholder{color:#b5c7df}
.gsearch .kbdhint{right:12px;color:white}
.kbdhint kbd{background:none;color:#b6cae4;border:none;box-shadow:none;padding:0 1px}
.gsearch:not(:focus-within):has(input:placeholder-shown) .gclear,.gsearch:focus-within .kbdhint,.gsearch:has(input:not(:placeholder-shown)) .kbdhint{display:none}
.gresults{width:min(460px,89vw);right:0;left:auto;top:48px;background:var(--paper);color:var(--ink);border:1px solid var(--rule);z-index:160}
.syncbar{position:static;gap:14px;color:inherit;font-size:12px;flex:none;white-space:nowrap}
#freshPill{border:none;gap:6px;color:inherit;background:none;font-size:inherit}
#freshPill svg{width:16px;height:16px}
.syncbar .lbl{color:inherit;font-size:12px}
.syncbar .switch{margin:0;gap:7px}
.syncbar .switch input:checked+.tr{background:#2587d9}
.app:has(#view-overview.on) .switch .tr{border:1px solid #fff4}
.views>.view:not(.view-overview){width:var(--frame);margin:0 auto;padding:0;min-height:50vh}
#viewRoot .view.view-leaving{margin:0}
#viewRoot:not([data-view=overview]){padding-top:80px}
#region-alerts{width:var(--frame);margin:0 auto 12px}
#viewRoot[data-view=overview] #region-alerts,#region-alerts:empty{display:none}
.alertbar.topalert{box-shadow:none;color:var(--warn);padding:12px 18px}
.vhead{display:flex;align-items:baseline;gap:22px;flex-wrap:wrap;padding:0;margin:0 0 26px;border:none;background:none}
.vhead h2{margin:0;font-size:clamp(28px,2.45vw,40px);letter-spacing:-.045em;font-weight:650;line-height:1.35;color:var(--ink)}
.vsub,.vhead .vsub{font-size:14px;color:var(--dim);font-weight:400;margin:0}
/* Main observation stage */
.sky{position:relative;isolation:isolate;display:grid;align-items:center}
.brief{grid-area:1/1;position:relative;z-index:1;max-width:570px;padding:54px 0 22px}
.cmd-date,.cmd-title,.cmd-sub{width:auto;max-width:none;color:white;text-shadow:none;margin:0;padding:0;text-wrap:pretty}
.cmd-date{font-size:14px;font-weight:500;color:#b8d4f1;letter-spacing:.06em}
.cmd-title{letter-spacing:-.04em;margin:14px 0 16px}
.cmd-gold{color:#7af1d3;background:none;-webkit-text-fill-color:currentColor;margin-left:.08em}
.cmd-badword{color:#ff9887}
.cmd-sub{font-size:15px;line-height:1.85;letter-spacing:.02em;color:#d3e3fb;max-width:32em}
.orbit-stage{grid-area:1/2;position:relative;display:grid;place-items:center;isolation:isolate}
.orbit-stage::before,.orbit-stage::after{content:"";position:absolute;width:103%;height:43%;border-radius:50%;border:1px solid #98cbff44;transform:rotate(-19deg);pointer-events:none}
.orbit-stage::after{transform:rotate(23deg);width:95%;height:59%;border-color:#aadfff25}
.cmd-globe{position:relative;inset:auto;opacity:1;pointer-events:auto;width:clamp(360px,30vw,480px);margin:0;transform:none;touch-action:none;cursor:grab}
.cmd-globe::before{display:none}
.glb-card::before,.glb-cluster-mini::before{display:none}
.glb-tag:not(.open) .glb-card,.glb-cluster-mini{border:1px solid #fff9;box-shadow:0 5px 20px #0003,inset 0 1px white}
.glb-mini-days{color:#375575}
.glb-tag.open .glb-card{color:#122642}
.cmd-stats,.cmd-grid,.cmd-grid2,.ov-evidence{width:var(--frame);max-width:none;margin:var(--gap) auto 0}
.cmd-stats{grid-template-columns:repeat(5,minmax(0,1fr));margin-top:-51px;border:1px solid var(--rule);border-radius:22px;position:relative;z-index:3;padding:24px 0}
.cmd-stat{display:flex;align-items:center;justify-content:center;gap:14px;background:none;-webkit-backdrop-filter:none;backdrop-filter:none;box-shadow:none;border:0;border-radius:0;margin:0;padding:0 12px;min-width:0;min-height:58px}
.cmd-stat+.cmd-stat{border-left:1px solid var(--rule)}
.cmd-stat-ic{display:grid;place-items:center;background:var(--wash);border-radius:var(--r-md);width:44px;height:44px;color:var(--accent);flex:none}
.cmd-stat-ic svg{width:23px;height:23px;color:inherit}
.cmd-stat-tx{display:flex;flex-direction:column;gap:5px}
.cmd-stat-tx b{font:600 25px/1.15 "Segoe UI","Microsoft YaHei",sans-serif;color:var(--ink);letter-spacing:-.02em}
.cmd-stat-tx>span{font-size:13px;color:var(--dim);white-space:nowrap}
.cmd-delta{font-size:12px}
.cmd-grid,.cmd-grid2{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr);align-items:start;gap:var(--gap)}
.cmd-grid2{grid-template-columns:repeat(2,minmax(0,1fr))}
.cmd-nodes,.cmd-card,.cmd-alert,.panel,.rankcard,.watchcard,.evidence,.md-pane,.md-row,.dl-section{
 border:1px solid var(--rule);background:var(--paper);border-radius:var(--r-lg);color:var(--ink);box-shadow:var(--lift);-webkit-backdrop-filter:none;backdrop-filter:none;min-width:0}
.cmd-nodes,.cmd-card,.cmd-alert,.panel,.watchcard,.dl-section{padding:24px}
.cmd-nodes{order:-1}
.cmd-card-h,.cmd-alert .cmd-card-h{display:flex;align-items:center;justify-content:space-between;margin:0 0 20px;padding:0;height:28px}
.cmd-card-h h3,.cmd-alert .cmd-card-h h3,.panel h3{font-size:18px;letter-spacing:-.015em;color:var(--ink);font-weight:650}
.cmd-card-h button,.cmd-alert .cmd-more,.cmd-link{color:var(--accent);background:none;border:none;box-shadow:none;font-weight:500}
.cmd-online{color:var(--dim);font-size:12px;font-weight:400;margin-left:10px}
.cmd-node-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.cmd-node{display:flex;gap:11px;align-items:center;background:var(--wash);box-shadow:none;border:1px solid transparent;border-radius:var(--r-md);padding:13px 14px;min-height:68px;-webkit-backdrop-filter:none;backdrop-filter:none;color:var(--ink)}
.cmd-node:hover{border-color:var(--accent);box-shadow:none}
.cmd-node-ic{width:34px;height:34px;box-shadow:none;filter:none;flex:none}
.cmd-node-ic svg{width:32px;height:32px;filter:none}
.cmd-node-tx{display:grid;grid-template-columns:1fr auto;align-items:center;gap:4px;width:100%}
.cmd-node-tx b{font-size:14px;color:var(--ink);font-weight:600}
.cmd-node-tx span{color:var(--dim);font-size:12px;white-space:nowrap}
.cmd-node-tx .cmd-node-exp{grid-column:1/-1;color:var(--dim)!important}
.cmd-node.st-bad .cmd-node-tx span:not(.cmd-node-exp){color:var(--bad)}
.cmd-node.st-warn .cmd-node-tx span:not(.cmd-node-exp){color:var(--warn)}
.cmd-alert{max-height:421px;overflow:auto;scrollbar-width:thin}
.cmd-alert-row{display:grid;grid-template-columns:1fr auto;width:100%;max-width:none;margin:0;padding:14px 0;border:0;border-top:1px solid var(--rule);border-radius:0;background:none;box-shadow:none;color:var(--ink);backdrop-filter:none}
.cmd-alert-row b{font-size:14px;font-weight:600}
.cmd-alert-row>span{grid-column:1/-1;font-size:13px;color:var(--dim)}
.cmd-alert-row .cmd-alert-meta{grid-area:1/2;font-size:0;margin:0;gap:0}
.cmd-alert-meta i{color:var(--bad);background:color-mix(in srgb,var(--bad) 9%,transparent);font-size:12px;border-radius:7px;line-height:1.5}
.cmd-alert-row:hover{background:var(--wash);transform:none}
.cmd-alert-empty,.cmd-ev-empty,.cmd-card,.cmd-ev{color:var(--dim)}
footer{color:var(--dim);margin:10px auto 0;font-size:12px}
/* Personal edition */
:root {
 --ink:#302f28;--dim2:#726e60;--ink-rgb:48,47,40;--dim-rgb:101,101,88;
 --bg:#f6f3eb;--paper:#fbf9f3;--wash:#f0ede4;--rule:#dedbcf;--accent:#745136;--accent2:#67452b;--accent-rgb:116,81,54;
 --focus:#a67946;--lift:none;--frame:min(86vw,1320px);--bar:84px;--gap:32px;
 --serif:"Songti SC","STSong","SimSun","Noto Serif CJK SC",serif;
 --soft:cubic-bezier(.16,1,.3,1);--border:var(--rule);--motion-switch:360ms var(--soft);--motion-micro:240ms var(--soft);--motion-back:520ms var(--soft);--motion-page:540ms var(--soft);
}
[data-theme=dark] {
 --bg:#202521;--paper:#282e29;--wash:#30372f;--rule:#41493f;--ink:#ede9de;--dim2:#b5b4a9;
 --ink-rgb:237,233,222;--dim-rgb:191,189,178;--accent:#edd1a7;--accent-rgb:237,209,167;--accent2:#e8bd94;--on-accent:#27251e;
}
html{scrollbar-gutter:stable;scroll-padding-top:var(--bar)}
*,*::before,*::after{transition-property:transform,opacity,clip-path!important;transition-timing-function:var(--soft)!important;animation-timing-function:var(--soft)}
.pulse,.dot,.view.on{animation:none}
button:active{transform:scale(.978)}
.mast{position:fixed;inset:0 0 auto;color:var(--ink);box-shadow:none;backdrop-filter:none}
.mast::after{content:"";position:absolute;inset:auto 7% 0;height:1px;background:currentColor;opacity:.14}
.mast.over-paper{background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(20px)}
.app:has(#view-overview.on) .mast:not(.over-paper){background:transparent}
.mast .iconrail button,.mast .iconrail button:hover{color:var(--ink);text-shadow:none}
.mast .iconrail .rlabel{color:var(--ink);text-shadow:none}
.mast .iconbtn{color:var(--ink);box-shadow:none;filter:none}
.mast .iconbtn svg{filter:none}
[data-theme=dark] .glb-tag:not(.open) .glb-card{color:#322e28}
.identity{color:inherit;font:600 19px/1 var(--serif);letter-spacing:.09em}
.identity svg{width:48px;height:40px}
.iconrail,.bottombar{color:var(--ink);text-shadow:none;mask:none;-webkit-mask:none}
.iconrail button,.iconrail button.on,.iconrail button.railsub,.iconrail button:hover:not(.on){color:inherit;background:none;border:0;box-shadow:none;opacity:.72;transform:none}
.iconrail button:is(.on,:hover){opacity:1}
.iconrail button .rlabel{color:var(--ink);text-shadow:none;font-size:14px;letter-spacing:.06em}
.nav-ind,.nav-ind.ready{position:absolute;left:0;top:auto;bottom:0;width:18px;height:1.5px;border:0;box-shadow:none;background:currentColor;opacity:.85;transition:transform .55s var(--soft)}
.iconbtn,.iconbtn:hover,#gq,#freshPill{color:inherit;background:none;border:0;box-shadow:none}
.iconbtn:hover,.identity:hover{transform:translateY(-2px)}
.gsearch{width:120px}
#gq{font:14px inherit;border-radius:0;border-bottom:1px solid #99886d66;padding-left:0}
#gq::placeholder,.kbdhint kbd{color:inherit;opacity:.8}
.kbdhint{right:0}
.gsearch .kbdhint,.gclear,.railctl,.tools{color:inherit}
.tools{gap:18px}
.railctl{gap:2px}
.bellbdg{background:#964730;color:#fff6ed}
#menuKey,.vhead,.bottombar{display:none}
#enterHome:hover span+span{transform:translateY(5px)}
#enterHome span+span{font:20px Georgia,serif}
@keyframes unfold{0%{clip-path:inset(50% 38% 50% 38%);transform:scale(1.08)}100%{clip-path:inset(0);transform:scale(1)}}
@keyframes typeset{from{transform:translateY(110%);opacity:.3}to{transform:translateY(0);opacity:1}}
@keyframes quietIn{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:translateY(0)}}
/* Desk */
#homeDesk{scroll-margin-top:0;padding-top:54px}
.syncbar .switch input:checked+.tr{background:var(--accent)}
.sky{width:var(--frame);margin:0 auto;padding:30px 0;min-height:0;background:none;grid-template-columns:1.15fr 1fr}
.brief{padding:24px 0;max-width:90%}
.cmd-title,.cmd-date,.cmd-sub,.cmd-gold{color:var(--ink)}
.cmd-title{font:500 clamp(34px,3.45vw,56px)/1.3 var(--serif);letter-spacing:0}
.cmd-date,.cmd-sub{color:var(--dim)}
.cmd-badword{color:var(--bad)}
.orbit-stage::before,.orbit-stage::after{border-color:var(--rule)}
.cmd-globe{width:clamp(290px,26vw,410px)}
.cmd-globe canvas{filter:saturate(.34) sepia(.27)}
.glb-tag:not(.open) .glb-card{transform:translate(0,calc(var(--dy)*var(--glb-k))) translate(-50%,-50%) scale(var(--gs))}
.glb-tag:not(.open) .glb-card,.glb-cluster-mini{background:#fcf8eeed;color:#332f2b;border-color:#fff9;box-shadow:0 4px 15px #332d211a}
.glb-mini-days{color:#685440}
.glb-tag.open .glb-card{background:var(--paper);color:var(--ink)}
.cmd-globe:has(.open) canvas{transform:scale(.965);opacity:.7}
.measures{margin-top:24px}
summary{cursor:pointer}
.measures summary{color:var(--accent);font-size:14px}
.cmd-stats{width:100%;margin:16px 0;display:flex;flex-wrap:wrap;background:none;box-shadow:none;padding:0;gap:12px 20px;border:none}
.cmd-stat,.cmd-stat+.cmd-stat{padding:0;gap:4px;border:0}
.cmd-stat-tx b{font-size:18px}
.cmd-stat-ic{display:none}
.cmd-grid,.cmd-grid2{gap:5vw;margin:0 auto}
.cmd-grid2{margin-top:40px}
.cmd-card,.cmd-nodes,.cmd-alert,.panel,.watchcard,.rankcard,.evidence,.dl-section,.md-pane,.md-row{
 border-radius:0;box-shadow:none;background:transparent;border:none;border-top:1px solid var(--rule);padding:26px 0;backdrop-filter:none}
.cmd-alert{max-height:435px}
.cmd-node,.cmd-node:hover{background:transparent;border:0;border-bottom:1px solid var(--rule);border-radius:0;padding:14px 0}
.cmd-node-grid{column-gap:24px;row-gap:0}
.cmd-node-ic{display:none}
.cmd-node-exp{color:var(--dim)!important}
.cmd-card-h h3,.cmd-alert .cmd-card-h h3,.panel h3,.dl-section h3{font:600 21px var(--serif)}
.cmd-card-h button,.cmd-link,.cmd-alert .cmd-more{font-size:13px}
.cmd-alert-row:hover,.cmd-node:hover,.watchrow:hover{transform:translateX(3px);background:transparent}
.cmd-alert-meta i{color:var(--bad)}
#viewRoot:not([data-view=overview]){padding-top:var(--bar)}
.channel-banner{width:var(--frame);margin:0 auto;padding:14px 0 10px}
.channel-banner>div{display:flex;align-items:baseline;gap:14px;flex-wrap:nowrap;min-width:0}
.channel-banner p{font-size:13px;letter-spacing:.02em;color:var(--dim);margin:0}
#viewRoot[data-view=overview] .channel-banner{display:none}
.alertbar.topalert{border:0;border-radius:8px;margin:0;background:color-mix(in srgb,var(--warn) 7%,var(--bg));padding:12px 16px}
.inbox{display:grid;grid-template-columns:minmax(0,1fr) minmax(295px,32%);gap:18px 5%;align-items:start}
.inbox>*{min-width:0;margin:0}
.message-list,.message-side{display:flex;flex-direction:column;gap:18px}
.message-list>*,.message-side>*{margin:0}
.inbox .rmeta:empty{display:none}
.inbox .toolbar{display:flex}
.inbox .feedbar{margin:0}
.tsec,.tsec+.tsec{margin:0}
.topomob :is(.tm-chip,.tm-hub),.nextcard,.msg .bubble{background:var(--wash);box-shadow:none;border:1px solid var(--rule);border-radius:var(--r-sm);color:var(--ink)}
.topo .tnode rect{fill:var(--wash);stroke:var(--rule)}
.topo .telabel{stroke:var(--bg)}
.tm-name,.tm-sub,.cmd-alert-empty{color:var(--ink)}
#channelName{height:auto;max-height:none;line-height:1.3;margin:0;font:650 20px/1.3 var(--serif);color:var(--ink);white-space:nowrap;flex:none}
#channelDescription{line-height:1.3;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
#topBtn{background:var(--paper);color:var(--ink);box-shadow:none;border:1px solid var(--rule)}
#homeDesk .cmd-node-exp{color:var(--dim)!important}
#homeDesk .cmd-alert-meta i{font-style:normal}
#homeDesk .cmd-alert-row .cmd-alert-meta{align-self:center}
.mast .iconbtn,.mast .iconbtn::before{background:transparent}
.mast .iconbtn:hover{background:var(--wash)}
.mast .iconbtn svg{color:inherit}
.mast .iconrail .bdg{background:#914d35}

.inbox .compose,.inbox .feedbar{background:var(--wash);box-shadow:none;border-radius:var(--r-md);border:1px solid var(--rule);padding:20px}
.inbox .feedbar{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.inbox .fbcell{box-shadow:none;border:none;background:none;padding:0;color:var(--dim)}
.inbox .toolbar{gap:6px;flex-wrap:wrap}

.inbox .compose textarea{min-height:156px;background:var(--paper);border:1px solid var(--rule);color:var(--ink);font-size:15px}
.inbox .crow{justify-content:end}
.seg,.toolbar,.scalebar,.evhead,.hctl{flex-wrap:wrap}
.seg button,.toolbar button,.btn,.dynfilter button,.evfilter button,.scalebar button,.hrange button,.hmetric button,.file-index a,.hexp,.hovl,.diagbtn,.dl-btn{
 border:1px solid var(--rule);color:var(--dim);border-radius:9px;box-shadow:none;background:transparent;min-height:36px;padding:7px 13px;text-decoration:none;font-size:13px;font-weight:500}
:is(.seg,.toolbar,.dynfilter,.evfilter,.scalebar,.hrange,.hmetric) button.on,.btn.primary,.file-index a:hover,.dl-btn.primary{
 color:var(--bg);background:var(--ink);box-shadow:none;border-color:var(--ink)}
.toolbar input.search{background:var(--paper);border:1px solid var(--rule);border-radius:8px}
.inbox .hint,.hint,.dl-sub,.watchgo{color:var(--dim);font-size:13px}
.inbox .seg{display:flex;gap:5px}
.inbox .seg button{padding:5px 8px}
.empty{display:grid;place-items:center;min-height:140px;color:var(--dim);font-size:15px;text-align:center}
.view-machines.on{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr);gap:24px 4%;align-items:start}
#region-machines{grid-column:1/-1}
.watchhead,.tgroup,.rankhead,.evhead h2{font-size:17px;font-weight:600;letter-spacing:0}
.watchrow{gap:12px;padding:14px 2px;border-color:var(--rule);font-size:14px;color:var(--dim);text-align:left}
.watchwhat b{color:var(--ink);margin:0 8px}
.watchwhat i{font-size:12px;font-style:normal;color:var(--bad)}
.watchwhat .status-warn{color:var(--warn)}
.md-row,.md-pane{padding:18px}
.md-row.on,.trow{background:var(--wash);border-color:var(--rule);box-shadow:none;border-radius:10px}
#region-tasks{display:grid;grid-template-columns:1fr 1fr;gap:28px 5%}
#region-tasks>*:not(.tsec){grid-column:1/-1}
.tsec{min-width:0}
.tgrid{display:grid;grid-template-columns:minmax(0,1fr)}
.trow .ic,.ptitle::before,.evhead h2::before{display:none}
.evhead{display:flex;gap:16px;align-items:center}
.evidence{margin-top:16px}
.evidence summary{color:var(--ink);font-size:16px}
.scalebar{padding:12px 0;background:none;border:none;box-shadow:none}
.file-index{display:flex;gap:10px;margin-bottom:30px}
.dl-section{scroll-margin-top:15px}
#mc-commands>div>div{background:var(--wash);border-radius:var(--r-xs);padding:20px}
#mc-commands table{border:0!important}
#mc-commands td{padding:11px 0!important}
#mc-commands td+td{padding-left:14px!important}
footer{padding:8px 0 2px}
@media(max-width:1150px){
 :root{--frame:92vw}
 .iconrail button,.iconrail button.railsub,.iconrail button.on{padding:0 8px}
 .tools{gap:6px}
 .gsearch{width:98px}
}
@media(max-width:1023px){
 :root{--frame:89vw;--bar:70px;--gap:20px}
 .mast-inner{gap:8px}
 .identity{font-size:17px;white-space:nowrap}
 .identity svg{width:38px}
 #menuKey{display:grid;align-content:center;gap:6px;height:42px;background:transparent;color:inherit;border:none;padding:7px}
 #menuKey span{width:22px;height:1.5px;background:currentColor;transition:transform .48s var(--soft)}
 .menu-open #menuKey span:first-child{transform:translateY(3.75px) rotate(45deg)}
 .menu-open #menuKey span:last-child{transform:translateY(-3.75px) rotate(-45deg)}
 .iconrail{display:none;max-height:calc(100svh - 90px);overflow-y:auto;position:absolute;top:calc(100% + 5px);right:5vw;width:min(340px,90vw);background:color-mix(in srgb,var(--paper) 94%,transparent);border:1px solid var(--rule);border-radius:18px;padding:14px;-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);box-shadow:0 22px 64px #211c1629}
 .menu-open .iconrail{display:grid;grid-template-columns:1fr;animation:quietIn .42s both}
 .menu-open .iconrail button{justify-content:start;gap:16px;min-height:44px;padding:0 16px}
 .menu-open .iconrail button.on{background:var(--wash);border-radius:10px}
 .menu-open .iconrail .ni{display:grid}
 .nav-ind{display:none}
 .menu-open .views{opacity:.65;transform:scale(.99);transform-origin:50% var(--depth-origin,0)}
 .views{transition:opacity var(--motion-back),transform .45s}
 .cmd-grid,.cmd-grid2,.view-machines.on{grid-template-columns:minmax(0,1fr)}
 .cmd-alert{max-height:none}
 .inbox{display:flex;flex-direction:column}
 .inbox>*{width:100%}
 .message-side{order:-1}
 .message-side .feedbar{display:flex;flex-wrap:wrap;gap:12px;padding:14px}
 .message-side .fbcell{flex:1 1 110px}
 #mc-commands>div{grid-template-columns:1fr!important}
 .inbox .compose textarea{min-height:98px}
}
@media(max-width:760px){
 .sky{grid-template-columns:1fr;gap:12px}
 .brief{grid-area:auto;max-width:none}
 .orbit-stage{grid-area:2/1}
 .cmd-globe{width:min(78vw,345px)}
 .orbit-stage{min-width:0}
 .glb-tag.open .glb-card{transform:translate(calc(var(--center-x,0px) - 50%),calc(var(--center-y,0px) - 50%))}
 .orbit-stage::before{width:96%}
 .cmd-sub{font-size:14px}
 .cmd-title{font-size:35px}
 .cmd-grid2{margin-top:0}
 .cmd-card,.cmd-nodes,.cmd-alert{padding:20px 0}
 .cmd-node-grid{gap:0 16px}
 .cmd-node-tx{grid-template-columns:1fr}
 .cmd-node-tx b{white-space:normal}
 .cmd-node-tx .cmd-node-exp{font-size:12px}
 .cmd-card-h h3,.cmd-alert .cmd-card-h h3{font-size:18px}
 .cmd-online{font-size:12px;margin-left:2px}
 .cmd-link{font-size:12px}
 .cmd-alert-row b{font-size:13px}
 .channel-banner{padding:10px 0 8px}
 .channel-banner>div{gap:10px}
 #channelName{font-size:18px}
 .channel-banner p{font-size:12px}
 .syncbar{gap:8px}
 .syncbar .agetext,.syncbar .lbl,.syncbar .switch{display:none}
 .mast-inner{gap:6px}
 .mast .iconrail button,.mast .iconrail button.on{padding:0 7px}
 .mast .identity .sisters{width:56px;height:34px}
 #menuKey{width:44px;height:44px}
  .gsearch{width:58px}
 #gq{font-size:14px;padding:0 2px}
 .gsearch:focus-within{position:absolute;left:5vw;right:5vw;width:auto;z-index:20;background:var(--bg);padding:6px 14px;border-radius:12px}
 .gresults{left:0;right:auto;top:52px}
 .kbdhint{display:none}
 #region-tasks{grid-template-columns:minmax(0,1fr)}
 .identity{gap:4px}
 .iconbtn{padding:6px}
 .file-index{gap:5px}
 .file-index a{font-size:12px;padding:8px}
 .trend-pair{grid-template-columns:minmax(0,1fr)}
 .feedbar,.seg,.toolbar,.evhead,.dynfilter,.evfilter{min-width:0;flex-wrap:wrap}
}
@media(max-width:360px){.identity span{display:none}.cmd-node-grid{grid-template-columns:1fr}}

/* ===== cmd31 动效库吸收（手写实现，无第三方脚本） ===== */
/* ① number-flow 式数字逐位滚动 */
.cmd-stat-tx b .nf-col{display:inline-block;height:1.15em;overflow:hidden;vertical-align:top}
.cmd-stat-tx b .nf-strip{display:flex;flex-direction:column;transition:transform .65s cubic-bezier(.22,1,.36,1)}
.cmd-stat-tx b .nf-strip i{font-style:normal;height:1.15em;line-height:1.15em;text-align:center}
/* ② SpinKit 式三点弹跳加载 */
.sk-dots{display:none;gap:3px;align-items:center;margin-left:2px}
.sk-dots.on{display:inline-flex}
.sk-dots i{width:5px;height:5px;border-radius:50%;background:#B8860B;animation:skBounce 1.1s ease-in-out infinite}
.sk-dots i:nth-child(2){animation-delay:var(--motion-micro)}
.sk-dots i:nth-child(3){animation-delay:var(--motion-switch)}
@keyframes skBounce{0%,80%,100%{transform:scale(.45);opacity:.45}40%{transform:scale(1.15);opacity:1}}
#freshPill.refreshing svg{animation:skSpin .9s linear infinite}
@keyframes skSpin{}
/* ③ micron 式果冻/弹跳微交互 */
@keyframes micronJelly{0%{transform:scale(1,1)}25%{transform:scale(.92,1.08)}45%{transform:scale(1.07,.94)}65%{transform:scale(.97,1.03)}82%{transform:scale(1.02,.99)}100%{transform:scale(1,1)}}
.jelly{animation:micronJelly .55s cubic-bezier(.22,1,.36,1)}
@keyframes micronBounce{35%{transform:translateY(-5px)}60%{transform:translateY(1px)}80%{transform:translateY(-2px)}}
.bouncy{animation:micronBounce .5s cubic-bezier(.22,1,.36,1)}
/* ④ Magic UI 式流光边框（异常卡）+ 光晕扫过（主按钮） */
@property --shine-a{syntax:'<angle>';initial-value:0deg;inherits:false}
.cmd-alert::after{content:"";position:absolute;inset:0;border-radius:inherit;padding:1.6px;pointer-events:none;z-index:2;
 background:conic-gradient(from var(--shine-a),transparent 0 62%,rgba(255,215,130,.95) 78%,rgba(255,255,255,.95) 84%,transparent 96%);
 -webkit-mask:linear-gradient(var(--c-000) 0 0) content-box,linear-gradient(var(--c-000) 0 0);-webkit-mask-composite:xor;
 mask:linear-gradient(var(--c-000) 0 0) content-box,linear-gradient(var(--c-000) 0 0);mask-composite:exclude;
 animation:shineSweep 3.6s linear infinite}
.cmd-alert.lvl-calm::after{animation-duration:6s;opacity:.55}
@keyframes shineSweep{to{--shine-a:360deg}}
.btn.primary{position:relative;overflow:hidden}
.btn.primary::after{content:"";position:absolute;inset:0;pointer-events:none;
 background:linear-gradient(105deg,transparent 35%,rgba(255,255,255,.55) 50%,transparent 65%);
 transform:translateX(-130%);transition:transform .7s cubic-bezier(.22,1,.36,1)}
.btn.primary:hover::after{transform:translateX(130%)}
/* ⑤ lucide-animated 式导航图标悬停小动作（每项不同） */
@media (hover:hover){
 .iconrail button:hover .ni svg,.bbar-btn:hover .ni svg{animation:icoSwing .6s cubic-bezier(.22,1,.36,1)}
 .iconrail button:nth-of-type(2):hover .ni svg{animation-name:icoBounce}
 .iconrail button:nth-of-type(3):hover .ni svg{animation-name:icoPulse}
 .iconrail button:nth-of-type(4):hover .ni svg{animation-name:icoSpin}
 .iconrail button:nth-of-type(5):hover .ni svg{animation-name:icoShake}
 .iconrail button:nth-of-type(6):hover .ni svg{animation-name:icoBounce}
 .iconrail button:nth-of-type(7):hover .ni svg{animation-name:icoSwing}
}
@keyframes icoSwing{0%{transform:rotate(0)}25%{transform:rotate(-13deg)}55%{transform:rotate(9deg)}80%{transform:rotate(-4deg)}100%{transform:rotate(0)}}
@keyframes icoBounce{0%{transform:translateY(0)}35%{transform:translateY(-4px)}65%{transform:translateY(1px)}100%{transform:translateY(0)}}
@keyframes icoPulse{0%{transform:scale(1)}40%{transform:scale(1.22)}100%{transform:scale(1)}}
@keyframes icoSpin{from{transform:rotate(0)}to{transform:rotate(360deg)}}
@keyframes icoShake{0%,100%{transform:translateX(0)}25%{transform:translateX(-2.5px)}55%{transform:translateX(2.5px)}80%{transform:translateX(-1px)}}
@media(prefers-reduced-motion:reduce){
 html:not(.motion-on) *,html:not(.motion-on) *::before,html:not(.motion-on) *::after{animation:none!important;transition:none!important;scroll-behavior:auto!important}
}

/* ===== cmd34 系统修正层（审计 26 条逐条修，见 cmd34 audit.md） =====
   token 收敛 + 对比度 + 触控 + 焦点 + 排印 + 零抖动；数值同值替换为主。 */
:root{--r-xs:10px;--r-sm:12px;--r-md:14px;--r-lg:20px;--r-xl:24px;--r-pill:999px;
 --z-leaving:6;--z-sync:12;--z-sonner:80;--z-mast:120;--z-results:160;
 --type-display:clamp(34px,4.6vw,58px);--type-title:22px;--type-body:14px;--type-small:12.5px;
 --space-group:28px;--space-card:18px;--dim:#42597a;--dim2:#4d637f}
[data-theme=dark]{--dim:#b9cadd;--dim2:#a7bcd4}
html{scrollbar-gutter:stable}
body{font-size:var(--type-body);min-height:100vh;min-height:100dvh}
h1,h2,h3,.cmd-title,.vhead h2{text-wrap:balance}
p,.cmd-sub,.vsub{text-wrap:pretty}
.num{font-variant-numeric:tabular-nums}
::selection{background:rgba(232,161,58,.35);color:inherit}
*{scrollbar-width:thin;scrollbar-color:rgba(120,140,165,.45) transparent}
a:focus-visible,button:focus-visible,input:focus-visible,textarea:focus-visible,
summary:focus-visible,[tabindex]:focus-visible{outline:3px solid var(--focus,#398bff);outline-offset:2px}
img{max-width:100%;height:auto}
/* hero 压缩：健康结论进首屏可见区（审计1） */
.sky{min-height:min(54svh,600px)}
.brief{padding-top:34px}
/* 触控目标 >=44px（审计10） */
.iconrail button{height:44px;min-height:44px}
.iconbtn{width:44px;height:44px;min-height:44px}
.btn{min-height:44px}
.sonner-item button{padding:10px;margin:-6px -6px -6px 0;min-width:36px;min-height:36px}
@media(max-width:1023px){#menuKey{width:44px;height:44px}}
@media(max-width:760px){
 .iconbtn{width:44px;height:44px;padding:9px}
 .gsearch{width:96px}
 .gsearch{transition:width var(--motion-switch)}
 .sky{min-height:min(64svh,620px)}
  :root{--type-display:32px;--space-group:18px;--space-card:14px}
}
/* z-index 体系同值收敛（审计18） */
.mast{z-index:var(--z-mast)}
.gresults{z-index:var(--z-results)}
#sonner{z-index:var(--z-sonner)}
.view.view-leaving{z-index:var(--z-leaving)}
/* cmd65 切画面隔离: 300ms 交叉过渡期间冻结双视图环境动画与玻璃模糊,
   合成器只跑 transform/opacity; 过渡结束摘类恢复, 观感不变。 */
#viewRoot.view-switching .view{will-change:transform,opacity}
#viewRoot.view-switching .view *,#viewRoot.view-switching .view *::before,#viewRoot.view-switching .view *::after{animation-play-state:paused!important;-webkit-backdrop-filter:none!important;backdrop-filter:none!important}
#viewRoot .view.view-leaving{pointer-events:none;contain:layout style}
.syncbar{z-index:var(--z-sync)}
/* 深色 mast 走 token（审计22） */
.mast{background:color-mix(in srgb,var(--bg) 94%,transparent);color:var(--ink)}
#gq::placeholder{color:inherit;opacity:.85}
/* cmd35 系统层: 颜色 token 收敛 + 懒加载骨架（数值同原硬编码，零视觉变化） */
:root{--c-fff:#fff;--c-000:#000;--c-111111:#111111;--c-3f5069:#3f5069;--c-e8a13a:#e8a13a;--c-0a0a0a:#0a0a0a;--c-f5f5f5:#f5f5f5;--c-42546e:#42546e;--c-b31942:#b31942;--c-c0392b:#c0392b;--c-3a2e12:#3a2e12;--c-e8eef7:#e8eef7;--c-d6452b:#d6452b;--c-1c2b3d:#1c2b3d;--c-d94f3d:#d94f3d;--c-e8f1fc:#e8f1fc;--c-14213d:#14213d;--c-16233b:#16233b;--c-c3d2e6:#c3d2e6;--c-c9a24b:#c9a24b;--c-e8cd8a:#e8cd8a;--c-e9b44c:#e9b44c;--c-b45309:#b45309;--c-b7791f:#b7791f;--c-2a1503:#2a1503;--c-f8e7bc:#f8e7bc;--c-efdba6:#efdba6;--c-34c759:#34c759;--c-4a3608:#4a3608;--c-23402e:#23402e;--c-b9c8de:#b9c8de;--c-f5e3b0:#f5e3b0;--c-cdebd8:#cdebd8}
.lazy-skel{display:grid;gap:14px;padding:18px 0}
.lazy-skel i{display:block;height:120px;border-radius:var(--r-lg,20px);
 background:linear-gradient(100deg,rgba(var(--ink-rgb),.05) 40%,rgba(var(--ink-rgb),.11) 50%,rgba(var(--ink-rgb),.05) 60%);
 background-size:200% 100%;animation:lazyShimmer 1.4s linear infinite}
@keyframes lazyShimmer{to{background-position:-200% 0}}
html:not(.motion-on) .lazy-skel i{animation:none}

/* ===== cmd36 A 液态玻璃胶囊顶部切换（大一档） ===== */
:root{--bar:96px}
.mast-inner{gap:16px}
.identity{font-size:22px;gap:11px}
.identity svg{width:56px;height:46px}
.mast .iconrail{position:relative;display:flex;align-items:center;gap:4px;margin:0 auto;
 padding:7px;border-radius:999px;overflow:visible;isolation:isolate;
 background:linear-gradient(160deg,rgba(255,255,255,.66),rgba(255,255,255,.34));
 border:1px solid rgba(255,255,255,.82);
 box-shadow:0 18px 44px rgba(122,84,32,.20),inset 0 1px 0 #fff,inset 0 -10px 24px rgba(201,151,47,.10);
 -webkit-backdrop-filter:blur(20px) saturate(1.65);backdrop-filter:blur(20px) saturate(1.65)}
.mast .iconrail::before{display:block;content:"";position:absolute;inset:0;border-radius:inherit;z-index:0;
 background:linear-gradient(158deg,rgba(255,255,255,.55),transparent 55%);pointer-events:none}
[data-theme=dark] .mast .iconrail{background:linear-gradient(160deg,rgba(52,60,52,.72),rgba(34,40,35,.55));
 border-color:rgba(255,255,255,.22);box-shadow:0 18px 44px rgba(0,0,0,.38),inset 0 1px 0 rgba(255,255,255,.25)}
.mast .iconrail button,.mast .iconrail button.on,.mast .iconrail button.railsub{
 position:relative;z-index:1;display:flex;align-items:center;justify-content:center;gap:8px;
 height:54px;min-height:54px;padding:0 21px;border-radius:999px;border:0;background:transparent;
 color:#5c4a33;opacity:1;font-size:16.5px;font-weight:550;letter-spacing:.04em;white-space:nowrap;
 transition:color .28s var(--soft),background .28s var(--soft),transform .18s var(--soft)}
.mast .iconrail button .rlabel{font-size:16.5px;color:inherit;letter-spacing:.04em;
 transition:transform .28s var(--soft),opacity .28s var(--soft)}
.mast .iconrail .ni{display:grid;place-items:center;width:20px;height:20px;flex:none}
.mast .iconrail .ni svg{width:20px;height:20px}
.mast .iconrail button:hover:not(.on){background:rgba(255,255,255,.62);color:#2b2118;opacity:1}
.mast .iconrail button:hover:not(.on) .rlabel{transform:translateY(-1px)}
.mast .iconrail button.on{color:#3a2e12;font-weight:750;opacity:1}
.mast .iconrail button.on .rlabel{transform:translateY(-.5px)}
.mast .iconrail button:active{transform:scale(.93)}
.mast .iconrail .bdg{position:static;margin-left:2px;min-width:23px;text-align:center}
.mast .nav-ind{display:block;position:absolute;left:0;top:7px;bottom:auto;width:80px;height:54px;z-index:0;
 border-radius:999px;border:1px solid rgba(255,255,255,.75);opacity:1;pointer-events:none;
 transform-origin:left center;transition:none!important;will-change:transform;
 background:linear-gradient(140deg,#f9ebc4,#ecd193 58%,#e3c47c);
 box-shadow:0 10px 26px rgba(201,151,47,.48),inset 0 1px 0 #fff,inset 0 -8px 16px rgba(160,110,30,.18)}
.mast .nav-ind::before{display:none}
.mast .tools{gap:10px}
.mast .gsearch{width:168px}
.mast #gq{height:52px;padding:0 46px 0 19px;border-radius:999px;font-size:15px;
 background:rgba(255,255,255,.52);border:1px solid rgba(255,255,255,.78);
 box-shadow:inset 0 1px 0 #fff,0 10px 26px rgba(122,84,32,.12);
 -webkit-backdrop-filter:blur(16px) saturate(1.5);backdrop-filter:blur(16px) saturate(1.5)}
[data-theme=dark] .mast #gq{background:rgba(52,60,52,.55);border-color:rgba(255,255,255,.2)}
.mast .iconbtn{width:52px;height:52px;min-height:52px;border-radius:50%;padding:13px;
 background:rgba(255,255,255,.52);border:1px solid rgba(255,255,255,.78);
 box-shadow:inset 0 1px 0 #fff,0 10px 26px rgba(122,84,32,.12);
 -webkit-backdrop-filter:blur(16px) saturate(1.5);backdrop-filter:blur(16px) saturate(1.5);
 transition:transform .22s var(--soft),background .22s var(--soft)}
[data-theme=dark] .mast .iconbtn{background:rgba(52,60,52,.55);border-color:rgba(255,255,255,.2)}
.mast .iconbtn:hover{transform:translateY(-2px) scale(1.05);background:rgba(255,255,255,.78)}
.mast .iconbtn:active{transform:scale(.92)}
@media(max-width:1380px){
 .mast .iconrail button,.mast .iconrail button.on{padding:0 15px;font-size:15.5px;gap:6px}
 .mast .iconrail button .rlabel{font-size:15.5px}
 .mast .gsearch{width:132px}.identity{font-size:20px}
}
@media(max-width:1750px){.syncbar .lbl{display:none}.mast .gsearch{width:122px}#freshPill .agetext{min-width:0}.mast .iconrail button,.mast .iconrail button.on{padding:0 12px}.mast-inner{gap:12px}}
@media(max-width:1150px){
 .mast .iconrail .ni{display:none}
 .mast .iconrail button,.mast .iconrail button.on{padding:0 13px}
 .mast .gsearch{width:104px}
}
/* 手机：胶囊三频道 + 菜单展开全部 */
@media(max-width:1023px){
 :root{--bar:84px}
 .mast-inner{gap:10px}
 .identity{font-size:19px}.identity svg{width:44px;height:38px}
 .mast .iconrail{display:flex;position:relative;inset:auto;width:auto;max-height:none;overflow:visible;
  padding:6px;gap:3px;margin-left:auto}
 .mast .iconrail button,.mast .iconrail button.on{height:50px;min-height:50px;padding:0 16px;font-size:15.5px}
 .mast .iconrail button .rlabel{font-size:15.5px}
 .mast .iconrail .ni{display:none}
 .mast .nav-ind{top:6px;height:50px}
 .mast .iconrail button:nth-of-type(n+4):not(.mob-show){display:none}
 .mast .iconrail.has-extra button:nth-of-type(3){display:none}
 .mast .gsearch{display:none}
 .mast .iconbtn{width:48px;height:48px;min-height:48px;padding:12px}
 #menuKey{display:grid;place-items:center;width:50px;height:50px;border-radius:50%;flex:none;
  background:rgba(255,255,255,.52);border:1px solid rgba(255,255,255,.78);
  box-shadow:inset 0 1px 0 #fff;-webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px)}
 [data-theme=dark] #menuKey{background:rgba(52,60,52,.55);border-color:rgba(255,255,255,.2)}
 .menu-open .mast .iconrail{display:grid;grid-template-columns:1fr;position:absolute;
  top:calc(100% + 8px);right:5vw;width:min(340px,90vw);border-radius:26px;padding:12px;gap:4px;
  background:linear-gradient(160deg,rgba(255,255,255,.88),rgba(255,255,255,.72));
  animation:quietIn .42s both}
 [data-theme=dark] .menu-open .mast .iconrail{background:linear-gradient(160deg,rgba(52,60,52,.94),rgba(34,40,35,.9))}
 .menu-open .mast .iconrail button:nth-of-type(n){display:flex;justify-content:flex-start;
  height:52px;min-height:52px;padding:0 18px;border-radius:16px}
 .menu-open .mast .iconrail .ni{display:grid}
 .menu-open .mast .nav-ind{display:none}
 .menu-open .mast .iconrail button.on{background:linear-gradient(140deg,#f9ebc4,#ecd193);
  box-shadow:0 8px 20px rgba(201,151,47,.4),inset 0 1px 0 #fff}
}
@media(max-width:560px){
 .identity span{display:none}
 .mast .iconrail button,.mast .iconrail button.on{padding:0 13px;font-size:15px}
 .mast .iconrail button .rlabel{font-size:15px}
}
html:not(.motion-on) .mast .iconrail button,html:not(.motion-on) .mast .iconbtn{transition:none!important}
.identity{flex:none;white-space:nowrap}
@media(max-width:1023px){
 .identity svg{width:34px}
 .mast .iconrail{padding:5px}
 .mast .iconrail button,.mast .iconrail button.on{height:48px;min-height:48px;padding:0 9px;font-size:14.5px}
 .mast .iconrail button .rlabel{font-size:14.5px}
 .mast .nav-ind{top:5px;height:48px}
 #menuKey{width:46px;height:46px}
}
.mast .nav-ind{z-index:1}
.mast .iconrail button{z-index:2}
.mast .tools{flex:none}

/* ===== cmd37 FlClash 果冻完整物理 ===== */
.mast .nav-ind{transform-origin:center center;will-change:transform}
.mast .iconrail{will-change:transform;transform-origin:center center}
.mast .iconrail button .ni,.mast .iconrail button .rlabel{will-change:transform}
.mast .iconrail button:active{transform:none}
.mast .iconbtn:active{transform:none}
@keyframes micronJelly{0%{transform:scale(1,1)}18%{transform:scale(.9,1.1)}38%{transform:scale(1.09,.93)}
 56%{transform:scale(.96,1.045)}72%{transform:scale(1.03,.98)}86%{transform:scale(.992,1.008)}100%{transform:scale(1,1)}}
.jelly{animation:micronJelly .62s cubic-bezier(.34,1.3,.64,1)}
@keyframes micronBounce{0%{transform:translateY(0) scale(1,1)}30%{transform:translateY(-6px) scale(.97,1.04)}
 52%{transform:translateY(1px) scale(1.05,.95)}70%{transform:translateY(-2.5px) scale(.99,1.01)}
 86%{transform:translateY(.5px) scale(1.01,.995)}100%{transform:translateY(0) scale(1,1)}}
.bouncy{animation:micronBounce .58s cubic-bezier(.34,1.3,.64,1)}
/* 主开关双维度: 旋钮圆角形变 + 旋转 + 轨道按压压扁 (skill §3(5)) */
.switch .tr{transition:background var(--motion-micro),transform var(--motion-back)}
.switch .tr::after{border-radius:50%;transition:left var(--motion-back),transform var(--motion-back),border-radius var(--motion-back)}
.switch input:checked + .tr::after{border-radius:34%}
.switch:active .tr{transform:scale(1.07,.88)}
html:not(.motion-on) .jelly,html:not(.motion-on) .bouncy{animation:none}
/* ===== cmd38 指示器拖拽 ===== */
.mast .iconrail{touch-action:none;cursor:grab;-webkit-user-select:none;user-select:none}
.mast .iconrail button{touch-action:none;cursor:grab}
.mast .iconrail.dragging,.mast .iconrail.dragging button{cursor:grabbing}
.mast .iconrail.dragging .nav-ind{box-shadow:0 16px 36px rgba(201,151,47,.62),inset 0 1px 0 #fff,inset 0 -8px 16px rgba(160,110,30,.22)}
.mast .iconrail button.drag-over{color:#2b2118;background:rgba(255,255,255,.5)}
.mast .iconrail button.drag-over .rlabel{transform:translateY(-2px) scale(1.07)}
.mast .iconrail button.drag-over .ni{transform:scale(1.14) rotate(-4deg)}
.mast .iconrail button .ni{transition:transform .22s var(--soft)}
html:not(.motion-on) .mast .iconrail button .ni{transition:none!important}

@media(max-width:1023px){
 .mast .railctl .iconbtn{display:none}
 .mast .iconrail button,.mast .iconrail button.on{padding:0 14px}
 .identity svg{width:40px}
}

/* ===== cmd39 FlClash 单一指示器层: 选中底与指示器合一, 无双胶囊叠加 =====
   skill §3(2) 双模导航 + §3(3) 锚点锁定: 形变体只有一个 (.nav-ind),
   按钮本体在任何状态 (选中/悬停/拖过/按压) 都不画底色,
   状态反馈只走标签/图标的颜色与形变, 层级: 胶囊玻璃 < 指示器 < 标签图标 */
.mast .iconrail button,
.mast .iconrail button.on,
.mast .iconrail button:hover,
.mast .iconrail button:hover:not(.on),
.mast .iconrail button.drag-over,
.mast .iconrail button:active,
.mast .iconrail.dragging button,
.mast .iconrail.dragging button.on{
 background:transparent!important;box-shadow:none!important;border-color:transparent!important}
.mast .iconrail button{transition:color .28s var(--soft),transform .18s var(--soft)}
.mast .iconrail button:hover:not(.on){color:#2b2118}
.mast .iconrail button.drag-over{color:#2b2118;font-weight:750}
.mast .iconrail .nav-ind{z-index:1}
.mast .iconrail button{z-index:2}
html:not(.motion-on) .mast .iconrail button{transition:none!important}

/* --- reveal (JS 加 home-anim 后才隐藏, 无 JS 不藏) --- */
html.motion-on .home-anim .rv{opacity:0;transform:translateY(28px) scale(.985);
 transition:opacity .85s var(--soft),transform .85s var(--soft);
 transition-delay:calc(var(--i,0)*75ms)}
html.motion-on .home-anim .rv.in{opacity:1;transform:none}
html:not(.motion-on) .rv{opacity:1!important;transform:none!important}
@media(max-width:760px){
 #homeDesk .sky{padding:22px 0 4px}
 #homeDesk .cmd-title{font-size:37px}
 #homeDesk .cmd-grid,#homeDesk .cmd-grid2{gap:18px;margin-top:20px}
 #homeDesk .cmd-card,#homeDesk .cmd-nodes,#homeDesk .cmd-alert{padding:21px 19px;border-radius:26px}
 #homeDesk .cmd-stat{padding:10px 15px 10px 11px}
}
@media(hover:none){
 #homeDesk .cmd-card:hover,#homeDesk .cmd-nodes:hover,#homeDesk .cmd-alert:hover{box-shadow:0 24px 54px rgba(122,84,32,.15),inset 0 1px 0 #fff}
}

/* ===== cmd43 去雾: 老大说雾蒙蒙。来源彻查 =====
   ② .prologue::after 底部 46% 高渐变罩到 --bg 72%;
   ③ .pre-bg 开场同款 .55 奶油罩 + .pre-glow screen 大光晕;
   ④ inscription/pre-title 30px 大模糊 text-shadow;
   ⑤ scene-notes::before 深色渐变罩; ⑥ 卡片 backdrop blur 18 + 白罩 .72。
   修法: 罩层大幅减薄只留可读性所需, 图本身提对比/饱和, 阴影收小, 卡片更实更清。 */
/* 双静态层交叉淡化: 两层各为缓存光栅 (scale 1.02 / 1.09+上移),
   只动 opacity, 合成器混合即可; 旧版单层 transform 动画每帧重采样
   整幅大图并拖着上方全部 backdrop-blur 玻璃面重模糊。视觉等价。 */
 content:"";position:absolute;inset:0;will-change:opacity;
 background:linear-gradient(180deg,rgba(249,243,234,.18) 0%,rgba(249,243,234,0) 30%,transparent 78%),
 url(/panel/muse-dawn-v1.webp) center bottom/100% 100% no-repeat,#f3e7d8;
 filter:saturate(1.12) contrast(1.05)}
 animation:homeKenX 26s ease-in-out infinite alternate}
@keyframes homeKenX{from{opacity:0}to{opacity:1}}
 background:linear-gradient(180deg,rgba(32,37,33,.22),transparent 42%),
 url(/panel/muse-night-v1.webp) center bottom/100% 100% no-repeat,#202521;
 filter:saturate(.72) contrast(1.06)}
 background:linear-gradient(180deg,transparent,color-mix(in srgb,var(--bg) 55%,transparent) 82%,var(--bg))}
/* 卡片去雾: 白罩减薄、blur 降档, 内容更实更清 */
#homeDesk .cmd-card,#homeDesk .cmd-nodes,#homeDesk .cmd-alert{
 background:linear-gradient(165deg,rgba(255,255,255,.92),rgba(255,255,255,.76) 55%,rgba(252,247,236,.85));
 -webkit-backdrop-filter:none;backdrop-filter:none}
[data-theme=dark] #homeDesk .cmd-card,[data-theme=dark] #homeDesk .cmd-nodes,[data-theme=dark] #homeDesk .cmd-alert{
 background:linear-gradient(165deg,rgba(56,64,56,.86),rgba(38,44,39,.72) 55%,rgba(44,48,40,.8))}
#homeDesk .cmd-stat{background:linear-gradient(160deg,rgba(255,255,255,.92),rgba(255,255,255,.72));
 -webkit-backdrop-filter:none;backdrop-filter:none}
#homeDesk .cmd-node{background:linear-gradient(160deg,rgba(255,255,255,.9),rgba(255,255,255,.7));
 -webkit-backdrop-filter:none;backdrop-filter:none}
.mast.over-paper{background:color-mix(in srgb,var(--bg) 94%,transparent);backdrop-filter:none;-webkit-backdrop-filter:none}

/* ===== cmd44 姐妹合照圆框品牌 (老大选 C) ===== */
.identity{gap:12px;text-align:left}
.identity .sisters{width:104px;height:56px;object-fit:cover;border-radius:999px;flex:none;
 border:2px solid #c9a24b;box-shadow:0 8px 22px rgba(122,84,32,.28),inset 0 0 0 2px #fff8e8;
 transition:transform .35s var(--soft)}
.identity:hover .sisters{transform:translateY(-2px) scale(1.04) rotate(-1deg)}
.identity:active .sisters{transform:scale(.94,1.05)}
.identity .id-tx{display:flex;flex-direction:column;gap:3px;line-height:1}
.identity .id-tx b{font:700 21px/1 var(--serif);letter-spacing:.04em;white-space:nowrap}
.identity .id-tx small{font-size:10.5px;font-weight:650;letter-spacing:.18em;color:var(--dim);white-space:nowrap}
footer .credit{display:block;margin-top:2px;font-size:11px;opacity:.75}
@media(max-width:1380px){.identity .sisters{width:88px;height:48px}.identity .id-tx b{font-size:18px}}
@media(max-width:1150px){.identity .id-tx{display:none}.identity .sisters{width:80px;height:44px}}
@media(max-width:760px){.identity .sisters{width:72px;height:40px}}
html:not(.motion-on) .identity .sisters{transition:none!important}


/* ===== cmd57 首页 B+C 融合: C 水面沉浸首屏 + B 杂志拼贴 =====
   动效编排: 大字遮罩升起 (rv stagger) / 碎片依次浮入 / 气泡弹簧 /
   朱红斜带滑入 / 跑马灯匀速; 动效开关优先, 无 JS 内容全显。 */
#homeDesk{width:100%;margin:0;padding:0}
/* cmd58 全宽出血: 首页取消视图容器边距与 1460 最大宽, 水面/杂志铺满两边;
   内容内边距保留 (hf-water/hf-mag 自带), 其他频道 gutter 不动。 */
#viewRoot[data-view=overview]{padding-left:0;padding-right:0;padding-top:0}
#view-overview{padding:0;width:100%;max-width:none;margin:0}
.hf-water,.hf-mag{width:100%;border-radius:0}
.hf{font-family:var(--serif);color:#2e2418}
.hf .serif{font-family:var(--serif)}
.hf-line{display:block;overflow:hidden;padding:.02em .06em .08em 0}
.hf-line>span{display:block}
.hf-bubble{color:#2e2418;background:#fffdf6;border:2px solid #2e2418;border-radius:22px;
 padding:14px 18px;font-size:16px;line-height:1.55;box-shadow:5px 6px 0 rgba(46,36,24,.85);
 font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
.hf-bubble b{color:#b8862b}
html.motion-on .hf-bubble{animation:hfBubble 5.2s ease-in-out infinite}
@keyframes hfBubble{0%,100%{translate:0 0}50%{translate:0 -7px}}
/* --- C 水面 --- */
.hf-water{position:relative;overflow:hidden;min-height:min(92svh,860px);
 padding:calc(var(--bar) + 30px) max(5vw,28px) 128px;background:#dceef2;isolation:isolate}
/* cmd59 衔接: 水面底渐变融进杂志奶油纸面 + 双层波浪压边,
   小肥鱼 (z4) 站在波浪上, 不再硬切; 深色融进深海纸面。 */
.hf-water::after{content:"";position:absolute;left:0;right:0;bottom:-1px;height:220px;
 z-index:3;pointer-events:none;
 background:
  url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1440 90' preserveAspectRatio='none'%3E%3Cpath d='M0,58 C180,18 360,86 560,54 C760,22 900,78 1100,50 C1240,30 1360,62 1440,44 L1440,90 L0,90 Z' fill='%23f6efdd' fill-opacity='.55'/%3E%3C/svg%3E") bottom/100% 140px no-repeat,
  url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1440 90' preserveAspectRatio='none'%3E%3Cpath d='M0,70 C220,34 420,84 640,62 C860,40 1040,82 1240,60 C1330,50 1400,66 1440,58 L1440,90 L0,90 Z' fill='%23f6efdd'/%3E%3C/svg%3E") bottom/100% 108px no-repeat,
  linear-gradient(to bottom,rgba(246,239,221,0) 0,rgba(246,239,221,.30) 46%,#f6efdd 100%)}
.hf-wall{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;
 object-position:72% 50%;z-index:-2}
html.motion-on .hf-wall{animation:hfWall 26s ease-in-out infinite alternate}
@keyframes hfWall{from{transform:scale(1.02)}to{transform:scale(1.09) translateY(-1.2%)}}
.hf-shade{position:absolute;inset:0;z-index:-1;background:linear-gradient(92deg,
 rgba(246,240,226,.96) 0,rgba(246,240,226,.82) 34%,rgba(246,240,226,0) 62%)}
.hf-vert{position:absolute;right:44px;top:calc(var(--bar) + 44px);writing-mode:vertical-rl;
 letter-spacing:.34em;font-size:20px;font-weight:700;color:#173a56;
 text-shadow:0 1px 0 rgba(255,255,255,.7)}
.hf-snow{position:absolute;color:#fff;font-size:24px;opacity:.9;
 text-shadow:0 2px 10px rgba(60,110,150,.5)}
.hf-snow.s2{font-size:17px}.hf-snow.s3{font-size:15px}
html.motion-on .hf-snow{animation:hfSnow 7s ease-in-out infinite}
@keyframes hfSnow{0%,100%{transform:translateY(0) rotate(0)}50%{transform:translateY(16px) rotate(24deg)}}
.hf-big{position:relative;z-index:3;margin-top:2svh}
.hf-greet{display:block;font-size:clamp(19px,2.2vw,30px);letter-spacing:.3em;
 color:#8a6a2b;font-weight:700;margin-bottom:18px}
.hf-big h1{font-size:clamp(84px,11.5vw,178px);line-height:1.0;font-weight:900;letter-spacing:-.01em}
.hf-big .off{margin-left:.55em}
.hf-outline{position:absolute;left:3.5vw;bottom:18px;font-size:clamp(90px,13vw,205px);
 font-weight:900;line-height:.9;color:transparent;-webkit-text-stroke:2px rgba(46,80,110,.5);z-index:1}
.hf-shard{position:absolute;z-index:4;background:rgba(255,253,246,.8);
 border:1px solid rgba(255,255,255,.9);border-radius:18px;padding:14px 20px;
 box-shadow:0 18px 40px rgba(40,70,100,.22);font-size:15.5px;line-height:1.7;
 font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;max-width:340px}
.hf-shard b.hf-num{font-size:34px;font-family:var(--serif)}
.hf-shard span{color:#5d4c36;font-size:13.5px}
.hf-shard.s1{left:max(5vw,28px);bottom:150px;transform:rotate(-1.6deg)}
.hf-shard.s2{left:calc(max(5vw,28px) + 250px);bottom:52px;transform:rotate(1.4deg)}
.hf-chibi{position:absolute;left:41%;bottom:56px;height:min(330px,42svh);z-index:4;
 filter:drop-shadow(0 18px 26px rgba(30,60,90,.35))}
.hf-bubble.bub-c{position:absolute;left:calc(41% - 215px);bottom:308px;width:315px;
 z-index:5;transform:rotate(2deg)}
/* --- B 杂志拼贴 --- */
.hf-mag{position:relative;overflow:hidden;background:#f6efdd;margin-top:-2px;
 padding:38px max(5vw,28px) 0;isolation:isolate}
.hf-mag::before{content:"";position:absolute;inset:0;z-index:-1;
 background:repeating-linear-gradient(0deg,transparent 0 3px,rgba(120,90,40,.04) 3px 4px)}
.hf-slash{position:absolute;left:-8%;top:400px;width:120%;height:138px;
 background:#b23a2e;transform:rotate(-6deg);z-index:0}
.hf-slash2{position:absolute;left:-8%;top:556px;width:120%;height:15px;
 background:#2e2418;transform:rotate(-6deg);z-index:0}
html.motion-on .hf-slash,html.motion-on .hf-slash2{animation:hfSlash 1.1s var(--soft) both}
@keyframes hfSlash{from{translate:-6% 0;opacity:0}to{translate:0 0;opacity:1}}
.hf-maid{position:absolute;left:-34px;top:10px;height:850px;z-index:2;
 filter:drop-shadow(18px 22px 30px rgba(80,55,20,.35));pointer-events:none}
.hf-mag-big{position:relative;z-index:3;margin-left:min(34vw,500px);
 font-size:clamp(72px,10vw,164px);line-height:1.02;font-weight:900}
.hf-mag-big .off{margin-left:.72em}
.hf-red{color:#b23a2e}
.hf-sticker{position:absolute;right:6.5vw;top:36px;height:315px;z-index:4;
 transform:rotate(5deg);filter:drop-shadow(0 18px 26px rgba(80,55,20,.4))}
html.motion-on .hf-sticker{animation:hfSticker 6s ease-in-out infinite}
@keyframes hfSticker{0%,100%{rotate:0deg}50%{rotate:-2.4deg}}
.hf-tape{position:absolute;right:calc(6.5vw + 84px);top:22px;width:145px;height:37px;
 background:rgba(224,182,92,.78);transform:rotate(-8deg);z-index:5}
.hf-vert-b{position:absolute;right:34px;top:400px;writing-mode:vertical-rl;
 letter-spacing:.3em;font-size:19px;font-weight:700;z-index:4}
.hf-bubble.bub-b{position:relative;z-index:5;width:340px;max-width:88vw;
 margin:118px 0 0 min(38vw,560px);transform:rotate(-2.5deg)}
.hf-index-wrap{position:relative;z-index:4;margin:36px 0 0 min(38vw,560px);max-width:640px}
.hf-index-h{font-size:13px;font-weight:800;letter-spacing:.3em;color:#8a6a2b;margin-bottom:10px}
.hf-index{list-style:none}
.hf-index li{display:flex;gap:16px;align-items:baseline;padding:9px 2px;
 border-bottom:1.5px solid rgba(46,36,24,.28);font-size:15.5px;
 font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
.hf-idx-no{font-weight:900;color:#b23a2e;font-variant-numeric:tabular-nums}
.hf-idx-when{font-weight:800;white-space:nowrap}
.hf-idx-tx{flex:1}.hf-idx-tx span{display:block;color:#6d5c46;font-size:13px}
.hf-idx-date{color:#6d5c46;font-variant-numeric:tabular-nums}
/* cmd130: GPT 日期图风格动态版 (黑12/朱红斜杠26/黑冬月十八)。
   月黑日红分色, 斜杠拉长成主视觉, 月份抬高日期下沉左高右低,
   整体 rotate(+6deg) + 数字 skewX(-16deg) 斜一点; 整层
   opacity:.3 (老大令 30% 不透明); z-index:0 图层置底不避开文字,
   index/chips/三栏/女仆全在它上面。半调点阵+速度线作原图装饰。 */
.hf-huge{position:absolute;left:1vw;right:0;bottom:96px;z-index:0;
 text-align:center;pointer-events:none;user-select:none;opacity:.3;
 transform:rotate(6deg);transform-origin:50% 50%}
.hf-huge::before{content:"";position:absolute;left:2%;top:-6%;
 width:190px;height:150px;transform:rotate(-14deg);
 background-image:radial-gradient(circle,#c8102e 2.6px,transparent 3.2px);
 background-size:17px 17px}
.hf-huge::after{content:"";position:absolute;right:1%;bottom:16%;
 width:200px;height:150px;transform:rotate(-14deg);
 background-image:radial-gradient(circle,#232323 2.4px,transparent 3px);
 background-size:17px 17px}
.hf-huge em{position:relative;display:flex;justify-content:center;
 align-items:center;font-family:"Arial Black","Inter","PingFang SC",
 "Microsoft YaHei","Noto Sans SC",sans-serif;font-style:italic;
 font-weight:900;line-height:.86;letter-spacing:-.07em;
 font-size:clamp(220px,29vw,500px);
 transform:skewX(-16deg) scaleY(1.12)}
.hf-huge b{font-weight:900}
.hf-dm{color:#232323;transform:translateY(-.09em)}
.hf-dd{color:#c8102e;transform:translateY(.10em)}
.hf-dslash{color:#c8102e;font-style:italic;font-weight:900;
 font-size:.96em;margin:0 -.10em;transform:scaleY(1.22) translateY(.01em)}
.hf-huge span{display:block;margin-top:.38em;text-align:right;
 padding-right:9vw;font-family:"PingFang SC","Microsoft YaHei",
 "Noto Sans SC",sans-serif;font-style:italic;font-weight:900;
 letter-spacing:.14em;font-size:clamp(38px,4.6vw,76px);color:#232323;
 transform:skewX(-14deg)}
.hf-chips{position:relative;z-index:4;display:flex;flex-wrap:wrap;gap:9px;
 margin:44px 0 0 min(34vw,500px)}
.hf-chip{display:inline-flex;align-items:center;gap:8px;border:1.5px solid #2e2418;
 background:#fffdf6;border-radius:999px;padding:8px 15px;font-size:14px;font-weight:700;
 cursor:pointer;box-shadow:3px 3px 0 rgba(46,36,24,.8);transition:transform .28s var(--soft);
 font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;color:#2e2418}
.hf-chip:hover{transform:translateY(-3px) rotate(-1deg)}
.hf-chip:active{transform:scale(.94,1.05)}
.hf-chip i{width:9px;height:9px;border-radius:50%;background:#3d9970;flex:none}
.hf-chip.st-warn i{background:#d9a441}.hf-chip.st-bad i{background:#b23a2e}
.hf-chip span{color:#6d5c46;font-weight:600;font-size:12.5px}
.hf-cols{position:relative;z-index:auto;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));
 gap:0;margin-top:52px;border-top:2.5px solid #2e2418}
.hf-col{position:relative;z-index:1;padding:24px 26px 30px;border-left:1.5px solid rgba(46,36,24,.3);
 font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;font-size:14px}
.hf-col:first-child{border-left:none;padding-left:2px}
.hf-col h3{font-family:var(--serif);font-size:21px;margin-bottom:14px}
.hf-col-sub{color:#6d5c46;font-size:13px;margin:-8px 0 10px}
.hf-col .cmd-next-row,.hf-col .cmd-relay-row,.hf-ev{display:flex;gap:12px;
 padding:8px 0;border-bottom:1px dashed rgba(46,36,24,.25);line-height:1.55}
.hf-col .cmd-next-when{font-weight:800;white-space:nowrap;color:#8a6a2b}
.hf-col .cmd-next-when b{display:block;font-size:12px;color:#6d5c46}
.hf-col .cmd-next-tx b{display:block}
.hf-col .cmd-relay-meta{color:#6d5c46;font-size:13px;padding-bottom:8px}
.hf-col .cmd-relay-who{font-weight:800;white-space:nowrap;color:#8a6a2b}
.hf-ev time{font-weight:800;color:#8a6a2b;font-variant-numeric:tabular-nums}
.hf-more{margin-top:16px;border:none;background:none;font-size:14px;font-weight:800;
 color:#b23a2e;cursor:pointer;padding:6px 0;letter-spacing:.06em}
.hf-more:hover{text-decoration:underline;text-underline-offset:4px}
/* cmd68 黄条在文档流最底部 (全部页面共用, 页脚小字在其上方,
   划到页面最下面才是它, 不固定置底);
   无缝循环: 两半轨逐字相同等宽, 间距含在半轨 padding 内,
   平移 -50% 恰为一半轨宽, 循环重开零错位零闪跳 (旧版 flex
   gap 不计入半宽, 每轮跳 22px)。内容不足屏宽时半轨 min-width
   撑满视口, 不露空档。 */
.hf-marquee{position:relative;background:#e0b65c;color:#241a0c;
 overflow:hidden;padding:13px 0;border-top:2.5px solid #2e2418}
.hf-marquee-in{display:flex;white-space:nowrap;font-weight:800;
 font-size:17px;letter-spacing:.14em;width:max-content;will-change:transform}
.hf-marquee-half{display:flex;gap:44px;padding-right:44px;min-width:100vw;
 justify-content:space-around;box-sizing:border-box}
html.motion-on .hf-marquee-in{animation:hfMarquee 30s linear infinite}
@keyframes hfMarquee{from{transform:translateX(0)}to{transform:translateX(-50%)}}
/* 深色: 水面压暗, 杂志转深海纸面, 姐妹与朱红保留 */
[data-theme=dark] .hf-water{background:#10222e}
[data-theme=dark] .hf-shade{background:linear-gradient(92deg,rgba(10,22,32,.94) 0,
 rgba(10,22,32,.78) 36%,rgba(10,22,32,0) 64%)}
[data-theme=dark] .hf-big,[data-theme=dark] .hf-vert{color:#f3ead8}
[data-theme=dark] .hf-greet{color:#e0b65c}
[data-theme=dark] .hf-outline{-webkit-text-stroke-color:rgba(188,214,245,.55)}
[data-theme=dark] .hf-mag{background:#171310;color:#f3ead8}
[data-theme=dark] .hf-water::after{background:
 url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1440 90' preserveAspectRatio='none'%3E%3Cpath d='M0,58 C180,18 360,86 560,54 C760,22 900,78 1100,50 C1240,30 1360,62 1440,44 L1440,90 L0,90 Z' fill='%23171310' fill-opacity='.55'/%3E%3C/svg%3E") bottom/100% 140px no-repeat,
 url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1440 90' preserveAspectRatio='none'%3E%3Cpath d='M0,70 C220,34 420,84 640,62 C860,40 1040,82 1240,60 C1330,50 1400,66 1440,58 L1440,90 L0,90 Z' fill='%23171310'/%3E%3C/svg%3E") bottom/100% 108px no-repeat,
 linear-gradient(to bottom,rgba(23,19,16,0) 0,rgba(23,19,16,.30) 46%,#171310 100%)}
[data-theme=dark] .hf-index li{border-bottom-color:rgba(243,234,216,.3)}
[data-theme=dark] .hf-idx-tx span,[data-theme=dark] .hf-idx-date,
[data-theme=dark] .hf-col-sub{color:#cdbd97}
[data-theme=dark] .hf-dm,[data-theme=dark] .hf-huge span{color:#f3ead8}
[data-theme=dark] .hf-dd,[data-theme=dark] .hf-dslash{color:#e8323e}
[data-theme=dark] .hf-cols{border-top-color:#f3ead8}
[data-theme=dark] .hf-col{border-left-color:rgba(243,234,216,.3)}
[data-theme=dark] .hf-col .cmd-next-row,[data-theme=dark] .hf-col .cmd-relay-row,
[data-theme=dark] .hf-ev{border-bottom-color:rgba(243,234,216,.25)}
@media(max-width:1100px){
 .hf-chibi{left:auto;right:16vw}.hf-bubble.bub-c{left:auto;right:calc(16vw + 190px)}
 .hf-maid{height:700px;left:-90px;top:8px}}
@media(max-width:760px){
 .hf-water{min-height:0;padding:calc(var(--bar) + 18px) 20px 330px}
 .hf-water::after{height:110px}
 .hf-greet{font-size:16px;letter-spacing:.18em}
 .hf-big h1{font-size:clamp(64px,19vw,92px)}
 .hf-vert{display:none}.hf-outline{font-size:76px;bottom:262px}
 .hf-shard{position:relative;left:auto;right:auto;bottom:auto;max-width:78vw}
 .hf-shard.s1{margin-top:26px}.hf-shard.s2{margin-top:14px;margin-left:34px;max-width:calc(100vw - 74px)}
 .hf-chibi{right:4px;left:auto;height:238px;bottom:14px}
 .hf-bubble.bub-c{position:relative;left:auto;right:auto;bottom:auto;
  width:min(300px,80vw);margin-top:18px}
 .hf-mag{padding:40px 20px 0}
 .hf-slash{top:330px;height:104px}.hf-slash2{top:448px}
 .hf-maid{height:470px;left:-168px;top:8px;opacity:.9}
 .hf-mag-big{margin-left:25vw;font-size:clamp(44px,13vw,58px);white-space:nowrap}
 .hf-mag-big .off{margin-left:.3em}
 .hf-sticker{height:158px;right:8px;top:16px}.hf-tape{right:52px;top:8px;width:88px;height:28px}
 .hf-vert-b{display:none}
 .hf-bubble.bub-b{margin:196px 0 0 24vw;width:min(290px,70vw)}
 .hf-index-wrap{margin-left:0}
 .hf-huge{left:-8vw;right:-8vw;bottom:110px}
 .hf-huge em{font-size:clamp(160px,56vw,260px)}
 .hf-huge span{font-size:34px;padding-right:16vw}
 .hf-huge::before,.hf-huge::after{width:110px;height:90px}
 .hf-chips{margin-left:0}
 .hf-cols{grid-template-columns:1fr}
 .hf-col{border-left:none;border-top:1.5px solid rgba(46,36,24,.3);padding:20px 2px 24px}
 .hf-col:first-child{border-top:none}
}
html:not(.motion-on) .hf-wall,html:not(.motion-on) .hf-bubble,
html:not(.motion-on) .hf-snow,html:not(.motion-on) .hf-sticker,
html:not(.motion-on) .hf-marquee-in,html:not(.motion-on) .hf-slash,
html:not(.motion-on) .hf-slash2{animation:none!important}

/* ===== 首页合成层与地球交互状态 =====
   晨景双静态层只交叉淡化 opacity; 首页玻璃面为预模糊等价实底,
   无 backdrop-filter, 背景变化不再触发整片重模糊 (导航胶囊保留
   液态玻璃模糊, 面积小且为标志性美术)。地球舞台 isolation +
   contain 隔离, 标签只动 transform/opacity, canvas 独立层;
   不用 paint containment (标签需溢出球面)。拖地球/惯性期间仍
   暂停环境动画, 把帧预算全留给拖动; 静态美术不变, 停稳恢复。 */
/* cmd72: decorative orbit rings removed -- the globe is the subject */
.server-globe .orbit-stage::before,.server-globe .orbit-stage::after{display:none}
.server-globe .orbit-stage{grid-area:auto;contain:layout style}
.server-globe .cmd-globe{filter:none;contain:layout style;isolation:isolate;
 width:clamp(440px,40vw,620px);margin:0 auto}
.server-globe .cmd-globe::before{content:"";position:absolute;left:8%;right:8%;bottom:-2%;height:12%;
 border-radius:50%;background:radial-gradient(ellipse at center,rgba(122,84,32,.30),transparent 68%);
 pointer-events:none;z-index:-1}
.cmd-globe canvas{filter:none;will-change:transform;transform:translateZ(0)}
.glb-tag{will-change:transform,opacity;contain:layout style}
.hf-water,.hf-mag{contain:layout style}
body.globe-interacting #homeDesk .cmd-node.st-ok .cmd-dot::after,
body.globe-interacting .server-globe .orbit-stage::before,
body.globe-interacting .server-globe .orbit-stage::after,
body.globe-interacting .glb-pulse,
body.globe-interacting .hf-snow{animation-play-state:paused}
body.globe-interacting .cmd-globe canvas{transition:none}
#region-globe{grid-column:1/-1}
.server-globe{display:grid;grid-template-columns:minmax(210px,.6fr) 1.4fr;align-items:center;gap:2vw;padding:8px 0 18px}
.server-globe-tx .cmd-kicker{font-size:12px;font-weight:750;letter-spacing:.34em;color:var(--accent)}
.server-globe-tx h3{font-size:clamp(26px,2.6vw,38px);line-height:1.3;margin:10px 0}
.server-globe-tx p{color:var(--dim);font-size:14.5px;line-height:1.7;margin:0}
@media(max-width:760px){.server-globe{grid-template-columns:1fr}
 .server-globe .cmd-globe{width:min(430px,88vw);margin:0 auto}}


@media (hover:hover) {
  .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) .glb-mini {visibility:hidden}
  .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) .glb-glance {
    position:absolute;display:block;box-sizing:border-box;
    left:50%;top:50%;translate:-50% -50%;width:188px;
    padding:10px 12px;border-radius:16px;background:#fbf8f1;color:#223144;
    box-shadow:0 7px 24px #172a4330;pointer-events:none;
  }
  [data-theme=dark] .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) .glb-glance {
    background:#203045;color:#f6f2e9;
  }
}
.server-globe .cmd-globe{aspect-ratio:1}
/* cmd100: hover overlap fix. Old cmd21 rules expanded the pill card
   (190x64, transitioned) while cmd96 glance is an absolute overlay;
   both card backgrounds showed at once during the transition, and
   glanceIn faded from opacity 0 over the still-visible pill.
   Single state now: pill never resizes; on card hover the pill chrome
   vanishes instantly and the opaque glance replaces it in one frame. */
@media (hover:hover) {
  .glb-tag:not(.open):hover .glb-card,
  .glb-tag:not(.open):focus-within .glb-card {
    width:auto;height:30px;padding:0;border-radius:var(--r-pill);--gs:1}
  .glb-tag:not(.open):hover .glb-mini,
  .glb-tag:not(.open):focus-within .glb-mini {display:flex}
  .glb-tag:not(.open):hover .glb-glance,
  .glb-tag:not(.open):focus-within .glb-glance {display:none;animation:none}
  .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) {
    background:transparent;border-color:transparent;box-shadow:none}
  .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible)::before {opacity:0}
  .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) .glb-mini {visibility:hidden}
  .glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) .glb-glance {display:block;animation:none}
}

/* ===== cmd102 地球文字清晰度全面优化 =====
   糊字根源: 标签透视 scale(.80-.95) 非整数重采样 (JS 已改恒 1)、
   入场/悬停 scale 动画、backdrop 毛玻璃、小数位移 (floatClamp 已取整)、
   11-12px 浅灰小字; 挤压换行根源: 海报牌 252px 内宽仅 ~196px,
   flex 子项可收缩且未设 nowrap, 入口机/到期日被压折行。
   本层: 实底无模糊、字号+0.5~1px、对比加深、行内不折行、
   海报加宽、动画只动 opacity/整数位移。 */
.cmd-globe{ -webkit-font-smoothing:antialiased; text-rendering:optimizeLegibility;
  font-kerning:normal; font-variant-numeric:tabular-nums; }
.cmd-globe *{ text-shadow:none; }
.glb-card,.glb-cluster-mini,.glb-fancard,.glb-glance{
  backdrop-filter:none; -webkit-backdrop-filter:none; }
.glb-tag:not(.open) .glb-card,.glb-cluster-mini,.glb-fancard{
  background:#fdfaf2; color:#2b2721; }
[data-theme=dark] .glb-tag:not(.open) .glb-card,
[data-theme=dark] .glb-cluster-mini,[data-theme=dark] .glb-fancard{
  background:#f4eee0; color:#2b2721; }
/* 小总结牌 */
.glb-mini{ gap:6px; padding:0 11px 0 9px; line-height:1.35; }
.glb-mini b,.glb-cluster-mini b{ font-size:13px; font-weight:750;
  letter-spacing:0; white-space:nowrap; flex:none; }
.glb-mini-days{ font-size:12px; font-weight:750; color:#5d4c33;
  white-space:nowrap; flex:none; }
.glb-mini .glb-flag,.glb-cluster-mini .glb-flag,.glb-fancard .glb-flag{ flex:none; }
.glb-fancard{ gap:6px; padding:0 11px 0 9px; line-height:1.35; }
.glb-fancard b{ font-size:13px; font-weight:750; letter-spacing:0;
  white-space:nowrap; flex:none; }
/* 悬停一瞥 / 点击详情 */
.glb-tag:not(.open) .glb-card:is(:hover,:focus-visible) .glb-glance{
  width:206px; padding:11px 13px; background:#fdfaf2; }
.glb-tag.open .glb-card{ width:248px; max-width:calc(100vw - 24px); padding:12px 14px 13px; overflow:hidden; box-sizing:border-box;
  background:#fdfaf2; color:#1d2a3d; }
.glb-card-top{ flex-wrap:nowrap; line-height:1.35; }
.glb-card-top b{ font-size:14.5px; font-weight:750; letter-spacing:0;
  white-space:nowrap; flex:none; }
.glb-card-top em{ font-size:12.5px; font-weight:700; white-space:nowrap; flex:none; }
.glb-card-sub{ flex-wrap:nowrap; font-size:12.5px; line-height:1.4; color:#44536a; }
.glb-city{ white-space:nowrap; flex:none; color:#2c3d55; }
.glb-count{ font-size:12.5px; white-space:nowrap; flex:none; color:#6d5516; }
.glb-dcell{ background:#f3ecdc; padding:6px 9px; min-width:0; overflow:hidden; box-sizing:border-box; }
.glb-dcell i{ font-size:12px; color:#5a687c; letter-spacing:.04em; line-height:1.4; }
.glb-dcell b{ display:block; font-size:13px; line-height:1.4; white-space:normal; overflow-wrap:anywhere; word-break:break-word; }
.glb-dgo,.glb-dclose{ font-size:13px; padding:7px 0; }
/* 洛杉矶海报牌: 加宽 + 行内绝不折行 */
.glb-poster{ width:296px; max-width:calc(100vw - 24px); background:#f8f2e4; }
.glb-poster-big{ opacity:.16; }
.glb-poster-vert{ font-size:12.5px; letter-spacing:.38em; color:#9c1439; }
.glb-poster-in{ padding:20px 20px 18px 42px; }
.glb-poster-kicker{ font-size:12.5px; letter-spacing:.26em; padding:4px 10px; }
.glb-poster-h{ font-size:40px; line-height:1.12; margin:9px 0 5px; }
.glb-poster-sub{ font-size:13px; line-height:1.45; color:#454f5e;
  white-space:nowrap; padding-bottom:10px; }
.glb-poster-sub .glb-flag{ flex:none; }
.glb-prow{ padding:9px 2px; }
.glb-prow-h{ flex-wrap:nowrap; gap:8px; line-height:1.35; }
.glb-pno{ font-size:12.5px; flex:none; }
.glb-prow-h b{ font-size:16px; font-weight:850; letter-spacing:0;
  white-space:nowrap; flex:none; }
.glb-prow-h .glb-flag{ flex:none; }
.glb-pwhen{ font-size:13px; white-space:nowrap; flex:none; }
.glb-prow-s{ flex-wrap:nowrap; white-space:nowrap; font-size:13px;
  line-height:1.45; color:#454f5e; margin-top:3px; }
.glb-pst{ white-space:nowrap; flex:none; font-weight:750; color:#0d7a4a; }
.glb-poster-go,.glb-poster-close{ font-size:13.5px; padding:9px 0; }
/* 动画去缩放: 只淡入/整数位移, 落定即像素对齐 */
@keyframes glbFadeIn{ from{ opacity:0 } to{ opacity:1 } }
.glb-cluster.open .glb-poster{ animation:glbFadeIn var(--motion-switch); }
.glb-cluster.open .glb-prow{ animation:glbFadeIn var(--motion-switch) backwards; }
.glb-tag.open .glb-detail{ animation:glbFadeIn var(--motion-switch); }
.glb-dcell{ animation:glbFadeIn var(--motion-switch) backwards; }
@media (hover:hover){
  .glb-tag:not(.open):hover .glb-glance,
  .glb-tag:not(.open):focus-within .glb-glance{ animation:none; }
}
.glb-fancard{ transform:translate(-50%,-38%); }
.glb-cluster.fan-on:not(.open) .glb-fancard{ transform:translate(-50%,-50%); }
.glb-tag{ will-change:auto; }
@media (max-width:820px){
  .glb-poster{ width:min(296px,calc(100vw - 20px));
    transform:translate(-36px,26px) translate(-50%,-50%); }
  .glb-tag.open .glb-card{ width:min(248px,calc(100vw - 24px)); }
  .glb-mini b,.glb-cluster-mini b{ font-size:12.5px; }
  .glb-mini-days{ font-size:12px; }
}

/* ===== cmd105 全局文字清晰 (动画全保留, 只换实现) =====
   糊字根源: ① transform 过渡中途小数位移 + 合成层以灰度 AA 光栅
   (丢 ClearType 次像素), 落定后层常驻 (will-change) 仍灰; ② 文字
   元素 scale/rotate/3D 倾斜 = 字形重采样; ③ 玻璃卡 text-shadow
   14px 白光晕; ④ 小数 resting transform (-.5px/scale.99 整页)。
   修法: 悬停位移改 top/left 过渡 (每帧重绘, 字形按设备像素重光栅,
   全程清晰, 位移幅度/时长/缓动不变); scale 只留图标/图片;
   will-change 只在动画进行时挂; 光晕删; resting 全部整数/none。 */
body{ -webkit-font-smoothing:subpixel-antialiased;
  text-rendering:optimizeLegibility; font-kerning:normal; }
.cmd-stat,.cmd-card,.cmd-nodes,.cmd-node,.panel,.btile,.tile,
.cmd-alert,.cmd-alert-row,.watchcard,.rankcard,.evidence,.md-pane,
.md-row,.verdict,.ovstrip,.ovnext,.hier .node,.msg .bubble,
[data-theme=dark] .cmd-stat,[data-theme=dark] .cmd-card,
[data-theme=dark] .cmd-nodes,[data-theme=dark] .cmd-node,
[data-theme=dark] .panel,[data-theme=dark] .btile,
[data-theme=dark] .tile{ text-shadow:none; }
/* 常驻合成层摘除: 胶囊/标签平时不建层, 动画时才挂 */
.mast .iconrail,.mast .iconrail button .rlabel{ will-change:auto; }
.mast .iconrail.dragging,.jelly,.bouncy{ will-change:transform; }
/* 悬停抬升: transform -> top (同幅度 -2px, 同 micro 档) */
.btn,.fbtn,.seg button,.md-row,.hrange button,.hmetric button,
.evfilter button,.scalebar button,.identity,.glb-dgo,.glb-dclose,
.glb-poster-go,.glb-poster-close,.hero-btn{
  position:relative; top:0;
  transition:top var(--motion-micro),left var(--motion-micro),
    box-shadow var(--motion-micro),background-color var(--motion-micro),
    color var(--motion-micro),border-color var(--motion-micro),
    opacity var(--motion-micro)!important; }
@media (hover:hover){
  .btn:hover,.fbtn:hover,.seg button:hover,.md-row:hover,
  .hrange button:hover,.hmetric button:hover,.evfilter button:hover,
  .scalebar button:hover,.identity:hover{
    top:-2px; transform:none; }
  .hero-btn:hover{ top:-2px; filter:none; }
}
/* 按压: scale(.95/.978) -> 下沉 1px (图标按钮保留果冻缩放) */
.btn:active,.fbtn:active,.seg button:active,.md-row:active,
.hrange button:active,.hmetric button:active,.evfilter button:active,
.scalebar button:active,.glb-dgo:active,.glb-dclose:active,
.glb-poster-go:active,.glb-poster-close:active,.hero-btn:active{
  top:1px; transform:none; }
/* 行悬停右滑: translateX(3px) -> left:3px */
.cmd-node,.cmd-alert-row,.watchrow{
  position:relative; left:0; top:0;
  transition:left var(--motion-micro),top var(--motion-micro),
    background-color var(--motion-micro),color var(--motion-micro),
    border-color var(--motion-micro),opacity var(--motion-micro)!important; }
@media (hover:hover){
  .cmd-node:hover,.cmd-alert-row:hover,.watchrow:hover{
    left:3px; top:0; transform:none; }
}
.cmd-node:active,.cmd-alert-row:active{ top:1px; transform:none; }
/* 导航标签: -.5px resting/hover -1px/drag-over scale -> top 整数 */
.mast .iconrail button .rlabel{
  position:relative; top:0;
  transition:top .28s var(--soft),opacity .28s var(--soft)!important; }
.mast .iconrail button.on .rlabel{ top:0; transform:none; }
.mast .iconrail button:hover:not(.on) .rlabel{ top:-1px; transform:none; }
.mast .iconrail button.drag-over .rlabel{ top:-2px; transform:none; }
/* 首页 chips: rotate+translate -> top 抬升 + 阴影加深 */
.hf-chip{ position:relative; top:0;
  transition:top .28s var(--soft),box-shadow .28s var(--soft)!important; }
.hf-chip:hover{ top:-3px; transform:none;
  box-shadow:5px 6px 0 rgba(46,36,24,.8); }
.hf-chip:active{ top:1px; transform:none;
  box-shadow:2px 2px 0 rgba(46,36,24,.8); }
/* 菜单展开整页 scale(.99) -> 整数下沉 (景深感保留) */
.menu-open .views{ transform:translateY(6px); }
/* 入场/数字/toast 去 scale 分量, 位移淡入保留 */
@keyframes globeIn{ from{ opacity:0; transform:translateY(26px); } }
@keyframes numSwap{ from{ opacity:0; transform:translateY(9px); } 60%{ opacity:1; } }
html.motion-on .home-anim .rv{ transform:translateY(28px); }
.sonner-item{ transform:translateY(14px); }
.sonner-item.out{ transform:translateY(8px); }
.glb-card:hover,.glb-card:focus-visible{ --gs:1; }

/* cmd107 参观版: 顶部果冻胶囊必须显眼可用——隐藏主人工具(搜索/刷新/铃铛),
   胶囊居中放大; 地球页服务端预渲染, 不靠懒加载 */
body.guest-mode .gsearch,body.guest-mode .syncbar{display:none!important}
body.guest-mode .railctl .iconbtn:first-child{display:none!important}
body.guest-mode .mast .iconrail{display:flex!important;position:relative;inset:auto;width:auto;height:auto;max-height:none;overflow:visible;margin:0 auto}
body.guest-mode .mast .iconrail button,body.guest-mode .mast .iconrail button.on{display:flex!important;min-width:118px;justify-content:center}
body.guest-mode .mast .iconrail .ni{display:grid!important}
@media(max-width:760px){body.guest-mode .mast .iconrail button,body.guest-mode .mast .iconrail button.on{min-width:92px;padding:0 10px}
body.guest-mode .identity .id-tx{display:none}}
/* cmd108: guest globe/nodes full width (owner region-globe parity) */
body.guest-mode .guest-nodes{grid-column:1/-1}
/* cmd109: 顶部果冻拖动——图标/图片禁原生拖拽, 否则 dragstart 打断 pointermove 拖一半断 */
.mast .iconrail svg,.mast .iconrail img{-webkit-user-drag:none;user-drag:none;pointer-events:none}
/* cmd110: 顶栏防重叠——mast-inner 原宽 var(--frame)=min(86vw,1320px),
   品牌(~270)+七频道胶囊(~880)+工具区(同步/搜索/铃铛/主题 ~480) 总宽远超
   1320, flex 溢出把工具区压到胶囊上、两端被裁。顶栏改用更宽的框,
   窄档逐级收紧(隐次要文字/缩搜索/缩胶囊内边距), 三段永不交叠 */
@media(min-width:1024px){
 .mast-inner{width:min(96vw,1760px);gap:14px}
 .mast .identity,.mast .iconrail,.mast .tools{flex:none}
 .mast .tools{gap:10px}
}
@media(min-width:1024px) and (max-width:1750px){
 .mast .iconrail button,.mast .iconrail button.on{padding:0 14px}
 .mast .gsearch{width:140px}
}
@media(min-width:1024px) and (max-width:1500px){
 .mast .identity .id-tx small{display:none}
 .mast .syncbar .agetext{display:none}
 .mast .syncbar{gap:8px}
 .mast .gsearch{width:116px}
 .mast .iconrail button,.mast .iconrail button.on{padding:0 11px;font-size:15px;gap:6px}
 .mast .iconrail button .rlabel{font-size:15px}
 .mast .iconbtn{width:46px;height:46px;min-height:46px;padding:11px}
 .mast #gq{height:46px}
}
@media(min-width:1024px) and (max-width:1280px){
 .mast .identity .id-tx{display:none}
 .mast .syncbar{display:none}
 .mast .gsearch{width:100px}
 .mast .gsearch .kbdhint{display:none}
 .mast #gq{padding:0 14px}
 .mast .iconrail button,.mast .iconrail button.on{padding:0 10px}
}
/* cmd111: 首页姐妹多点动作——只动图片/装饰层, 文字元素零 transform
   增量(气泡保持整数 translate 浮动), 不糊字。动作: 水面小肥鱼
   游水浮沉+摇摆+偶尔小跳落地压扁; 女仆大肥鱼呼吸摇曳; 贴纸
   小肥鱼蹦跳转头+胶带跟摆; 爱心/星光/泡泡上飘; 悬停放大,
   点击蹦跳+爱心迸发(JS), 鼠标视差走独立 translate 整数像素。 */
.hf-chibi{transform-origin:50% 92%;cursor:pointer;-webkit-user-drag:none;user-drag:none}
.hf-sticker{transform-origin:50% 88%;cursor:pointer;-webkit-user-drag:none;user-drag:none}
.hf-maid{transform-origin:38% 96%}
.hf-tape{transform-origin:50% 50%}
html.motion-on .hf-chibi{animation:hfChibiSwim 7s ease-in-out infinite}
@keyframes hfChibiSwim{
 0%,100%{transform:translateY(0) rotate(-1.6deg) scale(1,1)}
 18%{transform:translateY(-11px) rotate(1.8deg) scale(1,1)}
 36%{transform:translateY(-3px) rotate(-2.2deg) scale(1,1)}
 52%{transform:translateY(-14px) rotate(2deg) scale(.99,1.02)}
 64%{transform:translateY(0) rotate(0deg) scale(1.045,.945)}
 72%{transform:translateY(-6px) rotate(-1deg) scale(.99,1.015)}
 84%{transform:translateY(-2px) rotate(1.2deg) scale(1,1)}}
html.motion-on .hf-maid{animation:hfMaidSway 9s ease-in-out infinite}
@keyframes hfMaidSway{
 0%,100%{transform:translateY(0) rotate(0deg)}
 30%{transform:translateY(-7px) rotate(.55deg)}
 55%{transform:translateY(-2px) rotate(-.35deg)}
 78%{transform:translateY(-9px) rotate(.4deg)}}
html.motion-on .hf-sticker{animation:hfStickerHop 5.6s ease-in-out infinite}
@keyframes hfStickerHop{
 0%,100%{transform:translateY(0) rotate(5deg) scale(1,1)}
 22%{transform:translateY(-13px) rotate(1.5deg) scale(.99,1.02)}
 40%{transform:translateY(0) rotate(6.5deg) scale(1.04,.95)}
 55%{transform:translateY(-8px) rotate(3deg) scale(1,1)}
 75%{transform:translateY(-3px) rotate(7deg) scale(1,1)}}
html.motion-on .hf-tape{animation:hfTapeWiggle 5.6s ease-in-out infinite}
@keyframes hfTapeWiggle{
 0%,100%{transform:rotate(-8deg)}
 22%{transform:rotate(-4.5deg) translateY(-3px)}
 40%{transform:rotate(-10deg)}
 65%{transform:rotate(-6deg) translateY(-2px)}}
.hf-chibi,.hf-sticker{transition:scale .32s cubic-bezier(.34,1.45,.64,1)}
@media(hover:hover) and (pointer:fine){
 .hf-chibi:hover,.hf-sticker:hover{scale:1.06}
 .hf-chibi:active,.hf-sticker:active{scale:.94}}
.hf-spark{position:absolute;z-index:5;pointer-events:none;opacity:0;
 color:#e58bb1;font-size:20px;text-shadow:0 2px 8px rgba(180,90,130,.45)}
.hf-spark.p1{left:40%;bottom:330px}
.hf-spark.p2{left:47.5%;bottom:290px;color:#d9a441;font-size:17px}
.hf-spark.p3{left:44%;bottom:250px;color:#7fb6c9;font-size:15px}
.hf-spark.p4{right:calc(6.5vw + 190px);top:120px}
.hf-spark.p5{right:calc(6.5vw - 8px);top:210px;color:#d9a441;font-size:16px}
html.motion-on .hf-spark{animation:hfSparkRise 4.8s ease-in-out infinite}
html.motion-on .hf-spark.p2{animation-delay:1.5s}
html.motion-on .hf-spark.p3{animation-delay:2.8s;animation-duration:5.6s}
html.motion-on .hf-spark.p4{animation-delay:.9s}
html.motion-on .hf-spark.p5{animation-delay:2.3s}
@keyframes hfSparkRise{
 0%{opacity:0;transform:translate(0,10px) rotate(-8deg) scale(.7)}
 22%{opacity:.95}
 60%{opacity:.8;transform:translate(7px,-38px) rotate(9deg) scale(1.05)}
 100%{opacity:0;transform:translate(-5px,-78px) rotate(-6deg) scale(.9)}}
.hf-burst{position:absolute;z-index:8;pointer-events:none;color:#e58bb1;
 font-size:22px;text-shadow:0 2px 8px rgba(180,90,130,.5);
 animation:hfBurst .95s cubic-bezier(.16,1,.3,1) forwards}
@keyframes hfBurst{
 0%{opacity:0;transform:translate(-50%,-50%) scale(.5) rotate(-10deg)}
 25%{opacity:1}
 100%{opacity:0;transform:translate(calc(-50% + var(--bx,0px)),calc(-50% - 86px)) scale(1.25) rotate(14deg)}}
@media(max-width:760px){
 .hf-spark.p1{left:auto;right:150px;bottom:225px}
 .hf-spark.p2{left:auto;right:24px;bottom:200px}
 .hf-spark.p3{display:none}
 .hf-spark.p4{right:118px;top:70px}
 .hf-spark.p5{right:2px;top:130px}}
html:not(.motion-on) .hf-chibi,html:not(.motion-on) .hf-maid,
html:not(.motion-on) .hf-sticker,html:not(.motion-on) .hf-tape,
html:not(.motion-on) .hf-spark{animation:none!important}

/* cmd113: 节点巡检+拓扑重修——两块同款卡片, 人话标题, 大字节点,
   线标签带底丸不压线; 文字零缩放动画不糊字 */
#region-machwatch,#region-topo{min-width:0}
.watchcard,.topo-panel{background:var(--paper);border:1px solid var(--rule);
 border-radius:20px;padding:22px;box-shadow:none;height:100%}
.watch-top,.topo-head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;margin-bottom:16px}
.watch-top h3,.topo-head h2{font:650 21px/1.25 var(--serif);color:var(--ink);margin:0}
.watch-top p,.topo-head p{margin:5px 0 0;color:var(--dim);font-size:13.5px;line-height:1.5}
.watch-counts{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end;flex:none}
.watch-count{font-size:12.5px;font-weight:650;padding:5px 10px;border-radius:999px;background:var(--wash);color:var(--dim);white-space:nowrap}
.watch-count.is-bad{background:color-mix(in srgb,var(--bad) 12%,var(--paper));color:var(--bad)}
.watch-count.is-warn{background:color-mix(in srgb,var(--warn) 14%,var(--paper));color:var(--warn)}
.watch-count.is-ok{background:color-mix(in srgb,var(--ok) 12%,var(--paper));color:var(--ok)}
.watchrow{display:flex;align-items:center;gap:12px;width:100%;text-align:left;
 background:var(--wash);border:1px solid var(--rule);border-radius:14px;
 padding:14px;margin:0 0 10px;cursor:pointer;font:inherit;color:var(--ink)}
.watchrow.is-bad{border-color:color-mix(in srgb,var(--bad) 35%,var(--rule))}
.watchrow.is-warn{border-color:color-mix(in srgb,var(--warn) 35%,var(--rule))}
.watch-mark{flex:none;font-size:12px;font-weight:750;padding:4px 9px;border-radius:999px}
.watch-mark.status-bad{background:color-mix(in srgb,var(--bad) 14%,var(--paper));color:var(--bad)}
.watch-mark.status-warn{background:color-mix(in srgb,var(--warn) 16%,var(--paper));color:var(--warn)}
.watch-main{display:flex;flex-direction:column;gap:3px;min-width:0;flex:1}
.watch-main b{font-size:15.5px;color:var(--ink)}
.watch-main span{font-size:13.5px;line-height:1.55;color:var(--dim);overflow-wrap:anywhere}
.watchgo{flex:none;color:var(--accent);font-size:13px;font-weight:650;white-space:nowrap}
.watch-ok{margin-top:14px;padding-top:14px;border-top:1px solid var(--rule)}
.watch-ok-label{display:block;font-size:12.5px;font-weight:700;color:var(--dim);margin-bottom:9px}
.watch-chips{display:flex;flex-wrap:wrap;gap:7px}
.watch-chip{font:inherit;cursor:pointer;display:inline-flex;align-items:center;gap:7px;background:var(--wash);
 border:1px solid var(--rule);border-radius:999px;padding:6px 11px;
 font-size:13px;color:var(--ink);white-space:nowrap}
.watch-chip i{width:7px;height:7px;border-radius:50%;background:var(--ok);flex:none}
.watchnote{margin-top:10px;font-size:12.5px;color:var(--dim);line-height:1.55}
.topo-live{display:inline-flex;align-items:center;gap:7px;flex:none;font-size:12.5px;
 font-weight:650;color:var(--ok);background:color-mix(in srgb,var(--ok) 10%,var(--paper));
 padding:5px 11px;border-radius:999px}
.topo-live i{width:7px;height:7px;border-radius:50%;background:var(--ok)}
.topowrap{overflow-x:auto;margin:0}
.topo{min-width:620px}
.topo .tnode rect{fill:var(--wash);stroke:var(--rule);stroke-width:1.2}
.topo .tnode:hover rect{stroke:var(--accent);stroke-width:1.6}
.topo .tn-name{font-size:15.5px;font-weight:750}
.topo .tn-sub{font-size:12.5px}
.topo .tnode.ttarget text{font-size:13.5px;font-weight:650}
.topo .te-ok{stroke:var(--ok);stroke-opacity:.55;stroke-width:2.5;stroke-linecap:round}
.topo .te-bad{stroke:var(--bad);stroke-width:2.5;stroke-linecap:round}
.topo .te-unknown,.topo .te-pause{stroke:var(--mut);stroke-width:2.5;stroke-dasharray:5 5;stroke-linecap:round}
.topo text{text-shadow:none;stroke:none}
.topo-head h2::before{content:none!important}
.topo .telabel{font-size:12px;font-weight:650;fill:var(--dim);stroke:none}
.topo .telabel-bg{fill:var(--paper);stroke:var(--rule)}
.topolegend{margin-top:12px;padding-top:12px;border-top:1px solid var(--rule);font-size:12.5px}
@media(max-width:1024px){
 .view-machines.on{grid-template-columns:minmax(0,1fr)}
 #region-machwatch,#region-topo{grid-column:1/-1}
 .watchcard,.topo-panel{height:auto}
}
@media(max-width:560px){
 .watchcard,.topo-panel{padding:18px}
 .watch-top{flex-direction:column}
 .watch-counts{justify-content:flex-start}
}

/* cmd116: 恢复 cmd115 误删的拓扑图+主从详情卡, 在原结构上美化重做(不删内容) */
.watchcard,.topo-panel{border-radius:24px;box-shadow:0 10px 30px rgba(60,45,20,.06)}
.topowrap{background:var(--wash);border:1px solid var(--rule);border-radius:18px;padding:10px 6px}
.topo .tnode rect{fill:var(--paper);stroke:var(--rule);stroke-width:1.4}
.topo .tnode:hover rect{stroke:var(--accent);stroke-width:2}
.topo .te-ok{stroke-opacity:.45;stroke-width:2.2}
.topo .te-bad{stroke-width:2.4}
.md{gap:18px}
.md-row{border-radius:16px!important;padding:16px 18px!important;background:var(--paper);border:1px solid var(--rule);box-shadow:0 4px 16px rgba(60,45,20,.04)}
.md-row:hover{border-color:var(--accent)}
.md-row.on{background:var(--wash);border-color:var(--accent);box-shadow:inset 4px 0 0 var(--accent),0 6px 20px rgba(60,45,20,.07)}
.md-row .cname{font-size:16px;font-weight:750;color:var(--ink)}
.md-row .oneline{font-size:13px;color:var(--dim);line-height:1.55}
.md-pane{border-radius:24px!important;padding:24px!important;background:var(--paper);border:1px solid var(--rule);box-shadow:0 12px 34px rgba(60,45,20,.07)}
.md-phead{display:flex;align-items:center;flex-wrap:wrap;gap:10px;padding-bottom:14px;border-bottom:1px solid var(--rule);margin-bottom:8px}
.md-phead .cname{font-size:20px;font-weight:800;color:var(--ink)}
.md-phead .oneline{flex-basis:100%;font-size:13.5px;color:var(--dim);line-height:1.6}
.md-pill{font-size:12.5px;font-weight:720;padding:5px 12px;border-radius:999px}
.md-pill.is-ok{color:var(--ok);background:color-mix(in srgb,var(--ok) 12%,var(--paper))}
.md-pill.is-warn{color:var(--warn);background:color-mix(in srgb,var(--warn) 15%,var(--paper))}
.md-pill.is-bad{color:var(--bad);background:color-mix(in srgb,var(--bad) 12%,var(--paper))}
.md-pane .kv{padding:8px 0;font-size:13.5px}
.md-pane .chip{color:var(--ink);font-size:12.5px;font-weight:600}
@media(max-width:560px){.md-pane{padding:18px!important}.md-row{padding:14px 16px!important}}

/* cmd117: 服务器页横向杂志跨页——宽幅出血, 地球/巡检同排, 拓扑/机器同排,
   机器名单横排成条, 不再竖板面板; 内容一块不删, 只换排版 */
@media(min-width:1024px){
 .views>.view-machines{width:min(96vw,1680px)}
 .view-machines.on{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));
  gap:26px 28px;align-items:start}
 .view-machines .vhead{grid-column:1/-1}
 .view-machines #region-globe{grid-column:1/9}
 .view-machines #region-machwatch{grid-column:9/13;position:sticky;top:calc(var(--topnav-h,84px) + 18px)}
 .view-machines #region-topo{grid-column:1/8}
 .view-machines #region-machines{grid-column:8/13}
 .view-machines .server-globe{grid-template-columns:minmax(190px,.52fr) 1.48fr;gap:1.6vw;padding:4px 0 6px}
 .view-machines .watchcard{height:auto}
 .view-machines .md{display:block;margin-top:0}
 .view-machines .md-list{position:static;display:grid;
  grid-template-columns:repeat(2,minmax(0,1fr));gap:9px;margin-bottom:16px}
 .view-machines .md-row{margin:0!important;padding:12px 14px!important;min-height:0}
 .view-machines .md-row .oneline{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:12px}
 .view-machines .md-detail{min-width:0}
 body.guest-mode .view-machines #region-globe{grid-column:1/10}
 body.guest-mode .view-machines .guest-nodes{grid-column:10/13;position:sticky;
  top:calc(var(--topnav-h,84px) + 18px)}
}
@media(min-width:1024px) and (max-width:1280px){
 .view-machines #region-globe{grid-column:1/8}
 .view-machines #region-machwatch{grid-column:8/13}
 .view-machines #region-topo{grid-column:1/7}
 .view-machines #region-machines{grid-column:7/13}
}

/* cmd118: 十件套适配——cmdk命令面板/NumberFlow数字/Floating悬浮提示/TanStack表格排序/Sonner暂停 */
.cmdk-mask{position:fixed;inset:0;z-index:90;background:rgba(38,28,18,.34);backdrop-filter:blur(6px);display:flex;justify-content:center;align-items:flex-start;padding:12vh 16px 16px}
.cmdk{width:min(560px,100%);background:var(--paper,#fffaf0);color:var(--ink,#2b2118);border:1px solid rgba(120,90,50,.25);border-radius:18px;box-shadow:0 24px 60px rgba(60,40,15,.28);overflow:hidden;animation:cmdkIn .24s cubic-bezier(.16,1,.3,1)}
@keyframes cmdkIn{from{opacity:0;translate:0 -8px}to{opacity:1;translate:0 0}}
.cmdk input{width:100%;border:0;outline:0;background:transparent;color:inherit;font-size:17px;padding:18px 20px;border-bottom:1px solid rgba(120,90,50,.18)}
.cmdk-list{max-height:46vh;overflow:auto;padding:8px}
.cmdk-item{display:flex;justify-content:space-between;gap:12px;width:100%;text-align:left;border:0;background:transparent;color:inherit;padding:11px 12px;border-radius:11px;font-size:15px;cursor:pointer}
.cmdk-item small{opacity:.55}.cmdk-item.on{background:rgba(217,164,65,.22)}
.cmdk-empty{padding:18px;opacity:.6;text-align:center}
/* cmd120: tip z200 高于 mast z120, 否则顶栏背景裁掉提示上半截(截图双层假象); 单层完整显示 */
.float-tip{position:fixed;z-index:200;pointer-events:none;background:#2b2118;color:#fff6e8;font-size:12.5px;line-height:1.4;white-space:nowrap;padding:6px 10px;border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.22);opacity:0;transition:opacity .16s}
.float-tip.on{opacity:1}
th[data-sortable]{cursor:pointer;user-select:none}th[data-sortable]:after{content:" ↕";opacity:.45;font-size:.85em}
th[aria-sort="ascending"]:after{content:" ↑";opacity:1}th[aria-sort="descending"]:after{content:" ↓";opacity:1}
 .num-flow{font-variant-numeric:tabular-nums}

/* cmd119: 悬停提示只留一层(float-tip, 原生title已摘); 刷新模块缩小定宽静止,
   刷新时不再长出三点/文字变宽推挤整条导航 */
.mast .syncbar{gap:8px;width:190px;flex:none;justify-content:flex-end}
.mast #freshPill{width:96px;flex:none;justify-content:flex-start;gap:5px;font-size:12px;position:relative;overflow:hidden}
.mast #freshPill svg{width:14px;height:14px;flex:none}
.mast #freshPill .agetext{display:inline-block;width:6.2em;min-width:6.2em;max-width:6.2em;overflow:hidden;white-space:nowrap;text-align:left;font-variant-numeric:tabular-nums}
.mast #freshPill .sk-dots{display:none!important}
.mast .syncbar .switch{gap:5px;flex:none}
.mast .syncbar .switch .tr{width:32px;height:18px}
.mast .syncbar .switch .tr::after{width:14px;height:14px}
.mast .syncbar .switch input:checked+.tr::after{left:16px}
.mast .syncbar .lbl{font-size:12px;white-space:nowrap}
@keyframes skSpin119{to{transform:rotate(360deg)}}
.mast #freshPill.refreshing svg{animation:skSpin119 .9s linear infinite}
@media(min-width:1024px) and (max-width:1750px){.mast .syncbar{width:142px}.mast .syncbar .lbl{display:none}}
@media(min-width:1024px) and (max-width:1500px){.mast .syncbar{width:68px}.mast #freshPill{width:22px}.mast #freshPill .agetext{display:none}}
@media(max-width:1023px){.mast .syncbar{width:auto}.mast #freshPill{width:auto}}
"""

JS = r"""(function panelClient() {
// Server and client charts share metric fields, ranges and colors.
const [HIST_RANGES, HIST_METRICS, QUALITY_ORDER, QUALITY_LABELS, QUALITY_COLORS] = /*CHART_CONFIG*/null;
const HIST_LABELS = { '6h': '过去 6 小时', '24h': '过去 24 小时', '7d': '过去 7 天' };

var KEY = ''; try { KEY = new URLSearchParams(location.search).get('key') || ''; } catch (e) {}
/* cmd107: 旧带密码网址=管理员版, 无密码=参观版; 管理员页内请求带回 key */
function _kq(url) { if (!KEY) return url; return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'key=' + encodeURIComponent(KEY); }
var GUEST = !!window.__guest;
const UI_VER_JS = /*UI_VERSION*/null;
let _newVerNotified=false;
function notifyNewVersion(serverUi){ if(_newVerNotified) return; _newVerNotified=true;
  /* cmd77: stale cached page self-heals. Toast-only left old pages
   * with dead channel switching (lazy load returns on ui mismatch
   * forever). Reload once per server version; guard stops loops. */
  try{
    var k='panelReloadedFor';
    if(serverUi && sessionStorage.getItem(k)!==serverUi){
      sessionStorage.setItem(k,serverUi); location.reload(); return;
    }
  }catch(e){}
  try{ toast('网站有新版，方便时手动刷新一次即可','info'); }catch(e){} }
/* bfcache restore can resurrect a stale page: same one-shot heal. */
try{ window.addEventListener('pageshow',function(e){
  if(e.persisted){ try{
    var k='panelReloadedFor';
    if(sessionStorage.getItem(k)!=='bfcache-'+UI_VER_JS){
      sessionStorage.setItem(k,'bfcache-'+UI_VER_JS); location.reload();
    } }catch(_){} }
}); }catch(e){}
const motionPreference = matchMedia('(prefers-reduced-motion: reduce)');
/* cmd64 老大决定: 动效无条件开, 优先于系统减弱动态与一切旧存档 (cmd28/62/63 三次被门控绑架果冻, 源头拆除门控) */
const motionOK = () => true;
const deceleration = 'cubic-bezier(.16,1,.3,1)';
/* cmd37 FlClash 果冻完整物理 (skill §2/§3(2)/§3(3)/§4)
 * motionDuration 全局封装: 动效开关开=全时长, 关/系统减弱=0 (skill §2) */
const motionDuration = ms => motionOK() ? ms : 0;
const EASE_BACK = 'cubic-bezier(.34,1.56,.64,1)';   /* skill 主变形档 */
var _navPrev = null, _navSeq = 0, _navRaf = 0, _navCur = null;
function _navStop(box) {
  _navSeq++;
  if (_navRaf) { cancelAnimationFrame(_navRaf); _navRaf = 0; }
  if (box) box.style.transform = '';
}
function _jellyPop(el, dir) {
  /* 到达冲击: 图标/标签原位 pop (锚点锁定 skill §3(3)), back 档 340ms */
  if (!el || !el.animate || !motionOK()) return;
  const ni = el.querySelector('.ni'), lb = el.querySelector('.rlabel');
  if (ni) ni.animate([
    { transform: 'scale(.82,1.14) rotate(' + (-7 * dir) + 'deg)' },
    { transform: 'scale(1.16,.9) rotate(' + (4 * dir) + 'deg)', offset: .45 },
    { transform: 'scale(.97,1.03) rotate(' + (-1.5 * dir) + 'deg)', offset: .75 },
    { transform: 'scale(1,1) rotate(0deg)' }
  ], { duration: motionDuration(340), easing: EASE_BACK });
  if (lb) lb.animate([
    { transform: 'translateY(2px)' },
    { transform: 'translateY(-2px)', offset: .45 },
    { transform: 'translateY(0)' }
  ], { duration: motionDuration(340), easing: EASE_BACK });
}
function positionNavIndicators() {
  const box=document.querySelector('.mast .iconrail')||document.querySelector('.iconrail');
  if(!box) return;
  const active=box.querySelector('[data-nav].on');
  if(!active) return;
  var btns=Array.prototype.slice.call(box.querySelectorAll('[data-nav]'));
  var idx=btns.indexOf(active), extra=idx>=3 && innerWidth<=1023;
  btns.forEach(function(b){ b.classList.toggle('mob-show', extra && b===active); });
  box.classList.toggle('has-extra', !!extra);
  if(!active.offsetWidth){ requestAnimationFrame(positionNavIndicators); return; }
  let line=box.querySelector('.nav-ind');
  if(!line){ line=document.createElement('span');line.className='nav-ind ready';box.prepend(line); }
  var tx=active.offsetLeft, tw=active.offsetWidth, th=active.offsetHeight;
  line.style.height=th+'px'; line.style.top=active.offsetTop+'px';
  var prev=_navPrev;
  _navPrev={x:tx,w:tw};
  var cur=_navCur; /* 连点: 从当前视觉位置+速度续滑 (skill §3(2) 令牌守卫) */
  _navStop(box);
  if(!prev || (Math.abs(prev.x-tx)<.5 && !cur) || !motionOK()){
    line.style.width=tw+'px';
    line.style.transform='translate3d('+tx+'px,0,0)';
    line.style.borderRadius='999px';
    _navCur=null; return;
  }
  var seq=_navSeq;
  var st={ x:cur?cur.x:prev.x, w:cur?cur.w:prev.w,
           vx:cur?cur.vx:0, vw:cur?cur.vw:0 };
  var dir=tx>=st.x?1:-1, crossed=false, t0=performance.now(), last=t0;
  /* 邻居让位: 目标两侧按钮被果冻挤开再弹回 */
  [btns[idx-1],btns[idx+1]].forEach(function(b,i){
    if(b && b.animate) b.animate([
      {transform:'translateX(0)'},
      {transform:'translateX('+((i?1:-1)*4)+'px)',offset:.4},
      {transform:'translateX(0)'}
    ],{duration:motionDuration(420),easing:EASE_BACK,delay:motionDuration(90)});
  });
  function frame(now){
    if(seq!==_navSeq) return; /* 令牌过期: 旧动画作废 */
    var dt=Math.max(0,Math.min(.032,(now-last)/1000)); last=now;
    /* 双弹簧: 位置 k=300 zeta=.78 (过冲~2%), 宽度 k=340 zeta=.84;
       主行程落在 skill back 档 260-350ms, 尾部二次回弹由物理衰减 */
    var sub=3, h=dt/sub;
    for(var i=0;i<sub;i++){
      st.vx += (-300*(st.x-tx) - 2*.70*Math.sqrt(300)*st.vx)*h;
      st.x  += st.vx*h;
      st.vw += (-340*(st.w-tw) - 2*.84*Math.sqrt(340)*st.vw)*h;
      st.w  += st.vw*h;
    }
    _navCur={x:st.x,w:st.w,vx:st.vx,vw:st.vw};
    /* 速度感知拉伸 + 体积守恒压缩 + skew 拖尾 */
    var sp=Math.abs(st.vx);
    var sx=1+.52*Math.tanh(sp/1300);
    var sy=1-(sx-1)*.52;
    var sk=Math.max(-7,Math.min(7,st.vx*.003));
    line.style.width=st.w+'px';
    line.style.borderRadius=(999*sx)+'px / 999px';
    line.style.transform='translate3d('+st.x+'px,0,0) scale('+sx.toFixed(4)+','+sy.toFixed(4)+') skewX('+sk.toFixed(2)+'deg)';
    /* 胶囊整体微形变与指示器速度联动 */
    box.style.transform='scale('+(1+(sx-1)*.014).toFixed(4)+','+(1-(sx-1)*.011).toFixed(4)+')';
    if(!crossed && ((dir>0 && st.x>=tx) || (dir<0 && st.x<=tx))){
      crossed=true; _jellyPop(active,dir); /* 冲击到达 */
    }
    var done=Math.abs(st.x-tx)<.35 && Math.abs(st.vx)<9 &&
             Math.abs(st.w-tw)<.35 && Math.abs(st.vw)<9;
    if(done || now-t0>1400){
      line.style.width=tw+'px'; line.style.borderRadius='999px';
      line.style.transform='translate3d('+tx+'px,0,0)';
      box.style.transform=''; _navCur=null; _navRaf=0;
      if(!crossed) _jellyPop(active,dir);
      return;
    }
    _navRaf=requestAnimationFrame(frame);
  }
  _navRaf=requestAnimationFrame(frame);
}
/* 按压果冻: pointerdown 压扁 (micro 档), 松手 ease-out-back 弹回带二次形变 */
document.addEventListener('pointerdown',function(e){
  if(!motionOK()) return;
  var b=e.target.closest && e.target.closest('.mast .iconrail button,.mast .iconbtn');
  if(!b || !b.animate) return;
  var isIcon=b.classList.contains('iconbtn');
  b._pressAnim=b.animate(isIcon?[
    {transform:'scale(.9,1.08)'}
  ]:[
    {transform:'translateY(2px)'}
  ],{duration:motionDuration(130),easing:'ease-out',fill:'forwards'});
  var release=function(){
    document.removeEventListener('pointerup',release);
    document.removeEventListener('pointercancel',release);
    if(b._pressAnim){ try{b._pressAnim.cancel();}catch(_){} b._pressAnim=null; }
    b.animate(isIcon?[
      {transform:'scale(.9,1.08)'},
      {transform:'scale(1.06,.95)',offset:.42},
      {transform:'scale(.985,1.018)',offset:.72},
      {transform:'scale(1.008,.996)',offset:.88},
      {transform:'scale(1,1)'}
    ]:[
      {transform:'translateY(2px)'},
      {transform:'translateY(-2px)',offset:.42},
      {transform:'translateY(1px)',offset:.72},
      {transform:'translateY(0)',offset:.88},
      {transform:'translateY(0)'}
    ],{duration:motionDuration(340),easing:EASE_BACK});
  };
  document.addEventListener('pointerup',release);
  document.addEventListener('pointercancel',release);
});

/* ===== cmd38 指示器拖拽: 拉着拖着走 =====
 * 按住胶囊任意处拖动: 指示器跟手 + 速度感知拉伸/体积守恒/skew,
 * 拖过频道高亮预览, 松手弹簧吸附最近频道并切换; 拖动不误触点击。
 * 动效开关关: 仍可拖, 无形变、松手直接吸附。 */
var _dragSuppressClick = 0;
document.addEventListener('click', function (e) {
  if (Date.now() < _dragSuppressClick) { e.stopPropagation(); e.preventDefault(); }
}, true);
(function initNavDrag() {
  var box = document.querySelector('.mast .iconrail');
  if (!box) { setTimeout(initNavDrag, 300); return; }
  var drag = null;
  function visibleBtns() {
    return Array.prototype.slice.call(box.querySelectorAll('[data-nav]'))
      .filter(function (b) { return b.offsetWidth > 0; });
  }
  function nearestBtn(centerX) {
    var best = null, bd = 1e9;
    visibleBtns().forEach(function (b) {
      var d = Math.abs(b.offsetLeft + b.offsetWidth / 2 - centerX);
      if (d < bd) { bd = d; best = b; }
    });
    return best;
  }
  box.addEventListener('pointerdown', function (e) {
    if (e.button !== undefined && e.button !== 0) return;
    if (document.body.classList.contains('menu-open')) return;
    var btns = visibleBtns(); if (!btns.length) return;
    var line = box.querySelector('.nav-ind'); if (!line) return;
    var active = box.querySelector('[data-nav].on') || btns[0];
    var cur = _navCur;
    drag = {
      id: e.pointerId, startX: e.clientX, moved: false,
      indX: cur ? cur.x : active.offsetLeft,
      indW: cur ? cur.w : active.offsetWidth,
      x: cur ? cur.x : active.offsetLeft,
      w: cur ? cur.w : active.offsetWidth,
      vx: 0, lastX: e.clientX, lastT: performance.now(),
      minX: btns[0].offsetLeft,
      maxX: btns[btns.length - 1].offsetLeft + btns[btns.length - 1].offsetWidth
    };
  });
  box.addEventListener('dragstart', function (e) { e.preventDefault(); });
  window.addEventListener('pointermove', function (e) {
    if (!drag || e.pointerId !== drag.id) return;
    var dx = e.clientX - drag.startX;
    if (!drag.moved && Math.abs(dx) < 6) return;
    if (!drag.moved) {
      drag.moved = true;
      try { box.setPointerCapture(e.pointerId); } catch (_) {}
      _navStop(box); /* 停掉进行中的弹簧, 接管指示器 */
      box.classList.add('dragging');
    }
    e.preventDefault();
    var now = performance.now();
    var dt = Math.max(1, now - drag.lastT) / 1000;
    var instV = (e.clientX - drag.lastX) / dt;
    drag.vx = drag.vx * .55 + instV * .45;
    drag.lastX = e.clientX; drag.lastT = now;
    var line = box.querySelector('.nav-ind'); if (!line) return;
    var target = nearestBtn(drag.indX + dx + drag.w / 2);
    if (target) drag.w += (target.offsetWidth - drag.w) * .35; /* 宽度向目标频道形变 */
    drag.x = Math.max(drag.minX, Math.min(drag.maxX - drag.w, drag.indX + dx));
    /* 橡皮筋: 顶到边界时轻微过冲形变 */
    var over = (drag.indX + dx) - drag.x;
    var sx = 1, sy = 1, sk = 0;
    if (motionOK()) {
      sx = 1 + .52 * Math.tanh(Math.abs(drag.vx) / 1300) + Math.min(.12, Math.abs(over) / 400);
      sy = 1 - (sx - 1) * .52;
      sk = Math.max(-7, Math.min(7, drag.vx * .003));
    }
    line.style.width = drag.w + 'px';
    line.style.borderRadius = (999 * sx) + 'px / 999px';
    line.style.transform = 'translate3d(' + drag.x + 'px,0,0) scale(' +
      sx.toFixed(4) + ',' + sy.toFixed(4) + ') skewX(' + sk.toFixed(2) + 'deg)';
    if (motionOK()) box.style.transform =
      'scale(' + (1 + (sx - 1) * .014).toFixed(4) + ',' + (1 - (sx - 1) * .011).toFixed(4) + ')';
    visibleBtns().forEach(function (b) { b.classList.toggle('drag-over', b === target); });
    drag.target = target;
  });
  function endDrag(e, cancelled) {
    if (!drag || e.pointerId !== drag.id) return;
    var d = drag; drag = null;
    box.classList.remove('dragging');
    box.style.transform = '';
    visibleBtns().forEach(function (b) { b.classList.remove('drag-over'); });
    if (!d.moved) return; /* 没拖动: 放行正常点击 */
    _dragSuppressClick = Date.now() + 350; /* 拖动不误触点击 */
    var target = cancelled ? box.querySelector('[data-nav].on')
                           : (d.target || nearestBtn(d.x + d.w / 2));
    if (!target) { positionNavIndicators(); return; }
    /* 把拖拽终点位置+速度交给弹簧, 松手吸附带惯性 */
    _navPrev = { x: d.x, w: d.w };
    _navCur = { x: d.x, w: d.w, vx: motionOK() ? d.vx : 0, vw: 0 };
    setView(target.dataset.nav);
  }
  window.addEventListener('pointerup', function (e) { endDrag(e, false); });
  window.addEventListener('pointercancel', function (e) { endDrag(e, true); });
  window.addEventListener('blur', function () { if (drag) endDrag({ pointerId: drag.id }, true); });
})();

var _viewSeq = 0;
document.addEventListener('keydown', function (e) {
  if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) {
    e.preventDefault(); var q = document.getElementById('gq');
    if (q) { q.focus(); q.select(); }
  }
});
var state = { view: 'overview', filter: 'all', auto: true, histRange: '24h', histMetric: 'l', histOverlay: false, evFilter: 'all', dynKind: 'all', trendScale: '24h', accDoor: 'all', accUa: 'all', diagAbn: false, wkSel: 0, perView: {}, selMachine: 'entry', theme: 'light' };
try {
  var saved = JSON.parse(localStorage.getItem('panelState5') || '{}');
  if (saved.view) state.view = saved.view;
  if (saved.filter) state.filter = saved.filter;
  if (saved.auto === false) state.auto = false;
  if (Object.hasOwn(HIST_RANGES, saved.histRange)) state.histRange = saved.histRange;
  if (Object.hasOwn(HIST_METRICS, saved.histMetric)) state.histMetric = saved.histMetric;
  if (saved.histOverlay === true) state.histOverlay = true;
  if (['all', 'entry', 'exit', 'bingkuai', 'baobei', 'daxueba', 'panel', 'quality', 'traffic'].indexOf(saved.evFilter) >= 0) state.evFilter = saved.evFilter;
  if (['all', 'http', 'tls'].indexOf(saved.accDoor) >= 0) state.accDoor = saved.accDoor;
  if (['all', '手机浏览器', '桌面浏览器', 'curl', '脚本', '其他', '未知'].indexOf(saved.accUa) >= 0) state.accUa = saved.accUa;
  if (['all', 'event', 'log'].indexOf(saved.dynKind) >= 0) state.dynKind = saved.dynKind;
  state.trendScale = (saved.trendScale === 'weekly') ? 'weekly' : state.histRange;

  if (saved.diagAbn === true) state.diagAbn = true;
  if (typeof saved.wkSel === 'number' && saved.wkSel >= 0) state.wkSel = Math.floor(saved.wkSel);
  if (saved.perView && typeof saved.perView === 'object') state.perView = saved.perView;
  if (typeof saved.selMachine === 'string' && ['entry', 'exit', 'daxueba', 'baobei', 'bingkuai'].indexOf(saved.selMachine) >= 0) state.selMachine = saved.selMachine;
  if (saved.theme === 'dark' || saved.theme === 'light') state.theme = saved.theme;
} catch (e) {}
/* cmd10 F4: ?theme=dark|light 直达主题（覆盖存档，不写回存档），
 * 深色可链接直达与验收，不再被存档重置。 */
try { var _qt = new URLSearchParams(location.search).get('theme'); if (_qt === 'dark' || _qt === 'light') state.theme = _qt; } catch (e) {}
function save() { try { localStorage.setItem('panelState5', JSON.stringify(state)); } catch (e) {} }
function gen() { var el = document.getElementById('freshPill'); return el ? parseInt(el.dataset.gen || '0', 10) : 0; }
function ageText() {
  var s = Math.max(0, Math.floor(Date.now() / 1000) - gen());
  if (s < 5) return '刚刚更新';
  if (s < 60) return s + ' 秒前更新';
  if (s < 3600) return Math.floor(s / 60) + ' 分钟前更新';
  return Math.floor(s / 3600) + ' 小时前更新';
}
function tick() {
  var pill = document.getElementById('freshPill');
  if (pill) { pill.querySelector('.agetext').textContent = ageText(); pill.classList.toggle('stale', (Date.now() / 1000 - gen()) > 150); }
  var big = document.getElementById('ageBig');
  if (big) big.textContent = ageText().replace('更新', '');
}
const channels = /*CHANNEL_CONFIG*/null;
const VIEWS = Object.keys(channels);
const VIEW_TITLES = Object.create(null);
const VIEW_REGIONS = Object.create(null);
for (const name of VIEWS) [VIEW_TITLES[name], VIEW_REGIONS[name]] = channels[name];

/* cmd27 WAAPI 丝滑交叉过渡: 旧视图叠放淡出退场 + 新视图淡入升入,
 * 子元素 stagger; 连点取消旧动画并清理退场层. transform/opacity only. */
var _viewAnims = [];
var _leavingEl = null;
/* cmd65: 过渡进行中标记 + 延后 apply 队列(只留最新一份, 过渡结束在 idle 执行) */
var _switchingUntil = 0;
var _deferredApply = null;
function _viewSwitching() { return performance.now() < _switchingUntil; }
function _flushDeferredApply() {
  var f = _deferredApply; _deferredApply = null;
  if (f) { if (window.requestIdleCallback) requestIdleCallback(f, { timeout: 800 }); else setTimeout(f, 0); }
}
function _cleanupLeaving() {
  if (_leavingEl) { _leavingEl.classList.remove('view-leaving');
    _leavingEl.style.left = _leavingEl.style.top = _leavingEl.style.width = '';
    _leavingEl = null; }
}
function cancelViewAnims() {
  _viewAnims.forEach(function (a) { try { a.cancel(); } catch (e) {} });
  _viewAnims = []; _cleanupLeaving();
  _switchingUntil = 0;
  var r = document.getElementById('viewRoot'); if (r) r.classList.remove('view-switching');
}
function animateViewSwitch(oldEl, box, oldScroll, newEl, sign, seq, newScroll) {
  if (!motionOK() || !newEl || !newEl.animate) { _flushDeferredApply(); return; }
  _switchingUntil = performance.now() + 320;
  var _root = document.getElementById('viewRoot');
  if (_root) _root.classList.add('view-switching');
  setTimeout(function () {
    if (seq !== _viewSeq) return;
    _switchingUntil = 0;
    if (_root) _root.classList.remove('view-switching');
    _flushDeferredApply();
  }, 330);
  var E = deceleration;
  if (oldEl && box && oldEl !== newEl) {
    oldEl.classList.add('view-leaving');
    oldEl.style.left = box.l + 'px';
    oldEl.style.top = (box.t + (newScroll - oldScroll)) + 'px';
    oldEl.style.width = box.w + 'px';
    _leavingEl = oldEl;
    var oa = oldEl.animate([
      { opacity: 1, transform: 'translateY(0)' },
      { opacity: 0, transform: 'translateY(' + (-16 * sign) + 'px)' }
    ], { duration: 225, easing: E, fill: 'forwards' });
    _viewAnims.push(oa);
    oa.onfinish = function () { if (seq === _viewSeq) _cleanupLeaving(); };
  }
  _viewAnims.push(newEl.animate([
    { opacity: 0, transform: 'translateY(' + (16 * sign) + 'px)' },
    { opacity: 1, transform: 'translateY(0)' }
  ], { duration: 300, easing: E }));
  Array.prototype.slice.call(newEl.children, 0, 6).forEach(function (k, i) {
    _viewAnims.push(k.animate([
      { opacity: 0, transform: 'translateY(' + (9 * sign) + 'px)' },
      { opacity: 1, transform: 'translateY(0)' }
    ], { duration: 245, delay: 35 + i * 16, easing: E, fill: 'backwards' }));
  });
  var vt = document.getElementById('viewTitle');
  if (vt && vt.animate) _viewAnims.push(vt.animate([
    { opacity: 0, transform: 'translateY(' + (10 * sign) + 'px)' },
    { opacity: 1, transform: 'translateY(0)' }
  ], { duration: 225, easing: E }));
}
/* cmd35 lazy views: 非首屏视图首次切入才拉整页 section，之后走原 frag 刷新。 */
var _loadedViews = { overview: true, machines: !!window.__guest };
var _loadingViews = {};
function ensureView(v) {
  if (_loadedViews[v]) return null;
  if (_loadingViews[v]) return _loadingViews[v];
  /* cmd86: skeleton must never stick. Absolute path (relative broke
   * under /panel/), 12s abort + one auto-retry, ui mismatch still
   * renders (reload-once guard may already be spent; a rendered page
   * beats a forever skeleton), loading flag cleared on every path. */
  var _attempt = function (n) {
    var ctl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    var tm = ctl ? setTimeout(function () { ctl.abort(); }, 12000) : null;
    return fetch(_kq('/panel/frag?view=' + v + '&page=1'),
        { cache: 'no-store', signal: ctl ? ctl.signal : undefined })
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .catch(function (e) {
        if (n < 1) return new Promise(function (res) {
          setTimeout(function () { res(_attempt(n + 1)); }, 800); });
        throw e;
      })
      .finally(function () { if (tm) clearTimeout(tm); });
  };
  var p = _attempt(0)
    .then(function (payload) {
      if (payload.ui && payload.ui !== UI_VER_JS) notifyNewVersion(payload.ui);
      var old = document.getElementById('view-' + v);
      if (!old || typeof payload.page !== 'string') throw new Error('no page');
      var tpl = document.createElement('template');
      tpl.innerHTML = payload.page.trim();
      var fresh = tpl.content.firstElementChild;
      fresh.classList.toggle('on', state.view === v);
      old.replaceWith(fresh);
      _loadedViews[v] = true;
      delete _loadingViews[v];
      if (state.view === v) {
        document.getElementById('channelDescription').textContent =
          fresh.querySelector('.vsub')?.textContent || '';
      }
      [applyFeed, applySelMachine, applyTrendScale, applyEvFilter,
       applyAccFilter, applyDiagAbn, applyWkSel, histDataFromDOM]
        .forEach(function (f) { try { f(); } catch (e) {} });
      refreshTimes.set(v, Date.now());
    })
    .catch(function () {
      delete _loadingViews[v];
      var el = document.getElementById('view-' + v);
      var sub = el && el.querySelector('.vsub');
      if (sub) sub.textContent = '载入失败，网络好了再点一次这个频道重试。';
    })
    .finally(function () { delete _loadingViews[v]; });
  _loadingViews[v] = p;
  return p;
}
function setView(v, dir) {
  if (GUEST && v !== 'overview' && v !== 'machines') v = 'overview';
  closeMenu();
  /* views1: 旧视图名别名——events/logs 进动态并预置来源筛选，
   * briefing 进趋势每周档；旧 hash/旧存档/旧跳转都不失效。 */
  var _alias = null;
  if (v === 'events') { v = 'activity'; _alias = 'event'; }
  else if (v === 'logs') { v = 'activity'; _alias = 'log'; }
  else if (v === 'briefing') { v = 'trends'; _alias = 'weekly'; }
  if (!VIEW_TITLES[v]) v = 'overview';
  var prev = state.view;
  /* cmd27: 连点先取消上一轮交叉过渡; 捕获当前显示视图几何供退场叠放 */
  if (prev !== v) cancelViewAnims();
  var _root0 = document.getElementById('viewRoot');
  var _prevEl = (_root0 && prev !== v) ? _root0.querySelector('.view.on') : null;
  if (_prevEl && _prevEl.dataset.view === v) _prevEl = null;
  var _prevBox = _prevEl ? { l: _prevEl.offsetLeft, t: _prevEl.offsetTop,
    w: _prevEl.offsetWidth } : null;
  var _prevScroll = window.scrollY || 0;
  if (prev && prev !== v) { try { state.perView[prev] = window.scrollY || 0; } catch (e) {} }
  state.view = v; save();
  /* gen7: 视图进地址栏（#/视图）——链接可直达某视图，前进/后退同步切视图；
   * replaceState 不产生历史记录，刷新后仍在该视图；无 history 时跳过。 */
  try { if (typeof history !== 'undefined' && history.replaceState) history.replaceState(null, '', '#/' + v); } catch (e) {}
  var vt = document.getElementById('viewTitle');
  if (vt) vt.textContent = VIEW_TITLES[v];
  document.getElementById('channelName').textContent = VIEW_TITLES[v];
  document.getElementById('channelDescription').textContent =
    document.querySelector('#view-' + v + ' .vsub')?.textContent || '';
  var _navBtns = document.querySelectorAll('[data-nav]');
  _navBtns.forEach(button => {
    var _on = button.dataset.nav === v;
    if (_on) button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
    button.classList.toggle('on', _on);
  });
  var _seq = prev === v ? _viewSeq : ++_viewSeq;  /* cmd24 防连点令牌: 旧动画回调过期不摘新类 */
  var root = document.getElementById('viewRoot');
  if (root) {
    /* cmd26 方向感知: 导航序增大=down (内容从下方升入), 减小=up */
    var _order = VIEWS;
    var _pi = _order.indexOf(prev), _vi = _order.indexOf(v);
    root.dataset.dir = (dir === 'left' || (_pi >= 0 && _vi > _pi)) ? 'down'
      : (dir === 'right' || (_pi >= 0 && _vi < _pi)) ? 'up' : 'down';
    root.dataset.view = v;
    root.querySelectorAll('.view').forEach(function (s) { s.classList.toggle('on', s.dataset.view === v); });
  }
  positionNavIndicators();
  var _lazyP = ensureView(v);
  var _aliasAct = function () {
    if (_alias === 'event') setDynFilter('event');
    else if (_alias === 'log') { setDynFilter('log'); openEvidence(); }
    else if (_alias === 'weekly') setTrendScale('weekly');
    if (v === 'trends') applyTrendScale();
  };
  if (_lazyP) _lazyP.then(_aliasAct); else _aliasAct();
  var y = (state.perView && state.perView[v]) || 0;
  window.scrollTo({ top: y });
  /* cmd27: WAAPI 显式交叉过渡 (旧淡出退场 + 新淡入升入 + stagger) */
  if (prev && prev !== v && root) animateViewSwitch(_prevEl, _prevBox,
    _prevScroll, document.getElementById('view-' + v),
    root.dataset.dir === 'up' ? -1 : 1, _seq, y);
  if (prev && prev !== v) maybeRefreshSoon();
}
var _refreshSoonTimer = null;
function maybeRefreshSoon() {
  if (typeof setTimeout !== 'function') return;
  clearTimeout(_refreshSoonTimer);
  if (Date.now() - (refreshTimes.get(state.view) || 0) < 20000) return;
  /* cmd65: 切换先行数据后补——等交叉过渡结束 + idle 再刷新, 不撞帧 */
  _refreshSoonTimer = setTimeout(function () {
    if (window.requestIdleCallback) requestIdleCallback(function () { doRefresh(false); }, { timeout: 1500 });
    else doRefresh(false);
  }, 450);
}

// Interruptible focus feedback. Keep layout and caret position stable.
(function () {
  var active;
  function settle(event) {
    if (!motionOK()) return;
    if (event.target.id !== 'gq') return;
    var box = event.target.closest('.gsearch');
    if (!box || !box.animate) return;
    var from = getComputedStyle(box).translate || 'none';
    if (active) active.cancel();
    var enter = event.type === 'focusin';
    active = box.animate([
      { translate: from },
      { translate: enter ? '0 -2px' : '0 1px', offset: .36 },
      { translate: '0 0' }
    ], {duration: enter ? 390 : 220, easing: deceleration});
  }
  document.addEventListener('focusin', settle);
  document.addEventListener('focusout', settle);
})();
function applyTheme() {
  var dark = state.theme === 'dark';
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  var b = document.getElementById('themeBtn');
  if (b) b.title = dark ? '设置 · 切换浅色主题' : '设置 · 切换深色主题';
  var m = document.querySelector('meta[name="theme-color"]');
  if (m) m.setAttribute('content', dark ? '#0A0A0A' : '#FFFFFF');
  Globe.redraw();
}
function toggleTheme() { state.theme = (state.theme === 'dark') ? 'light' : 'dark'; save(); applyTheme(); }
/* gen9: 节点视图主从详情——点列表行切详情窗；选中态记 state.selMachine
 * （panelState5 持久化），60 秒 frag 刷新后由 applySelMachine() 恢复；
 * gotoCard（拓扑点节点）改走 selectMachine，不再展开 details 卡片。 */
var MD_MIDS = ['entry','exit','daxueba','baobei','bingkuai','ppflight','aliyun_hk','aliyun_light'];
function selectMachine(mid, opts) {
  if (MD_MIDS.indexOf(mid) < 0) mid = (state.selMachine && MD_MIDS.indexOf(state.selMachine) >= 0) ? state.selMachine : 'entry';
  state.selMachine = mid; save();
  document.querySelectorAll('.md-row').forEach(function (r) { var on = r.dataset.mid === mid; r.classList.toggle('on', on); r.setAttribute('aria-selected', on ? 'true' : 'false'); });
  document.querySelectorAll('.md-pane').forEach(function (p) { var _on = p.dataset.mid === mid;
    var _was = p.classList.contains('on'); p.classList.toggle('on', _on);
    if (_on && !_was) { p.classList.remove('pane-in'); void p.offsetWidth; p.classList.add('pane-in'); } });
  if (opts && opts.scroll) { var d = document.querySelector('.md-detail'); if (d) d.scrollIntoView({ behavior: !motionOK() ? 'instant' : 'smooth', block: 'start' }); }
}
function applySelMachine() { selectMachine(state.selMachine || 'entry'); }
/* drill1: 详情窗「这台的全部事件」——切到事件视图并把节点筛选预置为这台机器 */
function gotoMachineEvents(mid) { setView('activity'); setDynFilter('all'); setEvFilter(mid); }
function openEvidence() { var e = document.getElementById('evidenceLogs'); if (e) e.open = true; }
function gotoActivityLogs() { setView('activity'); setDynFilter('log'); openEvidence(); }
/* views1: 趋势时间尺度——24h/7d 是曲线档（与 histRange 同步，6h 在曲线
 * 头部仍可切），weekly 是简报档；尺度是参数不是视图，状态持久化。 */
function applyTrendScale() {
  var weekly = state.trendScale === 'weekly';
  var c = document.getElementById('trendCurve'), w = document.getElementById('trendWeekly');
  if (c) c.style.display = weekly ? 'none' : '';
  if (w) w.style.display = weekly ? '' : 'none';
  document.querySelectorAll('[data-scale]').forEach(function (b) { b.classList.toggle('on', b.dataset.scale === state.trendScale); });
}
/* trendrank1: 点排行行跳证据——先切到对应时间尺度，再滚到图区 */
function trendRankJump(scale, region) {
  setTrendScale(scale);
  var el = document.getElementById(region);
  if (el) el.scrollIntoView({ behavior: !motionOK() ? 'instant' : 'smooth', block: 'start' });
}
function setTrendScale(sc) {
  if (sc !== '24h' && sc !== '7d' && sc !== 'weekly') sc = '24h';
  state.trendScale = sc; save(); applyTrendScale();
  if (sc !== 'weekly' && state.histRange !== sc) setHistRange(sc);
}
/* shell1: Bento 格子点按跳视图——按钮/输入框/链接/卡片展开等交互元素除外，
 * 回车/空格键同样可跳（格子带 tabindex）。 */
function bindBento() {
  var bento = document.querySelector('.bento');
  if (!bento) return;
  bento.addEventListener('click', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    if (t.closest('button, a, input, textarea, select, details, summary, [data-nogoto]')) return;
    var tile = t.closest('[data-goto]');
    if (tile) setView(tile.dataset.goto);
  });
  bento.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var t = e.target;
    if (!t || !t.closest) return;
    var tile = t.closest('[data-goto]');
    if (tile) { e.preventDefault(); setView(tile.dataset.goto); }
  });
}
/* ---------- 节点拓扑：点节点跳卡片（topo1，路线图第 21 项） ----------
 * 拓扑图节点是 <g onclick="gotoCard(mid)">：先切到节点视图，再选中
 * 对应机器并平滑滚到详情窗；外网目标没有卡片，不可点。 */
function gotoAlerts() { setView('overview'); setTimeout(function () { var el = document.querySelector('.cmd-alert') || document.getElementById('region-alerts'); if (el) el.scrollIntoView({behavior: !motionOK() ? 'instant' : 'smooth', block:'center'}); }, 60); }
function gotoCard(mid) {
  /* cmd101: jumping to a machine must dismiss any open globe card
   * (LA poster / single detail) first, otherwise it stays displayed
   * over the globe after the scroll. Globe is defined later in the
   * script, hence the typeof guard at call time. */
  if (typeof Globe !== 'undefined' && Globe.close) Globe.close();
  setView('machines');
  selectMachine(mid, { scroll: true });
}
function setFilter(f, btn) {
  state.filter = f; save();
  document.querySelectorAll('[data-f]').forEach(function (b) { b.classList.toggle('on', b.dataset.f === f); });
  applyFeed();
}
/* ---------- 传话筒全量搜索（search1，路线图第 10 项） ----------
 * 搜索框 #q 与筛选按钮早就有（只在最新 15 条上筛，翻不到旧话）；现在
 * 服务端把全部历史消息都渲进 #feed，旧消息带 msg-old（CSS 默认隐藏）。
 * applyFeed 仍是纯客户端显隐：平时只显示最新 15 条；一旦有关键词或筛
 * 选（非“全部”），命中的旧消息也放出来，并把“找到 N 条 / 没找到”写进
 * #relaySearchMeta；清掉搜索就回到只显示最新 15 条。搜索框在 region-relay
 * 之外，60 秒 frag / 3 秒 feed 刷新不会丢输入；applyFeed 在每次刷新后
 * 都会重跑（applyFragments / pollFeed / doRefresh 兜底 / DOMContentLoaded），
 * 所以搜着的时候来了新留言，筛选结果也会跟着更新。 */
function applyFeed() {
  var q = (document.getElementById('q') || {}).value || '';
  q = q.trim().toLowerCase();
  var searching = !!q || state.filter !== 'all';
  var shown = 0, total = 0;
  document.querySelectorAll('#feed .msg').forEach(function (m) {
    total++;
    var okF = state.filter === 'all' || (state.filter === 'unread' ? m.dataset.unread === '1' : m.dataset.from === state.filter);
    var okQ = !q || m.textContent.toLowerCase().indexOf(q) >= 0;
    var ok = okF && okQ;
    if (ok) shown++;
    if (m.classList.contains('msg-old')) {
      /* 旧消息：只有搜着/筛着且命中才显示，行内 flex 盖过 .msg-old 的隐藏；
       * 平时（包括刚搜完清掉）一律藏起来，页面仍是最新 15 条。 */
      m.style.display = (ok && searching) ? 'flex' : 'none';
    } else {
      m.style.display = ok ? '' : 'none';
    }
  });
  /* relay3：日期分隔线（.feedday）随筛选走——一组里没行就把分隔线一起藏掉，
   * 与 applyEvFilter 藏空 evgroup 同款做法；行内 display 已由上面的循环
   * 逐行写死（msg-old 未命中也是 'none'），这里只读行内值。 */
  document.querySelectorAll('#feed .feedday').forEach(function (sep) {
    var any = false, el = sep.nextElementSibling;
    while (el && !el.classList.contains('feedday')) {
      if (el.classList.contains('msg') && el.style.display !== 'none') { any = true; break; }
      el = el.nextElementSibling;
    }
    sep.style.display = any ? '' : 'none';
  });
  var meta = document.getElementById('relaySearchMeta');
  if (meta) {
    if (!searching) meta.textContent = '';
    else if (shown) meta.textContent = '找到 ' + shown + ' 条（共 ' + total + ' 条）';
    else meta.textContent = '没找到相关留言，换个关键词或筛选试试';
  }
}
/* ---------- 事件时间线：按节点筛选（ev2，events2 加按天分组） ----------
 * 服务端渲染时全部行都在（data-node），筛选是纯客户端显隐——60 秒 frag
 * 刷新换掉 region-events 后 applyEvFilter() 会按已存选择重新筛一遍，
 * 选择记在浏览器里，下次打开还是上次筛的节点。events2 起行按天分组
 * （.evgroup > .evday + .evrows），筛的时候整组没行就把组头一起藏掉。 */
var EV_FILTERS = ['all', 'entry', 'exit', 'bingkuai', 'baobei', 'daxueba', 'panel', 'quality', 'traffic'];
function applyEvFilter() {
  var f = state.evFilter || 'all';
  var dk = state.dynKind || 'all';
  document.querySelectorAll('#region-events .evrow').forEach(function (r) {
    var srcOk = (dk === 'all' || r.dataset.src === dk);
    r.style.display = (srcOk && (f === 'all' || r.dataset.node === f)) ? '' : 'none';
  });
  document.querySelectorAll('[data-dyn]').forEach(function (b) { b.classList.toggle('on', b.dataset.dyn === dk); });
  document.querySelectorAll('#region-events .evgroup').forEach(function (g) {
    var any = false;
    g.querySelectorAll('.evrow').forEach(function (r) { if (r.style.display !== 'none') any = true; });
    g.style.display = any ? '' : 'none';
  });
  document.querySelectorAll('[data-ev]').forEach(function (b) { b.classList.toggle('on', b.dataset.ev === f); });
}
function setEvFilter(f) {
  if (EV_FILTERS.indexOf(f) < 0) f = 'all';
  state.evFilter = f; save();
  applyEvFilter();
}
function setDynFilter(k) {
  if (k !== 'event' && k !== 'log') k = 'all';
  state.dynKind = k; save();
  applyEvFilter();
}
/* ---------- 全局搜索（gsearch1，路线图第 22 项） ----------
 * 顶部一个搜索框，一次输入同时筛三处：事件时间线（最新 20 条）、服务
 * 日志摘要（近 30 分钟报错行）、传话筒留言（全部历史）。纯客户端，在
 * frag 已有的数据上筛；点一条结果跳到对应区域并高亮那一行（事件/日志
 * 先把本区筛选清掉、日志那行所在的 details 会自动展开，留言会同步写
 * 进传话筒自己的搜索框再跳过去）。结果按 data-ts / data-mid 在当前
 * DOM 里重找：60 秒 frag 刷新换掉行之后点结果，找不到就如实 toast，
 * 不跳错行；刷新后若框里还有关键词，结果会重筛一次。结果里的文案都
 * 经 gesc 转义——留言/日志原文里的 < > 不会变成真标签。 */
var GSEARCH_MAX = 5;
function gesc(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
function gShort(s, n) { s = String(s == null ? '' : s).replace(/\s+/g, ' '); return s.length > n ? s.slice(0, n) + '…' : s; }
function gCollect(q) {
  var out = { ev: [], log: [], msg: [] };
  document.querySelectorAll('#region-events .evrow[data-src="event"]').forEach(function (r) {
    if (r.textContent.toLowerCase().indexOf(q) < 0) return;
    var t = r.querySelector('.evtime'), x = r.querySelector('.evtext');
    out.ev.push({ key: r.dataset.ts || '', label: ((r.dataset.day ? r.dataset.day + ' ' : '') + (t ? t.textContent : '')) + ' · ' + gShort(x ? x.textContent : '', 64) });
  });
  document.querySelectorAll('#region-logs .logline').forEach(function (l) {
    if (l.textContent.toLowerCase().indexOf(q) < 0) return;
    var d = l.closest ? l.closest('details') : null;
    var svc = d ? (d.dataset.mid || '').replace(/^log-/, '') : '';
    var t = l.querySelector('.logtime'), x = l.querySelector('.logtext');
    out.log.push({ key: (d ? d.dataset.mid : '') + '|' + (l.dataset.ts || ''), label: svc + ' · ' + (t ? t.textContent : '') + ' · ' + gShort(x ? x.textContent : '', 56) });
  });
  document.querySelectorAll('#feed .msg').forEach(function (m) {
    if (m.textContent.toLowerCase().indexOf(q) < 0) return;
    var x = m.querySelector('.text');
    var meta = m.querySelector('.meta');
    out.msg.push({ key: m.dataset.mid || '', label: gShort(meta ? meta.textContent : '', 30) + ' — ' + gShort(x ? x.textContent : '', 52) });
  });
  return out;
}
function applyGSearch() {
  var box = document.getElementById('gresults');
  var input = document.getElementById('gq');
  if (!box || !input) return;
  var q = (input.value || '').trim().toLowerCase();
  if (!q) { box.style.display = 'none'; box.innerHTML = ''; return; }
  var res = gCollect(q);
  var total = res.ev.length + res.log.length + res.msg.length;
  var h = '';
  function group(title, items, kind) {
    if (!items.length) return;
    h += '<div class="ggroup">' + title + '（' + items.length + ' 条）</div>';
    items.slice(0, GSEARCH_MAX).forEach(function (it) {
      h += '<button type="button" class="gitem" onclick="gJump(\'' + kind + '\',\'' + gesc(it.key) + '\')">' + gesc(it.label) + '</button>';
    });
    if (items.length > GSEARCH_MAX) h += '<div class="gmore">还有 ' + (items.length - GSEARCH_MAX) + ' 条，点进对应区域查看</div>';
  }
  group('事件时间线', res.ev, 'ev');
  group('🪵 服务日志', res.log, 'log');
  group('📣 传话筒留言', res.msg, 'msg');
  if (!total) h = '<div class="gnone">没找到相关内容，换个关键词试试</div>';
  h += '<div class="gnote">只搜当前页上的内容：事件最新 20 条 · 日志近 30 分钟报错行 · 留言全部</div>';
  if (total) h += '<div class="gkeys">↑↓ 选择 · Enter 跳转 · Esc 关闭</div>';
  box.innerHTML = h;
  box.style.display = 'block';
  try { var _fi = box.querySelector ? box.querySelector('.gitem') : null; if (_fi && _fi.classList) _fi.classList.add('act'); } catch (e) {}
}
function gFlash(el) {
  if (!el) return;
  el.classList.add('ghl');
  setTimeout(function () { el.classList.remove('ghl'); }, 2500);
  el.scrollIntoView({ behavior: !motionOK() ? 'instant' : 'smooth', block: 'center' });
}
function gJump(kind, key) {
  if (kind === 'ev') {
    setView('activity'); setDynFilter('all'); setEvFilter('all');
    var row = document.querySelector('#region-events .evrow[data-ts="' + key + '"]');
    if (!row) { toast('那条事件已经不在最新 20 条里了'); return; }
    var det = row.querySelector ? row.querySelector('details') : null;
    if (det) det.open = true;
    gFlash(row);
  } else if (kind === 'log') {
    setView('activity'); setDynFilter('log'); openEvidence();
    var parts = String(key).split('|');
    var line = document.querySelector('#region-logs details[data-mid="' + parts[0] + '"] .logline[data-ts="' + (parts[1] || '') + '"]');
    if (!line) { toast('那条日志已经不在近 30 分钟里了'); return; }
    var det = line.closest ? line.closest('details') : null;
    if (det) det.open = true;
    gFlash(line);
  } else if (kind === 'msg') {
    var gq = document.getElementById('gq');
    var q = document.getElementById('q');
    if (q && gq) { q.value = gq.value; }
    setFilter('all');
    setView('relay');
    var m = document.querySelector('#feed .msg[data-mid="' + key + '"]');
    if (!m) { toast('那条留言已经不在列表里了'); return; }
    gFlash(m);
  }
}
/* feedwait1: 点归并行跳到那组最久没被读的那条——切未读筛选（旧未读也
 * 放出来），再闪烁定位；只改筛选视图，不动已读水位。 */
function feedWaitJump(id) {
  var q = document.getElementById('q');
  if (q) q.value = '';
  setFilter('unread');
  var m = document.querySelector('#feed .msg[data-mid="' + id + '"]');
  if (!m) { toast('那条留言已经不在列表里了'); return; }
  gFlash(m);
}
/* gen7: 全局搜索改命令面板式键盘导航（Raycast 式）——↑↓ 在结果间移动高亮，
 * Enter 跳高亮项（没高亮时跳首项，与旧行为一致），Esc 关闭；Ctrl/⌘+K
 * 聚焦搜索框见 DOMContentLoaded；高亮用 .gitem.act，渲染后默认选中首项。 */
function gMoveSel(d) {
  var items = document.querySelectorAll('#gresults .gitem');
  if (!items || !items.length) return;
  var cur = -1;
  for (var i = 0; i < items.length; i++) { if (items[i].classList && items[i].classList.contains('act')) { cur = i; break; } }
  var nx = cur < 0 ? (d > 0 ? 0 : items.length - 1) : (cur + d + items.length) % items.length;
  for (var j = 0; j < items.length; j++) { if (items[j].classList) items[j].classList.remove('act'); }
  if (items[nx].classList) items[nx].classList.add('act');
  if (items[nx].scrollIntoView) { try { items[nx].scrollIntoView({ block: 'nearest' }); } catch (e) { items[nx].scrollIntoView(); } }
}
function gsearchKey(e) {
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    if (e.preventDefault) e.preventDefault();
    gMoveSel(e.key === 'ArrowDown' ? 1 : -1);
  } else if (e.key === 'Enter') {
    var act = document.querySelector('#gresults .gitem.act');
    if (act) act.click();
    else { var first = document.querySelector('#gresults .gitem'); if (first) first.click(); }
  } else if (e.key === 'Escape') { gClear(); }
}
function gClear() {
  var input = document.getElementById('gq');
  if (input) input.value = '';
  var box = document.getElementById('gresults');
  if (box) { box.style.display = 'none'; box.innerHTML = ''; }
}
/* ---------- 访问记录：按门 / 按终端筛选（access2，路线图第 14 项第 2 步） ----------
 * 服务端渲染时全部行都在（data-door / data-ua），筛选是纯客户端显隐——
 * 60 秒 frag 刷新换掉 region-access 后 applyAccFilter() 会按已存选择重新
 * 筛一遍，选择记在浏览器里，下次打开还是上次筛的门与终端。acclog2：行是
 * 归并后的组（data-count = 组内条数），计数按条数不按行数；#accMeta 的
 * data-total 是服务端给的全部条数（页面只渲最近 20 条），不筛时写
 * 「最近 N 条已归并为 G 组（共 M 条）」（无归并时退回「最近 N 条（共 M 条）」），
 * 筛中时写「找到 N 条 · G 组（共 M 条）」。 */
var ACC_DOORS = ['all', 'http', 'tls'];
var ACC_UAS = ['all', '手机浏览器', '桌面浏览器', 'curl', '脚本', '其他', '未知'];
function applyAccFilter() {
  var fd = state.accDoor || 'all', fu = state.accUa || 'all';
  var groups = 0, entries = 0, totGroups = 0, totEntries = 0;
  document.querySelectorAll('#region-access .accrow').forEach(function (r) {
    var n = parseInt(r.dataset.count || '1', 10) || 1;
    totGroups++; totEntries += n;
    var ok = (fd === 'all' || r.dataset.door === fd) && (fu === 'all' || r.dataset.ua === fu);
    r.style.display = ok ? '' : 'none';
    if (ok) { groups++; entries += n; }
  });
  document.querySelectorAll('[data-acc-door]').forEach(function (b) { b.classList.toggle('on', b.dataset.accDoor === fd); });
  document.querySelectorAll('[data-acc-ua]').forEach(function (b) { b.classList.toggle('on', b.dataset.accUa === fu); });
  var meta = document.getElementById('accMeta');
  if (meta) {
    var tot = parseInt(meta.dataset.total || '0', 10);
    if (fd === 'all' && fu === 'all') {
      meta.textContent = (totGroups < totEntries)
        ? '最近 ' + totEntries + ' 条已归并为 ' + totGroups + ' 组（共 ' + tot + ' 条）。'
        : '最近 ' + totEntries + ' 条（共 ' + tot + ' 条）。';
    } else {
      meta.textContent = '找到 ' + entries + ' 条 · ' + groups + ' 组（共 ' + tot + ' 条）。';
    }
  }
}
function setAccDoor(v) {
  if (ACC_DOORS.indexOf(v) < 0) v = 'all';
  state.accDoor = v; save();
  applyAccFilter();
}
function setAccUa(v) {
  if (ACC_UAS.indexOf(v) < 0) v = 'all';
  state.accUa = v; save();
  applyAccFilter();
}
function toast(msg) {
  var box = document.getElementById('sonner');
  if (!box) { box = document.createElement('div'); box.id = 'sonner'; box.setAttribute('aria-live','polite'); document.body.appendChild(box); }
  var kind = /失败|没拉到|不在|复制失败/.test(msg) ? 'err' : (/已|成功|刷新/.test(msg) ? 'ok' : 'info');
  var icons = {ok:'<path d="M20 6 9 17l-5-5"/>', err:'<circle cx="12" cy="12" r="9"/><path d="m15 9-6 6M9 9l6 6"/>', info:'<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>'};
  var el = document.createElement('div'); el.className = 'sonner-item ' + kind;
  el.innerHTML = '<svg class="si-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + icons[kind] + '</svg><span></span><button type="button" aria-label="关闭">×</button>';
  el.querySelector('span').textContent = msg;
  while (box.children.length >= 3) box.removeChild(box.firstChild);
  box.appendChild(el);
  requestAnimationFrame(function(){ el.classList.add('in'); });
  var kill = function(){ el.classList.add('out'); setTimeout(function(){ el.remove(); }, 300); };
  el.querySelector('button').onclick = kill;
  var _kt=setTimeout(kill, 4200); el.onmouseenter=function(){clearTimeout(_kt);}; el.onmouseleave=function(){_kt=setTimeout(kill,1800);};
}
/* Floating UI 式防溢出: 展开牌超出视口时平移回界内 (shift middleware 原理) */
function floatClamp(el) {
  if (!el) return;
  el.style.setProperty('--float-x','0px'); el.style.setProperty('--float-y','0px');
  var r = el.getBoundingClientRect(), pad = 10, dx = 0, dy = 0;
  if (r.right > innerWidth - pad) dx = innerWidth - pad - r.right;
  if (r.left + dx < pad) dx = pad - r.left;
  if (r.bottom > innerHeight - pad) dy = innerHeight - pad - r.bottom;
  if (r.top + dy < pad) dy = pad - r.top;
  el.style.setProperty('--float-x', Math.round(dx) + 'px');
  el.style.setProperty('--float-y', Math.round(dy) + 'px');
}
document.addEventListener('click', function(){
  setTimeout(function(){
    document.querySelectorAll('.glb-tag.open .glb-card, .glb-cluster.open .glb-poster').forEach(floatClamp);
  }, 60);
}, true);
addEventListener('resize', function(){
  document.querySelectorAll('.glb-tag.open .glb-card, .glb-cluster.open .glb-poster').forEach(floatClamp);
});

function setRefreshing(on) {
  var btn = document.getElementById('refreshBtn'); if (btn) btn.classList.toggle('spin', on);
  var pill0 = document.getElementById('freshPill');
  if (pill0) { pill0.classList.toggle('refreshing', on);
    var dots = pill0.querySelector('.sk-dots'); if (dots) dots.remove(); }
  var at = document.querySelector('#freshPill .agetext');
  if (at) at.textContent = on ? '正在现采…' : ageText();
}
/* cmd60 增量刷新: DOM morph patch。只改变化的文本/属性/增删节点,
 * 保留未变子树节点身份 (图片/画布/动画/展开/焦点/滚动不重建),
 * 无整区 innerHTML、无 flash、无整页 reload。 */
function _nodeKey(el){
  if(el.nodeType!==1) return null;
  return el.id||el.dataset.mid||el.dataset.machine||el.dataset.nav||el.dataset.key||null;
}
function _syncAttrs(dst,src){
  /* cmd77: globe labels carry JS-written inline transform/opacity;
   * syncing style from fresh server HTML stripped them and the
   * label cache never rewrote -> labels faded out on frag refresh. */
  const keepStyle=dst.classList&&dst.classList.contains('glb-tag');
  /* cmd99: home reveal .rv.in is JS-written; server HTML never carries
   * .in, so class sync stripped it on 60s frag refresh -> home text
   * faded to blank. Preserve revealed state like glb-tag style. */
  const keepIn=dst.classList&&dst.classList.contains('rv')&&dst.classList.contains('in');
  for(const a of Array.from(dst.attributes))
    if(!src.hasAttribute(a.name)&&!(keepStyle&&a.name==='style')) dst.removeAttribute(a.name);
  for(const a of Array.from(src.attributes)){
    if(keepStyle&&a.name==='style') continue;
    if(a.name==='class'&&keepIn){
      const want=a.value.split(/\s+/).filter(Boolean);
      if(!want.includes('in')) want.push('in');
      const joined=want.join(' ');
      if(dst.getAttribute('class')!==joined) dst.setAttribute('class',joined);
      continue;
    }
    if(dst.getAttribute(a.name)!==a.value) dst.setAttribute(a.name,a.value);
  }
}
function _morph(dst,src){
  if(dst.nodeType!==src.nodeType||dst.nodeName!==src.nodeName){
    dst.replaceWith(src.cloneNode(true)); return;
  }
  if(dst.nodeType===3||dst.nodeType===8){
    if(dst.nodeValue!==src.nodeValue) dst.nodeValue=src.nodeValue;
    return;
  }
  if(dst.nodeType!==1) return;
  if(dst.isEqualNode(src)) return; /* 未变子树整棵跳过 */
  /* 画布/图片同源保留节点, 不重载不闪 */
  if(dst.tagName==='CANVAS') return;
  const wasOpen0=dst.tagName==='DETAILS'?dst.open:null;
  const manual0=dst.dataset&&dst.dataset.manual;
  _syncAttrs(dst,src);
  if(dst.tagName==='IMG') return;
  if(dst.tagName==='INPUT'||dst.tagName==='TEXTAREA'||dst.tagName==='SELECT'){
    if(document.activeElement!==dst && dst.value!==src.value) dst.value=src.value;
    return;
  }
  const wasOpen=wasOpen0;
  const manual=manual0;
  _morphChildren(dst,src);
  if(wasOpen!==null){
    if(dst.hasAttribute('data-ov')){ if(manual){dst.open=wasOpen;dst.dataset.manual='1';} }
    else dst.open=wasOpen;
  }
}
function _morphChildren(dst,src){
  const oldKids=Array.from(dst.childNodes), newKids=Array.from(src.childNodes);
  const keyed=new Map();
  oldKids.forEach(k=>{const key=_nodeKey(k); if(key) keyed.set(k.nodeName+':'+key,k);});
  const used=new Set(); let cursor=0;
  newKids.forEach((nk,i)=>{
    const key=_nodeKey(nk);
    let ok=key?keyed.get(nk.nodeName+':'+key):null;
    if(!ok||used.has(ok)){
      ok=null;
      for(let j=cursor;j<oldKids.length;j++){
        const c=oldKids[j];
        if(!used.has(c)&&c.nodeType===nk.nodeType&&c.nodeName===nk.nodeName&&!_nodeKey(c)){ok=c;cursor=j+1;break;}
      }
    }
    if(!ok){ dst.insertBefore(nk.cloneNode(true), dst.childNodes[i]||null); return; }
    used.add(ok);
    if(dst.childNodes[i]!==ok) dst.insertBefore(ok,dst.childNodes[i]||null);
    _morph(ok,nk);
  });
  oldKids.forEach(k=>{ if(!used.has(k)&&k.parentNode===dst) k.remove(); });
}
var _regionHtmlCache = new WeakMap();
function replaceRegion(dst, html) {
  if (!dst || _regionHtmlCache.get(dst) === html) return;
  _regionHtmlCache.set(dst, html);
  const tpl=document.createElement('template');
  tpl.innerHTML=html;
  const holder=document.createElement('div');
  holder.append(tpl.content.cloneNode(true));
  _morphChildren(dst,holder);
}
var _histData = null;
var _histPause = undefined; /* pauselast1: undefined=未读, null=无证据, 数组=暂停区间 */
var _histLive = undefined; /* reconend1: undefined=未读, null=无证据, {dots,pause}=实时判定 */
function histPad(n) { return (n < 10 ? '0' : '') + n; }
function histDT(ts) { var d = new Date((ts + 8 * 3600) * 1000); return histPad(d.getUTCMonth() + 1) + '-' + histPad(d.getUTCDate()) + ' ' + histPad(d.getUTCHours()) + ':' + histPad(d.getUTCMinutes()) + ':' + histPad(d.getUTCSeconds()); }
function histT(ts) { var d = new Date((ts + 8 * 3600) * 1000); return histPad(d.getUTCHours()) + ':' + histPad(d.getUTCMinutes()) + ':' + histPad(d.getUTCSeconds()); }
function histShort(ts) { var d = new Date((ts + 8 * 3600) * 1000); return histPad(d.getUTCMonth() + 1) + '-' + histPad(d.getUTCDate()) + ' ' + histPad(d.getUTCHours()) + ':' + histPad(d.getUTCMinutes()); }
function histNum(v) { var n = parseFloat(v); return isFinite(n) ? n : null; }
function histAnomalyReasons(s) {
  var rs = [];
  if (!s || typeof s !== 'object') return rs;
  if (!s.entry || typeof s.entry !== 'object') rs.push('入口机没采到数');
  if (!s.exit || typeof s.exit !== 'object') rs.push('出口机没采到数');
  if (!s.bingkuai || typeof s.bingkuai !== 'object') rs.push('大冰块没采到数');
  if (!s.daxueba || typeof s.daxueba !== 'object') rs.push('运营机心跳过期');
  var bb = s.baobei;
  if (bb && typeof bb === 'object') {
    var ok = histNum(bb.ok), n = histNum(bb.n);
    if (ok !== null && n !== null && ok < n) rs.push('大宝贝 ' + ok + '/' + n + ' 端口通');
  }
  /* qual1：采样点里探过、某目标不通，也算一次异常（与节点缺采同口径） */
  var qq = s.q;
  if (qq && typeof qq === 'object') {
    QUALITY_ORDER.forEach(function (name) {
      if (name in qq && histNum(qq[name]) === null) rs.push('出口质量：' + QUALITY_LABELS[name] + '不通');
    });
  }
  return rs;
}
/* chartread1: 异常标记改成带阴影的时段 + 落在线上的红点——连续异常合并
 * 成一段半透明红带（横跨整图高，掉线是段时间不是一个点），每段一个红
 * 点：该采样有值就落在曲线上，没值（缺采）就顶在带子上沿；悬停带子/
 * 红点显示时间与原因（markTitles: {index: 'MM-DD HH:MM · 原因'}，一段
 * 显示首次时间 + ' 至 ' + 末次时间）。单个异常也至少 3px 宽，288 个点
 * 挤在 280px 里才看得见。与服务端 _marks_svg 同款画法。 */
function histMarks(seriesList, n, w, h, mx, marks, markTitles, pauseMarks) {
  /* cardpause1: pauseMarks = 运营机 idle-pause missing samples — same
   * geometry, grey band/dot + 不用管 title suffix, rendered first so
   * true-anomaly red stays on top. Mirror of _marks_svg. */
  if ((!marks || !marks.length) && (!pauseMarks || !pauseMarks.length)) return '';
  var step = n > 1 ? (w - 8) / (n - 1) : w;
  function x(i) { return n > 1 ? 4 + (i / (n - 1)) * (w - 8) : w / 2; }
  function escT(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
  function renderMarks(idxs, fill, opacity, titleSuffix) {
  if (!idxs || !idxs.length) return '';
  var idx = idxs.filter(function (m) { return m >= 0 && m < n; });
  idx.sort(function (a, b) { return a - b; });
  idx = idx.filter(function (m, k) { return k === 0 || m !== idx[k - 1]; });
  if (!idx.length) return '';
  var runs = [];
  idx.forEach(function (i) {
    if (runs.length && i === runs[runs.length - 1][runs[runs.length - 1].length - 1] + 1) runs[runs.length - 1].push(i);
    else runs.push([i]);
  });
  var out = '';
  runs.forEach(function (run) {
    var i0 = run[0], i1 = run[run.length - 1];
    var bx = x(i0) - step / 2, bw = (i1 - i0 + 1) * step;
    if (bw < 3) { bx = x(i0) - 1.5; bw = 3; }
    if (bx < 0) { bw += bx; bx = 0; }
    var title = '';
    if (markTitles) {
      var t0 = markTitles[i0] || '';
      title = t0;
      if (run.length > 1) {
        var t1 = markTitles[i1] || '';
        var tm1 = t1.indexOf(' · ') >= 0 ? t1.split(' · ')[0] : t1;
        var tm0 = t0.indexOf(' · ') >= 0 ? t0.split(' · ')[0] : t0;
        if (tm1 && tm1 !== tm0) title = t0 + ' 至 ' + tm1;
      }
    }
    if (title && titleSuffix) title += titleSuffix;
    var titleEl = title ? '<title>' + escT(title) + '</title>' : '';
    out += '<rect x="' + (Math.round(bx * 10) / 10) + '" y="4" width="' + (Math.round(bw * 10) / 10) + '" height="' + (h - 8) + '" fill="' + fill + '" opacity="' + opacity + '">' + titleEl + '</rect>';
    var v = null;
    seriesList.forEach(function (vals) {
      if (i0 < vals.length && vals[i0] !== null && vals[i0] !== undefined && (v === null || vals[i0] > v)) v = vals[i0];
    });
    var cy = (v === null) ? 6 : Math.round((h - 4 - (v / mx) * (h - 8)) * 10) / 10;
    out += '<circle cx="' + (Math.round(x(i0) * 10) / 10) + '" cy="' + cy + '" r="3" fill="' + fill + '">' + titleEl + '</circle>';
  });
  return out;
  }
  return renderMarks(pauseMarks, 'var(--muted)', '0.14', ' · 空闲暂停类，不用管') +
    renderMarks(marks, 'var(--bad)', '0.10', '');
}
function histSpark(vals, color, vmax, marks, markTitles, pauseMarks) {
  var pts = [], i, v;
  for (i = 0; i < vals.length; i++) { if (vals[i] !== null && vals[i] !== undefined) pts.push([i, vals[i]]); }
  if (!pts.length) return '';
  var mx = vmax || 0;
  if (!mx) { mx = pts[0][1]; for (i = 1; i < pts.length; i++) if (pts[i][1] > mx) mx = pts[i][1]; }
  if (!mx || mx <= 0) mx = 1;
  var n = vals.length, w = 280, h = 44;
  function xy(i, v) {
    var x = n > 1 ? 4 + (i / (n - 1)) * (w - 8) : w / 2;
    return [Math.round(x * 10) / 10, Math.round((h - 4 - (v / mx) * (h - 8)) * 10) / 10];
  }
  var segs = [], cur = [];
  for (i = 0; i < n; i++) {
    v = vals[i];
    if (v === null || v === undefined) { if (cur.length >= 2) segs.push(cur); cur = []; }
    else cur.push(xy(i, v));
  }
  if (cur.length >= 2) segs.push(cur);
  var inner = '';
  if (!segs.length) {
    var p0 = xy(pts[0][0], pts[0][1]);
    inner = '<circle cx="' + p0[0] + '" cy="' + p0[1] + '" r="3" fill="' + color + '"/>';
  } else {
    for (var s = 0; s < segs.length; s++) {
      var sg0 = segs[s];
      inner += '<polygon points="' + sg0.map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + ' ' + sg0[sg0.length - 1][0] + ',40 ' + sg0[0][0] + ',40" fill="' + color + '" opacity="0.12"/>';
      inner += '<polyline points="' + segs[s].map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + '" fill="none" stroke="' + color + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    }
  }
  inner += histMarks([vals], n, w, h, mx, marks, markTitles, pauseMarks);
  return '<svg class="spark" viewBox="0 0 280 44" width="280" height="44" aria-hidden="true">' + inner + '</svg>';
}
function histDataFromDOM() {
  var el = document.getElementById('histData');
  if (el) {
    try {
      var d = JSON.parse(el.textContent || '[]');
      if (Array.isArray(d)) { _histData = d; }
    } catch (e) { /* 坏数据不拖垮整页，保留旧 _histData */ }
  }
  var pel = document.getElementById('histPause');
  if (pel) {
    try {
      var pv = JSON.parse(pel.textContent || 'null');
      _histPause = Array.isArray(pv) ? pv : null;
    } catch (e) { _histPause = null; }
  }
  var lel = document.getElementById('histLive');
  if (lel) {
    try {
      var lv = JSON.parse(lel.textContent || 'null');
      _histLive = (lv && typeof lv === 'object') ? lv : null;
    } catch (e) { _histLive = null; }
  }
  return !!_histData;
}
function histRangeBtns(range) {
  return ['6h', '24h', '7d'].map(function (r) {
    return '<button type="button" data-r="' + r + '"' + (r === range ? ' class="on"' : '') + ' onclick="setHistRange(\'' + r + '\')">' + ({ '6h': '6 小时', '24h': '24 小时', '7d': '7 天' })[r] + '</button>';
  }).join('');
}
function histMetricBtns(metric) {
  return ['l', 'm', 'd', 'ping', 'q', 't'].map(function (m) {
    return '<button type="button" data-m="' + m + '"' + (m === metric ? ' class="on"' : '') + ' onclick="setHistMetric(\'' + m + '\')">' + HIST_METRICS[m].label + '</button>';
  }).join('');
}
/* traffic1: 双线 spark（流量进/出）——与服务端 _spark2 同款：进青出品红、
 * 共用刻度；None 断线不断零；单点画圆点；marks 是红带 + 红点（见 histMarks）。 */
function histSpark2(valsIn, valsOut, marks, markTitles) {
  var n = Math.max(valsIn.length, valsOut.length), i, v;
  var pts = [];
  [valsIn, valsOut].forEach(function (vals) { for (i = 0; i < vals.length; i++) if (vals[i] !== null && vals[i] !== undefined) pts.push([i, vals[i]]); });
  if (!pts.length) return '';
  var mx = pts[0][1];
  for (i = 1; i < pts.length; i++) if (pts[i][1] > mx) mx = pts[i][1];
  if (!mx || mx <= 0) mx = 1;
  var w = 280, h = 44;
  function xy(i, v) {
    var x = n > 1 ? 4 + (i / (n - 1)) * (w - 8) : w / 2;
    return [Math.round(x * 10) / 10, Math.round((h - 4 - (v / mx) * (h - 8)) * 10) / 10];
  }
  function segs(vals) {
    var out = [], cur = [];
    for (i = 0; i < vals.length; i++) {
      v = vals[i];
      if (v === null || v === undefined) { if (cur.length >= 2) out.push(cur); cur = []; }
      else cur.push(xy(i, v));
    }
    if (cur.length >= 2) out.push(cur);
    return out;
  }
  var inner = '';
  [['var(--c1)', valsIn], ['var(--c3)', valsOut]].forEach(function (pair) {
    var color = pair[0], vals = pair[1], sg = segs(vals);
    if (!sg.length) {
      for (i = 0; i < vals.length; i++) if (vals[i] !== null && vals[i] !== undefined) { var p0 = xy(i, vals[i]); inner += '<circle cx="' + p0[0] + '" cy="' + p0[1] + '" r="3" fill="' + color + '"/>'; break; }
      return;
    }
    for (var s = 0; s < sg.length; s++) {
      var sg1 = sg[s];
      inner += '<polygon points="' + sg1.map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + ' ' + sg1[sg1.length - 1][0] + ',40 ' + sg1[0][0] + ',40" fill="' + color + '" opacity="0.12"/>';
      inner += '<polyline points="' + sg[s].map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + '" fill="none" stroke="' + color + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    }
  });
  inner += histMarks([valsIn, valsOut], n, w, h, mx, marks, markTitles);
  return '<svg class="spark" viewBox="0 0 280 44" width="280" height="44" aria-hidden="true">' + inner + '</svg>';
}
/* ovlay1: 趋势区多机叠加对比——四机同指标同图（共用刻度、各机一色），
 * 与服务端 _spark_multi / _hist_overlay_series 同款；大冰块负载只计
 * 真实 CPU 采样（r 标记），宿主机时代数值不进线。 */
var HIST_OVERLAY_COLORS = { entry: 'var(--c1)', exit: 'var(--c5)', bingkuai: 'var(--c4)', daxueba: 'var(--c3)' };
function histSparkMulti(series, vmax) {
  var pts = [], i, v;
  series.forEach(function (pair) { var vals = pair[0]; for (i = 0; i < vals.length; i++) if (vals[i] !== null && vals[i] !== undefined) pts.push([i, vals[i]]); });
  if (!pts.length) return '';
  var mx = vmax || 0;
  if (!mx) { mx = pts[0][1]; for (i = 1; i < pts.length; i++) if (pts[i][1] > mx) mx = pts[i][1]; }
  if (!mx || mx <= 0) mx = 1;
  var n = 0;
  series.forEach(function (pair) { if (pair[0].length > n) n = pair[0].length; });
  var w = 280, h = 44;
  function xy(i, v) {
    var x = n > 1 ? 4 + (i / (n - 1)) * (w - 8) : w / 2;
    return [Math.round(x * 10) / 10, Math.round((h - 4 - (v / mx) * (h - 8)) * 10) / 10];
  }
  var inner = '';
  series.forEach(function (pair) {
    var vals = pair[0], color = pair[1], segs = [], cur = [];
    for (i = 0; i < vals.length; i++) {
      v = vals[i];
      if (v === null || v === undefined) { if (cur.length >= 2) segs.push(cur); cur = []; }
      else cur.push(xy(i, v));
    }
    if (cur.length >= 2) segs.push(cur);
    if (!segs.length) {
      for (i = 0; i < vals.length; i++) if (vals[i] !== null && vals[i] !== undefined) { var p0 = xy(i, vals[i]); inner += '<circle cx="' + p0[0] + '" cy="' + p0[1] + '" r="3" fill="' + color + '"/>'; break; }
      return;
    }
    for (var s = 0; s < segs.length; s++) {
      var sg2 = segs[s];
      inner += '<polygon points="' + sg2.map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + ' ' + sg2[sg2.length - 1][0] + ',40 ' + sg2[0][0] + ',40" fill="' + color + '" opacity="0.12"/>';
      inner += '<polyline points="' + segs[s].map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + '" fill="none" stroke="' + color + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    }
  });
  return '<svg class="spark" viewBox="0 0 280 44" width="280" height="44" aria-hidden="true">' + inner + '</svg>';
}
function histOverlayRows(hh, metric, cfg) {
  var nodes = [['entry', '🏠 入口机 · 大甜心'], ['exit', '🚪 出口机 · 大甜心'], ['bingkuai', '🧊 大冰块'], ['daxueba', '🎓 运营机']];
  var rows = [];
  nodes.forEach(function (nd) {
    var key = nd[0], name = nd[1];
    var vals = hh.map(function (s) {
      var d = s[key];
      if (!d || typeof d !== 'object') return null;
      if (key === 'bingkuai' && metric === 'l' && !d.r) return null;
      return histNum(d[cfg.field]);
    });
    var have = vals.filter(function (v) { return v !== null; });
    if (!have.length) {
      /* reconend1 mirror: keep the no-sample machine for the legend. */
      var hostOnly = key === 'bingkuai' && metric === 'l' && hh.some(function (s) {
        var nd2 = s[key];
        return nd2 && typeof nd2 === 'object' && histNum(nd2[cfg.field]) !== null && !nd2.r;
      });
      rows.push({ key: key, name: name, color: HIST_OVERLAY_COLORS[key], vals: vals, empty: true, hostOnly: hostOnly });
      return;
    }
    var cur = null, curTs = 0;
    for (var i = vals.length - 1; i >= 0; i--) { if (vals[i] !== null) { cur = vals[i]; curTs = hh[i].ts; break; } }
    rows.push({ key: key, name: name, color: HIST_OVERLAY_COLORS[key], vals: vals, cur: cur, curTs: curTs, endTs: hh.length ? hh[hh.length - 1].ts : 0, mx: Math.max.apply(null, have), mn: Math.min.apply(null, have) });
  });
  return rows;
}
function histOverlayMissingSuffix(r) {
  /* reconend1 mirror of _hist_overlay_missing_suffix: reason only
   * with live evidence (histLive dots/pause, host-era caliber). */
  var parts = [];
  if (r.hostOnly) parts.push('只有宿主机时代采样，不计入负载线');
  var live = (_histLive === undefined) ? null : _histLive;
  if (live) {
    if (r.key === 'daxueba' && live.pause) parts.push('空闲暂停中·不用管');
    else if (live.dots && live.dots[r.key] === 'bad') parts.push('掉线中');
  }
  return parts.length ? '（' + parts.join('；') + '）' : '';
}
function setHistOverlay(on) {
  state.histOverlay = !!on; save();
  histRender(state.histRange, state.histMetric);
}
function histRate(v) {
  if (v === null || v === undefined || !isFinite(v)) return '—';
  if (v < 1024) return v.toFixed(0) + ' B/s';
  if (v < 1024 * 1024) return (v / 1024).toFixed(1) + ' KB/s';
  return (v / (1024 * 1024)).toFixed(2) + ' MB/s';
}
function histBytes(n) {
  if (n === null || n === undefined || !isFinite(n)) return '—';
  if (n >= 1024 * 1024 * 1024) return (n / (1024 * 1024 * 1024)).toFixed(1) + ' GB';
  if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n.toFixed(0) + ' B';
}
/* slim1（路线图第 26 项）：7 天视图按需拉数——页面只嵌 24 小时数据集
 * （_histData），切到 7 天时先查缓存（5 分钟有效），没有就 fetch
 * /panel/hist?range=7d；取回前先显示"正在拉取"，取回后按缓存重绘。
 * 60 秒 frag 刷新后 syncHist() 走同一路：缓存新鲜直接重绘，过期先用
 * 旧缓存画、后台悄悄拉新的。拉不到如实 toast，不画空图、不静默回落。 */
var _histCache = {};
var _histCacheAt = {};
var _histFetching = {};
function histFetchRange(range, cb) {
  var now = Date.now();
  if (_histCache[range] && now - _histCacheAt[range] < 5 * 60 * 1000) { if (cb) cb(_histCache[range]); return; }
  if (_histFetching[range]) return;
  _histFetching[range] = true;
  fetch(_kq('panel/hist?range=' + encodeURIComponent(range)), { cache: 'no-store' })
    .then(function (r) { if (!r.ok) throw new Error('hist-' + r.status); return r.json(); })
    .then(function (j) {
      _histFetching[range] = false;
      if (!j || !Array.isArray(j.points)) throw new Error('hist-bad');
      var entry = { points: j.points, total: j.total_in_range, anomaly: j.anomaly_count,
                    anomalyTrue: (typeof j.anomaly_true_count === 'number') ? j.anomaly_true_count : null,
                    anomalyPause: (typeof j.anomaly_pause_count === 'number') ? j.anomaly_pause_count : null,
                    anomalyOverlap: (typeof j.anomaly_overlap_count === 'number') ? j.anomaly_overlap_count : null,
                    pauseIntervals: Array.isArray(j.pause_intervals) ? j.pause_intervals : null,
                    bbPoints: j.baobei_points, bbBad: j.baobei_bad, bbLastBad: j.baobei_last_bad_ts,
                    bbBadOk: j.baobei_bad_ok, bbBadN: j.baobei_bad_n,
                    bbLatestOk: j.baobei_latest_ok, bbLatestN: j.baobei_latest_n,
                    at: Date.now() };
      _histCache[range] = entry; _histCacheAt[range] = entry.at;
      if (cb) cb(entry);
    })
    .catch(function () { _histFetching[range] = false; toast('7 天数据没拉到，稍后再试'); if (cb) cb(null); });
}
function histHead(range, metric) {
  var ovlBtn = '';
  if (metric === 'l' || metric === 'm' || metric === 'd') {
    ovlBtn = '<button type="button" class="hovl' + (state.histOverlay ? ' on' : '') + '" onclick="setHistOverlay(' + (!state.histOverlay) + ')">📊 叠加对比</button>';
  }
  return '<section class="panel"><h2>历史趋势 <span class="hrange">' + histRangeBtns(range) + '</span></h2>' +
    '<div class="hctl"><span class="hmetric">' + histMetricBtns(metric) + '</span>' + ovlBtn + '<button type="button" class="hexp" onclick="histExport()">⬇ 导出今日数据</button></div>';
}
/* 嵌回页面的永远是 24 小时全分辨率数据集（CSV 导出要今天的完整行），
 * 7 天点绝不嵌进来——否则导出会丢行、切回 6h/24h 也会丢点。 */
function histDataScript() {
  // slim1: re-embed only the 24h slice (CSV export needs today's full
  // rows; 7d points come from /panel/hist and must never be embedded,
  // or switching back to 6h/24h would see a stale 7d set).
  var h = (_histData || []).filter(function (s) { return s && typeof s === 'object' && isFinite(+s.ts) && +s.ts > 0; });
  if (h.length) {
    var last = 0;
    h.forEach(function (s) { if (s.ts > last) last = s.ts; });
    var cut = last - 24 * 3600;
    h = h.filter(function (s) { return s.ts >= cut; });
  }
  var pv = (_histPause === undefined) ? null : _histPause;
  var lv = (_histLive === undefined) ? null : _histLive;
  return '<script type="application/json" id="histData">' + JSON.stringify(h) + '</' + 'script>' +
    '<script type="application/json" id="histPause">' + JSON.stringify(pv) + '</' + 'script>' +
    '<script type="application/json" id="histLive">' + JSON.stringify(lv) + '</' + 'script>';
}
function histRender(range, metric) {
  var sec = document.getElementById('region-history');
  if (!sec) return;
  range = (range === '6h' || range === '7d') ? range : '24h';
  metric = (metric && HIST_METRICS[metric]) ? metric : (state.histMetric || 'l');
  if (range === '7d') { histRender7d(metric); return; }
  if (!_histData) histDataFromDOM();
  var h = (_histData || []).filter(function (s) { return s && typeof s === 'object' && isFinite(+s.ts) && +s.ts > 0; });
  h.sort(function (a, b) { return a.ts - b.ts; });
  histRenderFrom(h, range, metric, null);
}
function histRender7d(metric) {
  var sec = document.getElementById('region-history');
  if (!sec) return;
  var c = _histCache['7d'];
  if (!c) {
    sec.innerHTML = histHead('7d', metric) + '<div class="hint">正在拉取 7 天数据（首次打开 7 天视图时按需加载，约 400 个点）…</div></section>' + histDataScript();
    histFetchRange('7d', function (entry) { if (entry && state.histRange === '7d') histRenderFrom(entry.points, '7d', state.histMetric, entry); });
    return;
  }
  if (Date.now() - _histCacheAt['7d'] > 5 * 60 * 1000) {
    histFetchRange('7d', function (entry) { if (entry && state.histRange === '7d') histRenderFrom(entry.points, '7d', state.histMetric, entry); });
  }
  histRenderFrom(c.points, '7d', metric, c);
}
/* histtrend2: 趋势图时间轴 + 结构化异常块（与服务端 _hist_ticks /
 * _hist_anom_block 同款画法）。时间轴 5 个刻度取绘图切片自身的采样
 * 时间（6h/24h 为 HH:MM、7 天为 MM-DD），按切片下标百分比定位，与
 * SVG 的 x 映射对齐；异常块一原因一行（红点 + 原因 + ×N + 首次时间），
 * 7 天视图（抽稀后计数缩水）只列原因与首次时间、不写 ×N。 */
function histTicks(hh, range) {
  var n = hh.length;
  if (n < 2) return '';
  var idxs = [0, Math.floor(n / 4), Math.floor(n / 2), Math.floor(3 * n / 4), n - 1]
    .filter(function (v, i, a) { return a.indexOf(v) === i; });
  var spans = idxs.map(function (i) {
    var p = Math.round(i / (n - 1) * 1000) / 10;
    var lab = range === '7d' ? histShort(hh[i].ts).slice(0, 5) : histT(hh[i].ts).slice(0, 5);
    var tr = (i === 0) ? 'translateX(0)' : (i === n - 1 ? 'translateX(-100%)' : 'translateX(-50%)');
    return '<span style="left:' + p + '%;transform:' + tr + '">' + lab + '</span>';
  }).join('');
  return '<div class="tax">' + spans + '</div>';
}
function histAnomSplit(anoms, intervals) {
  /* pauselast1/trendledger1 mirror of _hist_anom_split: sole-reason
   * 运营机心跳过期 inside a pause interval (left edge -300s) is
   * pause-class missing; mixed stays true and counts overlapN when
   * it also carries 运营机心跳过期 inside an interval (head
   * reconciles with the card: pauseMarks = pauseN + overlapN).
   * intervals null -> unsplit, overlap never guessed. */
  if (!Array.isArray(intervals)) return { trueAnoms: anoms, pauseN: 0, overlapN: 0, splitOk: false };
  var trueAnoms = [], pauseN = 0, overlapN = 0;
  anoms.forEach(function (a) {
    var inPause = intervals.some(function (iv) {
      return iv && a[0] >= iv[0] - 300 && a[0] <= iv[1];
    });
    if (a[1] === '运营机心跳过期' && inPause) pauseN++;
    else {
      trueAnoms.push(a);
      if (inPause && a[1].split('、').indexOf('运营机心跳过期') >= 0) overlapN++;
    }
  });
  return { trueAnoms: trueAnoms, pauseN: pauseN, overlapN: overlapN, splitOk: true };
}
function histDaxuebaCardSplit(hh, marks, intervals) {
  /* cardpause1 mirror of _daxueba_card_split: null when no pause
   * evidence (old 异常 N 次 + red bands); else true/pause marks and
   * the reconciling stats suffix, wording identical to Python. */
  if (!Array.isArray(intervals)) return null;
  var trueMarks = [], pauseMarks = [], overlap = 0, names = [];
  var nameMap = [['入口机没采到数', '入口机'], ['出口机没采到数', '出口机'],
    ['大冰块没采到数', '大冰块'], ['大宝贝', '大宝贝'], ['出口质量：', '出口质量']];
  marks.forEach(function (i) {
    var ts = hh[i].ts;
    var inPause = intervals.some(function (iv) { return iv && ts >= iv[0] - 300 && ts <= iv[1]; });
    if (inPause) {
      pauseMarks.push(i);
      var rs = histAnomalyReasons(hh[i]).filter(function (r) { return r !== '运营机心跳过期'; });
      if (rs.length) {
        overlap++;
        rs.forEach(function (r) {
          nameMap.forEach(function (pair) {
            if (r.indexOf(pair[0]) === 0 && names.indexOf(pair[1]) < 0) names.push(pair[1]);
          });
        });
      }
    } else trueMarks.push(i);
  });
  if (!pauseMarks.length) {
    return { trueMarks: trueMarks, pauseMarks: pauseMarks,
      suffix: marks.length ? ' · 异常 ' + marks.length + ' 次' : '' };
  }
  var clause = '';
  if (overlap) {
    var who = names.length ? names.join('、') : '其它真异常';
    var down = (names.length && names.every(function (nm) {
      return nm === '入口机' || nm === '出口机' || nm === '大冰块';
    })) ? '掉线' : '';
    clause = '；其中 ' + overlap + ' 个与' + who + down + '重叠，已计入上方真异常';
  }
  var suffix = !trueMarks.length
    ? ' · 暂停缺采 ' + pauseMarks.length + ' 个采样（不用管' + clause + '） · 无真缺采'
    : ' · 真缺采 ' + trueMarks.length + ' 次 · 暂停缺采 ' + pauseMarks.length +
      ' 个采样（不用管' + clause + '）';
  return { trueMarks: trueMarks, pauseMarks: pauseMarks, suffix: suffix };
}

function histAnomRootParts(reason) {
  /* wkledger1 mirror of _hist_anom_root_parts: root = first true
   * cause; 运营机心跳过期 / 大宝贝端口 never root beside a true
   * cause; no true cause -> that cause heads its own row (baobei
   * normalized), so row counts reconcile with the head. */
  var causes = String(reason).split('、').filter(function (c) { return c; });
  if (!causes.length) causes = [String(reason)];
  function isBb(c) { return c.indexOf('大宝贝 ') === 0 && c.slice(-3) === '端口通'; }
  var root = null;
  causes.forEach(function (c) {
    if (root === null && c !== '运营机心跳过期' && !isBb(c)) root = c;
  });
  if (root === null) root = causes.some(isBb) ? '大宝贝端口不全' : causes[0];
  var incidental = [];
  causes.forEach(function (c) {
    if (c === root || (isBb(c) && root === '大宝贝端口不全')) return;
    var lab = c === '运营机心跳过期' ? '带运营机心跳过期'
      : (isBb(c) ? '大宝贝端口不全' : c);
    if (incidental.indexOf(lab) < 0) incidental.push(lab);
  });
  return { root: root, incidental: incidental };
}
function histAnomBlock(anoms, anomTotal, exact, pauseN, splitOk, overlapN) {
  function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
  pauseN = pauseN || 0;
  if (splitOk && pauseN && !anomTotal) {
    return '<div class="hanom calm"><div class="hanom-h">本时段无真异常 · 运营机空闲暂停类缺采 ' + pauseN + ' 个采样，不用管</div></div>';
  }
  /* wkledger1: merge reason rows by root cause, same sentences as
   * _hist_anom_block; combo breakdown kept in title. */
  var groups = {}, order = [];
  anoms.forEach(function (a) {
    var parts = histAnomRootParts(a[1]);
    var g = groups[parts.root];
    if (!g) {
      g = groups[parts.root] = { n: 0, first: a[0], combos: {}, comboOrder: [], inc: {}, incOrder: [] };
      order.push(parts.root);
    }
    g.n++;
    if (a[0] < g.first) g.first = a[0];
    if (!g.combos[a[1]]) { g.combos[a[1]] = 0; g.comboOrder.push(a[1]); }
    g.combos[a[1]]++;
    parts.incidental.forEach(function (lab) {
      if (!g.inc[lab]) { g.inc[lab] = 0; g.incOrder.push(lab); }
      g.inc[lab]++;
    });
  });
  var rows = order.slice(0, 5).map(function (root) {
    var g = groups[root];
    var why = root;
    if (exact && g.incOrder.length) {
      why += '（其中 ' + g.incOrder.map(function (lab) {
        return g.inc[lab] + ' 个同时' + lab;
      }).join('、') + '）';
    }
    var detail = g.comboOrder.map(function (c) {
      return exact ? c + ' ×' + g.combos[c] : c;
    }).join('；');
    var title = (g.comboOrder.length > 1 || g.comboOrder[0] !== root) ? ' title="' + esc(detail) + '"' : '';
    if (g.n > 1 && exact) {
      return '<div class="hanom-r"' + title + '><span class="hanom-dot"></span><span class="hanom-why">' + esc(why) +
        '</span><span class="hanom-cnt">×' + g.n + ' 次</span><span class="hanom-t">' + histShort(g.first) + ' 起</span></div>';
    }
    return '<div class="hanom-r"' + title + '><span class="hanom-dot"></span><span class="hanom-why">' + esc(why) +
      '</span><span class="hanom-t">' + histShort(g.first) + '</span></div>';
  }).join('');
  var more = order.length > 5 ? '<div class="hanom-more">等 ' + (order.length - 5) + ' 种根因</div>' : '';
  var head;
  overlapN = overlapN || 0;
  if (splitOk && (pauseN || overlapN)) {
    /* trendledger1 mirror: overlap already inside the true total. */
    head = '⚠️ 本时段真异常 ' + anomTotal + ' 次';
    if (pauseN) head += ' · 另有运营机空闲暂停类缺采 ' + pauseN + ' 个采样，不用管';
    if (overlapN) head += ' · 其中 ' + overlapN + ' 个同时带运营机空闲暂停缺采（那部分不用管，已计入真异常）';
  }
  else if (!splitOk) head = '⚠️ 本时段异常 ' + anomTotal + ' 次（暂停分账证据不足，按原计数）';
  else head = '⚠️ 本时段异常 ' + anomTotal + ' 次';
  return '<div class="hanom"><div class="hanom-h">' + head + '</div>' + rows + more + '</div>';
}

function histLoadSpikeNote(have) {
  /* spikejudge1: mirror of _load_spike_note — judge a load peak. */
  if (have.length < 20) return '';
  var mx = Math.max.apply(null, have);
  if (mx < 5) return '';
  var sv = have.slice().sort(function (a, b) { return a - b; });
  var med = sv.length % 2 ? sv[(sv.length - 1) / 2] : (sv[sv.length / 2 - 1] + sv[sv.length / 2]) / 2;
  if (mx < med * 6 + 3) return '';
  var spikes = have.filter(function (v) { return v > 5; });
  var rest = have.filter(function (v) { return v <= 5; });
  if (spikes.length <= Math.max(3, have.length * 0.05)) {
    return ' · 最高是孤立尖峰（' + spikes.length + ' 个采样超过 5，平常中位 ' + med.toFixed(2) +
      (rest.length ? '，去掉尖峰最高 ' + Math.max.apply(null, rest).toFixed(2) : '') + '，不是持续过载）';
  }
  return ' · 有 ' + spikes.length + ' 个采样超过 5（平常中位 ' + med.toFixed(2) + '），不是孤立尖峰，要当真忙看';
}
function histRenderFrom(h, range, metric, meta) {
  var sec = document.getElementById('region-history');
  if (!sec) return;
  var head = histHead(range, metric);
  if (!h.length) {
    sec.innerHTML = head + '<div class="hint">采集器每 5 分钟记一个点（负载 / 内存 / 磁盘 / 内网延迟 / 出口质量 / 流量 / 大宝贝端口通断），最多保留 7 天。暂无数据——再等几分钟，攒够点就画出来。</div></section>' + histDataScript();
    return;
  }
  var cut = h[h.length - 1].ts - HIST_RANGES[range];
  var hh = h.filter(function (s) { return s.ts >= cut; });
  if (!hh.length) hh = h;
  var n = hh.length;
  var span = n > 1 ? (hh[n - 1].ts - hh[0].ts) / 3600 : 0;
  /* slim1: 7 天视图的点是抽稀过的，hint 的总数用服务端给的全量计数；
   * 24h/6h 不抽稀，n 就是全量。 */
  var total = (meta && typeof meta.total === 'number') ? meta.total : n;
  var hint = '已采 ' + total + ' 个点 · 覆盖 ' + histDT(hh[0].ts) + ' – ' + histT(hh[n - 1].ts) + '（约 ' + span.toFixed(1) + ' 小时）· 每 5 分钟一个点 · 缺口表示那次没采到数';
  var out = [head + '<div class="hint">' + hint + '</div>'];
  var anoms = [];
  hh.forEach(function (s) { var rs = histAnomalyReasons(s); if (rs.length) anoms.push([s.ts, rs.join('、')]); });
  if (anoms.length) {
    /* pauselast1: 与服务端同一分账——24h/6h 吃页面嵌的 histPause 区间，
     * 7d 吃 /panel/hist meta 的区间与全量分账计数（抽稀行只作证据，
     * 头行计数不缩水）；无区间证据退回原计数并注明。 */
    var ivs = meta ? meta.pauseIntervals : ((_histPause === undefined) ? null : _histPause);
    var split = histAnomSplit(anoms, ivs);
    var exact = !meta;
    var anomTotal, pauseN = split.pauseN, overlapN = split.overlapN;
    if (meta && split.splitOk && typeof meta.anomalyTrue === 'number') {
      anomTotal = meta.anomalyTrue;
      if (typeof meta.anomalyPause === 'number') pauseN = meta.anomalyPause;
      if (typeof meta.anomalyOverlap === 'number') overlapN = meta.anomalyOverlap;
    } else if (meta && typeof meta.anomaly === 'number' && !split.splitOk) {
      anomTotal = meta.anomaly;
    } else {
      anomTotal = split.trueAnoms.length;
    }
    out.push(histAnomBlock(split.trueAnoms, anomTotal, exact, pauseN, split.splitOk, overlapN));
  }
  /* hgrid1: 卡片进双列网格（与服务端 history_html 同构；叠加/大宝贝通栏）。 */
  out.push('<div class="hgrid">');
  var nodes = [['entry', '🏠 入口机 · 大甜心'], ['exit', '🚪 出口机 · 大甜心'], ['bingkuai', '🧊 大冰块'], ['daxueba', '🎓 运营机']];
  var cfg = HIST_METRICS[metric];
  function fmtM(v) { if (v === null || v === undefined) return '—'; if (cfg.pct) return v.toFixed(1) + '%'; if (metric === 'ping') return v.toFixed(2) + ' ms'; if (metric === 'q') return v.toFixed(0) + ' ms'; return v.toFixed(2); }
  /* ovlay1: 叠加对比——负载/内存/磁盘一切换成四机同图（共用刻度、各机一色、
   * 图例带现在/最高值）；q/t/ping 不走叠加，大冰块负载只计真实 CPU 采样。 */
  var overlayOn = !!state.histOverlay && (metric === 'l' || metric === 'm' || metric === 'd');
  if (overlayOn) {
    var allRows = histOverlayRows(hh, metric, cfg);
    var rows = allRows.filter(function (r) { return !r.empty; });
    var missing = allRows.filter(function (r) { return r.empty; });
    if (!rows.length) {
      out.push('<div class="tcard wide"><div class="tname">📊 四机叠加对比</div><div class="tstats">本时段四机都没采到数（机器掉线或心跳过期）。</div></div>');
    } else {
      var legend = rows.map(function (r) {
        /* ovspike1: mirror — overlay legend carries the same spike judgement. */
        var spike = metric === 'l' ? histLoadSpikeNote(r.vals.filter(function (v) { return v !== null; })) : '';
        /* reconlast1 mirror: stale cur = 最后采样, same 900s rule. */
        var curLab = (r.curTs && r.endTs - r.curTs > 900)
          ? ('最后采样 ' + fmtM(r.cur) + '（' + histShort(r.curTs) + '）')
          : ('现在 ' + fmtM(r.cur));
        return '<div class="ovrow"><span class="ovchip" style="background:' + r.color + '"></span>' +
          '<span class="ovname">' + r.name + '</span>' +
          '<span class="ovval">' + curLab + ' · 最高 ' + fmtM(r.mx) + spike + '</span></div>';
      }).join('') + missing.map(function (r) {
        return '<div class="ovrow"><span class="ovchip" style="background:' + r.color + '"></span>' +
          '<span class="ovname">' + r.name + '</span>' +
          '<span class="ovval">本时段无采样' + histOverlayMissingSuffix(r) + '</span></div>';
      }).join('');
      var note = metric === 'l' ? '<div class="tstats">大冰块只计真实 CPU 采样（宿主机时代的负载数值不进线，与 24 小时小结同口径）。</div>' : '';
      out.push('<div class="tcard wide"><div class="tname">📊 四机叠加对比 · ' + cfg.label + '<span class="tnow">共用刻度</span></div>' +
        '<div class="tline">' + histSparkMulti(rows.map(function (r) { return [r.vals, r.color]; }), cfg.vmax) + '</div>' + histTicks(hh, range) +
        '<div class="ovlegend">' + legend + '</div>' + note + '</div>');
    }
  }
  /* qual1: 出口质量不按机器画线，按目标画线——四目标各一张卡片，每张
   * 一条延迟线 + 现在/最高/最低 + 不通次数；红点标在该目标不通的采样点上。 */
  if (metric === 'q') {
    QUALITY_ORDER.forEach(function (name) {
      var label = QUALITY_LABELS[name];
      var vals = hh.map(function (s) { var qq = s.q; return (qq && typeof qq === 'object') ? histNum(qq[name]) : null; });
      var marks = [];
      hh.forEach(function (s, i) { if (s.q && typeof s.q === 'object' && histNum(s.q[name]) === null) marks.push(i); });
      var have = vals.filter(function (v) { return v !== null; });
      if (!have.length) {
        var anyQ = hh.some(function (s) { return s.q && typeof s.q === 'object'; });
        var note = anyQ ? ('这段时间 ' + label + ' 一直不通。') : '暂无探测数据（功能刚上线，等下一个 5 分钟采样）。';
        out.push('<div class="tcard"><div class="tname">' + label + '</div><div class="tstats">' + note + '</div></div>');
        return;
      }
      var cur = null, curI = -1;
      for (var i = vals.length - 1; i >= 0; i--) { if (vals[i] !== null) { cur = vals[i]; curI = i; break; } }
      /* reconend1 mirror: stale probe cur = 最后采样, same 900s rule. */
      var curLab = (curI >= 0 && hh.length && hh[hh.length - 1].ts - hh[curI].ts > 900)
        ? ('最后采样 ' + fmtM(cur) + '（' + histShort(hh[curI].ts) + '）')
        : ('现在 ' + fmtM(cur));
      var stats = curLab + ' · 最高 ' + fmtM(Math.max.apply(null, have)) + ' · 最低 ' + fmtM(Math.min.apply(null, have));
      if (marks.length) stats += ' · 不通 ' + marks.length + ' 次';
      var titles = {};
      marks.forEach(function (mi) { titles[mi] = histShort(hh[mi].ts) + ' 出口质量：' + label + '不通'; });
      out.push('<div class="tcard"><div class="tname">' + label + '</div>' +
        '<div class="tline">' + histSpark(vals, QUALITY_COLORS[name], null, marks, titles) + '</div>' + histTicks(hh, range) +
        '<div class="tstats">' + stats + '</div></div>');
    });
  }
  /* traffic1: 流量不按单线画——入口机/出口机各一张卡片，每张进/出两条
   * 线（进青、出品红）+ 现在/最高/时段总流量；没采到的点留空缺。 */
  if (metric === 't') {
    [['entry', '🏠 入口机 · 大甜心'], ['exit', '🚪 出口机 · 大甜心']].forEach(function (nd) {
      var key = nd[0], name = nd[1];
      var vin = hh.map(function (s) { var t = s.t, d = (t && typeof t === 'object') ? t[key] : null; return (d && typeof d === 'object') ? histNum(d['in']) : null; });
      var vout = hh.map(function (s) { var t = s.t, d = (t && typeof t === 'object') ? t[key] : null; return (d && typeof d === 'object') ? histNum(d.out) : null; });
      var marks = [];
      hh.forEach(function (s, i) { if (!s.t || typeof s.t !== 'object' || !s.t[key] || typeof s.t[key] !== 'object') marks.push(i); });
      var haveIn = vin.filter(function (v) { return v !== null; });
      var haveOut = vout.filter(function (v) { return v !== null; });
      if (!haveIn.length && !haveOut.length) {
        var anyT = hh.some(function (s) { return s.t && typeof s.t === 'object'; });
        var note = anyT ? '这段时间没采到本机流量（机器掉线或探测失败）。' : '暂无流量采样（功能刚上线，等下一个 5 分钟采样）。';
        out.push('<div class="tcard"><div class="tname">' + name + '</div><div class="tstats">' + note + '</div></div>');
        return;
      }
      var curIn = null, curOut = null, curInI = -1, curOutI = -1;
      for (var i = vin.length - 1; i >= 0; i--) { if (vin[i] !== null) { curIn = vin[i]; curInI = i; break; } }
      for (var j = vout.length - 1; j >= 0; j--) { if (vout[j] !== null) { curOut = vout[j]; curOutI = j; break; } }
      var total = 0;
      for (var k = 0; k < hh.length; k++) total += ((vin[k] || 0) + (vout[k] || 0)) * 300;
      /* reconend1 mirror: either direction stale -> 最后采样 at the
       * older time; a direction with no sample keeps 现在 wording. */
      var endTs = hh.length ? hh[hh.length - 1].ts : 0;
      var curLab = (curInI >= 0 && curOutI >= 0 &&
                    (endTs - hh[curInI].ts > 900 || endTs - hh[curOutI].ts > 900))
        ? ('最后采样 进 ' + histRate(curIn) + ' · 出 ' + histRate(curOut) +
           '（' + histShort(Math.min(hh[curInI].ts, hh[curOutI].ts)) + '）')
        : ('现在 进 ' + histRate(curIn) + ' · 出 ' + histRate(curOut));
      var stats = curLab +
        ' · 最高进 ' + (haveIn.length ? histRate(Math.max.apply(null, haveIn)) : '—') +
        ' · 最高出 ' + (haveOut.length ? histRate(Math.max.apply(null, haveOut)) : '—') +
        ' · 本时段共 ' + histBytes(total);
      var titles = {};
      marks.forEach(function (mi) { titles[mi] = histShort(hh[mi].ts) + ' ' + (key === 'entry' ? '入口机' : '出口机') + '没采到数'; });
      out.push('<div class="tcard"><div class="tname">' + name + '</div>' +
        '<div class="tline">' + histSpark2(vin, vout, marks, titles) + '</div>' + histTicks(hh, range) +
        '<div class="tstats">' + stats + '</div></div>');
    });
  }
  if (metric !== 'q' && metric !== 't' && !overlayOn) nodes.forEach(function (nd) {
    var key = nd[0], name = nd[1];
    var vals = hh.map(function (s) { var d = s[key]; return (d && typeof d === 'object') ? histNum(d[cfg.field]) : null; });
    var hostNote = '';
    if (key === 'bingkuai' && metric === 'l') {
      /* spikejudge1: mirror — host-era load excluded when real samples exist. */
      var hostVals = [], realVals = hh.map(function (s) {
        var d = s[key]; var v = (d && typeof d === 'object') ? histNum(d.l) : null;
        if (v !== null && !d.r) { hostVals.push(v); return null; }
        return v;
      });
      if (realVals.some(function (v) { return v !== null; }) && hostVals.length) {
        vals = realVals;
        hostNote = ' · 宿主机时代负载最高 ' + Math.max.apply(null, hostVals).toFixed(2) + ' 不计（' + hostVals.length + ' 个采样，与叠加图同口径）';
      }
    }
    var marks = [];
    hh.forEach(function (s, i) { if (!s[key] || typeof s[key] !== 'object') marks.push(i); });
    var have = vals.filter(function (v) { return v !== null; });
    if (!have.length) {
      var anyData = false;
      hh.forEach(function (s) { var d = s[key]; if (d && typeof d === 'object' && (histNum(d.l) !== null || histNum(d.m) !== null || histNum(d.d) !== null)) anyData = true; });
      var note = (metric === 'ping' && anyData) ? '本机无延迟采样（只有出口机测内网延迟）。' : '这段时间没采到数（机器掉线或心跳过期）。';
      out.push('<div class="tcard"><div class="tname">' + name + '</div><div class="tstats">' + note + '</div></div>');
      return;
    }
    var cur = null, curI = -1;
    for (var i = vals.length - 1; i >= 0; i--) { if (vals[i] !== null) { cur = vals[i]; curI = i; break; } }
    /* downcard1 mirror: cur older than 900s vs window end = 最后采样. */
    var curLab = (curI >= 0 && hh.length && hh[hh.length - 1].ts - hh[curI].ts > 900)
      ? ('最后采样 ' + fmtM(cur) + '（' + histShort(hh[curI].ts) + '）')
      : ('现在 ' + fmtM(cur));
    var stats = curLab + ' · 最高 ' + fmtM(Math.max.apply(null, have)) + ' · 最低 ' + fmtM(Math.min.apply(null, have));
    if (metric === 'l') stats += hostNote || histLoadSpikeNote(have);
    /* cardpause1: 运营机卡与异常条同一分账（灰带+对账句），无证据退回现行 */
    var pauseMarks = null;
    var cardIvs = meta ? meta.pauseIntervals : ((_histPause === undefined) ? null : _histPause);
    var split = (key === 'daxueba') ? histDaxuebaCardSplit(hh, marks, cardIvs) : null;
    if (split) { marks = split.trueMarks; pauseMarks = split.pauseMarks; stats += split.suffix; }
    else if (marks.length) stats += ' · 异常 ' + marks.length + ' 次';
    var titles = {};
    marks.concat(pauseMarks || []).forEach(function (mi) { titles[mi] = histShort(hh[mi].ts) + ' ' + histAnomalyReasons(hh[mi]).join('、'); });
    out.push('<div class="tcard"><div class="tname">' + name + '</div>' +
      '<div class="tline">' + histSpark(vals, cfg.color, cfg.vmax, marks, titles, pauseMarks) + '</div>' + histTicks(hh, range) +
      '<div class="tstats">' + stats + '</div></div>');
  });
  var bbs = hh.map(function (s) { return s.baobei; }).filter(function (b) { return b && typeof b === 'object'; });
  var bad = bbs.filter(function (b) { var ok = histNum(b.ok), nn = histNum(b.n); return ok !== null && nn !== null && ok < nn; }).length;
  var lastBad = '';
  for (var bi = hh.length - 1; bi >= 0; bi--) {
    var b = hh[bi].baobei;
    if (b && typeof b === 'object') {
      var ok2 = histNum(b.ok), n2 = histNum(b.n);
      if (ok2 !== null && n2 !== null && ok2 < n2) { lastBad = ' · 最近一次 ' + histShort(hh[bi].ts); break; }
    }
  }
  var lastBb = null;
  for (var li = hh.length - 1; li >= 0; li--) { if (hh[li].baobei && typeof hh[li].baobei === 'object') { lastBb = hh[li].baobei; break; } }
  var curBb = lastBb ? ('最近采样 ' + lastBb.ok + '/' + lastBb.n + ' 端口通 · ') : '';
  /* slim1: 7 天视图的大宝贝点数用服务端给的全量计数（抽稀后 bbs 只有
   * 约 400 个点，点数本身不缩水）；最近一次不通的时间也用全量值。 */
  var bbN = (meta && typeof meta.bbPoints === 'number') ? meta.bbPoints : bbs.length;
  var bbBad = (meta && typeof meta.bbBad === 'number') ? meta.bbBad : bad;
  var bbLast = (meta && meta.bbLastBad) ? (' · 最近一次 ' + histShort(meta.bbLastBad)) : lastBad;
  /* trendledger1 mirror: single blip + latest sample full + live
   * ports full (histLive.baobei) -> calm sentence, same wording as
   * Python; any field missing -> old wording, never guessed. */
  var bbBadSmp = null;
  for (var ci = hh.length - 1; ci >= 0; ci--) {
    var cb = hh[ci].baobei;
    if (cb && typeof cb === 'object' && histNum(cb.ok) !== null && histNum(cb.n) !== null && cb.ok < cb.n) { bbBadSmp = hh[ci]; break; }
  }
  var bbBadTs = (meta && meta.bbLastBad) ? meta.bbLastBad : (bbBadSmp ? bbBadSmp.ts : null);
  var bbBadOk = (meta && typeof meta.bbBadOk === 'number') ? meta.bbBadOk : (bbBadSmp ? bbBadSmp.baobei.ok : null);
  var bbBadN = (meta && typeof meta.bbBadN === 'number') ? meta.bbBadN : (bbBadSmp ? bbBadSmp.baobei.n : null);
  var bbLatestOk = (meta && typeof meta.bbLatestOk === 'number') ? meta.bbLatestOk : (lastBb ? lastBb.ok : null);
  var bbLatestN = (meta && typeof meta.bbLatestN === 'number') ? meta.bbLatestN : (lastBb ? lastBb.n : null);
  var bbLive = (_histLive && Array.isArray(_histLive.baobei)) ? _histLive.baobei : null;
  var bbStats;
  if (bbBad === 1 && bbBadTs && bbBadOk !== null && bbBadN !== null &&
      bbLatestN > 0 && bbLatestOk === bbLatestN &&
      bbLive && bbLive[1] > 0 && bbLive[0] === bbLive[1]) {
    bbStats = '本时段只抖了一下（' + histShort(bbBadTs) + ' 一个采样 ' + bbBadOk + '/' + bbBadN +
      '），现已恢复 ' + bbLive[0] + '/' + bbLive[1] + ' 端口通 · 过去 ' + bbN + ' 个采样点里就这 1 个不通。';
  } else {
    bbStats = curBb + '过去 ' + bbN + ' 个采样点里 ' + bbBad + ' 个点有端口不通。' + bbLast;
  }
  out.push('<div class="tcard wide"><div class="tname">💎 大宝贝</div><div class="tstats">' + bbStats + '</div></div>');
  out.push('</div>');
  out.push(histDataScript());
  out.push('</section>');
  sec.innerHTML = out.join('\n');
}
function setHistRange(r) {
  if (r !== '6h' && r !== '24h' && r !== '7d') r = '24h';
  state.histRange = r; state.trendScale = r; save(); applyTrendScale();
  histRender(r, state.histMetric);
}
function setHistMetric(m) {
  if (!HIST_METRICS[m]) m = 'l';
  state.histMetric = m; save();
  histRender(state.histRange, m);
}
function histExport() {
  if (!_histData) histDataFromDOM();
  var h = (_histData || []).filter(function (s) { return s && typeof s === 'object' && isFinite(+s.ts) && +s.ts > 0; });
  h.sort(function (a, b) { return a.ts - b.ts; });
  var now = new Date(Date.now() + 8 * 3600 * 1000);
  var dayStart = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()) / 1000 - 8 * 3600;
  var rows = h.filter(function (s) { return s.ts >= dayStart; });
  if (!rows.length) { toast('今天还没有采样点，稍后再试'); return; }
  function cell(node, f) { var d = node && typeof node === 'object' ? histNum(node[f]) : null; return d === null ? '' : String(d); }
  function bbCell(s, f) { var b = s.baobei; if (!b || typeof b !== 'object') return ''; var v = histNum(b[f]); return v === null ? '' : String(v); }
  /* qual1: 出口质量四列（毫秒；不通留空，与其它缺失值同口径）。 */
  function qCell(s, name) { var qq = s.q; if (!qq || typeof qq !== 'object') return ''; var v = histNum(qq[name]); return v === null ? '' : String(v); }
  /* traffic1: 流量四列（KB/s，1 位小数；没采到留空，与其它缺失值同口径）。 */
  function tCell(s, key, dir) { var t = s.t; if (!t || typeof t !== 'object') return ''; var d = t[key]; if (!d || typeof d !== 'object') return ''; var v = histNum(d[dir]); return v === null ? '' : (v / 1024).toFixed(1); }
  var lines = ['时间,入口机负载,入口机内存%,入口机磁盘%,出口机负载,出口机内存%,出口机磁盘%,出口机内网延迟ms,大冰块负载,大冰块内存%,大冰块磁盘%,运营机负载,运营机内存%,运营机磁盘%,大宝贝通,大宝贝总数,Google延迟ms,YouTube延迟ms,X延迟ms,Cloudflare延迟ms,入口进KB/s,入口出KB/s,出口进KB/s,出口出KB/s'];
  rows.forEach(function (s) {
    lines.push([histDT(s.ts), cell(s.entry, 'l'), cell(s.entry, 'm'), cell(s.entry, 'd'),
      cell(s.exit, 'l'), cell(s.exit, 'm'), cell(s.exit, 'd'), cell(s.exit, 'ping'),
      cell(s.bingkuai, 'l'), cell(s.bingkuai, 'm'), cell(s.bingkuai, 'd'),
      cell(s.daxueba, 'l'), cell(s.daxueba, 'm'), cell(s.daxueba, 'd'),
      bbCell(s, 'ok'), bbCell(s, 'n'),
      qCell(s, 'google'), qCell(s, 'youtube'), qCell(s, 'x'), qCell(s, 'cloudflare'),
      tCell(s, 'entry', 'in'), tCell(s, 'entry', 'out'), tCell(s, 'exit', 'in'), tCell(s, 'exit', 'out')].join(','));
  });
  var fname = 'panel-history-' + now.getUTCFullYear() + '-' + histPad(now.getUTCMonth() + 1) + '-' + histPad(now.getUTCDate()) + '.csv';
  var blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' });
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = fname;
  document.body.appendChild(a); a.click();
  document.body.removeChild(a);
  setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
  toast('已导出今日 ' + rows.length + ' 个采样点');
}
/* ---------- 一键诊断报告（diag1）：复制 / 下载 ----------
 * 报告文本是服务端随每次采集新生成的（diag_html 里的 #diagText），
 * 复制与下载都是纯客户端动作，不新增接口；details 折叠态由
 * replaceRegion() 的 data-mid 机制跨 60 秒刷新保留。 */
function diagText() { var t = document.getElementById('diagText'); return t ? (t.value || '') : ''; }
/* ---------- 诊断报告：只看异常（diag20，路线图第 20 项） ----------
 * 服务端随每次采集同时生成两份报告：完整版（#diagText）与只看异常版
 * （#diagTextAlt，隐藏）。开关只交换两个 textarea 的值——复制与下载
 * 读的都是 #diagText，所以天然跟随开关；开关状态记在 state.diagAbn，
 * 60 秒 frag 刷新换掉诊断区后 applyDiagAbn() 按已存状态重筛；没有异
 * 常机时服务端不渲染 #diagTextAlt，开关禁用、如实写「当前无异常可筛」。 */
function applyDiagAbn() {
  var t = document.getElementById('diagText');
  var a = document.getElementById('diagTextAlt');
  var b = document.getElementById('diagAbnBtn');
  var n = document.getElementById('diagAbnNote');
  var v = document.getElementById('diagView');
  var va = document.getElementById('diagViewAlt');
  if (!t) return;
  if (!a || !a.value) {
    if (state.diagAbn) { state.diagAbn = false; save(); }
    if (b) { b.disabled = true; b.classList.remove('on'); }
    if (n) n.textContent = '当前无异常可筛';
    if (v) v.style.display = '';
    if (va) va.style.display = 'none';
    return;
  }
  var on = !!state.diagAbn;
  if (b) { b.disabled = false; b.classList.toggle('on', on); }
  if (n) n.textContent = on ? '只显示有异常的机子，复制/下载跟随开关' : '';
  /* diaglog2: 开关同时切换两个阅读视图（完整版 / 只看异常版），与
   * 隐藏 textarea 的值交换同步走——复制/下载读 textarea，眼睛看视图。 */
  if (v) v.style.display = on ? 'none' : '';
  if (va) va.style.display = on ? '' : 'none';
  var showingAbn = t.dataset.mode === 'abn';
  if (on && !showingAbn) { var tmp = t.value; t.value = a.value; a.value = tmp; t.dataset.mode = 'abn'; }
  else if (!on && showingAbn) { var tmp2 = t.value; t.value = a.value; a.value = tmp2; t.dataset.mode = 'full'; }
}
function toggleDiagAbn() {
  var a = document.getElementById('diagTextAlt');
  if (!a || !a.value) { toast('当前无异常可筛'); return; }
  state.diagAbn = !state.diagAbn; save();
  applyDiagAbn();
}
/* ---------- 每周简报：往周翻看（wkprev1，路线图第 31 项） ----------
 * 简报区一次渲染本周 + 全部往周存档（服务端一次出齐，纯客户端切换），
 * 选哪周就只显示哪周的完整简报；选择记在 state.wkSel，60 秒 frag 刷新
 * 换掉简报区后 applyWkSel() 按已存状态重筛；存档周不存在时不渲染按钮，
 * 此时 applyWkSel() 直接返回；存档周变少导致旧选择越界时回落到本周。 */
function applyWkSel() {
  var btns = document.querySelectorAll('.wkbtn');
  var briefs = document.querySelectorAll('.wkbrief');
  if (!btns.length || !briefs.length) return;
  var n = briefs.length, sel = state.wkSel || 0;
  if (sel < 0 || sel >= n) { sel = 0; state.wkSel = 0; save(); }
  btns.forEach(function (b) { b.classList.toggle('on', parseInt(b.dataset.wk || '0', 10) === sel); });
  briefs.forEach(function (d) { d.classList.toggle('on', parseInt(d.dataset.wk || '0', 10) === sel); });
}
function setWkSel(i) {
  state.wkSel = i; save();
  applyWkSel();
}
function copyDiag() {
  var txt = diagText();
  if (!txt) { toast('诊断报告还没生成，刷新一下再试'); return; }
  function done() { toast('已复制诊断报告，直接粘贴发给 Muse / Cue 就行'); }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(done, function () { copyDiagFallback(txt); });
  } else copyDiagFallback(txt);
}
function copyDiagFallback(txt) {
  /* diaglog2: #diagText 已是隐藏的复制源（不能直接 focus/select），兜底
   * 改用临时 textarea——建一个、选中、复制、删掉，不留痕迹。 */
  var tmp = document.createElement('textarea');
  tmp.value = txt;
  tmp.style.position = 'fixed'; tmp.style.opacity = '0';
  document.body.appendChild(tmp);
  tmp.focus(); tmp.select();
  try { document.execCommand('copy'); toast('已复制诊断报告，直接粘贴发给 Muse / Cue 就行'); }
  catch (e) { toast('复制失败，请手动选中报告文本复制'); }
  document.body.removeChild(tmp);
}
function diagDownload() {
  var txt = diagText();
  if (!txt) { toast('诊断报告还没生成，刷新一下再试'); return; }
  var now = new Date(Date.now() + 8 * 3600 * 1000);
  var fname = 'panel-diag-' + now.getUTCFullYear() + '-' + histPad(now.getUTCMonth() + 1) + '-' + histPad(now.getUTCDate()) + '-' + histPad(now.getUTCHours()) + histPad(now.getUTCMinutes()) + '.txt';
  var blob = new Blob([txt], { type: 'text/plain;charset=utf-8' });
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = fname;
  document.body.appendChild(a); a.click();
  document.body.removeChild(a);
  setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
  toast('已下载诊断报告');
}
/* export1（路线图第 15 项）：面板数据一键导出——服务端 /panel/export
 * 直出 history/weekly/events/access 打包 JSON；这里只负责下载。失败时
 * 如实 toast，不给空文件；按钮在下载期间禁用，完成后恢复。 */
function exportData() {
  var btn = document.getElementById('exportBtn');
  if (btn) { btn.disabled = true; btn.textContent = '正在打包…'; }
  function done() { if (btn) { btn.disabled = false; btn.textContent = '⬇ 导出面板数据'; } }
  fetch(_kq('panel/export'), { cache: 'no-store' })
    .then(function (r) {
      if (!r.ok) throw new Error('export-' + r.status);
      var disp = r.headers.get('Content-Disposition') || '';
      var m = /filename="([^"]+)"/.exec(disp);
      return r.blob().then(function (b) { return { blob: b, fname: m ? m[1] : null }; });
    })
    .then(function (res) {
      if (!res.blob || !res.blob.size) throw new Error('empty');
      var fname = res.fname || ('panel-export-' + new Date().toISOString().slice(0, 10) + '.json');
      var a = document.createElement('a');
      a.href = URL.createObjectURL(res.blob);
      a.download = fname;
      document.body.appendChild(a); a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
      done(); toast('已下载面板数据（JSON）');
    })
    .catch(function () { done(); toast('导出失败，没生成文件——网络好了再试'); });
}
function syncHist() {
  histDataFromDOM();
  if ((state.histRange && state.histRange !== '24h') || (state.histMetric && state.histMetric !== 'l') || state.histOverlay) histRender(state.histRange, state.histMetric);
}
const refreshTimes = new Map();
const afterRegion = {
  history: syncHist, events: applyEvFilter, weekly: applyWkSel,
  diag: applyDiagAbn, access: applyAccFilter, machines: applySelMachine
};

function updateUnread(count) {
  if (typeof count !== 'number') return;
  for (const id of ['relayBadge', 'relayBadgeB']) {
    const badge = document.getElementById(id);
    if (!badge) continue;
    const changed = badge.textContent !== String(count);
    badge.textContent = count;
    badge.style.display = count ? '' : 'none';
    if (changed && count) {
      badge.classList.remove('num-swap');
      void badge.offsetWidth;
      badge.classList.add('num-swap');
    }
  }
}


/* ===== cmd31 动效库吸收 ===== */
/* ① number-flow 式逐位滚动：每位数字一列 0-9，translateY 滚到新值，错峰 */
function nfRoll(el, oldText, newText) {
  if (!motionOK() || !/\d/.test(newText)) { el.classList.add('num-swap'); return; }
  var oldChars = String(oldText), newChars = String(newText);
  var html = '', di = 0;
  for (var i = 0; i < newChars.length; i++) {
    var c = newChars[i];
    if (/\d/.test(c)) {
      var from = /\d/.test(oldChars[i] || '') ? +oldChars[i] : 0;
      var strip = '';
      for (var d = 0; d <= 9; d++) strip += '<i>' + d + '</i>';
      html += '<span class="nf-col"><span class="nf-strip" data-from="' + from +
        '" data-to="' + c + '" data-di="' + (di++) + '">' + strip + '</span></span>';
    } else html += c;
  }
  el.innerHTML = html;
  el.querySelectorAll('.nf-strip').forEach(function (st) {
    var step = st.firstElementChild ? st.firstElementChild.offsetHeight : 0;
    st.style.transform = 'translateY(-' + (+st.dataset.from * step) + 'px)';
    st.style.transitionDelay = (+st.dataset.di * 45) + 'ms';
    requestAnimationFrame(function () { requestAnimationFrame(function () {
      st.style.transform = 'translateY(-' + (+st.dataset.to * step) + 'px)';
    }); });
  });
  setTimeout(function () { if (el.querySelector('.nf-col')) el.textContent = newText; }, 950);
}
/* ② SpinKit 加载点 + ③ micron 果冻点击（事件委托，frag 重渲不丢） */
document.addEventListener('pointerdown', function (e) {
  if (!motionOK()) return;
  var t = e.target.closest && e.target.closest('.btn,.fbtn,.cmd-alert-row,.seg button');
  var card = e.target.closest && e.target.closest('.cmd-node,.cmd-stat');
  var el = t || card; if (!el) return;
  var cls = t ? 'jelly' : 'bouncy';
  el.classList.remove(cls); void el.offsetWidth; el.classList.add(cls);
  setTimeout(function () { el.classList.remove(cls); }, 600);
});

function updateSummary(target, html) {
  const stats = Array.from(target.querySelectorAll('.cmd-stat-tx b'), b => b.textContent);
  replaceRegion(target, html);
  target.querySelectorAll('.cmd-stat-tx b').forEach((b, i) => {
    if (stats[i] === undefined || stats[i] === b.textContent) return;
    b.style.minWidth = Math.max(stats[i].length, b.textContent.length) + 'ch';
    nfRoll(b, stats[i], b.textContent);
  });
}

function updateGlobe(target, html) {
  const globe = target.querySelector('.cmd-globe');
  replaceRegion(target, html);
  const next = target.querySelector('.cmd-globe');
  if (!globe || !next) return;
  if (globe === next) { Globe.invalidate(); return; }
  // Retain the WebGL context and input bindings, replace the server's labels.
  const canvas = globe.querySelector('canvas');
  if (!canvas) return;
  globe.replaceChildren(canvas, ...Array.from(next.children).filter(el => el.tagName !== 'CANVAS'));
  next.replaceWith(globe);
  Globe.invalidate();
}

function applyFragments(payload, view, feedRevision) {
  if (view !== state.view) return;
  if (_viewSwitching()) { /* cmd65: morph 不撞过渡帧, 只留最新一份 */
    _deferredApply = function () { applyFragments(payload, view, feedRevision); };
    return;
  }
  if (view === 'machines' && Globe.isInteracting()) {
    Globe.deferFragment(() => applyFragments(payload, view, feedRevision));
    return;
  }
  const scroll = window.scrollY;
  const pill = document.getElementById('freshPill');
  if (pill && payload.gen) pill.dataset.gen = payload.gen;
  const currentFeed = feedRevision === feedState.revision;
  for (const name of ['alerts', ...VIEW_REGIONS[view]]) {
    const html = payload[name];
    const target = document.getElementById('region-' + name);
    if (!target || typeof html !== 'string') continue;
    if (name === 'diag' && document.activeElement?.id === 'diagText') continue;
    if (name === 'summary') updateSummary(target, html);
    else if (name === 'globe') updateGlobe(target, html);
    else if (name === 'relay') {
      if (currentFeed) feedRefreshRelay(html);
    } else {
      replaceRegion(target, html);
      afterRegion[name]?.();
    }
  }
  if (currentFeed) updateUnread(payload.unread_muse);
  refreshTimes.set(view, Date.now());
  tick();
  if (document.getElementById('gq')?.value.trim()) applyGSearch();
  if (view !== 'relay' && Math.abs(window.scrollY - scroll) > 2) window.scrollTo(0, scroll);
}

function pageFragments(html, view) {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const badge = doc.getElementById('relayBadge')?.textContent;
  const data = {gen: doc.getElementById('freshPill')?.dataset.gen};
  if (badge && /^\d+$/.test(badge)) data.unread_muse = Number(badge);
  for (const name of (GUEST ? [view === 'machines' ? 'globe' : 'summary']
      : ['alerts', ...VIEW_REGIONS[view]])) {
    const el = doc.getElementById('region-' + name);
    if (!el) throw new Error('Missing region ' + name);
    data[name] = el.innerHTML;
  }
  return data;
}

async function readPanel(path, signal, format) {
  const res = await fetch(_kq(path), {cache: 'no-store', signal});
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return res[format]();
}

let activeRefresh = null;
async function doRefresh(manual) {
  clearTimeout(_refreshSoonTimer);
  const view = state.view;
  if (activeRefresh?.view === view) return;
  activeRefresh?.controller.abort();
  const controller = new AbortController();
  const request = {view, controller};
  activeRefresh = request;
  const revision = feedState.revision;
  const timer = setTimeout(() => controller.abort(), 20000);
  const query = '?fresh=1';
  setRefreshing(true);
  try {
    let payload;
    try {
      payload = await readPanel('panel/frag' + query + '&view=' + view, controller.signal, 'json');
      if (payload.ui && payload.ui !== UI_VER_JS) notifyNewVersion(payload.ui); /* cmd86: still apply */
      if (payload.error || (GUEST ? [view === 'machines' ? 'globe' : 'summary']
          : ['alerts', ...VIEW_REGIONS[view]]).some(k => typeof payload[k] !== 'string'))
        throw new Error('Incomplete fragments');
    } catch (err) {
      if (controller.signal.aborted || state.view !== view) throw err;
      payload = pageFragments(await readPanel('panel' + query, controller.signal, 'text'), view);
    }
    if (activeRefresh !== request || state.view !== view) return;
    applyFragments(payload, view, revision);
    if (manual) toast('数据已刷新');
  } catch (err) {
    if (activeRefresh === request && state.view === view)
      toast('刷新失败，你看到的是 ' + ageText() + ' 的数据，网络好了再点刷新');
  } finally {
    clearTimeout(timer);
    if (activeRefresh === request) { activeRefresh = null; setRefreshing(false); }
  }
}

setInterval(tick, 1000);
async function postPanel(action, payload) {
  const response = await fetch(_kq('panel/' + action), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  const result = await response.json();
  if (!response.ok || result.error) throw new Error(result.error || action);
  return result;
}

var sendTo = 'all';
function setTo(t, btn) {
  sendTo = t;
  document.querySelectorAll('#toSeg button').forEach(function (b) { b.classList.toggle('on', b.dataset.to === t); });
}
function sendMsg() {
  var ta = document.getElementById('composeText');
  var text = (ta.value || '').trim();
  if (!text) { toast('先写点内容再发送'); return; }
  var btn = document.getElementById('sendBtn'); if (btn.disabled) return; btn.disabled = true; btn.textContent = '发送中…';
  postPanel('send', { to: sendTo, text: text }).then(function () {
    if (ta.value.trim() === text) ta.value = '';
    toast('已发送，留言马上就会出现在上面');
    pollFeed(true);
  }).catch(function () {
    toast('发送失败，内容还在输入框里，网络好了再试');
  }).finally(function () { btn.disabled = false; btn.textContent = '发送'; });
}
var feedState = { revision: 0, since: 0, um: -1, ug: -1, ux: -1, busy: false };
// svcrestart1（路线图第 29 项）：日志区 ↻ 重启按钮。POST /panel/svc-restart
//（面板 token 鉴权，服务端只放行 relay / panel-collect / panel-tls）；
// 重启中按钮禁用；成功后 5 秒再拉一次 /panel/api 验新鲜度——
// 数据刷新了才报"已恢复"，没刷新如实说"仍未刷新"，不谎报成功。60 秒
// frag 刷新会重渲日志区，按钮/提示随之复位（重启事件已记进时间线）。
function svcRestart(service, btn) {
  if (!btn || btn.disabled) return;
  var msg = document.getElementById('svcmsg-' + service);
  btn.disabled = true; btn.textContent = '重启中…';
  if (msg) msg.textContent = '';
  postPanel('svc-restart', { service: service }).then(function () {
    if (msg) msg.textContent = '✅ 重启指令已发出，正在确认服务恢复…';
    setTimeout(function () {
      fetch(_kq('panel/api?fresh=1'), { cache: 'no-store' })
        .then(function (r) { if (!r.ok) throw new Error('api'); return r.json(); })
        .then(function (j) {
          var fresh = j.generated_at && (Date.now() / 1000 - j.generated_at) < 120;
          if (msg) msg.textContent = fresh ? '✅ 服务已恢复（面板数据已刷新）' : '⚠️ 重启指令已发出，但面板数据仍未刷新，请稍候再看';
          if (btn) { btn.disabled = false; btn.textContent = '↻ 重启'; }
        }).catch(function () {
          if (msg) msg.textContent = '⚠️ 重启指令已发出，但没能确认服务状态，请看事件时间线';
          if (btn) { btn.disabled = false; btn.textContent = '↻ 重启'; }
        });
    }, 5000);
  }).catch(function (e) {
    if (msg) msg.textContent = '❌ 重启失败：' + (e.message || '网络错误');
    btn.disabled = false; btn.textContent = '↻ 重启';
  });
}
// ack1（路线图第 32 项）：告警条「已知晓」/「取消」。POST /panel/ack
//（面板 token 鉴权，服务端只认告警条上的七个键、时长只认 12/24/72）；
// 成功后立即拉一次 frag 重渲告警条，失败如实 toast，不谎报已静音。
// 刷新用 doRefresh(false)：手动刷新的成功 toast 会盖掉「已确认」的 toast，
// 灰条本身出现就是确认，不需要第二句。
// 60 秒 frag 刷新会重渲告警条，按钮/提示随之复位（确认已记进事件）。
function ackAlert(key, btn) {
  if (!btn || btn.disabled) return;
  /* alertonce1: 静音时长 select 有两处（横幅 ackHours / 结论区
     ackHoursVerdict），先找按钮所在容器内的，找不到再回退横幅的。 */
  var box = btn.closest ? btn.closest('.alertbar, .vcol, .verdict') : null;
  var sel = (box && box.querySelector('select'))
    || document.getElementById('ackHours');
  var hours = sel ? parseInt(sel.value, 10) : 24;
  if (hours !== 12 && hours !== 24 && hours !== 72) hours = 24;
  btn.disabled = true; btn.textContent = '确认中…';
  postPanel('ack', { key: key, hours: hours }).then(function (j) {
    toast('已确认，' + hours + ' 小时内不再飘红（至 ' + (j.until_cst || '') + '）');
    doRefresh(false);
  }).catch(function (e) {
    toast('确认失败：' + (e.message || '网络错误'));
    btn.disabled = false; btn.textContent = '已知晓';
  });
}
function unackAlert(key, btn) {
  if (!btn || btn.disabled) return;
  btn.disabled = true; btn.textContent = '取消中…';
  postPanel('unack', { key: key }).then(function () {
    toast('已取消确认，异常仍在就会重新飘红');
    doRefresh(false);
  }).catch(function (e) {
    toast('取消失败：' + (e.message || '网络错误'));
    btn.disabled = false; btn.textContent = '取消';
  });
}
/* feed3s1（2026-12-06 13:59 主人亲令）：传话筒区 3 秒真刷新——每 3 秒一次
 * 真实 /panel/feed 请求（cache: 'no-store'），有变化就重渲染留言列表。
 * 只刷传话筒区：其它视图仍走 60 秒 frag，不动。两处与旧版不同：
 * ① 不再只在传话筒视图才换列表——region-relay 常驻 DOM，别的视图切
 *    过来时列表已是 3 秒内的新数据；切回来不用等 60 秒 frag。
 * ② 滚动锚定到具体某条留言：换前记下视口内最顶上一条 .msg（data-mid）
 *    及其视口 Y，换后按 mid 找回同一条，把 scrollY 补到它回到原位。
 *    不能按整区高度差补——新留言从顶部插入、下方第 16 条同时掉出可
 *    见 15 条，整区高度甚至会缩水（探针实测 -25px），按高度差补会把
 *    正在读的那行顶出去。正盯着列表顶部看直播时（region 顶还没滚出
 *    视口顶）不锚定，新留言自然出现在眼前。compose 输入框与搜索框在
 *    region-relay 之外，刷新碰不到它们。 */
function feedRefreshRelay(html) {
  var rg = document.getElementById('region-relay');
  if (!rg) return;
  var sy = (typeof window !== 'undefined' && window.scrollY) || 0;
  var rt = rg.getBoundingClientRect ? rg.getBoundingClientRect().top + sy : 0;
  var anchor = null, anchorTop = 0;
  if (rt < sy && rg.querySelectorAll) {
    var msgs = rg.querySelectorAll('.msg');
    for (var i = 0; i < msgs.length; i++) {
      var r = msgs[i].getBoundingClientRect ? msgs[i].getBoundingClientRect() : null;
      if (r && r.top >= 0) { anchor = msgs[i]; anchorTop = r.top; break; }
    }
  }
  var amid = anchor ? anchor.dataset.mid : null;
  replaceRegion(rg, html);
  applyFeed();
  if (amid && rg.querySelector) {
    var again = rg.querySelector('[data-mid="' + amid + '"]');
    if (again && again.offsetHeight && again.getBoundingClientRect && window.scrollTo) {
      var nt = again.getBoundingClientRect().top;
      if (nt !== anchorTop) window.scrollTo(0, sy + (nt - anchorTop));
    }
  }
}
function pollFeed(force) {
  if (GUEST) return;
  if (feedState.busy) { if (force) feedState.queued = true; return; }
  if (!force && (!state.auto || document.hidden)) return;
  feedState.busy = true;
  if (force) { feedState.since = 0; feedState.um = feedState.ug = feedState.ux = -1; }
  var url = _kq('panel/feed?since=' + feedState.since + '&um=' + feedState.um + '&ug=' + feedState.ug + '&ux=' + feedState.ux);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  readPanel(url, controller.signal, 'json').then(function (j) {
    if (j.ui && j.ui !== UI_VER_JS) { notifyNewVersion(); }
    if (j.error) { var fse = document.getElementById('feedState'); if (fse) { fse.textContent = '传话筒读取失败 · 自动重试'; fse.className = 'err'; } return; }
    if (j.changed || feedState.um !== j.unread_muse) feedState.revision++;
    feedState.since = j.latest_id; feedState.um = j.unread_muse; feedState.ug = j.unread_gpt; feedState.ux = j.unread_xiaofeiyu;
    var tt = document.getElementById('tileRelayTotal'); if (tt) tt.textContent = j.total;
    var ts = document.getElementById('tileRelaySub'); if (ts) ts.textContent = 'Muse 未读 ' + j.unread_muse + ' · GPT 未读 ' + j.unread_gpt + ' · 小肥鱼未读 ' + j.unread_xiaofeiyu;
    updateUnread(j.unread_muse);
    if (j.changed && j.relay) { feedRefreshRelay(j.relay); }
    var now = new Date();
    var fl = document.getElementById('feedLast'); if (fl) fl.textContent = now.toTimeString().slice(0, 8);
    var fj = document.getElementById('feedLatest'); if (fj) fj.textContent = '#' + j.latest_id + ' · 共 ' + j.total + ' 条';
    var fu = document.getElementById('feedUnread'); if (fu) fu.textContent = 'Muse ' + j.unread_muse + ' · GPT ' + j.unread_gpt + ' · 小肥鱼 ' + j.unread_xiaofeiyu;
    var fs = document.getElementById('feedState'); if (fs) { fs.textContent = '正常 · 同步中'; fs.className = 'ok'; }
  }).catch(function () {
    var fs = document.getElementById('feedState'); if (fs) { fs.textContent = '连接失败 · 自动重试'; fs.className = 'err'; }
  }).finally(function () {
    clearTimeout(timeout);
    feedState.busy = false;
    if (feedState.queued) { feedState.queued = false; pollFeed(true); }
  });
}
/* feed3s1：传话筒区 3 秒真刷新（主人 2026-12-06 13:59 亲令）；其它视图仍 60 秒 frag。 */
setInterval(pollFeed, 3000);

setInterval(function () { if (state.auto && !document.hidden) doRefresh(false); }, 60000);
document.addEventListener('visibilitychange', function () {
  if (state.auto && !document.hidden && (Date.now() / 1000 - gen()) > 75) doRefresh(false);
});
window.addEventListener('scroll', function () {
  document.getElementById('topBtn').style.display = window.scrollY > 500 ? 'block' : 'none';
});

/* Globe module — satellite earth with server labels.
 * Single owner of globe state. Sub-parts: texture, WebGL renderer,
 * CPU fallback renderer, label projection, pointer interaction, loop.
 * The canvas element (and its WebGL context + uploaded texture) is
 * retained across fragment refreshes; only label DOM is replaced.
 *
 * Interaction contract: dragging AND coasting on inertia are one
 * interaction. Until settle (velocity below threshold) the body
 * carries .globe-interacting so ambient animation pauses and
 * fragment refreshes defer. On settle, ambient motion resumes and
 * any deferred fragment runs in its own frame -- never stacked on
 * the release frame, which was the release-time fps collapse.
 *
 * No auto-rotation (owner decision): continuous rotation kept the
 * labels moving at sub-pixel positions and blurred their text.
 * Rendering is event-driven -- frames are scheduled only by drag,
 * coasting, or an explicit invalidation (bind/resize/visibility/
 * texture/theme). A settled globe schedules nothing.
 */
const Globe = (() => {
  const state = {
    /* Asia face: ~112E centres Singapore/Hong Kong/Manila. */
    rot: 1.95, tilt: 0.32, vel: 0,
    dragging: false, coasting: false, pointerId: null, moved: 0,
    lastX: 0, lastY: 0, lastT: 0,
    openId: null, visible: true,
    canvas: null, box: null, labels: [], width: 0,
    raf: 0, lastFrame: 0, drawnKey: null, drawMs: 0,
    deferredFragment: null, fanTimer: 0,
  };
  /* Day: 8K satellite texture. Night: NASA Earth-at-Night derived
   * city-lights texture (self-hosted webp). Both equirectangular,
   * sampled with the same uv so lights register with the coastline. */
  const texture = { image: null, ready: false, retried: false, pixels: null };
  const nightTexture = { image: null, ready: false, pixels: null };
  /* Material map 4K: R=real cloud alpha (EUMETSAT), G=ocean mask,
   * B=land height for subtle bump. Baked offline, self-hosted. */
  const matTexture = { image: null, ready: false, pixels: null };
  /* Clouds v3: R=density core G=thickness B=detail (adaptive
   * local-contrast bake, no grey veil). */
  const cloudTexture = { image: null, ready: false, pixels: null };

  /* ---------- textures ---------- */
  /* cmd84: progressive real textures. Small (<600KB) real map first
   * so the globe is never dotted/atlas, hi-res swaps in when it
   * arrives. Large single images failed to load in some browsers,
   * which used to drop the day map to a dotted atlas fallback. */
  const globeDiag = { textures: {}, renderer: 'pending', error: '' };
  window.__globeDiag = globeDiag;
  function loadTex(slot, name, urls) {
    if (slot.image) return;
    slot.image = new Image();
    let idx = 0;
    const tryNext = () => {
      if (idx >= urls.length) {
        globeDiag.textures[name] = 'failed:' + urls.join(',');
        slot.image = null;
        return;
      }
      const url = urls[idx++];
      const img = new Image();
      img.onload = () => {
        slot.image = img; slot.ready = true; slot.pixels = null;
        globeDiag.textures[name] = url + ' ' + img.naturalWidth + 'x' +
          img.naturalHeight;
        if (state.canvas && state.canvas._globeRenderer) {
          const r = state.canvas._globeRenderer;
          /* cmd85: reset ONLY this slot. Resetting all flags on every
           * progressive swap re-uploaded the 8K day map repeatedly,
           * exhausting GPU memory -> black globe in real browser. */
          if (!r.cpu) {
            const flag = { day: 'uploaded', lights: 'nightUploaded',
              material: 'matUploaded', clouds: 'cloudUploaded' }[name];
            if (flag) r[flag] = false;
          }
        }
        state.drawnKey = null; scheduleFrame();
        /* cmd85: no background upgrade swap. First real texture that
         * loads stays; later urls are error fallbacks only. */
      };
      img.onerror = () => {
        globeDiag.textures[name] = 'error:' + url;
        tryNext();
      };
      img.src = window.globeFiles?.[url] || url;
    };
    tryNext();
  }
  function loadTexture() {
    loadTex(texture, 'day', ['/panel/earth-day-v3-4096.webp',
      '/panel/earth-sat-4096.webp']);
    loadTex(nightTexture, 'lights', ['/panel/earth-lights-v3-4096.webp',
      '/panel/earth-lights-v2-4096.webp']);
    loadTex(matTexture, 'material',
      ['/panel/earth-material-v3-2048.webp',
       '/panel/earth-material-v2-4096.webp']);
    loadTex(cloudTexture, 'clouds', ['/panel/earth-clouds-v4-4096.webp',
      '/panel/earth-clouds-v3-4096.webp']);
  }

  /* Subsolar point from real time (NOAA fractional-year series:
   * declination + equation of time). Returns radians. */
  function sunPosition(now) {
    const d = now || new Date();
    const start = Date.UTC(d.getUTCFullYear(), 0, 0);
    const doy = Math.floor((d - start) / 86400000);
    const utcH = d.getUTCHours() + d.getUTCMinutes() / 60 +
      d.getUTCSeconds() / 3600;
    const g = 2 * Math.PI / 365 * (doy - 1 + (utcH - 12) / 24);
    const eqtime = 229.18 * (0.000075 + 0.001868 * Math.cos(g) -
      0.032077 * Math.sin(g) - 0.014615 * Math.cos(2 * g) -
      0.040849 * Math.sin(2 * g));
    const decl = 0.006918 - 0.399912 * Math.cos(g) +
      0.070257 * Math.sin(g) - 0.006758 * Math.cos(2 * g) +
      0.000907 * Math.sin(2 * g) - 0.002697 * Math.cos(3 * g) +
      0.00148 * Math.sin(3 * g);
    let lonDeg = 15 * (12 - utcH) - eqtime / 4;
    lonDeg = ((lonDeg + 540) % 360) - 180;
    return { lat: decl, lon: lonDeg * Math.PI / 180 };
  }

  /* ---------- WebGL renderer ---------- */
  /* cmd74 C-scheme renderer: WebGL2 perspective sphere mesh
   * (288x144), SRGB8 day texture, dual cloud shells (low core
   * 1.012 + cirrus 1.027), Rayleigh rim + outer atmosphere.
   * Perspective-correct atmosphere, cloud shadows and reflected sunlight. */
  const VS = "#version 300 es\nlayout(location=0) in vec3 pos; layout(location=1) in vec3 nor; layout(location=2) in vec2 uv;\nuniform mat4 mvp; uniform mat3 nm;\nout vec3 vN; out vec2 vUv; out vec3 vPos;\nvoid main(){vN=nm*nor;vUv=uv;vPos=pos;gl_Position=mvp*vec4(pos,1.);}";
  const FS = `#version 300 es
precision highp float;
in vec3 vN; in vec2 vUv; in vec3 vPos;
uniform sampler2D dayTex, lightTex, matTex, cloudTex;
uniform int stage;  uniform vec3 sunDir; uniform float sunLat, sunLon, rot, cloudOff, shell, dark;
out vec4 frag;
float sstep(float a,float b,float x){float t=clamp((x-a)/(b-a),0.,1.);return t*t*(3.-2.*t);}
vec3 aces(vec3 x){return clamp(x*(2.51*x+.03)/(x*(2.43*x+.59)+.14),0.,1.);}
vec3 lin2srgb(vec3 c){c=max(c,0.);return mix(c*12.92,1.055*pow(c,vec3(1./2.4))-.055,step(.0031308,c));}
void main(){

 vec3 N=normalize(vN);
 float radius=shell>2.5?1.045:(shell>1.5?1.028:(shell>.5?1.016:1.));
 vec3 V=normalize(vec3(0.,0.,4.85)-radius*N);
 float mu=clamp(dot(N,V),0.,1.);
 float cosZ=dot(N,sunDir);
 float dayF=sstep(-.16,.20,cosZ);
 const float sat=.88,osoft=.52,wrap=.36,ambk=.09,lightK=.55,expK=.92,contrast=.02;
 const vec3 sunCol=vec3(1.02,1.,.92),ambCol=vec3(.24,.30,.42),nightCol=vec3(.07,.10,.18);

 // Distance of the camera ray from the sphere centre in earth radii.
 if(shell>2.5){
   vec3 tangent=N-dot(N,V)*V;
   float h=clamp((radius*length(tangent)-1.)/.045,0.,1.);
   float light=sstep(-.4,.45,dot(tangent,sunDir));
   float alpha=(1.-smoothstep(0.,1.,h))*exp(-2.*h)*(.31+.29*light);
   frag=vec4(mix(vec3(.19,.49,.85),vec3(.37,.72,1.),light),alpha);
   return;
 }
 if(shell>.5){
   bool high=shell>1.5;
   vec3 c=texture(cloudTex,vUv+vec2(cloudOff+(high?.013:0.),0.),.85).rgb;
   float density=high?.13*c.g*c.g:.68*(1.-exp(-2.6*max(c.r-.025,0.)));
   float alpha=density*sstep(.02,.32,mu)*mix(.42,1.,dayF);
   float top=.70+.16*c.g+.12*sqrt(max(cosZ,0.))+.06*(c.b-.5);
   vec3 tint=mix(vec3(.36,.44,.56),vec3(1.,.992,.974)*top,dayF);
   frag=vec4(tint*(1.-.08*dark),alpha);
   return;
 }
 float lat=asin(clamp(vPos.y,-1.,1.));
 float lon=atan(vPos.x,vPos.z)-3.14159265;
 vec3 alb=texture(dayTex,vUv).rgb; /* SRGB8: hardware-decoded linear */
 vec3 m=texture(matTex,vUv).rgb;
 float ocean=m.g;
 float lum=dot(alb,vec3(.2126,.7152,.0722));
 alb=mix(vec3(lum),alb,sat);
 vec3 soft=alb*vec3(.72,.86,1.02)+vec3(.004,.012,.024);
 alb=mix(alb,soft,ocean*osoft);
 if(osoft>.7) alb=mix(alb,vec3(.045,.10,.20),ocean*.45);
 lum=dot(alb,vec3(.2126,.7152,.0722));
 alb=mix(vec3(lum),alb,1.-.30*ocean);
   float arid=sstep(.06,.22,alb.r-alb.b)*(1.-ocean);
   alb=mix(alb,alb*vec3(1.02,.86,.64),arid*.55);
   float gex=max(alb.g-max(alb.r,alb.b),0.);
   alb.g-=gex*.35*(1.-ocean);
   vec3 oceanCol=mix(vec3(.012,.045,.105),vec3(.040,.145,.235),sstep(.01,.16,lum));
   alb=mix(alb,oceanCol,ocean*.72);
   lum=dot(alb,vec3(.2126,.7152,.0722));
   alb=mix(alb,sqrt(max(alb,0.))*.80,sstep(.42,.85,lum)*.65);
 vec2 sUV=vec2(sin(sunLon-lon),sunLat-lat); sUV/=max(length(sUV),.001);
 float lumSun=dot(texture(dayTex,vUv+sUV*vec2(.0018,-.0036)).rgb,vec3(.2126,.7152,.0722));
 float relief=clamp((lum-lumSun)*3.6,-.28,.28)*(1.-ocean); /* cmd90 terrain relief light */
 vec3 col;
 if(stage==0){ col=alb*1.18; }
 else{
   float diff=pow(clamp((dot(N,sunDir)+wrap)/(1.+wrap),0.,1.),1.25); /* cmd90 flatter disc */
   float hemi=.5+.5*N.y;
   vec3 amb=ambCol*(ambk+ambk*hemi);
   col=alb*(amb+sunCol*diff)*(1.+relief*dayF);
   col+=alb*pow(1.-clamp(N.z,0.,1.),2.0)*.10*dayF; /* cmd90 limb scatter fill */
   if(stage>=2){
     vec3 night=pow(alb,vec3(.72))*nightCol*1.08+alb*.030+vec3(.002,.004,.008);
     night=mix(night,vec3(.010,.022,.045)+alb*.018,ocean*.62); /* cmd80 night ocean deeper than land, coast reads */
     night+=(1.-ocean)*pow(alb,vec3(.6))*vec3(.018,.016,.010); /* cmd80 moonlit land lift */
     float nlum=dot(night,vec3(.2126,.7152,.0722)); night=mix(vec3(nlum)*vec3(.72,.84,1.18),night,.38); /* moonlit desat, not day-green */ /* gamma-lifted moonlit surface: coastline/detail survives */
     col=mix(night,col,dayF);
   }
   if(stage>=3){
     vec3 li=texture(lightTex,vUv).rgb;
     float ll=dot(li,vec3(.4,.45,.15));
     float hier=(pow(tanh(ll*1.45),1.6)*.80+sstep(.45,.92,ll)*.35)*lightK; /* point hierarchy, cores sparkle, halo suppressed in bake */
     vec3 lightCol=mix(vec3(1.,.72,.42),vec3(1.,.92,.78),sstep(.25,.85,ll)); /* cmd81 amber fringe to warm-white core */
     col+=lightCol*hier*(1.-sstep(-.08,.10,cosZ));
   }

   if(stage>=4){
     vec3 hv=sunDir+V;
     float n=clamp(dot(N,hv)/max(length(hv),.0001),0.,1.);
     float sheen=.68*pow(n,620.)+.135*pow(n,105.)+.028*pow(n,22.);
     col+=vec3(1.,.962,.90)*sheen*ocean*sstep(.0,.23,cosZ);
     float t=(cosZ+.03)/.13;
     col+=vec3(.042,.020,.010)*exp(-t*t)*(1.-ocean*.4);
   }
   if(stage>=5 && cosZ>0.){
     // Intersect the sun ray with the same moving low cloud shell.
     vec3 S=vec3(-cos(sunLat)*sin(sunLon),sin(sunLat),-cos(sunLat)*cos(sunLon));
     float t=.032256/(sqrt(cosZ*cosZ+.032256)+cosZ);
     vec3 p=normalize(normalize(vPos)+t*S);
     vec2 uv=vec2(atan(p.x,p.z)/6.2831853+cloudOff,.5-asin(clamp(p.y,-1.,1.))/3.14159265);
     float sh=sstep(.065,.60,textureLod(cloudTex,uv,1.65).r)*sstep(.015,.26,cosZ);
     col*=1.-vec3(.59,.53,.42)*sh;
   }
   if(stage>=6){
     float rim=pow(1.-mu,2.8);
     col+=vec3(.083,.265,.60)*rim*(.21+.79*sstep(-.35,.45,cosZ));
   }
 }
 col=max(col*(1.+contrast)+col*col*contrast*.6,0.);
 frag=vec4(lin2srgb(aces(col*expK*(1.-.15*dark))),1.);
}
`;

  function compile(gl, type, src) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, src);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      globeDiag.error = gl.getShaderInfoLog(shader);       gl.deleteShader(shader);
      return null;
    }
    return shader;
  }

  function sphereMesh(gl, seg, rings) {
    const pos = [], nor = [], uv = [], idx = [];
    for (let j = 0; j <= rings; j++) {
      const phi = j / rings * Math.PI;
      for (let i = 0; i <= seg; i++) {
        const th = i / seg * Math.PI * 2;
        const x = Math.sin(phi) * Math.sin(th), y = Math.cos(phi),
          z = Math.sin(phi) * Math.cos(th);
        pos.push(x, y, z); nor.push(x, y, z);
        /* cmd76: UNPACK_FLIP_Y_WEBGL=false, so v=0 samples the image
         * TOP row (north pole). j=0 is the north pole, hence v=j/rings.
         * The old 1-j/rings flipped every texture vertically:
         * Antarctica on top, Australia inverted, labels off-continent. */
        uv.push(i / seg, j / rings);
      }
    }
    for (let j = 0; j < rings; j++) for (let i = 0; i < seg; i++) {
      const a = j * (seg + 1) + i, b = a + seg + 1;
      idx.push(a, b, a + 1, b, b + 1, a + 1);
    }
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const buf = (loc, data, sz) => {
      const b = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, b);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, 0, 0);
    };
    buf(0, pos, 3); buf(1, nor, 3); buf(2, uv, 2);
    const ib = gl.createBuffer();
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ib);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint32Array(idx),
      gl.STATIC_DRAW);
    return { vao, count: idx.length };
  }

  function createRenderer(canvas) {
    if (canvas._globeRenderer) return canvas._globeRenderer;
    let gl = null;
    try {
      gl = canvas.getContext('webgl2',
        { alpha: true, antialias: true, premultipliedAlpha: true,
          preserveDrawingBuffer: false });
    } catch (err) { gl = null; globeDiag.error = 'ctx:' + err.message; }
    if (!gl) {
      globeDiag.renderer = 'cpu-no-webgl2';
      canvas._globeRenderer = { cpu: true };
      return canvas._globeRenderer;
    }
    const frag = compile(gl, gl.FRAGMENT_SHADER, FS);
    const vert = compile(gl, gl.VERTEX_SHADER, VS);
    const program = gl.createProgram();
    if (frag && vert) {
      gl.attachShader(program, vert);
      gl.attachShader(program, frag);
      gl.linkProgram(program);
    }
    if (!frag || !vert ||
        !gl.getProgramParameter(program, gl.LINK_STATUS)) {
      globeDiag.renderer = 'cpu-shader-link';
      globeDiag.error = (gl.getProgramInfoLog(program) || 'link').slice(0, 200);
      canvas._globeRenderer = { cpu: true };
      return canvas._globeRenderer;
    }
    globeDiag.renderer = 'webgl2';
    gl.useProgram(program);
    const mesh = sphereMesh(gl, 288, 144);
    const aniso = gl.getExtension('EXT_texture_filter_anisotropic');
    const maxAniso = aniso ? Math.min(16,
      gl.getParameter(aniso.MAX_TEXTURE_MAX_ANISOTROPY_EXT)) : 0;
    const mkTex = (unit, srgb, rgba) => {
      const t = gl.createTexture();
      gl.activeTexture(gl.TEXTURE0 + unit);
      gl.bindTexture(gl.TEXTURE_2D, t);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.REPEAT);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER,
        gl.LINEAR_MIPMAP_LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      if (aniso) gl.texParameterf(gl.TEXTURE_2D,
        aniso.TEXTURE_MAX_ANISOTROPY_EXT, maxAniso);
      gl.texImage2D(gl.TEXTURE_2D, 0, srgb ? gl.SRGB8_ALPHA8 : gl.RGBA8,
        1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(rgba));
      return t;
    };
    const uniforms = {};
    ['mvp', 'nm', 'dayTex', 'lightTex', 'matTex', 'cloudTex', 'stage',
     'sunDir', 'sunLat', 'sunLon', 'rot', 'cloudOff', 'shell',
     'dark'].forEach((n) => {
       uniforms[n] = gl.getUniformLocation(program, n);
     });
    canvas._globeRenderer = {
      gl, mesh, uniforms, checked: false,
      tex: mkTex(0, true, [120, 140, 170, 255]),
      nightTex: mkTex(1, false, [0, 0, 0, 255]),
      matTex: mkTex(2, false, [0, 0, 128, 255]),
      cloudTex: mkTex(3, false, [0, 0, 128, 255]),
      uploaded: false, nightUploaded: false, matUploaded: false,
      cloudUploaded: false,
    };
    return canvas._globeRenderer;
  }

  function uploadTexture(renderer, which) {
    const gl = renderer.gl;
    const conf = {
      day: [0, renderer.tex, texture, true, 'uploaded'],
      night: [1, renderer.nightTex, nightTexture, false, 'nightUploaded'],
      mat: [2, renderer.matTex, matTexture, false, 'matUploaded'],
      cloud: [3, renderer.cloudTex, cloudTexture, false, 'cloudUploaded'],
    }[which || 'day'];
    gl.activeTexture(gl.TEXTURE0 + conf[0]);
    gl.bindTexture(gl.TEXTURE_2D, conf[1]);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
    /* Full-resolution upload; only scales down below device limit. */
    const maxSize = gl.getParameter(gl.MAX_TEXTURE_SIZE);
    let source = conf[2].image;
    const srcW = source.naturalWidth || source.width;
    if (srcW > maxSize) {
      const scaled = document.createElement('canvas');
      scaled.width = maxSize;
      scaled.height = Math.round(maxSize *
        (source.naturalHeight || source.height) / srcW);
      scaled.getContext('2d').drawImage(source, 0, 0,
        scaled.width, scaled.height);
      source = scaled;
    }
    gl.texImage2D(gl.TEXTURE_2D, 0,
      conf[3] ? gl.SRGB8_ALPHA8 : gl.RGBA8, gl.RGBA, gl.UNSIGNED_BYTE,
      source);
    if (gl.getError() !== gl.NO_ERROR) throw new Error('texture-upload');
    gl.generateMipmap(gl.TEXTURE_2D);
    renderer[conf[4]] = true;
  }

  function mat4mul(a, b) {
    const o = new Float32Array(16);
    for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) {
      let s = 0;
      for (let k = 0; k < 4; k++) s += a[k * 4 + r] * b[c * 4 + k];
      o[c * 4 + r] = s;
    }
    return o;
  }
  const GLOBE_DIST = 4.85;
  function mvpFor(scale) {
    const f = 1 / Math.tan(13 * Math.PI / 180), near = 0.1, far = 20;
    const P = new Float32Array([f, 0, 0, 0, 0, f, 0, 0,
      0, 0, (far + near) / (near - far), -1,
      0, 0, 2 * far * near / (near - far), 0]);
    const T = new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0,
      0, 0, -GLOBE_DIST, 1]);
    const ct = Math.cos(state.tilt), st = Math.sin(state.tilt);
    const Rx = new Float32Array([1, 0, 0, 0, 0, ct, st, 0,
      0, -st, ct, 0, 0, 0, 0, 1]);
    /* cmd75: really rotate the mesh. Mesh vertex angle theta maps
     * to geographic lon theta-PI (uv.x=theta/2PI, u=0 at -180), so
     * Ry(-rot-PI) puts lon=rot at disc centre, matching label
     * projection and sun direction. Without this the continents
     * never moved while labels/terminator did. */
    const alpha = -state.rot - Math.PI;
    const ca = Math.cos(alpha), sa = Math.sin(alpha);
    const Ry = new Float32Array([ca, 0, -sa, 0, 0, 1, 0, 0,
      sa, 0, ca, 0, 0, 0, 0, 1]);
    const S = new Float32Array([scale, 0, 0, 0, 0, scale, 0, 0,
      0, 0, scale, 0, 0, 0, 0, 1]);
    return mat4mul(P, mat4mul(T, mat4mul(Rx, mat4mul(Ry, S))));
  }

  function drawWebGL(canvas, renderer) {
    const gl = renderer.gl, U = renderer.uniforms;
    if (texture.ready && !renderer.uploaded) uploadTexture(renderer);
    if (nightTexture.ready && !renderer.nightUploaded) {
      uploadTexture(renderer, 'night');
    }
    if (matTexture.ready && !renderer.matUploaded) {
      uploadTexture(renderer, 'mat');
    }
    if (cloudTexture.ready && !renderer.cloudUploaded) {
      uploadTexture(renderer, 'cloud');
    }
    gl.viewport(0, 0, canvas.width, canvas.height);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST);
    gl.disable(gl.BLEND);
    gl.bindVertexArray(renderer.mesh.vao);
    const sun = sunPosition();
    const dl = sun.lon - state.rot;
    const ct = Math.cos(state.tilt), st = Math.sin(state.tilt);
    const sy0 = Math.sin(sun.lat), sz0 = Math.cos(sun.lat) * Math.cos(dl);
    let sd = [Math.cos(sun.lat) * Math.sin(dl),
      sy0 * ct - sz0 * st, sy0 * st + sz0 * ct];
    const il = 1 / Math.hypot(sd[0], sd[1], sd[2]);
    sd = sd.map((v) => v * il);
    gl.uniform1i(U.dayTex, 0); gl.uniform1i(U.lightTex, 1);
    gl.uniform1i(U.matTex, 2); gl.uniform1i(U.cloudTex, 3);
    gl.uniform1i(U.stage, 7);

    gl.uniform3fv(U.sunDir, sd);
    gl.uniform1f(U.sunLat, sun.lat);
    gl.uniform1f(U.sunLon, sun.lon);
    gl.uniform1f(U.rot, state.rot);
    /* Clouds drift independently: one slow revolution per ~4 min. */
    gl.uniform1f(U.cloudOff, 0.03 + (Date.now() / 240000) % 1);
    gl.uniform1f(U.dark,
      document.documentElement.dataset.theme === 'dark' ? 1 : 0);
    const alpha = -state.rot - Math.PI;
    const ca = Math.cos(alpha), sa = Math.sin(alpha);
    gl.uniformMatrix3fv(U.nm, false, new Float32Array([
      ca, st * sa, -ct * sa,
      0, ct, st,
      sa, -st * ca, ct * ca]));
    const drawShell = (shell, scale) => {
      gl.uniform1f(U.shell, shell);
      gl.uniformMatrix4fv(U.mvp, false, mvpFor(scale));
      gl.drawElements(gl.TRIANGLES, renderer.mesh.count,
        gl.UNSIGNED_INT, 0);
    };
    drawShell(0, 1);
    /* Dual cloud shells: low core + high cirrus, spatial separation. */
    gl.enable(gl.BLEND);
    gl.enable(gl.CULL_FACE); gl.cullFace(gl.BACK);
    gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    gl.depthMask(false);
    drawShell(1, 1.016); /* cmd90 cloud parallax */
    drawShell(2, 1.028);
    // Render only the exposed back of the atmosphere shell.

    gl.cullFace(gl.FRONT);
    gl.enable(gl.CULL_FACE);
    drawShell(3, 1.045);
    gl.disable(gl.CULL_FACE);
    gl.depthMask(true);
    gl.disable(gl.BLEND);
    if (!renderer.checked) {
      renderer.checked = true;
      const pixel = new Uint8Array(4);
      gl.readPixels(canvas.width >> 1, canvas.height >> 1, 1, 1,
        gl.RGBA, gl.UNSIGNED_BYTE, pixel);
      if (pixel[3] === 0) throw new Error('blank-frame');
    }
  }

  /* ---------- CPU fallback renderer ----------
   * Only when WebGL is unavailable. Geometry that does not depend on
   * rotation is precomputed per size; rows outside the disc are
   * skipped except for the atmosphere glow band. */
  const cpuCache = { size: 0, geometry: null, image: null, canvas: null };
  function cpuGeometry(size) {
    if (cpuCache.size === size && cpuCache.geometry) {
      return cpuCache.geometry;
    }
    const count = size * size;
    const geo = {
      qx: new Float32Array(count), qy: new Float32Array(count),
      z: new Float32Array(count), shade: new Float32Array(count),
      fresnel: new Float32Array(count), glow: new Float32Array(count),
    };
    const D=GLOBE_DIST, scale=2*Math.tan(13*Math.PI/180)/size;
    for(let j=0;j<size;j++){
      const y=(size/2-j-.5)*scale;
      for(let i=0;i<size;i++){
        const x=(i+.5-size/2)*scale, idx=j*size+i;
        const r2=x*x+y*y, disc=1-(D*D-1)*r2;
        if(disc<0){
          const h=Math.min(1,(D*Math.sqrt(r2/(1+r2))-1)/.045);
          geo.glow[idx]=(1-h*h*(3-2*h))*Math.exp(-2*h);
          geo.z[idx]=-1;
        }else{
          const mu=Math.sqrt(disc), t=(D-mu)/(1+r2);
          geo.qx[idx]=t*x; geo.qy[idx]=t*y; geo.z[idx]=D-t;
          geo.shade[idx]=mu; geo.fresnel[idx]=(1-mu)**2.8;
        }
      }
    }
    cpuCache.size = size;
    cpuCache.geometry = geo;

    return geo;
  }

  function drawCPU(canvas) {
    const size = (state.dragging || state.coasting) ? 256 : 640; /* cmd82 less dotted aliasing */
    if (!cpuCache.canvas) cpuCache.canvas = document.createElement('canvas');
    const off = cpuCache.canvas;
    if (off.width !== size) { off.width = size; off.height = size; }
    const octx = off.getContext('2d');
    if (!cpuCache.image || cpuCache.image.width !== size) {
      cpuCache.image = octx.createImageData(size, size);
    }
    const px = cpuCache.image.data;
    let tex = null;
    if (texture.ready) {
      if (!texture.pixels) {
        const tc = document.createElement('canvas');
        tc.width = 4096; tc.height = 2048;
        const tctx = tc.getContext('2d');
        tctx.drawImage(texture.image, 0, 0, 4096, 2048);
        try {
          texture.pixels = tctx.getImageData(0, 0, 4096, 2048).data;
        } catch (err) { texture.pixels = null; }
      }
      tex = texture.pixels;
    }
    let matTex = null;
    if (matTexture.ready) {
      if (!matTexture.pixels) {
        const tc = document.createElement('canvas');
        tc.width = 2048; tc.height = 1024;
        const tctx = tc.getContext('2d');
        tctx.drawImage(matTexture.image, 0, 0, 2048, 1024);
        try {
          matTexture.pixels = tctx.getImageData(0, 0, 2048, 1024).data;
        } catch (err) { matTexture.pixels = null; }
      }
      matTex = matTexture.pixels;
    }
    let cloudTex = null;
    if (cloudTexture.ready) {
      if (!cloudTexture.pixels) {
        const tc = document.createElement('canvas');
        tc.width = 2048; tc.height = 1024;
        tc.getContext('2d').drawImage(cloudTexture.image, 0, 0, 2048, 1024);
        try { cloudTexture.pixels = tc.getContext('2d').getImageData(0, 0, 2048, 1024).data; }
        catch (err) { cloudTexture.pixels = null; }
      }
      cloudTex = cloudTexture.pixels;
    }
    let nightTex = null;
    if (nightTexture.ready) {
      if (!nightTexture.pixels) {
        const tc = document.createElement('canvas');
        tc.width = 2048; tc.height = 1024;
        const tctx = tc.getContext('2d');
        tctx.drawImage(nightTexture.image, 0, 0, 2048, 1024);
        try {
          nightTexture.pixels = tctx.getImageData(0, 0, 2048, 1024).data;
        } catch (err) { nightTexture.pixels = null; }
      }
      nightTex = nightTexture.pixels;
    }
    const sun = sunPosition();
    const sinSunLat = Math.sin(sun.lat), cosSunLat = Math.cos(sun.lat);
    const dark = document.documentElement.dataset.theme === 'dark' ? 1 : 0;
    const ct = Math.cos(state.tilt), st = Math.sin(state.tilt);
    const geo = cpuGeometry(size);
    const dl=sun.lon-state.rot, sz0=cosSunLat*Math.cos(dl);
    const sx=cosSunLat*Math.sin(dl), sy=sinSunLat*ct-sz0*st, sz=sinSunLat*st+sz0*ct;
      const sstep = (a, b2, x) => {
        const t = Math.max(0, Math.min(1, (x - a) / (b2 - a)));
        return t * t * (3 - 2 * t);
      };
    const offset=.53+(Date.now()/240000)%1+state.rot/(2*Math.PI);
    function cloudDistance(m){return .032256/(Math.sqrt(m*m+.032256)+m);}
    function sampleCloud(x,y,z){
      const u=(offset+Math.atan2(x,z*ct-y*st)/(2*Math.PI))*2048-.5;
      const v=Math.min(1023,Math.max(0,(.5-Math.asin(Math.min(1,Math.max(-1,(y*ct+z*st)/1.016)))/Math.PI)*1024-.5));
      const i=Math.floor(u), j=Math.floor(v), a=u-i, b=v-j;
      const left=(i&2047)*4, right=((i+1)&2047)*4, row=j*8192, next=Math.min(1023,j+1)*8192;
      return ((1-b)*(cloudTex[row+left]*(1-a)+cloudTex[row+right]*a)+b*(cloudTex[next+left]*(1-a)+cloudTex[next+right]*a))/255;
    }
    for (let idx = 0; idx < size * size; idx++) {
      const o = idx * 4;
      const z2 = geo.z[idx];
      if (z2 < 0) {
        px[o] = 78; px[o + 1] = 159; px[o + 2] = 247;
        px[o + 3] = geo.glow[idx] * (103 + 24 * dark);
        continue;
      }
      const qx = geo.qx[idx], qy = geo.qy[idx];
      const y = qy * ct + z2 * st;
      const z = -qy * st + z2 * ct;
      let r = 56, g = 107, b = 168, lr = 0, lg = 0, lb = 0;
      let cloudA = 0, oceanM = 0;
      const lat = Math.asin(Math.max(-1, Math.min(1, y)));
      const lon = state.rot + Math.atan2(qx, z);
      const u = ((lon / 6.2831853 + 0.5) % 1 + 1) % 1;
      const v = 0.5 - lat / Math.PI;
      if (tex) {
        const ti = (Math.min(2047, Math.max(0, (v * 2048) | 0)) * 4096 +
          Math.min(4095, (u * 4096) | 0)) * 4;
        r = tex[ti]; g = tex[ti + 1]; b = tex[ti + 2];
      }
      if (nightTex) {
        const ti = (Math.min(1023, Math.max(0, (v * 1024) | 0)) * 2048 +
          Math.min(2047, (u * 2048) | 0)) * 4;
        lr = nightTex[ti]; lg = nightTex[ti + 1]; lb = nightTex[ti + 2];
      }
      if (matTex) {
        const mi = (Math.min(1023, Math.max(0, (v * 1024) | 0)) * 2048 +
          Math.min(2047, (u * 2048) | 0)) * 4;
        cloudA = 0; /* cmd82: mat R is stale baked cloud, use cloudTex below */
        oceanM = matTex[mi + 1] / 255;
        const om = oceanM * 0.45;
        r += (r * 1.14 + 5 - r) * om;
        g += (g * 1.11 + 10 - g) * om;
        b += (b * 1.04 + 14 - b) * om;
      }
      const inv=1/Math.sqrt(1+GLOBE_DIST**2-2*GLOBE_DIST*z2);
      const vx=-qx*inv, vy=-qy*inv, vz=(GLOBE_DIST-z2)*inv;
      const cosZ=qx*sx+qy*sy+z2*sz;
      let shadowDens=0;
      if(cloudTex){
        const mu=geo.shade[idx];
        const t=cloudDistance(mu);
        const density=sampleCloud(qx+t*vx,qy+t*vy,z2+t*vz);
        cloudA=.68*(1-Math.exp(-2.6*Math.max(0,density-.025)))*sstep(.02,.32,mu)*(.42+.58*sstep(-.16,.20,cosZ));
        if(cosZ>0){
          const d=cloudDistance(cosZ);
          shadowDens=sampleCloud(qx+d*sx,qy+d*sy,z2+d*sz);
        }
      }
      const dayF = sstep(-0.16, 0.30, cosZ);
      const lightsF = 1 - sstep(-0.05, 0.16, cosZ);
      const luma = 0.213 * r + 0.715 * g + 0.072 * b;
      const dim = 1 - 0.15 * dark;
      const grade = (c) => Math.pow(Math.max(luma + (c - luma) * 0.86, 0) / 255,
        1.06) * 0.94 * 255;
      const gr = grade(r), gg = grade(g), gb = grade(b);
      const bright = (0.62 + 0.30 *
        Math.pow(Math.max(cosZ, 0), 0.55)) * dim;
      const hemi = (0.018 + 0.016 * Math.max(-1, Math.min(1, qy))) * dim;
      const band = Math.exp(-Math.pow((cosZ + 0.02) / 0.11, 2));
      const fres = geo.fresnel[idx] *
        (0.22 + 0.25 * dayF + 0.12 * dark) /* cmd94 atmo rim */ * dim;
      const warmAdd = lightsF * dim;
      const shadow = 1 - .34*sstep(.065,.60,shadowDens)*sstep(.015,.26,cosZ);
      const dayCloud = (185+48*Math.max(cosZ,0))*dim*dayF;
      const nightCloud = (1-dayF)*dim;
      const airR = (80+48*dayF+30*band)*fres;
      const airG = (118+50*dayF)*fres;
      const airB = (168+50*dayF-40*band)*fres;
      const ll = (lr * 0.40 + lg * 0.45 + lb * 0.15) / 255;
      const hier = Math.tanh(ll * 1.5) * 0.55 * 255;
      const hx = sx+vx, hy = sy+vy, hz = sz+vz;
      const ndh = Math.min(1,Math.max(0,(qx*hx+qy*hy+z2*hz)/Math.max(.0001,Math.sqrt(hx*hx+hy*hy+hz*hz))));
      const spec = oceanM*sstep(0,.23,cosZ)*(145*ndh**620+49*ndh**105+10*ndh**22)*dim;
      const surface = (1-cloudA)*shadow;
      const light = hier*warmAdd;
      px[o] = ((gr*(bright+hemi*.9)*dayF+(gr*.34+6)*nightCloud)+light+spec)*surface+(dayCloud*1+nightCloud*100)*cloudA+airR;
      px[o+1] = ((gg*(bright+hemi*.97)*dayF+(gg*.40+9)*nightCloud)+light*.87+spec*.96)*surface+(dayCloud*0.99+nightCloud*119)*cloudA+airG;
      px[o+2] = ((gb*(bright+hemi*1.05)*dayF+(gb*.52+14)*nightCloud)+light*.70+spec*.88)*surface+(dayCloud*0.96+nightCloud*150)*cloudA+airB;
      px[o + 3] = 255;
    }
    octx.putImageData(cpuCache.image, 0, 0);
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(off, 0, 0, canvas.width, canvas.height);
  }

  function replaceWithCPUCanvas(canvas) {
    if (canvas._globeCPU) return canvas;
    const next = document.createElement('canvas');
    next.id = canvas.id;
    next.width = canvas.width;
    next.height = canvas.height;
    next.className = canvas.className;
    next._globeCPU = true;
    next.dataset.globeBound = '1';
    if (canvas.parentNode) canvas.parentNode.replaceChild(next, canvas);
    state.canvas = next;
    return next;
  }

  /* ---------- sizing ---------- */
  function measure() {
    if (!state.box) return 0;
    if (!state.width) state.width = state.box.clientWidth;
    return state.width;
  }
  function sizeCanvas() {
    const width = measure();
    if (!width || !state.canvas) return;
    /* 2x supersampling: at DPR 1 the buffer used to equal CSS px
     * (620) with no MSAA -- jagged limb, soft texture. Render 2x
     * and let the compositor downscale; event-driven draws keep
     * the cost negligible on the 4060. Cap guards small GPUs. */
    const dpr = window.devicePixelRatio || 1;
    const scale = Math.min(1.5, Math.max(dpr, 1.5)) * (state.renderScale || 1);
    const want = Math.min(1240, Math.round(width * scale));
    if (Math.abs(state.canvas.width - want) > 2) {
      state.canvas.width = want;
      state.canvas.height = want;
      const renderer = state.canvas._globeRenderer;
      if (renderer && renderer.gl) renderer.checked = false;
    }
  }

  /* ---------- labels ---------- */
  function collectLabels() {
    state.labels = Array.from(state.box.querySelectorAll('.glb-tag'))
      .map((el) => ({
        el,
        lat: parseFloat(el.dataset.lat) * Math.PI / 180,
        lon: parseFloat(el.dataset.lon) * Math.PI / 180,
        id: el.dataset.glb,
        card: el.querySelector('.glb-card, .glb-cluster-mini'),
        dy: parseFloat(el.style.getPropertyValue('--dy')) || 0,
        leader: el.querySelector('.glb-leader'),
        dx: parseFloat(el.style.getPropertyValue('--dx')) || 0,
        px: null, py: null, opacity: null, scale: null,
        offset: null, pointerEvents: null, zIndex: null,
      }));
    const k = Math.min(1, state.width / 440).toFixed(3);
    const fk = Math.min(1, state.width / 472).toFixed(3);
    for (const label of state.labels) {
      label.el.style.setProperty('--glb-k', k);
      label.el.style.setProperty('--fk', fk);
    }
  }

  function projectLabels() {
    const width = measure();
    if (!width) return;
    if (!state.labels.length) collectLabels();
    const cx = width / 2, cy = width / 2;
    const perspF = 1 / (4.85 * Math.tan(13 * Math.PI / 180));
    const ct = Math.cos(state.tilt), st = Math.sin(state.tilt);
    const inset = width < 340 ? 70 : 96;
    const shift = Math.min(1, width / 440);
    for (const label of state.labels) {
      if (!label.el.style.transform || label.el.style.opacity === '') {
        label.px = label.py = label.opacity = label.scale = null;
        label.offset = label.pointerEvents = label.zIndex = null;
        label._appliedNudge = undefined;
      }
      const dl = label.lon - state.rot;
      const cosLat = Math.cos(label.lat);
      const x = cosLat * Math.sin(dl);
      const y = Math.sin(label.lat);
      const z = cosLat * Math.cos(dl);
      const y2 = y * ct - z * st;
      const z2 = y * st + z * ct;
      /* Integer pixels: resting labels stay pixel-aligned/sharp. */
      const px = Math.round(cx + x * perspF * width / 2 /
        (1 - z2 / 4.85));
      const py = Math.round(cy - y2 * perspF * width / 2 /
        (1 - z2 / 4.85));
      if (px !== label.px || py !== label.py) {
        label.px = px; label.py = py;
        label.el.style.transform =
          'translate3d(' + px + 'px,' + py + 'px,0)';
        if (width < 360) {
          label.el.style.setProperty('--center-x',
            Math.round(cx - px) + 'px');
          label.el.style.setProperty('--center-y',
            Math.round(cy - py) + 'px');
        }
        const zi = 2 + Math.round(z2 * 10);
        if (zi !== label.zIndex) {
          label.zIndex = zi;
          label.el.style.zIndex = String(zi);
        }
      }
      const opacity = Math.round(
        Math.min(1, Math.max(0,(z2 - 1/GLOBE_DIST) / .14)) * 20) / 20;
      if (opacity !== label.opacity) {
        label.opacity = opacity;
        label.el.style.opacity = String(opacity);
      }
      /* cmd102: no perspective scale on text cards -- fractional
       * scale resamples glyphs and reads as blur; opacity fade
       * alone carries the limb depth cue. */
      const scale = 1;
      if (scale !== label.scale) {
        label.scale = scale;
        label.el.style.setProperty('--gs', scale.toFixed(2));
      }
      /* Keep the card inside the stage near the limb. Applied via the
       * independent translate property so no custom-property write
       * invalidates the card subtree. */
      const offset = state.openId === label.id ? 0
        : Math.round(Math.max(inset - px,
            Math.min(width - inset - px, label.dx * shift)) / 4) * 4;
      if (offset !== label.offset) {
        label.offset = offset;
        if (label.card) label.card.style.translate = offset + 'px 0';
      }
      label._vis = opacity > 0.3 && state.openId !== label.id;
      label._ax = px + offset; label._ay = py + label.dy*shift;
      label._dy = label.dy*shift;
      const pe = opacity > 0.55 ? 'auto' : 'none';
      if (label.card && pe !== label.pointerEvents) {
        label.pointerEvents = pe;
        label.card.style.pointerEvents = pe;
      }
    }
  }

  /* Label collision avoidance: visible mini cards that would
   * overlap get a vertical nudge (leader line keeps the anchor
   * relationship clear). Quantized so resting labels stay put. */
  function avoidLabelCollisions() {
    const vis = state.labels.filter((l) => l._vis && l.card);
    for (const l of vis) l._nudge = 0;
    for (let i = 0; i < vis.length; i++) {
      for (let j = i + 1; j < vis.length; j++) {
        const a = vis[i], b = vis[j];
        if (Math.abs(a._ax - b._ax) < 155 &&
            Math.abs((a._ay + a._nudge) - (b._ay + b._nudge)) < 38) {
          b._nudge += (b._ay >= a._ay ? 40 : -40);
        }
      }
    }
    for (const l of vis) {
      if (l._nudge !== l._appliedNudge || l.offset !== l._lastOffset || l._dy !== l._lastDy) {
        l._lastOffset = l.offset; l._lastDy = l._dy;
        if(l.leader){
          const y=l._dy+l._nudge;
          l.leader.style.width='1px';
          l.leader.style.transform='rotate('+Math.atan2(y,l.offset)+'rad) scaleX('+Math.hypot(l.offset,y)+')';
        }
        l._appliedNudge = l._nudge;
        l.card.style.translate =
          (l.offset || 0) + 'px ' + l._nudge + 'px';
      }
    }
  }

  /* ---------- draw ---------- */
  function draw() {
    const t0 = performance.now();
    sizeCanvas();
    const canvas = state.canvas;
    if (!canvas) return;
    try {
      if (canvas._globeCPU) {
        drawCPU(canvas);
      } else {
        const renderer = createRenderer(canvas);
        if (renderer.cpu) drawCPU(replaceWithCPUCanvas(canvas));
        else drawWebGL(canvas, renderer);
      }
      state.canvas.dataset.globeMode = state.canvas._globeCPU ? 'cpu' : 'webgl';
    } catch (err) {
      globeDiag.error = String(err.message || err);
      if (canvas._globeCPU) throw err;
      globeDiag.renderer = 'cpu-error'; drawCPU(replaceWithCPUCanvas(canvas)); state.canvas.dataset.globeMode = 'cpu';
    }
    const lk = state.rot.toFixed(4)+'|'+state.tilt.toFixed(4)+'|'+measure();
    if (lk !== state.labelKey) { state.labelKey = lk; projectLabels(); avoidLabelCollisions(); }
    const ms = performance.now() - t0;
    state.drawMs = state.drawMs ? state.drawMs * 0.9 + ms * 0.1 : ms;
    state.frameCount = (state.frameCount || 0) + 1;
    if (state.frameCount % 90 === 0) {
      if (state.drawMs > 14 && (state.renderScale || 1) > 0.72) { state.renderScale = 0.72; state.drawnKey = null; }
      else if (state.drawMs < 6 && state.renderScale) { state.renderScale = 1; state.drawnKey = null; }
    }
  }

  /* ---------- interaction state ---------- */
  function setInteracting(on) {
    document.body.classList.toggle('globe-interacting', on);
  }
  const SETTLE_VEL = 0.0022;
  function isInteracting() { return state.dragging || state.coasting; }
  /* Interaction ends here and only here: ambient animation resumes,
   * CPU fallback redraws once at full resolution, and a deferred
   * fragment refresh runs in its own frame instead of stacking DOM
   * rebuild on the release/coast frames. */
  function settle(drawPending = true) {
    state.coasting = false;
    state.vel = 0;
    setInteracting(false);
    state.drawnKey = null;
    if (drawPending) scheduleFrame();
    if (state.deferredFragment) {
      const run = state.deferredFragment;
      state.deferredFragment = null;
      requestAnimationFrame(() => run());
    }
  }
  function applyOpen() {
    document.body.classList.toggle('glb-open', !!state.openId);
    if (!state.box) return;
    for (const el of state.box.querySelectorAll('.glb-tag')) {
      el.classList.toggle('open',
        !!state.openId && el.dataset.glb === state.openId);
    }
  }
  function setOpen(id) {
    state.openId = id; state.labelKey = null;
    if (!state.dragging && state.coasting) settle();
    state.vel = 0;
    applyOpen();
    scheduleFrame();
  }
  /* cmd101: full dismissal for goto jumps. Clearing openId alone is
   * not enough for the LA cluster: fan-on may be armed, and the
   * clicked poster row keeps focus, so :focus-within would keep
   * hover/fan states alive and the browser could scroll the focused
   * row back into view after gotoCard scrolls to the detail pane. */
  function closeGlobe() {
    clearTimeout(state.fanTimer);
    if (state.box) {
      for (const el of state.box.querySelectorAll('.fan-on'))
        el.classList.remove('fan-on');
      const ae = document.activeElement;
      if (ae && state.box.contains(ae) && ae.blur) ae.blur();
    }
    if (state.openId) setOpen(null);
    else applyOpen();
  }

  function bind(box, canvas) {
    state.box = box;
    state.canvas = canvas;
    state.width = 0;
    state.labelKey = null; state.labels = [];
    applyOpen();
    scheduleFrame();
    if (canvas.dataset.globeBound) return;
    canvas.dataset.globeBound = '1';

    box.addEventListener('click', (e) => {
      if (state.movedAfterDrag) return;
      const go = e.target.closest('[data-glb-goto]');
      if (go) { e.stopPropagation(); const mid = go.dataset.glbGoto; closeGlobe(); gotoCard(mid); return; }
      const close = e.target.closest('[data-glb-close]');
      if (close) { e.stopPropagation(); closeGlobe(); return; }
      const open = e.target.closest('[data-glb-open]');
      if (open) {
        e.stopPropagation();
        setOpen(state.openId === open.dataset.glbOpen
          ? null : open.dataset.glbOpen);
        return;
      }
      if (state.openId) setOpen(null);
    });
    box.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const go = e.target.closest('[data-glb-goto]');
      if (go) {
        e.preventDefault();
        const mid = go.dataset.glbGoto;
        closeGlobe(); gotoCard(mid);
        return;
      }
      const open = e.target.closest('[data-glb-open]');
      if (open) {
        e.preventDefault();
        setOpen(state.openId === open.dataset.glbOpen
          ? null : open.dataset.glbOpen);
      }
    });
    box.addEventListener('dragstart', (e) => e.preventDefault());

    /* Cluster fan: show on hover, hide after a grace period so the
     * cards and leader lines live and die together. */
    box.addEventListener('pointerover', (e) => {
      if (state.dragging) return;
      if (!e.target.closest('.glb-cluster-mini, .glb-fan2')) return;
      const cluster = box.querySelector('.glb-cluster');
      if (cluster && !cluster.classList.contains('open')) {
        clearTimeout(state.fanTimer);
        cluster.classList.add('fan-on');
      }
    });
    box.addEventListener('pointerout', (e) => {
      if (state.dragging) return;
      const cluster = box.querySelector('.glb-cluster');
      if (!cluster) return;
      if (e.relatedTarget && cluster.contains(e.relatedTarget)) return;
      clearTimeout(state.fanTimer);
      state.fanTimer = setTimeout(
        () => cluster.classList.remove('fan-on'), 260);
    });

    box.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || !e.isPrimary) return;
      if (e.target.closest(
        '[data-glb-goto],[data-glb-close],[data-glb-open]')) return;
      e.preventDefault();
      state.pointerId = e.pointerId;
      state.dragging = true;
      state.moved = 0;
      state.lastX = e.clientX;
      state.lastY = e.clientY;
      state.lastT = performance.now();
      state.vel = 0;
      box.classList.add('dragging');
      setInteracting(true);
      try { box.setPointerCapture(e.pointerId); } catch (err) {}
    });
    box.addEventListener('pointermove', (e) => {
      if (!state.dragging || state.pointerId !== e.pointerId) return;
      e.preventDefault();
      const now = performance.now();
      const dx = e.clientX - state.lastX;
      const dy = e.clientY - state.lastY;
      state.moved += Math.abs(dx) + Math.abs(dy);
      const dt = Math.max(now - state.lastT, 1);
      state.rot -= dx * 0.006;
      state.tilt = Math.max(-0.15,
        Math.min(0.85, state.tilt + dy * 0.003));
      const instant = -dx * 0.006 * (16.7 / dt);
      state.vel = Math.max(-0.09, Math.min(0.09,
        state.vel * 0.65 + instant * 0.35));
      state.lastX = e.clientX;
      state.lastY = e.clientY;
      state.lastT = now;
      scheduleFrame();
    });
    const endDrag = (e) => {
      if (!state.dragging || state.pointerId !== e.pointerId) return;
      if (e.type === 'pointercancel') state.vel = 0;
      state.dragging = false;
      state.pointerId = null;
      box.classList.remove('dragging');
      if (!motionOK() || performance.now() - state.lastT > 90) {
        state.vel = 0;
      }
      if (Math.abs(state.vel) >= SETTLE_VEL) {
        state.coasting = true;
        state.lastFrame = performance.now();
        scheduleFrame();
      } else {
        settle();
      }
      state.movedAfterDrag = state.moved > 7;
      setTimeout(() => { state.movedAfterDrag = false; }, 350);
    };
    box.addEventListener('lostpointercapture', endDrag);
    box.addEventListener('pointerup', endDrag);
    box.addEventListener('pointercancel', endDrag);

    if ('ResizeObserver' in window && !box._globeResizeObserver) {
      box._globeResizeObserver = new ResizeObserver((entries) => {
        var _w = Math.round(entries[0].contentRect.width);
        if (!_w || _w === state.width) return; /* cmd65: 隐藏零宽不作废已绘帧 */
        state.width = _w;
        state.labelKey = null; state.labels = [];
        state.drawnKey = null;
        scheduleFrame();
      });
      box._globeResizeObserver.observe(box);
    }
    if ('IntersectionObserver' in window && !state.visibilityObserver) {
      state.visibilityObserver = new IntersectionObserver((entries) => {
        state.visible = entries[0].isIntersecting;
        if (state.visible) scheduleFrame();
      });
      state.visibilityObserver.observe(box);
    }
  }

  /* ---------- frame scheduler ----------
   * Event-driven: no perpetual loop, no idle timer. A frame runs
   * only when scheduled by interaction or invalidation; coasting
   * reschedules itself until settle, then nothing is pending. */
  function scheduleFrame() {
    if (!state.raf) state.raf = requestAnimationFrame(frame);
  }
  function frame(ts) {
    state.raf = 0;
    if (!state.canvas || !state.canvas.isConnected) {
      const canvas = document.getElementById('glbCanvas');
      if (canvas) bind(canvas.parentNode, canvas);
    }
    if (!state.canvas) return;
    if (document.hidden || !state.visible) return; /* cmd65: 保留 drawnKey, 回来同 key 不重绘 */
    if (!state.dragging && !state.coasting && state.drawnKey &&
        typeof _viewSwitching === 'function' && _viewSwitching()) {
      setTimeout(scheduleFrame, 340); return; /* cmd65: 重绘等过渡结束 */
    }
    loadTexture();
    if (state.coasting) {
      if (!motionOK()) {
        settle(false);
      } else {
        /* Strong deceleration: tau ~315ms, clean short tail. */
        const steps = state.lastFrame
          ? Math.min(3, (ts - state.lastFrame) * 0.03) : 1;
        const decay = Math.pow(0.90, steps);
        state.rot += state.vel * (1 - decay) / 0.10;
        state.vel *= decay;
        if (Math.abs(state.vel) < SETTLE_VEL) settle(false);
        else scheduleFrame();
      }
    }
    state.lastFrame = ts || 0;
    const quality = (state.dragging || state.coasting) ? 0 : 1;
    const key = quality + '|' + state.rot.toFixed(4) + '|' + state.tilt.toFixed(4) + '|' +
      measure() + '|' + (texture.ready ? 1 : 0) +
      (nightTexture.ready ? 1 : 0) + (matTexture.ready ? 1 : 0) +
      (cloudTexture.ready ? 1 : 0) +
      '|' + Math.floor(Date.now() / (state.canvas._globeCPU ? 90 : 16)) + '|' +
      Math.floor(Date.now() / 60000) + '|' +
      document.documentElement.dataset.theme;
    if (key !== state.drawnKey) {
      state.drawnKey = key;
      draw();
    }
    /* cmd89 smooth cloud drift: continuous rAF while visible
     * (was 150ms tick = 6.7fps choppy). Stops when hidden/offscreen. */
    if (!document.hidden && state.visible && motionOK() &&
        state.canvas && state.canvas.isConnected) {
      if (!state.canvas._globeCPU || state.dragging || state.coasting) scheduleFrame();
      else if (!state.idleCPU) state.idleCPU=setTimeout(()=>{
        state.idleCPU=0;
        if(motionOK() && state.visible && !document.hidden) scheduleFrame();
      },95);
    }
  }

  function init() {
    const canvas = document.getElementById('glbCanvas');
    if (canvas) bind(canvas.parentNode, canvas);
    loadTexture();
    scheduleFrame();
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) scheduleFrame();
    });
    /* Terminator tracks real time: one redraw a minute while the
     * page is open, nothing between ticks. */
    if (!state.sunTimer) {
      state.sunTimer = setInterval(() => {
        state.drawnKey = null;
        scheduleFrame();
      }, 60000);
    }
    /* Cloud drift tick: only while the globe is on screen, the page
     * is visible and motion is on; a settled off-screen globe still
     * schedules nothing. */
    if (!state.cloudTimer) {
      state.cloudTimer = setInterval(() => {
        if (document.hidden || !state.visible || !motionOK() ||
            !state.canvas || !state.canvas.isConnected ||
            state.dragging || state.coasting) return;
        scheduleFrame();
      }, 1000); /* cmd89 watchdog only; rAF drives drift */
    }
    if (!state.domObserver && window.MutationObserver) {
      state.domObserver = new MutationObserver(() => {
        const current = document.getElementById('glbCanvas');
        if (current && current !== state.canvas) {
          bind(current.parentNode, current);
        }
      });
      state.domObserver.observe(document.body,
        { childList: true, subtree: true });
    }
  }

  return {
    init,
    applyOpen,
    close: closeGlobe,
    isDragging: () => state.dragging,
    isInteracting,
    stop: () => { if (!state.dragging) settle(); else state.vel = 0; },
    deferFragment: (run) => { state.deferredFragment = run; },
    stats: () => ({
      renderer: state.canvas && state.canvas._globeCPU ? 'CPU兜底'
        : 'WebGL2',
      canvas: state.canvas
        ? state.canvas.width + 'x' + state.canvas.height : '-',
      dpr: window.devicePixelRatio || 1,
      dragging: state.dragging,
      drawMs: state.drawMs,
    }),
    redraw: () => { state.drawnKey = null; scheduleFrame(); },
    invalidate: () => {
      state.labelKey = null; state.labels = [];
      state.width = 0;
      state.drawnKey = null;
      applyOpen();
      scheduleFrame();
    },
  };
})();
document.addEventListener('DOMContentLoaded', Globe.init);
document.addEventListener('DOMContentLoaded', function () {
  startGallery();
  if(!location.hash) state.view="overview";
  var sw = document.getElementById('autoSw'); if (sw) { sw.checked = state.auto; sw.addEventListener('change', function () { state.auto = sw.checked; save(); }); }

  applyTheme();
  applySelMachine();
  bindBento();
  /* gen7: 链接里的 #/视图 优先于存过的视图（显式导航胜过记忆）。 */
  try { var _hv = (typeof location !== 'undefined' && location.hash || '').replace(/^#\/?/, ''); if (VIEW_TITLES[_hv] || _hv === 'events' || _hv === 'logs' || _hv === 'briefing') state.view = _hv; } catch (e) {}
  setView(state.view);
  positionNavIndicators();
  /* cmd65: 空闲逐个预取未加载频道(相邻优先, trends 最大放最后), 首次切换不再等骨架;
     省流量/隐藏页不预取; 导航 hover/按下立即预取该频道。 */
  try {
    document.querySelectorAll('[data-nav]').forEach(function (b) {
      var go = function () { ensureView(b.dataset.nav); };
      b.addEventListener('pointerenter', go, { passive: true });
      b.addEventListener('pointerdown', go, { passive: true });
    });
    if (!(navigator.connection && navigator.connection.saveData)) {
      var _order = VIEWS.filter(function (x) { return x !== state.view && x !== 'trends'; });
      if (state.view !== 'trends') _order.push('trends');
      var _pi = 0;
      var _prefetchNext = function () {
        if (document.hidden || _viewSwitching()) { setTimeout(_prefetchNext, 2000); return; }
        while (_pi < _order.length && _loadedViews[_order[_pi]]) _pi++;
        if (_pi >= _order.length) return;
        var p = ensureView(_order[_pi++]);
        var again = function () { setTimeout(_prefetchNext, 1200); };
        if (p && p.then) p.then(again, again); else again();
      };
      if (window.requestIdleCallback) requestIdleCallback(_prefetchNext, { timeout: 4000 });
      else setTimeout(_prefetchNext, 2500);
    }
  } catch (e) {}
  window.addEventListener('resize', positionNavIndicators);
  /* gen7: 前进/后退改了 #/视图 就跟过去；Ctrl/⌘+K 聚焦全局搜索（Raycast 式命令入口，不改搜索本身）。 */
  try { if (typeof window !== 'undefined' && window.addEventListener) { window.addEventListener('hashchange', function () { try { var hv = (location.hash || '').replace(/^#\/?/, ''); if ((VIEW_TITLES[hv] || hv === 'events' || hv === 'logs' || hv === 'briefing') && hv !== state.view) setView(hv); } catch (e) {} }); } } catch (e) {}
  /* gen8: 按 / 同样聚焦全局搜索（Raycast 式）；输入框/文本域里打字时不触发。 */
  try { document.addEventListener('keydown', function (e) { if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) { var t = e.target; if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return; var gq = document.getElementById('gq'); if (gq) { e.preventDefault(); gq.focus(); if (gq.select) gq.select(); } } }); } catch (e) {}
  document.querySelectorAll('[data-f]').forEach(function (b) { b.classList.toggle('on', b.dataset.f === state.filter); });
  histDataFromDOM(); if (state.histRange !== '24h' || state.histMetric !== 'l' || state.histOverlay) histRender(state.histRange, state.histMetric);
  applyFeed(); applyEvFilter(); applyAccFilter(); applyDiagAbn(); applyWkSel(); applyTrendScale(); tick();
});


/* ===== cmd40 首页精美动画: reveal stagger / 数字计数 / 卡片倾斜高光 /
   hero 滚动视差 (只动首页, 动效开关优先) ===== */
(function homeFx(){
  var desk = document.getElementById('homeDesk');
  if (!desk) return;
  var counted = new WeakSet();
  function countUp(b){
    if (counted.has(b) || !motionOK()) return;
    var m = /^([\d.]+)(.*)$/.exec(b.textContent.trim());
    if (!m) return;
    counted.add(b);
    var end = parseFloat(m[1]), suf = m[2] || '', dec = (m[1].split('.')[1] || '').length;
    if (!isFinite(end) || end <= 0) return;
    var t0 = performance.now(), dur = motionDuration(1050);
    (function step(t){
      var p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 4);
      b.textContent = (end * e).toFixed(dec) + suf;
      if (p < 1) requestAnimationFrame(step); else b.textContent = m[1] + suf;
    })(t0);
  }
  var io = null;
  function scan(){
    var els = desk.querySelectorAll('.rv:not(.in)');
    if (!motionOK()) { els.forEach(function(el){ el.classList.add('in'); }); return; }
    desk.classList.add('home-anim');
    if (!('IntersectionObserver' in window)) {
      els.forEach(function(el){ el.classList.add('in'); });
      desk.querySelectorAll('.hf-num').forEach(countUp); return;
    }
    if (!io) io = new IntersectionObserver(function(entries){
      entries.forEach(function(en){
        if (!en.isIntersecting) return;
        io.unobserve(en.target);
        en.target.classList.add('in');
        var b = en.target.querySelector && en.target.querySelector('.hf-num');
        if (b) countUp(b);
      });
    }, {rootMargin:'0px 0px -6% 0px', threshold:.08});
    els.forEach(function(el){
      var r = el.getBoundingClientRect();
      if (r.top < innerHeight && r.bottom > 0 && desk.dataset.homeSeen) el.classList.add('in');
      else io.observe(el);
    });
    desk.dataset.homeSeen = '1';
  }
  scan();
  var scanQueued = false;
  new MutationObserver(function(muts){
    if (scanQueued) return;
    for (var i = 0; i < muts.length; i++) {
      /* cmd99 fallback: if a revealed .rv loses .in by any path, rescan
       * (scan re-adds .in instantly for in-viewport els once homeSeen). */
      if (muts[i].type === 'attributes' && muts[i].target.classList &&
          muts[i].target.classList.contains('rv') &&
          !muts[i].target.classList.contains('in')) {
        scanQueued = true;
        requestAnimationFrame(function(){ scanQueued = false; scan(); });
        return;
      }
      for (var j = 0; j < muts[i].addedNodes.length; j++) {
        if (muts[i].addedNodes[j].nodeType === 1) {
          scanQueued = true;
          requestAnimationFrame(function(){ scanQueued = false; scan(); });
          return;
        }
      }
    }
  }).observe(desk, {childList:true, subtree:true, attributes:true, attributeFilter:['class']});
  /* 卡片倾斜 + 高光跟随 (桌面 hover) */
  if (matchMedia('(hover:hover) and (pointer:fine)').matches) {
    var raf = 0, cur = null, rectCache = new WeakMap();
    desk.addEventListener('pointermove', function(e){
      if (Globe.isDragging()) return;
      var card = e.target.closest && e.target.closest(
        '.hf-shard,.hf-col,.hf-chip');
      if (!card || !motionOK()) return;
      var r = rectCache.get(card);
      if (!r) { r = card.getBoundingClientRect(); rectCache.set(card, r); }
      var px = (e.clientX - r.left) / r.width, py = (e.clientY - r.top) / r.height;
      cur = {card:card, px:px, py:py,
             rx:(0.5 - py) * 4.4, ry:(px - 0.5) * 5.6,
             stat:card.classList.contains('hf-chip')};
      if (!raf) raf = requestAnimationFrame(function(){
        raf = 0;
        if (!cur) return;
        cur.card.style.setProperty('--mx', (cur.px * 100) + '%');
        cur.card.style.setProperty('--my', (cur.py * 100) + '%');
        if (!cur.stat) cur.card.style.translate = '0 -3px';
      });
    });
    desk.addEventListener('pointerout', function(e){
      var card = e.target.closest && e.target.closest(
        '.hf-shard,.hf-col,.hf-chip');
      if (!card || card.contains(e.relatedTarget)) return;
      rectCache.delete(card);
      if (cur && cur.card === card) cur = null;
      if (motionOK() && card.animate) {
        card.style.translate = '';
        card.animate([{translate:'0 -3px'},
          {translate:'0 1px', offset:.55},
          {translate:'0 0'}],
          {duration:motionDuration(520), easing:'cubic-bezier(.34,1.4,.64,1)'});
      } else card.style.translate = '';
    });
  }
  /* cmd111 姐妹互动: 点小肥鱼蹦跳+爱心迸发; 鼠标视差只动图片层
     独立 translate(整数像素), 与 CSS transform 动画叠加, 文字不动 */
  desk.addEventListener('click', function(e){
    var img = e.target.closest && e.target.closest('.hf-chibi,.hf-sticker');
    if (!img || !motionOK() || !img.animate) return;
    img.animate([
      {transform:'translateY(0) rotate(0deg) scale(1,1)'},
      {transform:'translateY(-34px) rotate(-5deg) scale(.96,1.06)', offset:.38},
      {transform:'translateY(0) rotate(3deg) scale(1.07,.92)', offset:.68},
      {transform:'translateY(-12px) rotate(-2deg) scale(.99,1.02)', offset:.84},
      {transform:'translateY(0) rotate(0deg) scale(1,1)'}],
      {duration:motionDuration(760), easing:'cubic-bezier(.34,1.3,.64,1)'});
    var host = img.parentElement;
    if (!host) return;
    var hr = host.getBoundingClientRect();
    ['♥','✦','♥'].forEach(function(ch, i){
      var s = document.createElement('span');
      s.className = 'hf-burst'; s.textContent = ch;
      s.style.left = Math.round(e.clientX - hr.left) + 'px';
      s.style.top = Math.round(e.clientY - hr.top) + 'px';
      s.style.setProperty('--bx', ((i - 1) * 34) + 'px');
      if (i === 1) s.style.color = '#d9a441';
      host.appendChild(s);
      setTimeout(function(){ s.remove(); }, 1000);
    });
  });
  if (matchMedia('(hover:hover) and (pointer:fine)').matches) {
    var praf = 0, pmx = 0, pmy = 0;
    desk.addEventListener('pointermove', function(e){
      if (!motionOK()) return;
      pmx = e.clientX / Math.max(1, innerWidth) - .5;
      pmy = e.clientY / Math.max(1, innerHeight) - .5;
      if (praf) return;
      praf = requestAnimationFrame(function(){
        praf = 0;
        var layers = [['.hf-chibi', 14, 8], ['.hf-sticker', -11, 7],
                      ['.hf-maid', 6, 4]];
        layers.forEach(function(L){
          var el = desk.querySelector(L[0]);
          if (el) el.style.translate =
            Math.round(pmx * L[1]) + 'px ' + Math.round(pmy * L[2]) + 'px';
        });
      });
    }, {passive:true});
    desk.addEventListener('pointerleave', function(){
      desk.querySelectorAll('.hf-chibi,.hf-sticker,.hf-maid')
        .forEach(function(el){ el.style.translate = ''; });
    });
  }
  /* hero 滚动视差 */
  var scene = desk.querySelector('.hf-water');
  var land = scene && scene.querySelector('.hf-wall');
  var insc = scene && scene.querySelector('.hf-big');
  var sraf = 0, sceneH = scene ? scene.offsetHeight : 0;
  addEventListener('resize', function(){ sceneH = scene ? scene.offsetHeight : 0; }, {passive:true});
  function parallax(){
    sraf = 0;
    if (!motionOK() || !scene) return;
    var y = window.scrollY, h = sceneH || 1;
    if (y > h * 1.4) return;
    if (land) land.style.translate = '0 ' + Math.round(y * 0.22) + 'px';
    if (insc) {
      insc.style.translate = '0 ' + Math.round(y * -0.07) + 'px';
      insc.style.opacity = String(Math.max(0, 1 - y / (h * 0.92)));
    }
  }
  addEventListener('scroll', function(){
    if (!sraf) sraf = requestAnimationFrame(parallax);
  }, {passive:true});
})();


/* Perf probe: open the panel with ?perf=1 to read real frame numbers
 * on the owner's machine (fps, frame avg/p95/max, long tasks, globe
 * renderer/draw cost). Inert without the parameter. */
(function perfProbe() {
  if (!new URLSearchParams(location.search).has('perf')) return;
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;left:12px;bottom:12px;z-index:9999;' +
    'background:rgba(20,16,10,.88);color:#f3e7d8;font:12px/1.7 monospace;' +
    'padding:10px 14px;border-radius:12px;pointer-events:none;' +
    'white-space:pre';
  document.body.appendChild(box);
  const deltas = [];
  let last = performance.now(), longCount = 0, longMax = 0, longTotal = 0;
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        longCount++;
        longTotal += e.duration;
        if (e.duration > longMax) longMax = e.duration;
      }
    }).observe({ entryTypes: ['longtask'] });
  } catch (err) {}
  function frame(now) {
    deltas.push(now - last);
    last = now;
    if (deltas.length > 240) deltas.shift();
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
  setInterval(() => {
    if (deltas.length < 10) return;
    const sorted = deltas.slice().sort((a, b) => a - b);
    const avg = deltas.reduce((a, b) => a + b, 0) / deltas.length;
    const p95 = sorted[Math.floor(sorted.length * 0.95)];
    const max = sorted[sorted.length - 1];
    const g = Globe.stats();
    box.textContent =
      'FPS ' + (1000 / avg).toFixed(0) +
      '  帧 avg ' + avg.toFixed(1) + 'ms p95 ' + p95.toFixed(1) +
      ' max ' + max.toFixed(0) + '\n' +
      '长任务 ' + longCount + ' 次 max ' + longMax.toFixed(0) +
      'ms 累计 ' + longTotal.toFixed(0) + 'ms\n' +
      '地球 ' + g.renderer + ' canvas ' + g.canvas + ' dpr ' + g.dpr +
      ' draw ' + g.drawMs.toFixed(2) + 'ms' +
      (g.dragging ? '  [拖动中]' : '') + '\n' +
      '动效 motion-on=' + document.documentElement.classList.contains('motion-on') +
      ' reduced=' + matchMedia('(prefers-reduced-motion: reduce)').matches +
      ' 果冻=' + (document.querySelector('.mast .nav-ind')||{}).style?.transform;
  }, 500);
})();

// Only inline HTML handlers cross the client boundary.
window.__panelMain=true;
Object.assign(window, {
  setView, toggleTheme, doRefresh, gotoAlerts, gotoCard, selectMachine,
  gotoActivityLogs, gotoMachineEvents, setTrendScale, trendRankJump,
  applyGSearch, gJump, gClear, gsearchKey, setDynFilter, setEvFilter,
  ackAlert, unackAlert, svcRestart, setAccDoor, setAccUa, applyAccFilter,
  applyFeed, pollFeed, sendMsg, setTo, setFilter, feedWaitJump, setWkSel,
  copyDiag, diagDownload, toggleDiagAbn, exportData, histExport,
  setHistMetric, setHistRange, setHistOverlay
});
const rootElement = document.documentElement;
function closeMenu() {
  rootElement.classList.remove('menu-open');
  document.getElementById('menuKey').setAttribute('aria-expanded','false');
}
function startGallery() {
  if ('scrollRestoration' in history) history.scrollRestoration='manual';
  if (!location.hash || location.hash==='#/overview') state.perView.overview=0;
  const menu = document.getElementById('menuKey');
  const mast = document.querySelector('.mast');
  menu.onclick = () => {
    rootElement.style.setProperty('--depth-origin',scrollY+'px');
    const open=rootElement.classList.toggle('menu-open');
    menu.setAttribute('aria-expanded', String(open));
    if(open) document.querySelector('.iconrail .on')?.focus({preventScroll:true});
  };
  document.addEventListener('pointerdown',e=>{if(!mast.contains(e.target)) closeMenu()});
  document.addEventListener('keydown', e=>{
    if (e.key==='Escape') {
      if(rootElement.classList.contains('menu-open')) menu.focus();
      closeMenu();
    }
  });
  mast.addEventListener('focusout', e=>{ if(e.relatedTarget && !mast.contains(e.relatedTarget))closeMenu(); });
  const _eh=document.getElementById('enterHome');
  if(_eh)_eh.onclick=()=>{
    document.getElementById('homeDesk').scrollIntoView({behavior: !motionOK()?'instant':'smooth'});};
  const tint=()=>mast.classList.toggle('over-paper',window.scrollY>28);
  tint();window.addEventListener('scroll',tint,{passive:true});
  motionPreference.addEventListener('change',()=>{cancelViewAnims();Globe.stop()});
  if ('IntersectionObserver' in window) {
    const seen=new WeakSet();
    const observer=new IntersectionObserver(entries=>{
      let delay=0;
      for(const {target,isIntersecting} of entries){
        if(!isIntersecting)continue;
        observer.unobserve(target);
        if(!motionOK() || !target.animate || window.scrollY<24)continue;
        target.animate([{opacity:0,transform:'translateY(20px)'},{opacity:1,transform:'translateY(0)'}],
          {duration:720,easing:deceleration,delay:Math.min(delay,160),fill:'backwards'});
        delay+=65;
      }
    },{rootMargin:'0px 0px -4% 0px'});
    const scan=()=>document.querySelectorAll('.hf-mag,.hf-cols,.view>.evidence,.dl-section,.tsec,.trend-pair').forEach(el=>{
      if(!seen.has(el)){seen.add(el);observer.observe(el)}
    });
    scan();
    new MutationObserver(scan).observe(document.getElementById('viewRoot'),{childList:true,subtree:true});
  }
  // Native scrolling site-wide (cmd104): the former water-scene wheel glide
  // fought native scroll at the water/magazine boundary and felt stuck.
}


/* cmd118 十件套适配: cmdk / NumberFlow / Floating UI / TanStack Table */
(function uiKit118(){
  /* cmdk: Ctrl+K 命令面板 (频道+动作, 模糊过滤, 键盘全程) */
  var mask=null,items=[],sel=0;
  function collect(){
    items=[];
    document.querySelectorAll('[data-nav]').forEach(function(b){
      items.push({label:b.textContent.trim().replace(/\s+/g,' '),hint:'去看看',run:function(){setView(b.dataset.nav);}});
    });
    items.push({label:'刷新数据',hint:'动作',run:function(){doRefresh(true);}});
    items.push({label:'切换深浅配色',hint:'动作',run:function(){toggleTheme();}});
    items.push({label:'回到顶部',hint:'动作',run:function(){scrollTo({top:0,behavior:'smooth'});}});
    if(!GUEST) items.push({label:'搜索留言和事件',hint:'动作',run:function(){var q=document.getElementById('gq');if(q){q.focus();q.select();}}});
  }
  function render(q){
    var list=mask.querySelector('.cmdk-list');list.innerHTML='';
    var hits=items.filter(function(it){return !q||it.label.toLowerCase().indexOf(q.toLowerCase())>=0;});
    sel=Math.min(sel,Math.max(0,hits.length-1));
    if(!hits.length){list.innerHTML='<div class="cmdk-empty">没找到，换个词试试</div>';return hits;}
    hits.forEach(function(it,i){
      var b=document.createElement('button');b.type='button';b.className='cmdk-item'+(i===sel?' on':'');
      b.innerHTML='<span></span><small></small>';b.firstChild.textContent=it.label;b.lastChild.textContent=it.hint;
      b.onmouseenter=function(){sel=i;render(q);};
      b.onclick=function(){close();it.run();};list.appendChild(b);
    });return hits;
  }
  function close(){if(mask){mask.remove();mask=null;}}
  function open(){
    if(mask){close();return;} collect();sel=0;
    mask=document.createElement('div');mask.className='cmdk-mask';mask.setAttribute('role','dialog');mask.setAttribute('aria-label','命令面板');
    mask.innerHTML='<div class="cmdk"><input placeholder="想去哪，或者想做什么…" aria-label="命令搜索"><div class="cmdk-list"></div></div>';
    document.body.appendChild(mask);
    var inp=mask.querySelector('input');render('');inp.focus();
    inp.oninput=function(){sel=0;render(inp.value.trim());};
    mask.onpointerdown=function(e){if(e.target===mask)close();};
    inp.onkeydown=function(e){
      var hits=render(inp.value.trim());
      if(e.key==='ArrowDown'){e.preventDefault();sel=Math.min(sel+1,hits.length-1);render(inp.value.trim());}
      else if(e.key==='ArrowUp'){e.preventDefault();sel=Math.max(sel-1,0);render(inp.value.trim());}
      else if(e.key==='Enter'&&hits[sel]){e.preventDefault();var it=hits[sel];close();it.run();}
      else if(e.key==='Escape'){close();}
    };
  }
  document.addEventListener('keydown',function(e){
    if((e.ctrlKey||e.metaKey)&&(e.key==='k'||e.key==='K')){e.preventDefault();e.stopPropagation();open();}
  },true);
  /* Floating UI: 悬浮提示 flip/shift 防溢出 */
  var tip=document.createElement('div');tip.className='float-tip';tip.setAttribute('role','tooltip');document.body.appendChild(tip);
  function showTip(el){
    if(el.hasAttribute('title')){el.setAttribute('data-tip',el.getAttribute('title'));el.removeAttribute('title');}
    var t=el.getAttribute('data-tip')||el.getAttribute('aria-label');if(!t)return;
    tip.textContent=t;tip.classList.add('on');
    var r=el.getBoundingClientRect(),tw=tip.offsetWidth,th=tip.offsetHeight;
    var x=Math.round(Math.min(Math.max(8,r.left+r.width/2-tw/2),innerWidth-tw-8));
    var y=Math.round(r.top-th-8);if(y<8)y=Math.round(r.bottom+8);
    tip.style.left=x+'px';tip.style.top=y+'px';
  }
  function hideTip(){tip.classList.remove('on');}
  document.addEventListener('pointerover',function(e){
    var el=e.target.closest&&e.target.closest('.iconbtn,#freshPill,[data-tip]');
    if(el)showTip(el);else hideTip();
  },{passive:true});
  document.addEventListener('focusin',function(e){
    var el=e.target.closest&&e.target.closest('.iconbtn,#freshPill,[data-tip]');if(el)showTip(el);
  });
  document.addEventListener('focusout',hideTip);
  addEventListener('scroll',hideTip,{passive:true,capture:true});
  addEventListener('wheel',hideTip,{passive:true,capture:true});
  document.addEventListener('pointerdown',hideTip,true);
  /* NumberFlow: 指标数字变化时整数步进滚动, 不糊字 */
  var prev=new WeakMap();
  function numOf(t){var m=String(t).replace(/,/g,'').match(/-?\d+(\.\d+)?/);return m?parseFloat(m[0]):null;}
  function flow(el,from,to,suffix){
    if(from===null||to===null||from===to)return;
    var dec=(String(to).split('.')[1]||'').length,t0=performance.now(),dur=520;
    el.classList.add('num-flow');
    (function step(now){
      var k=Math.min(1,(now-t0)/dur),e=1-Math.pow(1-k,3),v=from+(to-from)*e;
      el.textContent=v.toFixed(dec)+suffix;
      if(k<1&&el.isConnected)requestAnimationFrame(step);else el.textContent=to.toFixed(dec)+suffix;
    })(t0);
  }
  var root=document.getElementById('viewRoot');
  if(root&&window.MutationObserver){
    new MutationObserver(function(muts){
      muts.forEach(function(m){
        var el=m.target.parentElement;if(!el)return;
        if(!el.matches('.cmd-stat strong,.stat b,.metric b,.hstat b,.btile b,.tile b'))return;
        var now=numOf(el.textContent),old=prev.has(el)?prev.get(el):numOf(m.oldValue||'');
        var suf=el.textContent.replace(/[\d.,-]/g,'').trim();
        prev.set(el,now);if(old!==null&&now!==null&&old!==now)flow(el,old,now,suf?' '+suf:'');
      });
    }).observe(root,{characterData:true,subtree:true,characterDataOldValue:true});
  }
  /* TanStack Table: 表头点击排序 (数字/文本, aria-sort) */
  document.addEventListener('click',function(e){
    var th=e.target.closest&&e.target.closest('th');if(!th)return;
    var table=th.closest('table'),tbody=table&&table.tBodies[0];if(!tbody)return;
    var idx=Array.prototype.indexOf.call(th.parentNode.children,th);
    var dir=th.getAttribute('aria-sort')==='ascending'?-1:1;
    table.querySelectorAll('th').forEach(function(h){h.removeAttribute('aria-sort');h.dataset.sortable='1';});
    th.setAttribute('aria-sort',dir>0?'ascending':'descending');
    Array.prototype.slice.call(tbody.rows).sort(function(a,b){
      var x=a.cells[idx]?a.cells[idx].textContent.trim():'',y=b.cells[idx]?b.cells[idx].textContent.trim():'';
      var nx=numOf(x),ny=numOf(y);
      return dir*((nx!==null&&ny!==null)?nx-ny:x.localeCompare(y,'zh'));
    }).forEach(function(r){tbody.appendChild(r);});
  });
  /* Sonner: 悬停暂停自动消失 */
  document.addEventListener('pointerover',function(e){
    var it=e.target.closest&&e.target.closest('.sonner-item');if(it)it.dataset.hover='1';
  },{passive:true});
})();

})();
"""



NAV_HOME = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="8" height="8" rx="2"/><rect x="13" y="3" width="8" height="8" rx="2"/><rect x="3" y="13" width="8" height="8" rx="2"/><rect x="13" y="13" width="8" height="8" rx="2"/></svg>'
NAV_NODE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><circle cx="7.5" cy="7.5" r="1" fill="currentColor"/><circle cx="7.5" cy="16.5" r="1" fill="currentColor"/></svg>'
NAV_CHAT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 12a8 8 0 0 1-8 8H4l2.3-2.9A8 8 0 1 1 21 12Z"/></svg>'
NAV_TASK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8.5 8.5h7M8.5 12.5h7M8.5 16.5h4"/></svg>'
NAV_TREND = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 17l5-6 4 3 6-8"/><path d="M18 6h3v3"/></svg>'
NAV_BRIEF = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9h10M7 13h10M7 17h6"/></svg>'
NAV_EVENT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3l10 18H2L12 3Z"/><path d="M12 10v4M12 17.5v.5"/></svg>'
NAV_LOG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r="1.2" fill="currentColor"/><circle cx="4.5" cy="12" r="1.2" fill="currentColor"/><circle cx="4.5" cy="18" r="1.2" fill="currentColor"/></svg>'
NAV_FILES = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/></svg>'
# navhead2: 碟形线描已拆除——与机架插画同类问题：装饰性线稿读着像没加载
# 出来的占位，侧栏留白改由状态卡上移消化，不再靠插画填。

# ---------------------------------------------------------------- shell1: 视图渲染
# 渲染按视图拆分：每个 view_*_html 只组装自己视图的区域（region-* 的 id 与
# /panel/frag 的键一一对应，服务端行为不动）；render_page 只拼 App Shell。
# 总览不再是长滚动页——Bento 驾驶舱六格（状态 / 机器 / 趋势 / 出口质量 /
# 事件 / 待办），点格子跳对应视图；机器 / 趋势 / 事件三视图本趟迁入，
# 简报 / 日志 / 传话筒 / 任务先入新壳、视觉重做在第 2 趟。
def _bento_machines(d):
    rows = []
    for _mid, name, dot, oneline, _open, _body in machine_status(d):
        # machines5: 标题/副行重排——机器名独占一行（.bm-top），状态文本逐字
        # 不变改放副行 .bm-sub；一行式时右侧长状态会把名字挤到只剩几个像素。
        rows.append(f'<div class="bm-row"><div class="bm-top"><span class="dot {dot}"></span><span class="cname">{_esc(name)}</span></div><div class="bm-sub">{_esc(oneline)}</div></div>')
    return ('<div class="bt-h"><h3>五台机器</h3><span class="go">查看全部 ›</span></div>' + "".join(rows))


def _quality_baselines(d):
    """qualjudge1: per-target usual latency = median of the history
    samples' q values over the last 24h. Fewer than 12 samples for a
    target -> no baseline (None), never a guessed judgement."""
    now = _epoch(d.get("generated_at"))
    hist = d.get("history")
    if not now or not isinstance(hist, list):
        return {}
    vals = {name: [] for name in _QUALITY_ORDER}
    for s in hist:
        if not isinstance(s, dict):
            continue
        ts = _epoch(s.get("ts"))
        if ts < now - 86400 or ts > now:
            continue
        qq = s.get("q")
        if not isinstance(qq, dict):
            continue
        for name in _QUALITY_ORDER:
            v = _num(qq.get(name))
            if v is not None and v > 0:
                vals[name].append(v)
    out = {}
    for name, vs in vals.items():
        if len(vs) >= 12:
            vs.sort()
            out[name] = vs[len(vs) // 2] if len(vs) % 2 else (vs[len(vs) // 2 - 1] + vs[len(vs) // 2]) / 2
    return out


def _quality_judge(ms, base):
    """(judgement sentence, css class, ratio) of a current latency vs
    its usual median. Thresholds are wide on purpose: probe jitter is
    tens of ms, so only a real slowdown should read as one."""
    if ms is None or not base:
        return None, "", None
    r = ms / base
    if r <= 0.8:
        return "比平常快", "", r
    if r <= 1.25:
        return "与平常差不多", "", r
    if r <= 1.75:
        return "比平常慢一些", "qj-slow", r
    if r <= 2.5:
        return "明显比平常慢", "qj-slow", r
    return "比平常慢很多", "qj-slow", r


def _bento_quality(d):
    q = _quality(d)
    ex = d.get("exit") if isinstance(d.get("exit"), dict) else {}
    pi = ex.get("ping_internal") if isinstance(ex.get("ping_internal"), dict) else {}
    if not q:
        inner = '<div class="bt-empty">出口质量暂无探测（出口机掉线或探测未出数）。</div>'
    else:
        labels = _QUALITY_LABELS
        bases = _quality_baselines(d)
        cells = []
        down, slow, judged = [], [], 0
        for name in _QUALITY_ORDER:
            v = q.get(name)
            if not isinstance(v, dict):
                continue
            val = f'{v["ms"]:.0f} <small>ms</small>' if v.get("ms") is not None else ('通' if v.get("ok") else '不通')
            judge, cls, ratio = _quality_judge(v.get("ms"), bases.get(name))
            if not v.get("ok"):
                down.append(labels[name])
                judge, cls = "不通", "qj-down"
            elif ratio is not None and ratio > 1.25:
                slow.append((labels[name], judge))
            sub = ""
            if judge:
                judged += 1
                sub = judge
                if bases.get(name):
                    sub += f' · 平常约 {bases[name]:.0f} ms'
                sub = f'<div class="qj {cls}">{sub}</div>'
            cells.append(f'<div class="bq-cell"><div class="qn">{labels[name]}</div><div class="qv">{val}</div>{sub}</div>')
        if not cells:
            inner = '<div class="bt-empty">出口质量暂无探测。</div>'
        else:
            if down:
                verdict = "、".join(down) + " 不通，其余目标见下（平常基线为近 24 小时中位）。"
            elif slow:
                verdict = "都通，但 " + "、".join(n + " " + j for n, j in slow) + "（对比近 24 小时平常中位）。"
            elif judged:
                verdict = "四个目标都通，与近 24 小时平常差不多。"
            else:
                verdict = "四个目标都通（历史样本不足，暂无平常基线对比）。"
            inner = (f'<div class="bq-verdict">{verdict}</div>'
                     '<div class="bq-grid">' + "".join(cells) + '</div>')
    note = f'出口机内网延迟 {pi["ms"]} ms' if pi.get("ms") is not None else '出口机内网延迟未知'
    return ('<div class="bt-h"><h3>出口质量</h3><span class="go">看趋势 ›</span></div>' + inner
            + f'<div class="bq-note">{note}</div>')



def _load_judge(cur, cores):
    """loadjudge1: (sentence, css class, share) judging load1 against core
    count. load1 ~= runnable tasks; share = cur/cores. No cores -> no guess."""
    if cur is None or not cores or cores <= 0:
        return None, "", None
    r = cur / cores
    if r < 0.10:
        return "很空闲", "", r
    if r < 0.35:
        return "挺轻松", "", r
    if r < 0.70:
        return "有点忙，但还扛得住", "", r
    if r < 1.0:
        return "接近满载", "lv-busy", r
    return "已超过核数，任务开始排队", "lv-over", r


def _load_verdict(cur, peak, d):
    """Verdict line + foot suffix for the key-trend tile. Cores come from
    live entry stats (d.entry.cpu); missing -> say so, never invent."""
    entry = d.get("entry") if isinstance(d.get("entry"), dict) else {}
    cores = _num(entry.get("cpu"))
    cores = int(cores) if cores and cores > 0 else None
    word, cls, share = _load_judge(cur, cores)
    if not word:
        return ('<div class="bt-load-verdict">入口机核数没采到，忙不忙暂不判断（只看曲线与极值）。</div>', "")
    pct = round(share * 100)
    share_s = "不到一成" if share < 0.10 else f"约占 {pct}%"
    verdict = f'<div class="bt-load-verdict {cls}">{word} — 入口机 {cores} 核，当前负载{share_s}。</div>'
    peak_share = peak / cores if peak is not None else None
    foot = ""
    if peak_share is not None:
        foot = (" · 过去 24 小时最高也" + ("不到一成" if peak_share < 0.10
                else f"约占 {round(peak_share * 100)}%"))
    return verdict, foot


def _bento_trend(d):
    head = '<div class="bt-h"><h3>关键趋势 · 入口机负载 24 小时</h3><span class="go">看趋势 ›</span></div>'
    now = _epoch(d.get("generated_at"))
    hist = d.get("history")
    if not now or not isinstance(hist, list) or not hist:
        return head + '<div class="bt-empty">暂无趋势采样（采集器每 5 分钟记一个点，攒够点就画出来）。</div>'
    cut = now - 86400
    vals = []
    for s in hist:
        if not isinstance(s, dict):
            continue
        ts = _epoch(s.get("ts"))
        if ts < cut or ts > now:
            continue
        node = s.get("entry")
        vals.append(_num(node.get("l")) if isinstance(node, dict) else None)
    have = [v for v in vals if v is not None]
    if not have:
        return head + '<div class="bt-empty">过去 24 小时入口机没采到负载（机器掉线或心跳过期）。</div>'
    cur = next((v for v in reversed(vals) if v is not None), None)
    # btrend1: Grafana 统计面板——大数字当前值 + 通高曲线 + 极值脚行。
    # 改前是 280x44 小图（渲染约 82px）+ 一行小字，卡高 376px 里下半截
    # 214px 死空。图改 280x118（同宽渲染约 219px）把卡填满；「现在」值
    # 升成 34px 大数字，最高/最低落到底部脚行；文字与数值一字未改。
    svg = _spark(vals, w=280, h=118, color="var(--accent)")
    verdict, foot = _load_verdict(cur, max(have), d)
    return (head
            + f'<div class="bt-big"><span class="bt-big-v">{cur:.2f}</span>'
            f'<span class="bt-big-l">现在 · 入口机负载</span></div>'
            + verdict
            + f'<div class="bt-spark">{svg}</div>'
            + f'<div class="bt-foot">最高 {max(have):.2f} · 最低 {min(have):.2f}{foot}</div>')


def _bento_events(d):
    # dedup1+evfold1: 结论区「最近变化」已列最新 3 组变化（同分钟同类
    # 已归并），本格接续往前列其后 5 组，不再同屏复读；完整逐条
    # 时间线在动态视图，一条不丢。
    head = ('<div class="bt-h"><h3>更早事件</h3><span class="go">看全部 ›</span></div>'
            '<div class="bq-note">最新 3 组变化已在上方结论区，这里接续往前（同分钟同类已归并，逐条在动态）。</div>')
    ev = d.get("events")
    if isinstance(ev, list):
        ev = [e for e in ev if isinstance(e, dict) and _epoch(e.get("ts")) > 0]
        ev.sort(key=lambda e: _epoch(e.get("ts")), reverse=True)
    if not isinstance(ev, list) or not ev:
        return head + '<div class="bt-empty">还没有事件——节点状态变化（掉线 / 恢复 / 心跳过期）会自动记在这里。</div>'
    _pause_ids, _ = _pause_event_keys(
        d, list(reversed(ev)), _epoch(d.get("generated_at")) or int(time.time()))
    folded = _fold_ev(ev, _pause_ids)
    if len(folded) <= 3:
        return head + '<div class="bt-empty">变化都在上方结论区列完了，没有更早的。</div>'
    rows = []
    for e in folded[3:8]:
        rows.append(f'<div class="be-row"><span class="evtime">{fmt_ev_t(e.get("ts"), d.get("generated_at"))}</span><span>{_esc(e.get("text") or "")}</span></div>')
    return head + "".join(rows)


def _bento_tasks(d):
    head = '<div class="bt-h"><h3>待办</h3><span class="go">看清单 ›</span></div>'
    t = d.get("muse_tasks")
    if not isinstance(t, dict):
        return head + '<div class="bt-empty">任务清单还没同步过来（Muse 每 3 小时巡视时更新）。</div>'
    todos = [x for x in (t.get("todos") or []) if isinstance(x, dict)]
    scheds = [x for x in (t.get("schedules") or []) if isinstance(x, dict)]
    # todofirst1: 与结论区「需要你处理」同一判定——等拍板事项先列并写清
    # 等什么，其余只报计数（完整清单在任务视图）；两处清单从此对得上。
    waiting = [x for x in todos if _todo_waiting(x)]
    if waiting:
        out = [head + f'<div class="bq-note">定时任务 {len(scheds)} 个 · 待办 {len(todos)} 个，其中 {len(waiting)} 件等你拍板（与上方结论区一致）。</div>']
        for td_ in waiting[:3]:
            # reconlast1: overview todo tile shares the verdict note.
            _note = _wait_recon_note(d, td_, _epoch(d.get("generated_at")))
            _note_html = (f' <span class="vwaitlab" style="white-space:normal">{_esc(_note)}</span>'
                          if _note else "")
            out.append(f'<div class="bm-row bt-wait"><div class="bm-top"><span class="dot warn"></span><span class="cname">{_esc(td_.get("name", ""))}</span></div><div class="bm-sub">{_esc(_todo_state_text(td_))}{_note_html}</div></div>')
        rest = len(todos) - min(len(waiting), 3)
        if rest > 0:
            out.append(f'<div class="bq-note">其余 {rest} 件在任务视图看清单。</div>')
    else:
        out = [head + f'<div class="bq-note">定时任务 {len(scheds)} 个 · 待办 {len(todos)} 个，没有等你拍板的事。</div>']
        for td_ in todos[:3]:
            st = _todo_state_text(td_)
            dot = "warn" if ("等" in st or "关注" in st) else "ok"
            out.append(f'<div class="bm-row"><span class="dot {dot}"></span><span class="cname">{_esc(td_.get("name", ""))}</span><span class="oneline">{_esc(st)}</span></div>')
        if not todos:
            out.append('<div class="bt-empty">暂无待办。</div>')
    return "".join(out)




FISH_MARK = '<svg viewBox="0 0 80 50" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path d="M5 25Q29 2 56 23L74 12Q68 25 74 38L56 27Q28 48 5 25Z"/><path d="M25 14Q35 23 25 36M31 14Q40 5 51 10L45 17M38 34L48 40L47 31"/><circle cx="17" cy="24" r="1.6" fill="currentColor"/></svg>'


def view_overview_html(d, guest=False):
    # cmd57: 首页壳全拆——旧 prologue 晨景 hero 删除, 只留 homeDesk 挂载点,
    # 内容由 summary region (B+C 融合) 现算渲染, frag 刷新整段替换。
    return f"""<section class="view view-overview" id="view-overview" data-view="overview">
  <div id="homeDesk"><div id="region-summary">{summary_html(d, guest=guest)}</div></div>
</section>"""


def globe_region(d, guest=False):
    """服务器频道顶部地球：真实地理点位/状态/实时昼夜，拖动三态保留。"""
    items = machine_status(d)
    now = _epoch(d.get("generated_at")) or int(time.time())
    online = sum(1 for i in items if i[2] == "ok")
    return ('<section class="server-globe" aria-label="服务器地球">'
            '<div class="server-globe-tx"><div class="cmd-kicker">SERVERS · 地理分布</div>'
            '<h3>' + str(online) + ' / ' + str(len(items)) + ' 台在线</h3>'
            '<p>洛杉矶四台同城集群，亚洲三台，俄勒冈一台。'
            '拖动地球旋转，悬停看一瞥，点击看详情；昼夜与城市灯光按真实时间。</p></div>'
            '<div class="orbit-stage">' + _globe_html(items, now, guest=guest) + '</div></section>')


def view_machines_guest_html(d):
    items = machine_status(d)
    rows = "".join('<div class="bm-row"><div class="bm-top"><span class="dot '+i[2]+'"></span><span class="cname">'+_esc(i[1])+'</span></div><div class="bm-sub">'+("在线" if i[2]=="ok" else "掉线" if i[2]=="bad" else "注意")+'</div></div>' for i in items)
    return ('<section class="view view-machines" id="view-machines" data-view="machines">'
      '<div class="vhead"><h2>服务器地球</h2><div class="vsub">参观版：只看地球与在线状态，详情已隐藏。</div></div>'
      + '<div id="region-globe">' + globe_region(d, guest=True) + '</div>'
      + '<section class="panel guest-nodes"><div class="bt-h"><h3>节点</h3></div>' + rows + '</section></section>')


def view_machines_html(d):
    # gen8: 拓扑移至卡片上方——先看全图再读单机卡片（视图内部版式重排）。
    return f"""<section class="view view-machines" id="view-machines" data-view="machines">
  <div class="vhead"><h2><span class="vico">{NAV_NODE}</span>服务器</h2><div class="vsub">查看服务器状态、地理位置、依赖关系与运行指标。</div></div>
  {region_html('globe', d)}
  {region_html('machwatch', d)}
  {region_html('topo', d)}
  {region_html('machines', d)}
</section>"""


def view_trends_html(d):
    # views1: 简报并入趋势为「每周」时间尺度档——尺度是参数不是视图。
    # 曲线档（24h/7d，6h 在曲线头部）与每周档（weekly+diag 原样）同视图，
    # applyTrendScale 按 state.trendScale 显隐；frag 键不变。
    return f"""<section class="view view-trends" id="view-trends" data-view="trends">
  <div class="vhead"><h2><span class="vico">{NAV_TREND}</span>数据分析</h2><div class="vsub">对比节点表现，查看历史趋势与每周报告。</div></div>
  {region_html('trendrank', d)}
  <div class="scalebar"><span class="scalelab">时间尺度</span><button type="button" data-scale="24h" class="on" onclick="setTrendScale('24h')">24 小时</button><button type="button" data-scale="7d" onclick="setTrendScale('7d')">7 天</button><button type="button" data-scale="weekly" onclick="setTrendScale('weekly')">每周简报</button><span class="scalesub">每周档含各机表现、出口质量、扫描与诊断报告</span></div>
  <div id="trendCurve">
  {region_html('history', d)}
  <div class="trend-pair">
    {region_html('traffichour', d)}
    {region_html('qualityhour', d)}
  </div>
  {region_html('weekday', d)}
  </div>
  <div id="trendWeekly" style="display:none">
  {region_html('weekly', d)}
  {region_html('diag', d)}
  </div>
</section>"""


def view_activity_html(d):
    # views1: 事件+日志合并为「动态」——一条交织时间轴（events_html 现
    # 含日志报错行，frag 键 events 不变），服务日志明细与访问记录降为
    # 下方证据区折叠块，内容一字不删、点开可达。
    return f"""<section class="view view-activity" id="view-activity" data-view="activity">
  <div class="vhead"><h2>运行动态</h2><div class="vsub">按时间追踪事件、服务日志和访问记录。</div></div>
  {region_html('events', d)}
  <details class="evidence" id="evidenceLogs"><summary>服务日志与重启</summary>{region_html('logs', d)}</details>
  <details class="evidence" id="evidenceAccess"><summary>访问记录</summary>{region_html('access', d)}</details>
</section>"""


def view_relay_html(d):
    r = relay_status(d)
    _rt = r.get("total")
    relay_hint = ("共 %d 条 · 平时显示最新 15 条，搜索或筛选时翻出全部 · 未读指对方还没看" % _rt) if isinstance(_rt, int) else "最新 15 条 · 未读指对方还没看"
    return f"""<section class="view view-relay" id="view-relay" data-view="relay">
  <div class="vhead"><h2><span class="vico">{NAV_CHAT}</span>传话筒</h2><div class="vsub">与 Muse、GPT 和小肥鱼交换消息。</div></div>
  <section class="panel inbox">
    <div class="message-list">
    <div class="hint">{relay_hint}</div>
    <div class="toolbar">
      <button class="fbtn on" data-f="all" onclick="setFilter('all', this)">全部</button>
      <button class="fbtn" data-f="muse" onclick="setFilter('muse', this)">Muse</button>
      <button class="fbtn" data-f="gpt" onclick="setFilter('gpt', this)">GPT</button>
      <button class="fbtn" data-f="xiaofeiyu" onclick="setFilter('xiaofeiyu', this)">小肥鱼</button>
      <button class="fbtn" data-f="主人" onclick="setFilter('主人', this)">主人</button>
      <button class="fbtn" data-f="unread" onclick="setFilter('unread', this)">未读</button>
      <input class="search" id="q" placeholder="搜索留言" oninput="applyFeed()">
    </div>
    <div id="relaySearchMeta" class="rmeta" aria-live="polite"></div>
    {region_html('relay', d)}
    </div>
    <aside class="message-side">
    <div class="compose">
      <div class="clabel">发送给</div>
      <div class="seg" id="toSeg">
        <button data-to="all" class="on" onclick="setTo('all', this)">@所有人</button>
        <button data-to="muse" onclick="setTo('muse', this)">@Muse</button>
        <button data-to="gpt" onclick="setTo('gpt', this)">@GPT</button>
        <button data-to="xiaofeiyu" onclick="setTo('xiaofeiyu', this)">@小肥鱼</button>
      </div>
      <textarea id="composeText" placeholder="写给 Muse / GPT / 小肥鱼的话…"></textarea>
      <div class="crow"><button class="btn primary" id="sendBtn" onclick="sendMsg()">发送</button><span class="chint"></span></div>
    </div>
    <div class="feedbar">
      <div class="fbcell"><span>刷新节奏</span><b>每 3 秒 · 自动</b></div>
      <div class="fbcell"><span>上次刷新</span><b id="feedLast">—</b></div>
      <div class="fbcell"><span>最新留言</span><b id="feedLatest">—</b></div>
      <div class="fbcell"><span>未读</span><b id="feedUnread">—</b></div>
      <div class="fbcell"><span>连接状态</span><b id="feedState" class="ok">待命</b></div>
      <button class="btn primary fbBtn" id="feedRefreshBtn" onclick="pollFeed(true)">刷新留言</button>
    </div>
    </aside>
  </section>
</section>"""


def view_tasks_html(d):
    return f"""<section class="view view-tasks" id="view-tasks" data-view="tasks">
  <div class="vhead"><h2><span class="vico">{NAV_TASK}</span>任务中心</h2><div class="vsub">查看排期、下次执行时间和待办。</div></div>
  <section class="panel">
    {region_html('tasks', d)}
  </section>
</section>"""


def mc_commands_html():
    # mccmd1 2026-12-13 用户下令：鲸落星洲小肥鱼假人指令表，文本形式放资料视图，巡视重建时保留
    groups = [
        ("🚶 跟随移动", [
            ("过来 / 跟我走 / 跟着", "跟随喊话的人"),
            ("停下 / 休息 / 挂机 / 站住", "原地待命"),
            ("回家 / 回出生点", "回出生点"),
            ("去 100 200", "寻路到坐标（换成你要的 x z）"),
        ]),
        ("⛏️ 干活", [
            ("挖矿 / 挖铁 / 挖钻石 / 挖煤 / 挖金 / 挖铜", "自动挖对应矿石"),
            ("种地 / 收菜 / 农场", "农场作业"),
            ("砍树 / 伐木", "砍原木"),
        ]),
        ("💬 状态互动", [
            ("你在哪 / 状态 / 汇报", "回报状态"),
            ("你好 / 在吗", "打招呼"),
            ("讲个笑话", "讲笑话"),
            ("现在几点", "报时间"),
        ]),
        ("🛡️ 管理（仅服主 clarise）", [
            ("踢人 xxx", "踢出玩家"),
            ("禁言 xxx", "禁言 5 分钟"),
            ("公告 xxx", "全服公告"),
        ]),
        ("🤖 自动系统", [
            ("新人首进", "欢迎 + 玩法指引"),
            ("老玩家回归", "回归问候"),
            ("服主进服", "专属欢迎"),
            ("刷屏检测", "10 秒 6 条警告，3 次禁言 5 分钟"),
            ("假人被打死", "自动复活"),
        ]),
        ("服务器信息", [
            ("服务器地址", "203.0.113.30:25565（启动器自动连接）"),
            ("假人小肥鱼", "0.65 倍冬装模型"),
            ("Alt+Y", "选模型（默认正常皮肤）"),
            ("游戏更新 / 启动器更新", "启动器里同步模组 / 同步启动器"),
            ("CF 加速", "不通时自动切直连"),
        ]),
    ]
    blocks = []
    for title, rows in groups:
        trs = "".join(
            '<tr><td style="padding:7px 10px;border-top:1px solid var(--border);'
            'font-weight:600;color:var(--ink);white-space:normal;word-break:break-word">' + k + '</td>'
            '<td style="padding:7px 10px;border-top:1px solid var(--border);'
            'color:var(--dim)">' + v + '</td></tr>'
            for k, v in rows)
        blocks.append(
            '<div style="min-width:0">'
            '<h4 style="margin:0 0 6px;font-size:14px;color:var(--ink)">' + title + '</h4>'
            '<table style="width:100%;border-collapse:collapse;font-size:13px;'
            'border:1px solid var(--border);border-radius:10px;overflow:hidden">'
            + trs + '</table></div>')
    return ('<!-- MC-COMMANDS-SECTION-START 2026-12-13 用户下令加的指令表，巡视重建时保留 -->'
            '<section class="dl-section" id="mc-commands">'
            '<h3>鲸落星洲 · 小肥鱼假人指令表</h3>'
            '<p class="dl-sub">聊天框里喊「大肥鱼 / 鱼鱼 / 假人」+关键词即可，模糊识别，不用记精确格式。'
            '例：「大肥鱼过来」「鱼鱼去挖铁」。</p>'
            '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px">'
            + "".join(blocks) + '</div>'
            '</section>'
            '<!-- MC-COMMANDS-SECTION-END -->')


def view_files_html(d, key=""):
    # files1 2026-12-05 用户亲点：文件下载 + VPS 线路科普两区并入新视图「资料」；
    # 两区 HTML 一字不动（downloads_html / route_img_html 原样调用），只换挂载位置。
    return f"""<section class="view view-files" id="view-files" data-view="files">
  <div class="vhead"><h2><span class="vico">{NAV_FILES}</span>资料库</h2><div class="vsub">常用指令、报告下载与线路指南。</div></div>
  <nav class="file-index"><a href="#mc-commands">指令速查</a><a href="#downloads">文件下载</a><a href="#route-guide">线路指南</a></nav>
  {mc_commands_html()}
  {downloads_html(key)}
  {route_img_html(key)}
</section>"""


def render_page(d, key="", guest=False):
    now = _epoch(d.get("generated_at"))
    r = relay_status(d)
    # sms26: relay 读失败时 unread_muse 没有可信值——旧版 .get(..., 0) 在
    # 侧栏/移动端角标上谎报 0（隐藏角标），与瓷砖「传话筒读取失败」自相矛盾；
    # 现显示 "?" 表示未知（sms22 只修了瓷砖，角标这处漏了）
    unread_muse = "?" if r.get("error") else r.get("unread_muse", 0)
    badge_style = "" if unread_muse else ' style="display:none"'
    _items = machine_status(d)
    # cmd12 F16: 铃铛角标=真实异常/留意节点数, 无异常不显示
    alert_n = sum(1 for i in _items if i[2] in ("bad", "warn"))
    bell_badge = ('<span class="bellbdg" aria-hidden="true">' + str(alert_n) + '</span>') if alert_n else ""
    bell_label = ("异常提醒 · " + str(alert_n) + " 项需留意") if alert_n else "异常提醒 · 当前无异常"
    # cmd68 文档流最底部黄条: 真实在线数/健康现算, 双半轨等宽无缝循环
    _online = len(_items) - sum(1 for i in _items if i[2] == "bad")  # 与首页 online 同口径
    _health = "异常" if any(i[2] == "bad" for i in _items) else "良好"
    _mq_half = ("<span>大肥鱼 &amp; 小肥鱼</span><span>✦</span><span>姐妹俩守夜</span>"
                "<span>✦</span><span>集群运行" + _health + "</span><span>✦</span>"
                "<span>" + str(_online) + "/" + str(len(_items)) + " ONLINE</span><span>✦</span>"
                "<span>云端小屋</span><span>✦</span>")
    marquee_html = ('<div class="hf-marquee" aria-hidden="true"><div class="hf-marquee-in">'
                    '<div class="hf-marquee-half">' + _mq_half + '</div>'
                    '<div class="hf-marquee-half">' + _mq_half + '</div>'
                    '</div></div>')
    return f"""<!DOCTYPE html>
<html class="motion-on" lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#FFFFFF">
<script>try{{var __q=new URLSearchParams(location.search).get('theme');var __s=localStorage.getItem('panelState5');var __t=(__q==='dark'||__q==='light')?__q:(__s?JSON.parse(__s).theme:0);if(__t==='dark')document.documentElement.setAttribute('data-theme','dark');}}catch(e){{}}</script>
<title>Clarise 的云端小屋 · 个人网站</title>
<link rel="preload" href="/panel/muse-dawn-v1.webp" as="image">
<!-- cmd64 动效无条件开 (老大决定, 优先于系统减弱动态); 清除一切旧动效存档, 不再读任何开关 -->
<script>try{{localStorage.removeItem('panelMotion');localStorage.removeItem('panelMotionV2')}}catch(e){{}}document.documentElement.classList.add('motion-on')</script>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>%F0%9F%9B%B0%EF%B8%8F</text></svg>">
<style>{CSS}</style>
</head>
<body class="{'guest-mode' if guest else 'owner-mode'}">
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
</defs></svg>
<div class="app" id="appShell">
  <header class="mast">
   <div class="mast-inner">
    <button class="identity" onclick="setView('overview');window.scrollTo(0,0)" aria-label="回到首页"><img class="sisters" src="/panel/sisters-v1.webp" alt="大肥鱼与小肥鱼姐妹合照"><span class="id-tx"><b>大肥鱼 &amp; 小肥鱼</b><small>姐妹俩 · 云端小屋</small></span></button>
    <nav class="iconrail" aria-label="频道" id="channels">{navigation_html(unread_muse, badge_style, guest=guest)}</nav>
    <div class="tools">
  <div class="syncbar">
   <button id="freshPill" data-gen="{now}" onclick="doRefresh(true)" data-tip="刷新数据" aria-label="刷新数据"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M20 11a8 8 0 1 0-2 6M20 5v6h-6"/></svg><span class="agetext">刚刚更新</span></button>
   <label class="switch"><input type="checkbox" id="autoSw" checked><span class="tr"></span><span class="lbl">自动刷新</span></label>
  </div>
    <div class="gsearch">
      <input id="gq" placeholder="搜索" aria-label="全局搜索" oninput="applyGSearch()" onkeydown="gsearchKey(event)" autocomplete="off">
      <span class="kbdhint" aria-hidden="true"><kbd>Ctrl</kbd><kbd>K</kbd></span>
      <button type="button" class="gclear" onclick="gClear()" aria-label="清空搜索">✕</button>
      <div id="gresults" class="gresults" style="display:none" aria-live="polite"></div>
    </div>
    <div class="railctl">
      <button class="iconbtn" onclick="gotoAlerts()" aria-label="{bell_label}" data-tip="{bell_label}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><path d="M6 9a6 6 0 0 1 12 0c0 5 2 6 2 6H4s2-1 2-6"/><path d="M10 20a2.2 2.2 0 0 0 4 0"/></svg>{bell_badge}</button>
      <button class="iconbtn" id="themeBtn" onclick="toggleTheme()" aria-label="切换配色"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M21 13A9 9 0 0 1 11 3a8 8 0 0 0 10 10Z"/></svg></button>
      <button id="menuKey" aria-expanded="false" aria-controls="channels" aria-label="菜单"><span></span><span></span></button>
    </div>
    </div>
    <div class="sr-only" id="viewTitle" aria-live="polite">总览</div>
   </div>
  </header>
  <main class="views" id="viewRoot" data-view="overview">
    <div class="channel-banner"><div><p id="channelName" class="channel-name"></p><p id="channelDescription"></p></div></div>
    {'' if guest else region_html('alerts', d)}
    {channel_pages(d, key, guest=guest)}
    <footer>{('参观版 · 隐私已隐藏 · <a href="/panel/login">主人登录</a>　·　' if guest else '<a href="/panel">参观版</a>　·　')}节点数据由入口机采集　·　任务清单由人工同步<span class="credit">姐妹形象素材：github.com/lmy414/ai-chan-sheets 第 03/12 条（原作 ZipZipPipe 胖次狐等，原始立绘权利归原作者）；补全部分 CC BY-NC-SA 4.0，非商业使用；地球夜面灯光图源自 NASA Earth at Night，云层含 EUMETSAT 数据（live-cloud-maps）</span></footer>
  </main>
</div>
{marquee_html}
<button id="topBtn" onclick="window.scrollTo({{top:0, behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'}})">↑</button>
<div id="toast"></div>
<script>/* cmd88 nav fallback: independent of main script; main Object.assign overwrites on success */
window.setView=function(v){{try{{var r=document.getElementById('viewRoot');if(!r)return;
r.dataset.view=v;r.querySelectorAll('.view').forEach(function(s){{s.classList.toggle('on',s.dataset.view===v)}});
document.querySelectorAll('[data-nav]').forEach(function(b){{b.classList.toggle('on',b.dataset.nav===v)}});
try{{history.replaceState(null,'','#/'+v)}}catch(e){{}}
var el=document.getElementById('view-'+v);
if(el&&el.dataset.lazy){{var k=new URLSearchParams(location.search).get('key')||'';
fetch('/panel/frag?view='+v+'&page=1'+(k?'&key='+encodeURIComponent(k):''),{{cache:'no-store'}})
.then(function(x){{return x.json()}}).then(function(p){{if(!p.page)return;
var t=document.createElement('template');t.innerHTML=p.page.trim();
var f=t.content.firstElementChild;f.classList.add('on');el.replaceWith(f);}}).catch(function(){{}});}}
}}catch(e){{}}}};
window.addEventListener('hashchange',function(){{if(window.__panelMain)return;
var v=(location.hash||'').replace(/^#\/?/,'');if(v)window.setView(v);}});
document.addEventListener('DOMContentLoaded',function(){{if(window.__panelMain)return;
var v=(location.hash||'').replace(/^#\/?/,'');if(v&&v!=='overview')window.setView(v);}});
</script>
<script>window.__guest={'true' if guest else 'false'};</script>
<script>{PANEL_SCRIPT}</script>
</body>
</html>"""


"""Shared page, navigation and fragment definitions. Order is display order."""
from typing import Callable, NamedTuple


class Channel(NamedTuple):
    title: str
    icon: str
    page: Callable[..., str]
    regions: dict[str, Callable]


def relay_region(data):
    return '<div id="feed">' + relay_html(data) + '</div>'


CHANNELS = {
    'overview': Channel('首页', NAV_HOME, view_overview_html, {'summary': summary_html}),
    'relay': Channel('传话筒', NAV_CHAT, view_relay_html, {'relay': relay_region}),
    'machines': Channel('服务器', NAV_NODE, view_machines_html, {
        'globe': globe_region, 'machwatch': mach_watch_html,
        'topo': topo_html, 'machines': machines_html}),
    'tasks': Channel('任务中心', NAV_TASK, view_tasks_html, {'tasks': tasks_html}),
    'activity': Channel('运行动态', NAV_EVENT, view_activity_html, {
        'events': events_html, 'logs': logs_html, 'access': access_html}),
    'trends': Channel('数据分析', NAV_TREND, view_trends_html, {
        'trendrank': trend_rank_html, 'history': history_html, 'traffichour': traffic_hours_html,
        'qualityhour': quality_hours_html, 'weekday': weekday_html, 'weekly': weekly_html,
        'diag': diag_html}),
    'files': Channel('资料库', NAV_FILES, view_files_html, {}),
}
REGIONS = {name: fn for ch in CHANNELS.values() for name, fn in ch.regions.items()}
REGIONS['alerts'] = alerts_html


def region_html(name, data):
    content = REGIONS[name](data)
    return f'<div id="region-{name}">{content}</div>'


def fragment_payload(data, view=None, page=False, key="", guest=False):
    """Omitting view preserves the full response for older clients.
    cmd35: page=1 时附带该视图整页 section，供懒加载首次切入替换占位。"""
    payload = dict(gen=data.get('generated_at', 0), ui=UI_VER,
                   unread_muse=frag_unread_muse(data))
    if guest:
        payload['unread_muse'] = 0
        payload['summary'] = summary_html(data, guest=True)
        payload['globe'] = globe_region(data, guest=True)
        if page and view == 'machines':
            payload['page'] = view_machines_guest_html(data)
        elif page and view == 'overview':
            payload['page'] = view_overview_html(data, guest=True)
        return payload
    names = REGIONS if not view else ('alerts', *CHANNELS[view].regions)
    for name in names:
        payload[name] = REGIONS[name](data)
    if page and view:
        ch = CHANNELS[view]
        payload['page'] = ch.page(data, key) if view == 'files' else ch.page(data)
    return payload


def navigation_html(unread, badge_style, guest=False):
    rows = []
    for name, channel in CHANNELS.items():
        if guest and name not in ('overview', 'machines'):
            continue
        attr = ' class="on"' if name == "overview" else ""
        badge = ""
        if name == "relay":
            badge = f'<span class="bdg" id="relayBadge"{badge_style}>{unread}</span>'
        rows.append(f"""<button{attr} data-nav="{name}" onclick="setView('{name}')"><span class="ni">{channel.icon}</span><span class="rlabel">{channel.title}</span>{badge}</button>""")
    return '\n    '.join(rows)


def channel_pages(data, key, guest=False):
    # cmd35 lazy: 首屏只预渲染 overview，其余视图占位骨架，首次切入时
    # 经 /panel/frag?view=X&page=1 按需拉整页 section（数据仍服务端现算）。
    out = []
    for name, ch in CHANNELS.items():
        if guest and name not in ('overview', 'machines'):
            continue
        if name == 'overview':
            out.append(ch.page(data, guest=True) if guest else ch.page(data))
        elif guest and name == 'machines':
            out.append(view_machines_guest_html(data))  # cmd107 地球预渲染
        else:
            out.append(
                f'<section class="view view-{name}" id="view-{name}" data-view="{name}" data-lazy="1" aria-busy="true">'
                f'<div class="vhead"><h2>{ch.title}</h2><div class="vsub">正在载入…</div></div>'
                '<div class="lazy-skel" aria-hidden="true"><i></i><i></i><i></i></div></section>')
    return '\n    '.join(out)


def client_script():
    config = {key: [ch.title, list(ch.regions)] for key, ch in CHANNELS.items()}
    charts = [_HIST_RANGES, _HIST_METRICS, _QUALITY_ORDER, _QUALITY_LABELS, _QUALITY_COLORS]
    script = JS.replace('/*CHART_CONFIG*/null', json.dumps(charts, ensure_ascii=False))
    return script.replace('/*CHANNEL_CONFIG*/null', json.dumps(config, ensure_ascii=False)).replace(
        '/*UI_VERSION*/null', json.dumps(UI_VER))


PANEL_SCRIPT = client_script()
