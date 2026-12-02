#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包电脑版「每日签到领积分」自动签到（本地 / GitHub Actions 双模式）。

技术背景
--------
复用豆包电脑版客户端自身的签到接口，用已登录账号的 Cookie 调用：

  1) 查状态  POST https://www.doubao.com/alice/ug/campaign/v3/detail/
             body: {"campaign_group_code": "pc_incentive_task_mvp_v3"}
             -> data.tasks[] 中 campaign_code == "daily_signin" 的
                daily_checkin.checked_in_today / reward_status / continuous_days

  2) 执行签到 POST https://www.doubao.com/alice/ug/campaign/landing/checkin
             body: {"scene": "pc_incentive_task_mvp_v3"}
             -> code=0, data.checked_in / idempotent / reward_amount

该接口幂等：当天已签到时再次调用返回 idempotent=true，不会重复发奖。

Cookie 来源（二选一）
-------------------
  - 云端：环境变量 DOUBAO_COOKIES = 完整 Cookie 的 JSON 对象字符串
          （由 doubao_export.py 从本地客户端导出后存入 GitHub Secret）
  - 本地：脚本同目录 _profile2_cookies.json（doubao_export.py 生成）

接口参数
--------
平台查询参数从豆包电脑版客户端 2.32.6 抓包固化；device_id 走环境变量
DOUBAO_DEVICE_ID 可覆盖，web_id 自动取 Cookie 的 s_v_web_id。

安全约定
--------
  - Cookie 明文只在进程内存中使用，不写入日志、不回显；
  - 通知里账号只显示脱敏 ID；推送状态只记录渠道名与结果。
