#!/usr/bin/env python3
"""HTTPS front door for the cluster panel (port 25886).
Serves the panel (panel token) over TLS, reusing panel_api for
collection + rendering, and forwards POST /panel/send (the owner's
@ compose box) to the relay on 25884, which owns message creation.
Also fronts the relay itself: /relay/* forwards to the relay on
127.0.0.1:25884 with the caller's own token (GPT's cloud environment
cannot reach plain HTTP 25884 and gets a cert mismatch on the bare IP,
so this door — same host + valid LE cert as the panel — is its entry).
The relay re-authenticates every forwarded request; this door never
requires the panel token for /relay/*. Cert:
 /srv/relay/tls/fullchain.pem + key.pem
(Let's Encrypt for 203.0.113.20.sslip.io via acme.sh).
"""
import hashlib
import hmac
import json
import ssl
import time
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, "/srv/relay")
import panel_api  # noqa: E402

TOKENS = json.loads(Path("/srv/relay/tokens.json").read_text())
PANEL_TOKEN = os.environ.get("PANEL_TOKEN", "")
# cmd106 双版本: 主人 Cookie 会话(30天)完整版 / 朋友免登录参观版
SESSION_COOKIE = "panel_session"
SESSION_TTL = 30 * 86400
_login_fails = {}

def _session_value():
    exp = str(int(time.time()) + SESSION_TTL)
    sig = hmac.new(PANEL_TOKEN.encode(), ("panel-session." + exp).encode(), hashlib.sha256).hexdigest()
    return exp + "." + sig

def _session_ok(headers):
    if not PANEL_TOKEN:
        return False
    raw = headers.get("Cookie") or ""
    for part in raw.split(";"):
        part = part.strip()
        if part.startswith(SESSION_COOKIE + "="):
            val = part[len(SESSION_COOKIE) + 1:]
            exp, _, sig = val.partition(".")
            if not exp.isdigit() or int(exp) < time.time():
                return False
            want = hmac.new(PANEL_TOKEN.encode(), ("panel-session." + exp).encode(), hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, want)
    return False

def _cookie_header():
    return (SESSION_COOKIE + "=" + _session_value()
            + "; Path=/; Max-Age=" + str(SESSION_TTL)
            + "; HttpOnly; Secure; SameSite=Lax")

