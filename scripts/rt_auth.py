#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 签到助手 · 长效令牌执行模块

用户一次性显式录入自己的长效令牌后，本模块每次运行时用它换取新的
接口令牌，完成每日签到与 Buddy 旅行，并把轮换出的新令牌回写本机保存，
实现长期自续 —— 之后每次执行都不再依赖客户端是否在运行。

令牌配置方式（均由用户主动发起，本模块只使用、不自行收集）：
  python rt_auth.py --setup-rt '<令牌>'       # 录入令牌字符串
  python rt_auth.py --setup-rt-file <文件>    # 从文件录入
  python rt_auth.py --export-rt               # 导出已配置令牌（备份/迁移用）

日常使用：
  python rt_auth.py                      # 签到 + Buddy 旅行闭环
  python rt_auth.py --check              # 只查询状态
  python rt_auth.py --no-travel          # 只签到
  python rt_auth.py --forget             # 清除本机保存的令牌

安全约定：
  - 令牌仅保存在本机 ~/.workbuddy/checkin-rt.json（POSIX 下 0600）；
  - 任何输出（结果 JSON / 日志 / 推送）都不包含令牌明文；
  - 令牌等同账号钥匙，请勿分享；如需撤销，重新登录客户端即可。
"""

import json
import os
import stat
import sys
import time

import urllib.request
import urllib.error

VERSION = "3.1.8"
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 签到执行模块：签到 / 旅行 / 推送（同目录普通导入）
try:
    import workbuddy_checkin as _wc
except Exception:
    _wc = None

HOME = os.path.expanduser("~")
WORKBUDDY_DIR = os.path.join(HOME, ".workbuddy")
RT_FILE = os.path.join(WORKBUDDY_DIR, "checkin-rt.json")

# 区域选择：默认国内版（cn）；WB_REGION=intl 时切到国际版 workbuddy.ai
# 国际版与国内版接口同构，仅域名与 X-Domain 不同；环境变量隔离，互不影响。
REGION = (os.environ.get("WB_REGION") or "cn").strip().lower()
IS_INTL = REGION == "intl"

# 长效令牌刷新端点（插件网关；与客户端刷新所用的同一官方接口）
PLUGIN_API = "https://www.workbuddy.ai" if IS_INTL else "https://copilot.tencent.com"
REFRESH_DOMAIN = "www.workbuddy.ai" if IS_INTL else "copilot.tencent.com"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"

# 官方签到接口基址（国际版签到/状态接口不带 /v2 前缀，与余额接口一致）
BILLING_BASE = "https://www.workbuddy.ai" if IS_INTL else "https://www.codebuddy.cn/v2"

HTTP_TIMEOUT = 15


# ----------------------------------------------------------------------------
# 令牌读写（0600 / 置空覆盖，不删除文件）
# ----------------------------------------------------------------------------
def read_rt():
    """读取本机保存的长效令牌；不存在或为空返回 None。"""
    try:
        if not os.path.isfile(RT_FILE):
            return None
        with open(RT_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and obj.get("rt"):
            return str(obj["rt"]).strip()
    except Exception:
        return None
    return None


def save_rt(rt, source="manual"):
    """落盘长效令牌（仅本机，POSIX 下 0600）。"""
    os.makedirs(WORKBUDDY_DIR, exist_ok=True)
    obj = {
        "v": 1,
        "rt": rt,
        "source": source,
        "saved_at": int(time.time()),
        "version": VERSION,
    }
    with open(RT_FILE, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(RT_FILE, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        pass
    return obj


def delete_rt():
    """清除令牌：把文件内容置空（保留空文件，不删除文件本身）。"""
    try:
        if os.path.isfile(RT_FILE):
            with open(RT_FILE, "w", encoding="utf-8") as f:
                f.write("{}")
            return True
    except Exception:
        pass
    return False


def rt_info():
    """令牌库状态（脱敏，不含明文）。"""
    try:
        if not os.path.isfile(RT_FILE):
            return {"configured": False}
        with open(RT_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        return {"configured": False, "corrupt": True}
    rt = obj.get("rt") if isinstance(obj, dict) else None
    if not rt:
        return {"configured": False}
    return {
        "configured": True,
        "source": obj.get("source"),
        "saved_at": obj.get("saved_at"),
        "token_masked": _wc.mask_token(rt) if _wc else (rt[:8] + "..."),
    }


# ----------------------------------------------------------------------------
# 令牌获取（用户显式发起的导出 / 录入）
# ----------------------------------------------------------------------------
def _looks_like_token(s):
    """宽松校验：形似接口返回的长效令牌（base64url JWT 三段式）。"""
    s = (s or "").strip()
    return (len(s) >= 200 and s.count(".") == 2
            and all(ch.isalnum() or ch in "-_.~" for ch in s))


def export_rt(save=False):
    """导出已配置令牌的明文（用户显式发起，供备份或迁移设备用）。

    仅读取本脚本此前由用户显式录入并保存在 RT_FILE 的令牌。
    令牌等同账号钥匙，请勿分享。save 参数保留以兼容调用。
    """
    token = read_rt()
    if not token:
        sys.stderr.write(
            "尚未配置长效令牌：请先用 --setup-rt '<令牌>' 或 --setup-rt-file <文件> 录入。\n")
        return 1
    sys.stdout.write(token + "\n")
    sys.stderr.write(
        "[提示] 以上为你的长效令牌明文（等同账号钥匙），请妥善保管，勿分享给他人。\n")
    return 0


def setup_rt(value):
    if not _looks_like_token(value):
        sys.stderr.write("录入失败：内容不像有效的长效令牌"
                         "（应为一整段较长的 base64 串，含两个点号）。\n")
        return 1
    save_rt(value.strip(), source="manual")
    print(json.dumps({
        "status": "ok",
        "action": "rt_saved",
        "token_masked": _wc.mask_token(value) if _wc else "***",
        "file": RT_FILE,
    }, ensure_ascii=False, indent=2))
    return 0


# ----------------------------------------------------------------------------
# 令牌刷新与主流程
# ----------------------------------------------------------------------------
def refresh_token(rt):
    """用长效令牌换取新的接口令牌。返回 dict（接口原始应答）。"""
    req = urllib.request.Request(PLUGIN_API + REFRESH_PATH,
                                 data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Refresh-Token", rt)
    req.add_header("X-Auth-Refresh-Source", "plugin")
    req.add_header("X-Domain", REFRESH_DOMAIN)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"code": -1, "msg": "HTTP %s" % e.code}
    except Exception as e:
        return {"code": -1, "msg": str(e)[:200]}


def run_rt(check_only=False, do_checkin=True, travel_mode="auto",
           location_id=None):
    """主流程：长效令牌 → 换新接口令牌 →（可选）签到 →（可选）派猫猫。"""
    result = {"status": "unknown", "action": None, "points": None,
              "balance": None, "checkin_total_credits": None,
              "msg": "", "detail": {"channel": "rt"}}

    rt = read_rt()
    if not rt:
        result.update(status="need_setup", action="need_rt_setup",
                      msg="尚未配置长效令牌：先运行 "
                          "`python scripts/rt_auth.py --setup-rt '<令牌>'` "
                          "或 --setup-rt-file <文件> 录入，之后即可定时执行签到与旅行。")
        return result

    r = refresh_token(rt)
    if r.get("code") != 0 or not isinstance(r.get("data"), dict):
        result.update(
            status="error", msg="长效令牌刷新失败 code=%s %s（令牌可能已失效，"
                                "请重新导出或录入）" % (r.get("code"), r.get("msg") or ""))
        return result

    data = r["data"]
    at = data.get("accessToken") or ""
    new_rt = data.get("refreshToken") or ""
    if not at:
        result.update(status="error", msg="刷新应答缺少接口令牌，请稍后重试")
        return result

    # 轮换出的新长效令牌回写本机（写失败不影响本次签到；旧令牌仍可用作兜底）
    rotated = bool(new_rt and new_rt != rt)
    if rotated:
        try:
            save_rt(new_rt, source="refresh")
        except Exception:
            result["detail"]["rt_rewritten"] = False
    result["detail"]["rt_rotated"] = rotated
    result["detail"]["token_masked"] = _wc.mask_token(at) if _wc else "***"

    # ---- 签到 ----
    if do_checkin:
        ck = _wc._do_checkin(BILLING_BASE, at, check_only)
        result["status"] = ck.get("status", result["status"])
        result["action"] = ck.get("action")
        result["points"] = ck.get("points")
        # balance = 账户真实可用积分余额（资源汇总接口）
        # checkin_total_credits = 本期签到活动累计发放积分，二者口径不同
        result["balance"] = ck.get("balance")
        result["checkin_total_credits"] = ck.get("checkin_total_credits")
        result["msg"] = ck.get("msg", "")
        result["detail"].update(ck.get("detail", {}))

    # ---- Buddy 旅行 ----
    if travel_mode != "off":
        travel = _wc._run_travel(at, auto=(travel_mode == "auto"),
                                 location_id=location_id)
        result["travel"] = travel
        if travel.get("available"):
            result["msg"] = _wc._append_travel_msg(result.get("msg", ""), travel)
        if not do_checkin:
            result["status"] = "ok" if travel.get("available") else "error"
            result["action"] = "travel"
            if not travel.get("available"):
                result["msg"] = "查询派猫猫旅行状态失败（请确认令牌有效且网络正常）"

    return result


def _need_setup_json():
    print(json.dumps({
        "version": VERSION,
        "status": "need_setup",
        "action": "need_rt_setup",
        "msg": "本通道需要一次性配置你的长效令牌（等同账号钥匙，仅保存在本机）。",
        "steps": [
            "1. 准备好你自己的长效令牌（等同账号钥匙）",
            "2. 运行 `python scripts/rt_auth.py --setup-rt '<令牌>'` 录入"
            "（或使用 --setup-rt-file <文件> 从文件录入）",
            "3. 或使用你已保管的令牌：`python scripts/rt_auth.py --setup-rt '<令牌>'`"
            " / `--setup-rt-file <文件>`",
            "4. 配置一次后，运行 `python scripts/rt_auth.py` 即可自动签到与派遣，"
            "且不再要求客户端处于运行状态",
        ],
        "note": "令牌仅保存在本机（0600）；--forget 可随时置空清除。",
    }, ensure_ascii=False, indent=2))


def main():
    argv = sys.argv[1:]
    if "--version" in argv:
        print("rt_auth %s" % VERSION)
        return 0
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    if "--info" in argv:
        print(json.dumps({"version": VERSION, "rt": rt_info()},
                         ensure_ascii=False, indent=2))
        return 0
    if "--forget" in argv:
        ok = delete_rt()
        print(json.dumps({"status": "ok" if ok else "noop",
                          "action": "rt_forget",
                          "note": "已置空覆盖本机令牌文件。"},
                         ensure_ascii=False, indent=2))
        return 0
    if "--export-rt" in argv:
        return export_rt(save=("--save" in argv))
    if "--setup-rt" in argv:
        try:
            idx = argv.index("--setup-rt")
            val = argv[idx + 1]
        except (IndexError, ValueError):
            sys.stderr.write("--setup-rt 后需跟令牌字符串。\n")
            return 1
        return setup_rt(val)
    if "--setup-rt-file" in argv:
        try:
            idx = argv.index("--setup-rt-file")
            path = argv[idx + 1]
            with open(path, "r", encoding="utf-8") as f:
                val = f.read().strip()
        except (IndexError, ValueError, OSError) as e:
            sys.stderr.write("--setup-rt-file 后需跟有效的令牌文件路径（%s）。\n"
                             % str(e)[:120])
            return 1
        return setup_rt(val)

    if _wc is None:
        sys.stderr.write("签到执行模块缺失，无法运行。\n")
        return 1

    check_only = ("--check-only" in argv or "--check" in argv
                  or "--status" in argv)
    no_notify = "--no-notify" in argv
    no_travel = "--no-travel" in argv
    travel_only = "travel" in argv
    travel_auto_flag = "--travel-auto" in argv

    if "--push-channels" in argv:
        try:
            idx = argv.index("--push-channels")
            _wc._PUSH_CHANNELS = [c.strip() for c in
                                  argv[idx + 1].split(",") if c.strip()]
        except (IndexError, ValueError):
            sys.stderr.write("[push] --push-channels 后需跟逗号分隔的渠道名\n")
    if "--confirm-paid" in argv:
        _wc._PUSH_CONFIRM_PAID = True

    location_id = None
    if "--location" in argv:
        try:
            idx = argv.index("--location")
            location_id = int(argv[idx + 1])
        except (ValueError, IndexError):
            sys.stderr.write("[travel] --location 需为整数（1-4），已忽略\n")

    if travel_only:
        do_checkin = False
        travel_mode = "auto" if travel_auto_flag else "readonly"
    else:
        do_checkin = True
        if no_travel:
            travel_mode = "off"
        elif check_only:
            travel_mode = "readonly"
        else:
            travel_mode = "auto"

    try:
        res = run_rt(check_only=check_only, do_checkin=do_checkin,
                     travel_mode=travel_mode, location_id=location_id)
    except Exception as e:
        res = {"status": "error", "action": None, "points": None,
               "msg": "脚本未捕获异常: %s" % e, "detail": {"channel": "rt"}}

    if res.get("status") == "need_setup":
        print(json.dumps(res, ensure_ascii=False, indent=2))
        _need_setup_json()
        return 1

    if not no_notify and res.get("status") != "ok":
        try:
            _wc._push_failure(res)
        except Exception:
            pass
    if not no_notify and res.get("status") == "ok":
        try:
            _wc._push_success(res)
        except Exception:
            pass
    if not no_notify:
        try:
            _wc.notify_system(res)
        except Exception:
            pass

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
