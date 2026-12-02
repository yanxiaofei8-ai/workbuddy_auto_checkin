#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从本地豆包电脑版客户端导出已登录账号的 Cookie（Windows）。

用途
----
为 doubao_checkin.py 的 GitHub Actions 云端运行准备 Cookie Secret。
无需关闭豆包客户端：用 SQLite immutable 只读模式绕过独占锁。

原理
----
  1. Local State 的 os_crypt.encrypted_key → base64 → 去 DPAPI 前缀 → CryptUnprotectData 得 AES key；
  2. Cookie encrypted_value 为 v10/v11：nonce=enc[3:15]，tag=末16字节，密文=enc[15:-16]，
     用 AESGCM(key).decrypt(nonce, 密文+tag, None)；
  3. DB version≥24 时解密结果前 32 字节是 host sha256，必须截掉。

用法
----
  python doubao_export.py            # 自动挑当前登录账号，导出到本地缓存 + 打印 Secret 字符串
  python doubao_export.py --profile "Profile 2"   # 指定 profile
  python doubao_export.py --secret    # 只输出可粘贴到 GitHub Secret 的纯 JSON（便于管道/复制）
  python doubao_export.py --output scripts/_account_b.json  # 双账号：导出到不同文件避免覆盖

多账号说明：客户端同一时刻只有一个账号是活跃登录态。要导出另一个账号的 Cookie，
请在客户端切换到该账号后再运行本工具（两账号分别导出、分别更新各自的 GitHub Secret）。
"""

import argparse
import base64
import ctypes
from ctypes import wintypes
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


# --------------------------------------------------------------------------- DPAPI
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_byte))]


def dpapi_unprotect(blob):
    inp = _BLOB(len(blob), ctypes.cast(ctypes.create_string_buffer(blob), ctypes.POINTER(ctypes.c_byte)))
    out = _BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out))
    if not ok:
        raise RuntimeError("CryptUnprotectData 失败")
    data = ctypes.string_at(out.pbData, out.cbData)
    ctypes.windll.kernel32.LocalFree(out.pbData)
    return data


def aes_key(user_data_dir):
    with open(os.path.join(user_data_dir, "Local State"), "r", encoding="utf-8") as f:
        ls = json.load(f)
    raw = base64.b64decode(ls["os_crypt"]["encrypted_key"])
    if raw.startswith(b"DPAPI"):
        raw = raw[5:]
    return dpapi_unprotect(raw)


def decrypt_value(enc, host, key):
    if not enc:
        return ""
    if enc[:3] in (b"v10", b"v11"):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce, bt = enc[3:15], enc[15:]
        body, tag = bt[:-16], bt[-16:]
        v = AESGCM(key).decrypt(nonce, body + tag, None)
        if len(v) >= 32 and hashlib.sha256(host.encode()).digest() == v[:32]:
            v = v[32:]
        return v.decode("utf-8", "replace")
    return enc.decode("utf-8", "replace")


# --------------------------------------------------------------------------- Cookie 库
def open_cookies_immutable(path):
    """以 immutable 只读打开被客户端独占的 Cookie 库；失败则回退到带共享标志的句柄读取。"""
    try:
        con = sqlite3.connect("file:" + path + "?immutable=1", uri=True)
        con.execute("select count(*) from cookies").fetchone()
        return con, None
    except Exception:
        pass
    # 用 CreateFileW 以最大共享模式读取（部分 profile 仍可被这种方式打开）
    try:
        k = ctypes.windll.kernel32
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.CreateFileW.restype = wintypes.HANDLE
        h = k.CreateFileW(path, 0x80000000, 0x1 | 0x2 | 0x4, None, 3, 0x80, None)
        if h not in (None, -1, 0xFFFFFFFFFFFFFFFF):
            try:
                size = k.GetFileSizeW(h, None)
                buf = ctypes.create_string_buffer(size)
                read = wintypes.DWORD()
                k.ReadFile(h, buf, size, ctypes.byref(read), None)
                tmp = os.path.join(tempfile.gettempdir(), "db_export_" + str(abs(hash(path))) + ".db")
                with open(tmp, "wb") as f:
                    f.write(buf.raw[:read.value])
                return sqlite3.connect(tmp), tmp
            finally:
                k.CloseHandle(h)
    except Exception:
        pass
    raise IOError("Cookie 库被独占且无法只读打开: %s" % os.path.basename(os.path.dirname(os.path.dirname(path))))


def read_profile(user_data_dir, profile, key):
    cpath = os.path.join(user_data_dir, profile, "Network", "Cookies")
    if not os.path.isfile(cpath):
        return None
    con, tmp = open_cookies_immutable(cpath)
    try:
        version = None
        try:
            version = int(con.execute("select value from meta where key='version'").fetchone()[0])
        except Exception:
            pass
        rows = con.execute(
            "select host_key,name,encrypted_value,expires_utc from cookies "
            "where host_key like '%doubao.com'").fetchall()
    finally:
        con.close()
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass

    cookies = {}
    expiry = {}
    for host, name, enc, exp in rows:
        val = decrypt_value(enc, host, key)
        if not val or "<fail:" in val:
            continue
        cookies[name] = val
        # Chromium 时间是 1601-01-01 起的微秒
        if exp and exp > 0:
            try:
                dt = datetime.datetime(1601, 1, 1) + datetime.timedelta(microseconds=exp)
                expiry[name] = dt
            except Exception:
                pass
    return {"profile": profile, "cookies": cookies, "expiry": expiry, "version": version}


def current_uid(cookies):
    """从 multi_sids + sessionid 判断当前登录账号（sessionid 的 sid 对应哪个 uid）。"""
    ms = cookies.get("multi_sids", "")
    # 形如 uid:sid|uid:sid ，分隔符可能是 %3A %7C
    decoded = ms.replace("%3A", ":").replace("%7C", "|")
    pairs = []
    for seg in decoded.split("|"):
        if ":" in seg:
            uid, sid = seg.split(":", 1)
            if uid.isdigit() and len(uid) >= 10:
                pairs.append((uid, sid))
    session = cookies.get("sessionid", "")
    for uid, sid in pairs:
        if session and sid and session.startswith(sid[:8]):
            return uid
    # 退而求其次：x-tt-multi-sids 或第一段
    if pairs:
        return pairs[0][0]
    ids = re.findall(r"(\d{10,})", ms)
    return ids[0] if ids else ""


def mask(uid):
    if not uid:
        return "未知"
    return uid[:3] + "*" * (len(uid) - 7) + uid[-4:] if len(uid) > 7 else uid[:1] + "***"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", help="指定 profile（如 'Default' 或 'Profile 2'）；默认自动挑选当前登录账号")
    ap.add_argument("--secret", action="store_true", help="只输出可粘贴到 GitHub Secret 的纯 JSON")
    ap.add_argument("--output", help="本地缓存输出路径；默认 scripts/_profile2_cookies.json")
    args = ap.parse_args()

    if os.name != "nt":
        print("仅支持 Windows", file=sys.stderr)
        return 2

    localapp = os.environ.get("LOCALAPPDATA")
    ud = os.path.join(localapp, "Doubao", "User Data")
    if not os.path.isdir(ud):
        print("未找到豆包用户数据目录: %s" % ud, file=sys.stderr)
        return 2

    try:
        key = aes_key(ud)
    except Exception as exc:
        print("AES key 解密失败: %s" % exc, file=sys.stderr)
        return 2

    profiles = []
    if args.profile:
        r = read_profile(ud, args.profile, key)
        if r:
            profiles.append(r)
    else:
        # 自动发现含 doubao Cookie 的 profile
        for name in os.listdir(ud):
            p = os.path.join(ud, name, "Network", "Cookies")
            if os.path.isfile(p):
                try:
                    r = read_profile(ud, name, key)
                except Exception as exc:
                    print("跳过 %s: %s" % (name, str(exc)[:60]), file=sys.stderr)
                    continue
                if r and r["cookies"]:
                    profiles.append(r)

    if not profiles:
        print("未找到任何含豆包 Cookie 的 profile", file=sys.stderr)
        return 3

    # 挑 Cookie 最完整（关键项最多）的作为当前登录账号
    KEY_FIELDS = {"sessionid", "sessionid_ss", "sid_tt", "multi_sids", "odin_tt", "uid_tt", "s_v_web_id"}
    def score(r):
        return len(KEY_FIELDS & set(r["cookies"]))
    profiles.sort(key=score, reverse=True)
    chosen = profiles[0]

    cookies = chosen["cookies"]
    uid = current_uid(cookies)
    expiry = chosen["expiry"]

    # 关键 Cookie 完整性检查
    missing = sorted(KEY_FIELDS - set(cookies))
    if missing:
        print("警告: 缺少关键 Cookie: %s" % ", ".join(missing), file=sys.stderr)

    # 有效期提示（取 sessionid）
    sess_exp = expiry.get("sessionid")
    days_left = None
    if sess_exp:
        days_left = (sess_exp - datetime.datetime.now()).days
        print("登录态有效期至 %s（约 %d 天）" % (sess_exp.strftime("%Y-%m-%d"), days_left), file=sys.stderr)

    payload = {"cookies": cookies, "account_id": uid, "profile": chosen["profile"]}

    if args.secret:
        # 纯 JSON，便于重定向到文件或复制到剪贴板
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    # 本地缓存（供 doubao_checkin.py 直接读取）
    cache = args.output or os.path.join(HERE, "_profile2_cookies.json")
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)

    print("已导出 profile: %s" % chosen["profile"], file=sys.stderr)
    print("当前账号: %s" % mask(uid), file=sys.stderr)
    print("Cookie 数: %d" % len(cookies), file=sys.stderr)
    print("本地缓存: %s" % cache, file=sys.stderr)
    print("\n===== 以下内容粘贴到 GitHub Secret: DOUBAO_COOKIES =====")
    print(json.dumps(payload, ensure_ascii=False))
    print("===== 结束 =====")
    if days_left is not None and days_left <= 7:
        print("\n⚠️ 登录态即将到期，建议尽快在客户端重新登录后再次导出。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