LOGIN_PAGE = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>主人登录 · 云端小屋</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6efe3;font-family:system-ui,sans-serif;color:#3a2f22}
.card{background:#fffdf7;border:1px solid #e6d9bd;border-radius:20px;padding:36px 34px;box-shadow:0 18px 50px rgba(90,70,30,.14);width:min(340px,88vw);text-align:center}
h1{font-size:22px;margin:0 0 6px}p{color:#8a7a5c;font-size:14px;margin:0 0 22px}
input{width:100%;box-sizing:border-box;padding:13px 14px;border:1px solid #ddd0ae;border-radius:12px;font-size:16px;margin-bottom:14px}
button{width:100%;padding:13px;border:0;border-radius:12px;background:#b34724;color:#fff;font-size:16px;cursor:pointer}
.err{color:#b3261e;font-size:14px;min-height:20px;margin-bottom:8px}
a{color:#8a6a2b;font-size:14px}</style></head><body>
<form class="card" method="post" action="/panel/login">
<h1>🐳 云端小屋</h1><p>主人登录后是完整版，记住这台设备 30 天</p>
<div class="err">__ERR__</div>
<input type="password" name="password" placeholder="主人密码" autocomplete="current-password" autofocus required>
<button type="submit">登录</button>
<p style="margin-top:16px"><a href="/panel">先以朋友身份参观 →</a></p>
</form></body></html>"""

CERT = "/srv/relay/tls/fullchain.pem"
KEY = "/srv/relay/tls/key.pem"


def _relay_forward(method, raw_path, query, headers, body):
    """Forward one request to the relay on 127.0.0.1:25884 and return
    (status, body_bytes, content_type). The caller's token rides along
    as X-Token (from the header, or converted from ?key=); the relay is
    the auth authority and 401s bad tokens itself."""
    stripped = raw_path[len("/relay"):]
    if not stripped.startswith("/") or stripped.startswith("/panel"):
        return 404, json.dumps({"error": "no such path"}).encode(), "application/json; charset=utf-8"
    url = "http://127.0.0.1:25884" + stripped
    if query:
        url += "?" + query
    hdrs = {"Content-Type": headers.get("Content-Type", "application/json")}
    tok = headers.get("X-Token")
    if not tok:
        tok = dict(parse_qs(query)).get("key", [None])[0] if query else None
    if tok:
        hdrs["X-Token"] = tok
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "application/json; charset=utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type", "application/json; charset=utf-8")
    except Exception as e:
        return 502, json.dumps({"error": type(e).__name__}).encode(), "application/json; charset=utf-8"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json; charset=utf-8", cache="no-store", extra=None):
        data = body.encode() if isinstance(body, str) else body
        # gzip1（2026-12-23 慢速彻查）：面板页约 700KB 无压缩直出，
        # 洛杉矶到国内传输明显拖慢；客户端支持时压缩大响应。
        gz = (len(data) > 10240 and not ctype.startswith("image/")
              and "gzip" in (self.headers.get("Accept-Encoding") or ""))
        if gz:
            import gzip as _gzip
            data = _gzip.compress(data, compresslevel=6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        for _k, _v in (extra or []):
            self.send_header(_k, _v)
        if cache == "no-store":
            # cmd77: belt-and-braces against stale HTML in old caches
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/relay" or parsed.path.startswith("/relay/"):
            status, body, ctype = _relay_forward(
                "GET", parsed.path, parsed.query, self.headers, None)
            return self.reply(status, body, ctype)
        path, qs = parsed.path, parse_qs(parsed.query)
        # cmd2: scenic assets (hero/rail/alert/avatar) — pure images,
        # no panel data, served without key with long cache.
        if path in ("/panel/muse-night-v1.webp", "/panel/muse-dawn-v1.webp", "/panel/hero.webp", "/panel/rail.webp",
                    "/panel/alert.webp", "/panel/avatar.webp",
                    "/panel/hero3.webp", "/panel/rail3.webp",
                    "/panel/alert3.webp",
                    "/panel/earth-sat-4096.webp",
                    "/panel/earth-sat-8192.webp",
                    "/panel/earth-sat-8192-v2.webp",
                    "/panel/earth-night-4096.webp",
                    "/panel/earth-lights-4096.webp",
                    "/panel/earth-material-4096.webp",
                    "/panel/earth-lights-v2-4096.webp",
                    "/panel/earth-material-v2-4096.webp",
                    "/panel/earth-clouds-v3-4096.webp",
                    "/panel/earth-day-v3-4096.webp",
                    "/panel/earth-clouds-v4-4096.webp",
                    "/panel/earth-lights-v3-4096.webp",
                    "/panel/earth-material-v3-2048.webp",
                    "/panel/sisters-v1.webp",
                    "/panel/sisters-water-v1.webp",
                    "/panel/maid-cut-v1.webp",
                    "/panel/winter-chibi-v1.webp",
                    "/panel/winter2-chibi-v1.webp"):
            f = Path("/srv/relay/assets") / Path(path).name
            if f.is_file():
                return self.reply(200, f.read_bytes(), "image/webp",
                                  cache="public, max-age=604800, immutable")
            return self.reply(404, json.dumps({"error": "no asset"}))
        key = qs.get("key", [""])[0]
        # cmd107 老大定版: 旧带密码网址进管理员版(原地渲染不跳转),
        # 正常无密码网址进参观版; Cookie 不再决定版本。
        owner = bool(key and PANEL_TOKEN and hmac.compare_digest(key, PANEL_TOKEN))
        if path == "/panel/login":
            if owner:
                return self.reply(302, b"", extra=[("Location", "/panel")])
            return self.reply(200, LOGIN_PAGE.replace("__ERR__", ""),
                              "text/html; charset=utf-8")
        if path == "/panel/logout":
            return self.reply(302, b"", extra=[("Location", "/panel"),
                ("Set-Cookie", SESSION_COOKIE + "=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax")])
        guest = not owner
        if guest and path not in ("/", "/panel", "/panel/frag"):
            return self.reply(401, json.dumps({"error": "login required"}))
        if path in ("/", "/panel"):
            try:
                # access1（路线图第 14 项）：只记页面打开，不记接口调用；
                # log_access 自带 try/except，记失败也不影响出页面
                panel_api.log_access("tls", self.client_address[0],
                                     self.headers.get("User-Agent", ""))
                data = panel_api.get_data(force=qs.get("fresh", ["0"])[0] == "1")
                return self.reply(200, panel_api.render_page(data, key=(key if owner else ""), guest=guest),
                                  "text/html; charset=utf-8")
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/feed":
            try:
                def _qi(name, default):
                    try:
                        return int(qs.get(name, [default])[0])
                    except Exception:
                        return default
                payload = panel_api.feed_payload(_qi("since", 0), _qi("um", -1), _qi("ug", -1), _qi("ux", -1))
                return self.reply(200, json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/frag":
            try:
                view = qs.get("view", [None])[0]
                if view and view not in panel_api.CHANNELS:
                    return self.reply(400, json.dumps({"error": "unknown view"}))
                if guest and view not in (None, "overview", "machines"):
                    return self.reply(403, json.dumps({"error": "guest view"}))
                data = panel_api.get_data(force=qs.get("fresh", ["0"])[0] == "1")
                payload = panel_api.fragment_payload(
                    data, view, page=qs.get("page", ["0"])[0] == "1", key=(key if owner else ""), guest=guest)
                return self.reply(200, json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/api":
            try:
                data = panel_api.get_data(force=qs.get("fresh", ["0"])[0] == "1")
                # slim1: history 字段只带 24 小时切片（见 api_payload）
                return self.reply(200, json.dumps(panel_api.api_payload(data), ensure_ascii=False))
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/hist":
            # slim1（路线图第 26 项）：7 天趋势按需拉数；不是页面打开，
            # 不记 access 日志（与 export 同口径）
            try:
                payload, err = panel_api.hist_payload(qs.get("range", ["7d"])[0])
                if payload is None:
                    return self.reply(503, json.dumps(
                        {"error": err or "暂无历史采样"}, ensure_ascii=False))
                return self.reply(200, json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/img":
            # routeimg1 2026-12-05：线路科普图内联返回（白名单见 panel_api.IMG_FILES，
            # 只认两个文件名）。鉴权与 /panel 页同套；不带 Content-Disposition，
            # 浏览器直接显示图片；不是页面打开，不记 access 日志。
            try:
                res = panel_api.image_payload(qs.get("file", [""])[0])
                if res[0] is None:
                    return self.reply(404, json.dumps({"error": res[1]}, ensure_ascii=False))
                data, mime, name = res
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/download":
            # dl1 2026-12-05：固定三份文件的下载（白名单见 panel_api.DL_FILES，
            # 只认三个文件名，不接受任意路径）。鉴权与 /panel 页同套——本函数
            # 开头已验 key == PANEL_TOKEN；不是页面打开，不记 access 日志。
            try:
                res = panel_api.download_payload(qs.get("file", [""])[0])
                if res[0] is None:
                    return self.reply(404, json.dumps({"error": res[1]}, ensure_ascii=False))
                data, mime, name = res
                disp = ("attachment; filename*=UTF-8''"
                        + urllib.parse.quote(name))
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Disposition", disp)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        if path == "/panel/export":
            # export1（路线图第 15 项）：面板数据打包下载；不是页面打开，
            # 不记 access 日志（access1 的"只记页面打开"口径不变）
            try:
                payload, fname = panel_api.export_payload()
                if payload is None:
                    return self.reply(503, json.dumps(
                        {"error": "面板数据文件都读不到，导出失败"}, ensure_ascii=False))
                body = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition",
                                 'attachment; filename="' + fname + '"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
        return self.reply(404, json.dumps({"error": "no such path"}))

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/relay" or parsed.path.startswith("/relay/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length > 65536:
                return self.reply(413, json.dumps({"error": "body too large"}))
            status, body, ctype = _relay_forward(
                "POST", parsed.path, parsed.query, self.headers,
                self.rfile.read(length))
            return self.reply(status, body, ctype)
        qs = parse_qs(parsed.query)
        if parsed.path == "/panel/login":
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length > 4096:
                return self.reply(413, json.dumps({"error": "body too large"}))
            ip = self.client_address[0]
            now = time.time()
            fails = [t for t in _login_fails.get(ip, []) if now - t < 600]
            if len(fails) >= 10:
                return self.reply(429, LOGIN_PAGE.replace("__ERR__", "尝试太多，10 分钟后再试"),
                                  "text/html; charset=utf-8")
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            pw = form.get("password", [""])[0]
            if PANEL_TOKEN and hmac.compare_digest(pw, PANEL_TOKEN):
                _login_fails.pop(ip, None)
                return self.reply(302, b"", extra=[("Location", "/panel?key=" + urllib.parse.quote(pw))])
            fails.append(now); _login_fails[ip] = fails
            return self.reply(401, LOGIN_PAGE.replace("__ERR__", "密码不对，再试一次"),
                              "text/html; charset=utf-8")
        _pk = qs.get("key", [""])[0]
        if not (_pk and PANEL_TOKEN and hmac.compare_digest(_pk, PANEL_TOKEN)):
            return self.reply(401, json.dumps({"error": "login required"}))
        if parsed.path == "/panel/svc-restart":
            # svcrestart1（路线图第 29 项）：TLS 门自己接重启，不经 relay
            # 转发——重启 panel-tls 就是重启本进程，2 秒延迟后才动手，
            # 响应先出去。放行名单在 panel_api.svc_restart 里（relay /
            # panel-collect / panel-tls；sing-box 永远不放行）。
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length > 65536:
                return self.reply(413, json.dumps({"error": "body too large"}))
            try:
                service = json.loads(self.rfile.read(length))["service"]
                assert isinstance(service, str)
            except Exception:
                return self.reply(400, json.dumps({"error": "need {service: name}"}))
            try:
                ok, payload = panel_api.svc_restart(service)
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
            return self.reply(200 if ok else 403, json.dumps(payload, ensure_ascii=False))
        if parsed.path in ("/panel/ack", "/panel/unack"):
            # ack1（路线图第 32 项）：TLS 门自己接确认/取消，不经 relay
            # 转发。键与时长白名单在 panel_api.ack_set / ack_clear 里
            # （七个告警键、12/24/72 小时）；其余一律拒绝、不落盘。
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length > 65536:
                return self.reply(413, json.dumps({"error": "body too large"}))
            try:
                body = json.loads(self.rfile.read(length))
                key = body["key"]
                assert isinstance(key, str)
                hours = body.get("hours")
            except Exception:
                return self.reply(400, json.dumps({"error": "need {key: name, hours?: 12|24|72}"}))
            try:
                if parsed.path == "/panel/ack":
                    ok, payload = panel_api.ack_set(key, hours)
                else:
                    ok, payload = panel_api.ack_clear(key)
            except Exception as e:
                return self.reply(500, json.dumps({"error": type(e).__name__}))
            return self.reply(200 if ok else 403, json.dumps(payload, ensure_ascii=False))
        if parsed.path != "/panel/send":
            return self.reply(404, json.dumps({"error": "no such path"}))
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > 65536:
            return self.reply(413, json.dumps({"error": "body too large"}))
        req = urllib.request.Request(
            "http://127.0.0.1:25884/panel/send",
            data=self.rfile.read(length),
            headers={"X-Token": PANEL_TOKEN,
                     "Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return self.reply(resp.status, resp.read().decode())
        except urllib.error.HTTPError as e:
            return self.reply(e.code, e.read().decode())
        except Exception as e:
            return self.reply(502, json.dumps({"error": type(e).__name__}))


if __name__ == "__main__":
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    srv = ThreadingHTTPServer(("0.0.0.0", 25886), H)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.serve_forever()
