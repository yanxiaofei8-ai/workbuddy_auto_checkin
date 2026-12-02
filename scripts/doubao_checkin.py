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

多账号
------
本脚本一次只处理一个账号。云端由 workflow 起多个 job，每个 job 把对应
账号的 Cookie 注入同一个环境变量 DOUBAO_COOKIES，并用 DOUBAO_ACCOUNT_LABEL
标注账号别名（仅用于通知文案区分）。

Cookie 来源（三选一，按优先级）
-----------------------------
  - 云端：环境变量 DOUBAO_COOKIES = 完整 Cookie 的 JSON 对象字符串
          （由 doubao_export.py 从本地客户端导出后存入 GitHub Secret）
  - 本地：环境变量 DOUBAO_COOKIE_FILE 指定的缓存文件
  - 本地：脚本同目录 _profile2_cookies.json（doubao_export.py 默认产物）

无活动资格
----------
部分账号登录态有效但未被发放签到活动，服务端返回 code=2 / campaign not found。
这与登录态失效（code=710012001 / login invalid）不同。此时返回
status="no_campaign" 并正常退出，不判失败、不重复领取，通知里明确标注；
一旦平台向该账号开放活动，无需改代码即会自动生效。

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
    path = (os.environ.get("DOUBAO_COOKIE_FILE") or "").strip() or os.path.join(HERE, "_profile2_cookies.json")
    if not os.path.isfile(path):
        raise RuntimeError("未找到 Cookie：请设置 DOUBAO_COOKIES / DOUBAO_COOKIE_FILE，或运行 doubao_export.py 生成本地缓存")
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
    """查签到状态。返回 (state_dict, ok, note)。

    note == "NO_CAMPAIGN"：登录态有效但该账号当前没有签到活动资格
    （code=2 / campaign not found），调用方应跳过，而不是判为执行失败。
    """
    code, raw = post(DETAIL_PATH, params, {"campaign_group_code": GROUP}, cookies)
    if code != 200:
        return {}, False, "状态查询 HTTP %s" % code
    obj = parse_json(raw)
    biz = obj.get("code")
    msg = str(obj.get("message") or obj.get("msg") or "").lower()
    if biz == 2 or "campaign not found" in msg:
        return {}, False, "NO_CAMPAIGN"
    if biz not in (0, None):
        return {}, False, "状态查询业务码 %s" % biz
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
        "label": (os.environ.get("DOUBAO_ACCOUNT_LABEL") or "").strip(),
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
        if note == "NO_CAMPAIGN":
            result["status"] = "no_campaign"
            result["action"] = "skipped_no_campaign"
            result["msg"] = "该账号当前无签到活动资格（campaign not found），已跳过；活动开放后自动生效"
            return result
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
            status = res.get("status")
            label = res.get("label") or ""
            acct = ("%s / %s" % (label, res.get("account"))) if label else res.get("account")
            if status == "ok":
                title, outcome = "【豆包签到成功 ✅】", "成功"
            elif status == "no_campaign":
                title, outcome = "【豆包签到 ⚠️ 该账号暂无活动】", "已跳过"
            else:
                title, outcome = "【豆包签到失败 ⚠️】", "需要关注"

            if status == "no_campaign":
                lines = [title, "账号: %s" % acct, "执行结果: 已跳过",
                         "说明: %s" % (res.get("msg") or "-")]
            else:
                lines = [
                    title,
                    "账号: %s" % acct,
                    "执行结果: %s" % outcome,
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

    return 0 if res.get("status") in ("ok", "no_campaign") else 1


if __name__ == "__main__":
    sys.exit(main())