"""

import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

GROUP = "pc_incentive_task_mvp_v3"
DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
CHECKIN_PATH = "/alice/ug/campaign/landing/checkin"
BASE = "https://www.doubao.com"

# 客户端 2.32.6 抓包固化的平台参数（已实测可用）
DEFAULT_DEVICE_ID = "3704685116285483"
PLATFORM = {
    "version_code": "20800",
    "aid": "497858",
    "device_platform": "web",
    "web_platform": "desktop",
    "use-olympus-account": "1",
    "samantha_web": "1",
    "pc_version": "2.32.6",
    "doubao_pc_version": "5.72.66",
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 DoubaoDesktop/2.32.6")


# --------------------------------------------------------------------------- Cookie
def load_cookies():
    """返回 {name: value}。优先环境变量 DOUBAO_COOKIES，其次本地缓存文件。"""
    raw = (os.environ.get("DOUBAO_COOKIES") or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and "cookies" in obj and isinstance(obj["cookies"], dict):
                obj = obj["cookies"]
            if isinstance(obj, dict) and obj:
                return {str(k): str(v) for k, v in obj.items()}
        except Exception as exc:
            raise RuntimeError("DOUBAO_COOKIES 不是合法 JSON: %s" % exc)
    path = os.path.join(HERE, "_profile2_cookies.json")
    if not os.path.isfile(path):
        raise RuntimeError("未找到 Cookie：请设置 DOUBAO_COOKIES 或运行 doubao_export.py 生成本地缓存")
    with open(path, "r", encoding="utf-8") as f:
        obj = json.load(f)
    if "cookies" in obj:
        obj = obj["cookies"]
    if not obj:
        raise RuntimeError("Cookie 缓存为空")
    return {str(k): str(v) for k, v in obj.items()}


def cookie_header(cookies):
    # 过滤掉空值与双下划线开头的内部字段
    return "; ".join("%s=%s" % (k, v) for k, v in cookies.items()
                     if v and not k.startswith("__"))


def account_id(cookies):
    """从 multi_sids + sessionid 解出当前登录账号 ID（脱敏用）。

    multi_sids 形如 uid:sid|uid:sid（分隔符可能被编码为 %3A / %7C）。
    当前登录账号 = sessionid 前缀所匹配的那一对，而不是第一个 uid。
    """
    import re
    ms = cookies.get("multi_sids", "").replace("%3A", ":").replace("%7C", "|")
    pairs = []
    for seg in ms.split("|"):
        if ":" in seg:
            uid, sid = seg.split(":", 1)
            if uid.isdigit() and len(uid) >= 10:
                pairs.append((uid, sid))
    session = cookies.get("sessionid", "")
    for uid, sid in pairs:
        if session and sid and session.startswith(sid[:8]):
            return uid
    if pairs:
        return pairs[0][0]
    ids = re.findall(r"(\d{10,})", ms)
    return ids[0] if ids else ""


def mask_id(uid):
    if not uid:
        return "未知账号"
    return uid[:3] + "*" * (len(uid) - 7) + uid[-4:] if len(uid) > 7 else uid[:1] + "***"


# --------------------------------------------------------------------------- 请求
def build_params(cookies):
    params = dict(PLATFORM)
    device_id = (os.environ.get("DOUBAO_DEVICE_ID") or "").strip() or DEFAULT_DEVICE_ID
    params["tea_uuid"] = hashlib.sha256(("doubao-dev:" + device_id).encode()).hexdigest()
    web_id = cookies.get("s_v_web_id", "")
    if web_id:
        params["web_id"] = web_id
    return params


def post(path, params, body, cookies):
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    headers = {
        "Content-Type": "application/json",
        "Referer": "https://www.doubao.com/pc/agent-explore",
        "Origin": "https://www.doubao.com",
        "User-Agent": UA,
        "Cookie": cookie_header(cookies),
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return -1, str(e)


def parse_json(raw):
    try:
        return json.loads(raw)
    except Exception:
        return {}


# --------------------------------------------------------------------------- 业务
def query_status(params, cookies):
    """查签到状态。返回 (state_dict, ok, note)。"""
    code, raw = post(DETAIL_PATH, params, {"campaign_group_code": GROUP}, cookies)
    if code != 200:
        return {}, False, "状态查询 HTTP %s" % code
    obj = parse_json(raw)
    if obj.get("code") not in (0, None):
        return {}, False, "状态查询业务码 %s" % obj.get("code")
    tasks = ((obj.get("data") or {}).get("tasks")) or []
    for t in tasks:
        if t.get("campaign_code") == "daily_signin":
            dc = t.get("daily_checkin") or {}
            return {
                "checked_in_today": bool(dc.get("checked_in_today")),
                "reward_status": dc.get("reward_status"),
                "continuous_days": dc.get("continuous_days"),
                "last_checkin_date": dc.get("last_checkin_date"),
                "total_days": dc.get("total_days"),
                "reward_amount": (dc.get("reward") or {}).get("reward_amount"),
                "task_status": t.get("task_status"),
            }, True, ""
    return {}, False, "活动中未找到 daily_signin 任务（可能账号无此活动）"


def do_checkin(params, cookies):
    """执行签到。返回 (data_dict, ok, note)。"""
    code, raw = post(CHECKIN_PATH, params, {"scene": GROUP}, cookies)
    if code != 200:
        return {}, False, "签到 HTTP %s" % code
    obj = parse_json(raw)
    if obj.get("code") not in (0, None):
        return {}, False, "签到业务码 %s" % obj.get("code")
    return obj.get("data") or {}, True, ""


def run():
    result = {
        "status": "error",
        "account": "",
        "action": "",
        "checked_in_today": None,
        "continuous_days": None,
        "idempotent": None,
        "reward_amount": None,
        "msg": "",
    }
    try:
        cookies = load_cookies()
    except Exception as exc:
        result["msg"] = str(exc)
        return result

    uid = account_id(cookies)
    result["account"] = mask_id(uid)

    params = build_params(cookies)

    # 1) 先查状态
    state, ok, note = query_status(params, cookies)
    if not ok:
        result["msg"] = note
        return result
    result["checked_in_today"] = state.get("checked_in_today")
    result["continuous_days"] = state.get("continuous_days")

    if state.get("checked_in_today"):
        result["status"] = "ok"
        result["action"] = "already"
        result["idempotent"] = True
        result["reward_amount"] = state.get("reward_amount")
        result["msg"] = "今日已签到（状态查询确认），跳过重复领取"
        return result

    # 2) 未签到 → 执行签到
    data, ok, note = do_checkin(params, cookies)
    if not ok:
        result["msg"] = note
        return result
    result["status"] = "ok"
    result["action"] = "checked_in"
    result["checked_in_today"] = bool(data.get("checked_in"))
    result["idempotent"] = bool(data.get("idempotent"))
    result["continuous_days"] = data.get("continuous_days")
    result["reward_amount"] = data.get("reward_amount")
    result["msg"] = "签到成功" if not data.get("idempotent") else "幂等返回（今日已签到）"
    return result


def main():
    res = run()
    print(json.dumps(res, ensure_ascii=False))

    # 可选：复用 cloud_run.py 的推送通道（三渠道）
    if os.environ.get("DOUBAO_NOTIFY") == "1":
        try:
            import cloud_run
            ok = res.get("status") == "ok"
            title = "【豆包签到成功 ✅】" if ok else "【豆包签到失败 ⚠️】"
            lines = [
                title,
                "账号: %s" % res.get("account"),
                "执行结果: %s" % ("成功" if ok else "需要关注"),
                "动作: %s" % (res.get("action") or "-"),
                "今日已签到: %s" % res.get("checked_in_today"),
                "连续签到: %s 天" % (res.get("continuous_days") if res.get("continuous_days") is not None else "-"),
                "单次奖励: %s 积分" % (res.get("reward_amount") if res.get("reward_amount") is not None else "-"),
                "说明: %s" % (res.get("msg") or "-"),
            ]
            text = "\n".join(lines)
            targets = [
                ("飞书", (os.environ.get("FEISHU_WEBHOOK") or "").strip(), cloud_run.feishu_body),
                ("企业微信", (os.environ.get("WECOM_WEBHOOK") or "").strip(), cloud_run.wecom_body),
            ]
            cloud_run.notify_all(text, targets)
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as f:
                    f.write("### 豆包每日签到\n\n```text\n%s\n```\n\n" % text)
        except Exception as exc:
            print("推送失败: %s" % exc, file=sys.stderr)

    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
