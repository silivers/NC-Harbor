#!/usr/bin/env python3
# Reliable screenshot helper for ancient adb 1.0.26.29 (no exec-out; /data & /sdcard
# absolute paths get rewritten to PC-relative when they are the last `shell` token).
# Workaround: run the whole capture+encode as ONE device-shell command using a
# RELATIVE path inside /sdcard, then pull base64 over stdout. No file-pull needed.
import sys, base64, subprocess, os

NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def pick_device():
    """动态选取设备：优先 NC_ADB，否则 adb devices 里第一台在线设备。"""
    env = os.environ.get("NC_ADB", "").strip()
    if env:
        return env
    try:
        out = subprocess.run(["adb", "devices"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, creationflags=NO_WIN,
                             timeout=20).stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
    except Exception as e:
        print("[!] adb devices 失败: %s" % e, file=sys.stderr)
    raise RuntimeError("没有在线的 adb 设备；先连接设备或设置 NC_ADB")


def shot(local):
    dev = pick_device()
    cmd = ("cd /sdcard && rm -f __ncshot.png && screencap -p __ncshot.png "
           "&& cat __ncshot.png | base64")
    proc = subprocess.run(["adb", "-s", dev, "shell", cmd],
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=NO_WIN)
    raw = proc.stdout.decode("ascii", "ignore")
    data = "".join(c for c in raw if c in
                   "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
    data += "=" * ((-len(data)) % 4)
    png = base64.b64decode(data)
    if len(png) < 1000:
        raise RuntimeError(f"screenshot too small ({len(png)} bytes) - likely truncated")
    with open(local, "wb") as f:
        f.write(png)
    print(f"wrote {local} ({len(png)} bytes)")

if __name__ == "__main__":
    local = sys.argv[1] if len(sys.argv) > 1 else "_shots/current.png"
    os.makedirs(os.path.dirname(local), exist_ok=True)
    shot(local)
