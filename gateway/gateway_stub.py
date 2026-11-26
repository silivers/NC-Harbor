#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3 断网登录 · 本地 HTTPS 登录网关（42lab-login.sunborngame.com 接管）。

两种模式：
  record  —— 把客户端请求原样转发给真服（TLS），返回真响应；同时把
             (method, path, body) -> (status, resp_body) 记录到 gateway_rec.json。
             用途：在外网可用时抓一遍完整登录，拿到所有 API 的真实响应。
  offline —— 只查 recording；命中回放原样字节，未命中回通用成功 JSON。
             用途：断网验收。

证书：srv.crt + srv.key（SAN 覆盖 *.sunborngame.com），设备信任由 sysca_*.0 安装。
监听 8443（设备侧 iptables 把 443 DNAT 过来，避免与本机 VMware 的 443 冲突）。

用法:
    python gateway_stub.py record    # 录制模式（需外网）
    python gateway_stub.py offline   # 离线回放模式

注（验证码服务端绕过，2026-10-10）：offline 模式下默认对 `/config` 响应剥离
`graphic_verify_html_url` 并把 `anti_addiction_switch` 置 0；对未命中的 `/account/*`、
登录类请求回放录制的 `auto_login` 成功响应，以绕过 Mica SDK 的短信/图形验证。
总开关 `NC_BYPASS_VERIFY=0` 可关闭（恢复原始回放，便于排错）。
"""
import base64
import json
import os
import re
import ssl
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import nc_runtime  # 同目录：官服地址/端口/路径的唯一真相源

HERE = nc_runtime.GATEWAY
REC_FILE = nc_runtime.REC_FILE
CERT = os.path.join(HERE, "srv.crt")
KEY = os.path.join(HERE, "srv.key")

REAL_HOST = "42lab-login.sunborngame.com"

# 回放时把凭证里的 expires 重写成 2100-01-01，让一次录制长期有效
TOKEN_EXPIRES = 4102444800
TOKEN_RE = re.compile(r"([A-Za-z0-9+/=]{8,})\.([A-Za-z0-9+/=]{8,})")
MODE = sys.argv[1] if len(sys.argv) > 1 else "record"
# 端口来自统一运行时（NC_GW_PORT > gateway/state.json > 默认）。
PORT = int(nc_runtime.ports()["gw"])

# 服务端绕过验证码开关（默认开）。置 NC_BYPASS_VERIFY=0 可关。
# 作用：① 剥离 /config 里的 graphic_verify_html_url（SDK 滑块图形验证触发 URL）
#       ② 将 anti_addiction_switch 置 0（防沉迷实名验证）
#       ③ 将 real_switch 置 0（强制实名认证开关，关闭后跳过实名认证弹窗）
#       ④ 对未命中的 /account/*、登录类请求回放录制的 auto_login 成功响应，
#          让 Mica SDK 以为已登录成功，从而不强制走短信/图形验证。
BYPASS_VERIFY = os.environ.get("NC_BYPASS_VERIFY", "1") == "1"

# 凭证续期开关（默认开）。置 NC_REISSUE_TOKEN=0 可关，回放【原始未篡改】的 token。
# 为什么要能关：reissue_token() 重写了 base64 payload 里的 expires 但「签名原样保留」，
# 于是 token 变成 payload 与签名不匹配。本地 stub 不校验签名所以无所谓，
# 但【官服会校验签名】——带续期 token 连 47.95.218.202:7001 必被拒（弹「登录状态失效」）。
# 需要直连官服补录真实下行时，必须关掉本开关回放原始 token。
# 见 PITFALLS G8（只写了本地不校验，未提签名对官服的副作用）。
REISSUE_TOKEN = os.environ.get("NC_REISSUE_TOKEN", "1") == "1"

# 离线回放时，把录制里的云服务器地址（GAME_IP）改写为本地 stub 地址（LOCAL_IP）。
# 背景：部分模拟器对「外部 IP」流量不走 Android OUTPUT nat，导致设备侧
# `47.95.218.202:7001 -> 本地:7001` 的 DNAT 计数 pkts=0、实际未重定向，
# 游戏直连云服务器、绕开本地 stub（且云服没有本地修复）。网关在回放 gate_list
# 时直接改写 IP，使游戏连到本地 stub，无需依赖 DNAT。
# 本地地址取 NC_HIJACK_IP（与 dns_stub 一致；start_offline.py 会注入 PC IP）；
# 未设置则跳过改写（回放原始录制，便于切回官服/云服验收）。
GAME_IP = nc_runtime.GAME_IP
LOCAL_IP = os.environ.get("NC_HIJACK_IP", "").strip()
print(f"[*] gate_list 改写: GAME_IP={GAME_IP} -> LOCAL_IP={LOCAL_IP or '(未设置,跳过)'}",
      flush=True)

LOCK = threading.Lock()
REC: dict = {}
if os.path.exists(REC_FILE):
    REC = json.load(open(REC_FILE, encoding="utf-8"))


def key_of(method, path, body, host=""):
    return f"{method} {host}{path}?{body.decode('utf-8', 'replace')}"[:2000]


# ---------------------------------------------------------------- 前缀兜底索引
# Go 版 ncofflined 迁移（2026-10-10）：录制文件里部分请求体带 trace_id /
# 时间戳等**易变字段**，完整键永远命中不了。这里建一张「忽略请求体」的前缀索引：
#   "METHOD host/path?" 与 "METHOD /path?" 两种前缀各自指向唯一的完整键。
# 只有唯一候选时才登记，避免同路径多请求体互相串味。
PREFIX_INDEX = {}


def build_prefix_index(rec):
    """prefix -> [完整键, ...]，随后只保留唯一候选的。"""
    seen = {}
    for k in rec:
        i = k.find("?")
        if i < 0:
            continue
        head = k[:i]                       # "METHOD host/path" 或 "METHOD /path"
        seen.setdefault(head + "?", set()).add(k)
        # 同时登记去掉 host 的形式（兼容早期无 host 的录制条目）
        sp = head.find(" ")
        if sp >= 0:
            rest = head[sp + 1:]
            slash = rest.find("/")
            if slash > 0:                  # 确实带 host
                no_host = head[:sp + 1] + rest[slash:]
                if no_host != head:
                    seen.setdefault(no_host + "?", set()).add(k)
    # 无 host 前缀同时会收到「带 host 键」派生出的候选，导致原本存在的
    # 无 host 录制项被误判为歧义。优先选真正以该前缀开头的键，避免脱敏后
    # 请求体变化使精确命中失效时丢掉兜底。
    out = {}
    for prefix, candidates in seen.items():
        if len(candidates) == 1:
            out[prefix] = next(iter(candidates))
            continue
        own = [k for k in candidates if k.startswith(prefix)]
        if len(own) == 1:
            out[prefix] = own[0]
    return out


def lookup(method, host, path, body):
    """三级查找：完整键(带 host) -> 完整键(无 host) -> 前缀索引(忽略请求体)。"""
    full = key_of(method, path, body, host)
    if full in REC:
        return REC[full], full
    legacy = key_of(method, path, body)
    if legacy in REC:
        return REC[legacy], legacy
    for cand in (f"{method} {host}{path}?"[:2000], f"{method} {path}?"[:2000]):
        k = PREFIX_INDEX.get(cand)
        if k and k in REC:
            return REC[k], k
    return None, full


def reissue_token(tok: str) -> str:
    """把 token 里 base64 payload 的 expires 重写为 TOKEN_EXPIRES 后返回新 token。

    token 结构: <b64(payload)>.<签名>
    客户端（Lua）不解析 token，只是透传给游戏服；本地 stub 也不校验签名，
    因此重写 payload 不影响可用性，但能让录制下来的凭证长期不过期。
    """
    def rep(m):
        b64, sig = m.group(1), m.group(2)
        try:
            pad = "=" * (-len(b64) % 4)
            payload = base64.b64decode(b64 + pad)
            obj = json.loads(payload)
        except Exception:
            return m.group(0)
        if not isinstance(obj, dict) or "expires" not in obj:
            return m.group(0)
        if obj["expires"] >= TOKEN_EXPIRES:
            return m.group(0)
        obj["expires"] = TOKEN_EXPIRES
        nb64 = base64.b64encode(
            json.dumps(obj, separators=(",", ":")).encode()
        ).decode()
        print(f"[gw]   token reissued: expires -> {TOKEN_EXPIRES}", flush=True)
        return f"{nb64}.{sig}"

    return TOKEN_RE.sub(rep, tok)


def transform_config(body: str) -> str:
    """服务端绕过验证码（抓手①）：剥离 SDK 的图形验证触发 URL 并关闭防沉迷。

    仅作用于离线回放的 /config 响应。返回的是 HTTP 响应体原文（字符串）。
    """
    # graphic_verify_html_url 是 SDK 加载滑块/图形验证页的地址；置空 → SDK 无页可加载
    # config 有 两种形态：直接字段 "graphic_verify_html_url":"..." 与
    # 包装形态 {"k":"graphic_verify_html_url","v":"..."}，两种都置空。
    body = re.sub(r'"graphic_verify_html_url"\s*:\s*"[^"]*"', '"graphic_verify_html_url":""', body)
    body = re.sub(r'\{\s*"k"\s*:\s*"graphic_verify_html_url"\s*,\s*"v"\s*:\s*"[^"]*"',
                  '{"k":"graphic_verify_html_url","v":""', body)
    # anti_addiction_switch=1 时 SDK 可能强制实名/真人验证；置 0 关闭
    body = re.sub(r'\{\s*"k"\s*:\s*"anti_addiction_switch"\s*,\s*"v"\s*:\s*"1"',
                  '{"k":"anti_addiction_switch","v":"0"', body)
    # real_switch=1 时 SDK 强制实名认证（防沉迷实名弹窗）；置 0 关闭，跳过实名认证
    body = re.sub(r'\{\s*"k"\s*:\s*"real_switch"\s*,\s*"v"\s*:\s*"1"',
                  '{"k":"real_switch","v":"0"', body)
    return body


def auto_login_success():
    """返回录制里任一 auto_login 成功响应（body, ctype），用于账号旁路。"""
    for k in REC:
        if "auto_login" in k and REC[k].get("status") == 200:
            return REC[k].get("body"), REC[k].get("ctype", "application/json")
    return None, None


def _is_account_path(path: str) -> bool:
    """判定是否为账号/登录类请求（用于未命中时做旁路）。

    2026-11-08 修正：Mica SDK 3.0.0.22 的登录走
      POST /sms/phone_login   发送验证码
      POST /phone/sms_login   提交验证码换 token
    两者都不含 "/login" 子串（是 "_login"），原判定全部落到 generic ok，
    响应里没有 token，SDK 就卡在验证码环节永远等不到登录成功。
    这里补 sms / phone / verify 类路径，使其回放 auto_login 成功响应。
    """
    p = path.split("?")[0].lower()
    if (p.startswith("/account/") or p.startswith("/sdk")
            or p.endswith("/login") or "/login" in p):
        return True
    return any(k in p for k in ("/sms", "/phone", "verify", "verification"))


def _is_analytics_path(path):
    """埋点/统计类接口：离线环境无真实后端，一律放行 200，
    不因录制到的 5xx（如 /tracking/sdk_login 的 502）中止登录流程。"""
    p = path.split("?")[0].lower()
    return any(k in p for k in ("/tracking/", "sdk_login", "ad-track",
                               "track-api", "/slog", "/analytics", "sdk_log"))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print(f"[gw] {fmt % args}", flush=True)

    # ---------------------------------------------------------- helpers
    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _respond(self, status, body, ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _forward_real(self, method, path, body):
        """record 模式：转发给真服。目标域名取请求头的 Host，
        这样同一网关能同时接管 *.sunborngame.com 与阿里云 OSS 等不同域名。"""
        host = self.headers.get("Host") or REAL_HOST
        url = f"https://{host}{path}"
        print(f"[gw]   upstream {url}", flush=True)
        req = urllib.request.Request(url, data=body if body else None, method=method)
        for h in ("Content-Type", "User-Agent", "Accept", "Authorization"):
            v = self.headers.get(h)
            if v:
                req.add_header(h, v)
        ctx = ssl.create_default_context()
        try:
            with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:
            print(f"[gw] 转发失败 {path}: {e}", flush=True)
            return 502, b'{"code":502,"msg":"upstream fail"}'

    # ---------------------------------------------------------- verbs
    def _handle(self, method):
        path = self.path
        body = self._read_body()
        host = self.headers.get("Host") or REAL_HOST
        k = key_of(method, path, body, host)
        print(f"[gw] {MODE} {method} {path} body={len(body)}B", flush=True)
        if body:
            print(f"[gw]   req: {body[:500]!r}", flush=True)

        if MODE == "record":
            status, rbody = self._forward_real(method, path, body)
            with LOCK:
                REC[k] = {"status": status, "ctype": "application/json",
                          "body": rbody.decode("utf-8", "replace")}
                json.dump(REC, open(REC_FILE, "w", encoding="utf-8"),
                          ensure_ascii=False, indent=1)
            print(f"[gw]   => {status} {len(rbody)}B  recorded", flush=True)
            print(f"[gw]   resp: {rbody[:500]!r}", flush=True)
            self._respond(status, rbody)
        else:  # offline
            # 埋点/统计类接口离线环境无真实后端，强制返回 200 成功，
            # 避免游戏因录制到的 5xx（如 /tracking/sdk_login 502）中止登录
            if _is_analytics_path(path):
                rbody = b'{"code":0,"msg":"","data":{}}'
                print(f"[gw]   => 埋点接口离线放行 200 {len(rbody)}B", flush=True)
                self._respond(200, rbody)
                return
            hit, mk = lookup(method, host, path, body)
            if hit is not None:
                if mk != key_of(method, path, body, host):
                    print(f"[gw]   前缀兜底命中: {mk[:80]}", flush=True)
                rbody = hit["body"]
                if LOCAL_IP:
                    # 把录制里的云服 IP 改写为本地 stub 地址（仅离线回放；record 模式不经此分支）
                    rbody = rbody.replace(GAME_IP, LOCAL_IP)
                if BYPASS_VERIFY and ("config" in path):
                    rbody = transform_config(rbody)
                    print(f"[gw]   config 绕过：已剥离 graphic_verify / anti_addiction", flush=True)
                if REISSUE_TOKEN:
                    rbody = reissue_token(rbody).encode("utf-8")   # 凭证续期
                else:
                    rbody = rbody.encode("utf-8")                  # 原始字节（连官服用）
                print(f"[gw]   => replay {hit['status']} {len(rbody)}B", flush=True)
                self._respond(hit["status"], rbody, hit.get("ctype", "application/json"))
            else:
                # 未命中：账号/登录类请求做服务端绕过，回放 auto_login 成功，避免短信/图形验证
                if BYPASS_VERIFY and _is_account_path(path):
                    ab, act = auto_login_success()
                    if ab:
                        rbody = (reissue_token(ab) if REISSUE_TOKEN else ab).encode("utf-8")
                        print(f"[gw]   => 账号旁路：返回 auto_login 成功（绕过验证码） {len(rbody)}B", flush=True)
                        self._respond(200, rbody, act)
                        return
                rbody = b'{"code":0,"msg":"","data":{}}'
                print(f"[gw]   => MISS, generic ok", flush=True)
                self._respond(200, rbody)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")


def main():
    global PREFIX_INDEX
    PREFIX_INDEX = build_prefix_index(REC)
    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError as e:
        we = getattr(e, "winerror", None)
        if we == 10013:
            raise SystemExit(
                "[!] 网关端口 %d bind 被拒（winerror 10013）。常见原因：落在 Windows 保留段"
                "（Hyper-V/模拟器会动态占用，如 8372-8471）或需要管理员权限（<1024）。"
                "换端口：改 gateway/state.json 的 ports.gw 或设 NC_GW_PORT。" % PORT)
        if we == 10048:
            raise SystemExit(
                "[!] 网关端口 %d 已被占用（见 gateway.log）。先 `nc.py serve stop` 或结束占用进程。" % PORT)
        raise
    # 发布包不预置私钥：直接单独启动网关时也要能自愈出本机证书。
    import gen_certs
    gen_certs.ensure()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print(f"[*] gateway {MODE} listening :{PORT}  (rec={len(REC)} 条)", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
