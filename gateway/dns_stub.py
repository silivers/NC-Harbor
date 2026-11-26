#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3 断网登录 · 本地 DNS 服务（设备 iptables 把 udp/tcp 53 DNAT 到这里）。

规则：
  - 查询名以 .sunborngame.com 结尾（或等于）→ 回动态探测到的 PC 内网 IP
    （来源 NC_HIJACK_IP > 本机选路），这样 SDK 的 HTTPS 网关、埋点域名全部落到
    PC 上的 gateway_stub。
  - 其他域名 → 转发上游 DNS（119.29.29.29），超时回 NXDOMAIN（断网下自然失败）。

用法: python dns_stub.py [秒数]   # 不给秒数则常驻
"""
import os
import socket
import socketserver
import struct
import sys
import threading

import nc_runtime  # 同目录：端口/路径的唯一真相源

# 端口来自统一运行时（NC_DNS_PORT > gateway/state.json > 默认）。
DNS_PORT = int(nc_runtime.ports()["dns"])
LISTEN = ("0.0.0.0", DNS_PORT)
UPSTREAM = ("119.29.29.29", 53)
# 透传模式：NC_DNS_MODE=pass 时全部域名走上游转发，不劫持任何域名。
# 用途：切回官服登录（官方抓包 / 官方账号验证）。默认不设 = 劫持模式（现状不变）。
PASS_MODE = os.environ.get("NC_DNS_MODE", "").strip().lower() == "pass"


def _detect_local_ip():
    """探测本机内网 IP，避免写死（DHCP 换 IP 后旧值会失效）。

    启动脚本 start_offline.py 会通过环境变量 NC_HIJACK_IP 注入探测结果；
    单独运行时这里自己探测一次。
    """
    env = os.environ.get("NC_HIJACK_IP", "").strip()
    if env:
        return env
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        if s:
            s.close()


HIJACK_IP = _detect_local_ip()
SUFFIX = "sunborngame.com"
# 额外精确劫持：资源版本检查走阿里云 OSS
EXTRA_HIJACK = {"gf-yuntu.oss-cn-beijing.aliyuncs.com"}

# DNS 报文辅助


def read_name(pkt, off):
    labels = []
    while True:
        if off >= len(pkt):
            break
        n = pkt[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:                      # 压缩指针
            ptr = struct.unpack(">H", pkt[off:off + 2])[0] & 0x3FFF
            sub, _ = read_name(pkt, ptr)
            labels.append(sub)
            off += 2
            break
        labels.append(pkt[off + 1:off + 1 + n].decode("ascii", "replace"))
        off += 1 + n
    return ".".join(l for l in labels if l), off


def build_resp(query, qname, ip):
    """构造 A 记录响应。"""
    tid = query[:2]
    flags = struct.pack(">H", 0x8180)             # QR=1, RD=1, RA=1
    hdr = tid + flags + query[4:6] + struct.pack(">HHH", 1, 0, 0)
    # question 原样（从 header 后开始到 question 结束）
    q_end = 12
    while q_end < len(query) and query[q_end] != 0:
        q_end += 1 + query[q_end]
    q_end += 1
    if q_end + 4 > len(query):
        return None
    question = query[12:q_end + 4]
    # answer: name ptr + A IN 1 TTL + 4B ip
    ans = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 300, 4) + socket.inet_aton(ip)
    return hdr + question + ans


def build_nxdomain(query):
    tid = query[:2]
    flags = struct.pack(">H", 0x8183)
    return tid + flags + query[4:12]


class UDPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        try:
            qname, _ = read_name(data, 12)
        except Exception:
            return
        if not PASS_MODE and (qname.endswith(SUFFIX) or qname in EXTRA_HIJACK):
            resp = build_resp(data, qname, HIJACK_IP)
            print(f"[dns] HIJACK {qname} -> {HIJACK_IP}", flush=True)
            if resp:
                sock.sendto(resp, self.client_address)
        else:
            # 转发上游
            try:
                up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                up.settimeout(3)
                up.sendto(data, UPSTREAM)
                r, _ = up.recvfrom(4096)
                sock.sendto(r, self.client_address)
                print(f"[dns] fwd {qname}", flush=True)
            except Exception:
                print(f"[dns] fwd-fail {qname} (NXDOMAIN)", flush=True)
                sock.sendto(build_nxdomain(data), self.client_address)


class TCPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(3)
            data = self.request.recv(4096)
            if len(data) < 14:
                return
            qname, _ = read_name(data[2:], 10)
            if not PASS_MODE and (qname.endswith(SUFFIX) or qname in EXTRA_HIJACK):
                resp = build_resp(data[2:], qname, HIJACK_IP)
                self.request.sendall(struct.pack(">H", len(resp)) + resp)
            else:
                up = socket.create_connection(UPSTREAM, 3)
                up.sendall(data)
                r = up.recv(4096)
                self.request.sendall(r)
                up.close()
        except Exception:
            pass


class UDPServer(socketserver.ThreadingUDPServer):
    allow_reuse_address = True


class TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def main():
    secs = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    try:
        us = UDPServer(LISTEN, UDPHandler)
        ts = TCPServer(LISTEN, TCPHandler)
    except OSError as e:
        we = getattr(e, "winerror", None)
        if we == 10013:
            raise SystemExit(
                "[!] DNS 端口 %d 需要管理员权限，且可能被上次提权会话的孤儿进程占用。"
                " 请以管理员身份运行 `python nc.py serve restart`，或设置 NC_DNS_PORT 为非特权端口（默认 15353）。" % DNS_PORT)
        if we == 10048:
            raise SystemExit(
                "[!] DNS 端口 %d 已被占用（见 dns.log）。先 `nc.py serve stop` 或结束占用进程。" % DNS_PORT)
        raise
    threading.Thread(target=ts.serve_forever, daemon=True).start()
    mode = "PASS(全部走上游)" if PASS_MODE else f"hijack *.{SUFFIX} -> {HIJACK_IP}"
    print(f"[*] dns stub on :{DNS_PORT}  mode: {mode}", flush=True)
    if secs:
        threading.Timer(secs, lambda: os._exit(0)).start()
    us.serve_forever()


if __name__ == "__main__":
    main()
