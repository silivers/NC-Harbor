#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""首次安装时生成本地网关 CA / 服务器证书（发布包不预置任何私钥）。

生成物（全部落在 gateway/ 目录，随本机保存，不随包分发）：
    ca.key / ca.crt         本地 CA（CN=NCOfflineCA，自签）
    srv.key / srv.crt       网关服务器证书，由该 CA 签发
    sysca_db571f82.0        Android 系统证书目录用的 CA 副本
    sysca_0e4b7f54.0        同上（issuer hash 命名）

为什么 sysca 文件名固定：Android 用 subject hash_old 命名系统证书，
CN=NCOfflineCA 的 subject hash_old 恒为 db571f82、issuer hash 为
0e4b7f54，因此换新密钥后文件名不变，设备侧只需重新推送即可。

用法:
    python gateway/gen_certs.py           缺文件才生成（启动链自动调用）
    python gateway/gen_certs.py --force   强制重新签发（安装/换机时执行）
    python gateway/gen_certs.py --check   校验现有证书链一致性，退出码判定
"""
import argparse
import datetime
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

CA_KEY = os.path.join(HERE, "ca.key")
CA_CRT = os.path.join(HERE, "ca.crt")
SRV_KEY = os.path.join(HERE, "srv.key")
SRV_CRT = os.path.join(HERE, "srv.crt")
SYSCA = [os.path.join(HERE, "sysca_db571f82.0"),
         os.path.join(HERE, "sysca_0e4b7f54.0")]

CA_CN = "NCOfflineCA"
SRV_CN = "42lab-login.sunborngame.com"
SAN_DNS = (
    "42lab-login.sunborngame.com",
    "*.sunborngame.com",
    "sunborngame.com",
    "42lab-ad-track-api.sunborngame.com",
    "42lab.cdn.sunborngame.com",
    "gf-yuntu.oss-cn-beijing.aliyuncs.com",
)
ALL_FILES = [CA_KEY, CA_CRT, SRV_KEY, SRV_CRT] + SYSCA

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
except ImportError:
    raise SystemExit(
        "[!] 缺少 cryptography。请先执行：pip install -r requirements.txt")


def _write(path, data, private=False):
    """原子落盘；私钥在 POSIX 上收紧到 600。"""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    if private and os.name != "nt":
        os.chmod(path, 0o600)


def _ca_name():
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_CN)])


def build():
    """生成整套 CA + 服务器证书，返回写出的文件列表。"""
    from cryptography.x509.oid import ExtendedKeyUsageOID

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = _ca_name()
    ca = (x509.CertificateBuilder()
          .subject_name(ca_name)
          .issuer_name(ca_name)
          .public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(days=1))
          .not_valid_after(now + datetime.timedelta(days=3650))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                         critical=True)
          .sign(ca_key, hashes.SHA256()))

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv = (x509.CertificateBuilder()
           .subject_name(x509.Name([
               x509.NameAttribute(NameOID.COMMON_NAME, SRV_CN)]))
           .issuer_name(ca_name)
           .public_key(srv_key.public_key())
           .serial_number(x509.random_serial_number())
           .not_valid_before(now - datetime.timedelta(days=1))
           .not_valid_after(now + datetime.timedelta(days=3650))
           .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                          critical=True)
           .add_extension(x509.SubjectAlternativeName(
               [x509.DNSName(d) for d in SAN_DNS]), critical=False)
           .add_extension(x509.ExtendedKeyUsage(
               [ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
           .sign(ca_key, hashes.SHA256()))

    key_pem = lambda k: k.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption())
    cert_pem = lambda c: c.public_bytes(serialization.Encoding.PEM)

    _write(CA_KEY, key_pem(ca_key), private=True)
    _write(CA_CRT, cert_pem(ca))
    _write(SRV_KEY, key_pem(srv_key), private=True)
    _write(SRV_CRT, cert_pem(srv))
    for path in SYSCA:
        _write(path, cert_pem(ca))
    return ALL_FILES


def ensure():
    """启动链调用：缺任意文件才生成，避免每次启动换证书。"""
    if all(os.path.isfile(p) for p in ALL_FILES):
        return False
    build()
    return True


def check():
    """校验现有证书链、私钥匹配与 SAN，返回 (ok, 说明列表)。"""
    notes = []
    missing = [os.path.basename(p) for p in ALL_FILES if not os.path.isfile(p)]
    if missing:
        return False, ["缺失文件: " + ", ".join(missing)]

    try:
        ca = x509.load_pem_x509_certificate(open(CA_CRT, "rb").read())
        srv = x509.load_pem_x509_certificate(open(SRV_CRT, "rb").read())
        srv_key = serialization.load_pem_private_key(
            open(SRV_KEY, "rb").read(), password=None)
        ca_key = serialization.load_pem_private_key(
            open(CA_KEY, "rb").read(), password=None)
    except Exception as e:
        return False, ["证书读取失败: %s" % e]

    if ca.subject != ca.issuer:
        notes.append("CA 非自签")
    if ca.public_key().public_numbers() != ca_key.public_key().public_numbers():
        notes.append("CA 私钥不匹配")
    if srv.subject != ca.subject and srv.issuer != ca.subject:
        notes.append("服务器证书不是该 CA 签发")
    try:
        srv.verify_directly_issued_by(ca)
    except Exception as e:
        notes.append("证书签名校验失败: %s" % e)
    if srv.public_key().public_numbers() != srv_key.public_key().public_numbers():
        notes.append("服务器私钥不匹配")
    try:
        san = srv.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        lack = [d for d in SAN_DNS if d not in san]
        if lack:
            notes.append("SAN 缺少: " + ", ".join(lack))
    except x509.ExtensionNotFound:
        notes.append("服务器证书缺少 SAN")
    ca_bytes = open(CA_CRT, "rb").read()
    for p in SYSCA:
        if open(p, "rb").read() != ca_bytes:
            notes.append("sysca 副本与 ca.crt 不一致: " + os.path.basename(p))
    return (not notes), notes


def main():
    ap = argparse.ArgumentParser(description="本地网关证书生成器")
    ap.add_argument("--force", action="store_true", help="强制重新签发")
    ap.add_argument("--check", action="store_true", help="校验现有证书链")
    args = ap.parse_args()

    if args.check:
        ok, notes = check()
        if ok:
            print("[OK] 证书链完整：CA 自签、服务器证书匹配、SAN 齐全、sysca 副本一致")
        else:
            for n in notes:
                print("[FAIL]", n)
        return 0 if ok else 1

    if args.force or not ensure():
        files = build()
        print("[OK] 已生成 %d 个证书文件（gateway/）：" % len(files))
        for p in files:
            print("     " + os.path.basename(p))
        print("[*] 首次启动会强制向设备重装 CA（sysca_db571f82.0）")
        return 0

    print("[OK] 证书已存在，跳过生成；--force 可重新签发")
    return 0


if __name__ == "__main__":
    sys.exit(main())
