#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# cron: 0 8 * * *
"""
京东 Cookie(jdck) 有效性检测 + 失效禁用 + 企业微信通知（呆呆面板版）
================================================================================
运行在呆呆面板定时任务里，纯标准库，无需 pip 依赖。

能力：
  1. 通过面板 API 读取所有 JD_COOKIE 环境变量（兼容青龙多账号 & 分隔格式）
     - 已禁用条目同样读取，但不发送检测请求；仅在报告/通知中标注列出
     - 已禁用账号不参与统计、不触发禁用动作、不计入连续失效计数
  2. 对启用中的账号逐账号双接口交叉校验（GetJDUserInfoUnion 主 + islogin 备）：
       任一接口判有效即视为有效；仅当两个接口都明确失效才判失效；
       网络异常/风控导致的无法判断一律记为「异常」，绝不禁用（防误杀）
  3. 失效账号自动禁用（双保险，避免误杀有效 pt_key）：
       保险A：双接口交叉验证 —— 任一接口判有效即视为有效，仅双接口都确认失效才判失效
       保险B：连续失效确认 —— 需连续 N 次（默认 2）判失效才真正禁用，首次只记录
       - 单账号条目失效 -> 整条 enabled=false（value 保留，可随时恢复）
       - 多账号条目部分失效 -> 移除失效账号后写回，原值备份到本地文件
       - 多账号条目全部失效 -> 整条 enabled=false
       - 网络异常/风控导致的"无法判断"一律记为异常，绝不禁用
  4. 企业微信通知：有效、无效、已禁用都推送（走面板已配置的推送渠道）
  5. 非面板环境可降级为只读检测（直接读 JD_COOKIE 环境变量 / jdCookies.txt）

用法：
  python3 jd_ck_check.py                 # 检测 + 禁用 + 通知（默认全开）
  python3 jd_ck_check.py --dry-run       # 只预览会禁用哪些，不写入、不通知
  python3 jd_ck_check.py --no-disable    # 只检测 + 通知，不改动环境变量
  python3 jd_ck_check.py --no-notify     # 不推送通知
  python3 jd_ck_check.py --json          # JSON 格式报告
  python3 jd_ck_check.py --quiet         # 只打印失效/异常账号
  python3 jd_ck_check.py --debug         # 打印各接口原始返回，定位误判原因

可选环境变量：
  JD_COOKIE                  兜底 cookie（非面板模式使用），多账号用 & 分隔
  JD_CK_CHECK_DELAY          账号间检测间隔秒数，默认 0.3（防风控）
  JD_CK_CHECK_DISABLE=0      关闭自动禁用（等同 --no-disable）
  JD_CK_CHECK_FAIL_THRESHOLD 连续失效几次才禁用，默认 2；设 1 则立即禁用
  JD_CK_CHECK_NOTIFY=0       关闭通知（等同 --no-notify）
  JD_CK_CHECK_NOTIFY_CHANNEL 指定通知渠道名或类型，如 wecom_bot / 我的企业微信
                             不设则用面板默认推送渠道（含你已配好的企业微信）
  WECOM_WEBHOOK_URL          非面板模式下的企业微信群机器人 webhook（兜底直发）

面板自动注入（无需手动配置）：
  DAIDAI_API_BASE / DAIDAI_TOKEN / DAIDAI_NOTIFY_URL / DAIDAI_TOKEN
  DAIDAI_NOTIFY_CHANNEL_ID / DAIDAI_SCRIPTS_DIR

退出码：0=全部有效  1=存在失效/异常  2=未读到任何 cookie
================================================================================
"""

import os
import re
import sys
import json
import time
import argparse
from datetime import datetime
from urllib import request, error
from urllib.parse import unquote, urlencode

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.0 Mobile/15E148 Safari/604.1"
)
# islogin 接口用 jdapp UA（与 faker2/jd_CheckCK.js 一致），机房 IP 上更不容易被风控
UA_JDAPP = (
    "jdapp;iPhone;10.1.2;15.0;network/wifi;"
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148;supportJDSHWK/1"
)
URL_INFO = "https://me-api.jd.com/user_new/info/GetJDUserInfoUnion"
URL_LOGIN = "https://plogin.m.jd.com/cgi-bin/ml/islogin"
BACKUP_FILE = "jd_ck_disabled_backup.jsonl"
STATE_FILE = "jd_ck_fail_state.json"   # 连续失效计数（防单次风控误判禁用）
ENV_NAMES = ("JD_COOKIE", "JD_COOKIES")
DEBUG = False   # --debug 时打开，打印每个接口的原始返回，便于定位误判


def _dbg(msg):
    if DEBUG:
        print("[debug] " + msg, file=sys.stderr)


def _state_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), STATE_FILE)


def account_key(cookie):
    """账号稳定标识：优先 pt_pin，取不到则用 cookie 前 32 字符。"""
    m = re.search(r"pt_pin=([^;]+)", cookie) or re.search(r"pin=([^;]+)", cookie)
    if m:
        try:
            return "pin:" + unquote(m.group(1))
        except Exception:
            return "pin:" + m.group(1)
    return "ck:" + (cookie or "")[:32]


def load_fail_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_fail_state(state):
    try:
        with open(_state_path(), "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        _dbg("保存连续失效状态失败: %s" % e)


# ==================================================================
# 一、Cookie 有效性检测（与青龙多账号格式兼容）
# ==================================================================
def _http_get(url, cookie, referer, host=None, timeout=12, ua=None):
    headers = {
        "Cookie": cookie,
        "User-Agent": ua or UA,
        "Accept": "*/*",
        "Accept-Language": "zh-cn",
        "Referer": referer,
        "Connection": "close",
    }
    if host:
        headers["Host"] = host
    req = request.Request(url, headers=headers)
    with request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def _parse_json_loose(body):
    """兼容纯 JSON 与 JSONP（如 GetJDUserInfoUnion({...})）两种响应。"""
    body = (body or "").strip()
    if not body.startswith("{"):
        s, e = body.find("{"), body.rfind("}")
        if s >= 0 and e > s:
            body = body[s:e + 1]
    try:
        return json.loads(body)
    except Exception:
        return None


def check_by_info(cookie):
    """主接口 me-api，返回 (status, nickname)；无法判断返回 None。"""
    try:
        body = _http_get(
            URL_INFO, cookie,
            "https://home.m.jd.com/myJd/newhome.action?sceneval=2&ufc=&",
            host="me-api.jd.com",
        )
        _dbg("info 原始返回: %s" % body[:300])
        data = _parse_json_loose(body)
    except Exception as e:
        _dbg("info 请求异常: %s" % e)
        return None
    if not isinstance(data, dict) or "retcode" not in data:
        _dbg("info 无 retcode，判为无法判断")
        return None
    rc = str(data.get("retcode"))
    if rc == "0":
        nickname = ""
        try:
            nickname = data["data"]["userInfo"]["baseInfo"]["nickname"] or ""
        except Exception:
            pass
        if not nickname:
            m = re.search(r"pt_pin=([^;]+)", cookie) or re.search(r"pin=([^;]+)", cookie)
            if m:
                nickname = unquote(m.group(1))
        return ("valid", nickname)
    # 只有明确的"未登录"信号才判失效；其它 retcode 交给备用接口，避免误杀
    if rc in ("1001", "99") or data.get("msg") in ("not login", "Not Login"):
        return ("invalid", "")
    _dbg("info retcode=%s 非明确失效信号，交给备用接口" % rc)
    return None


def check_by_login(cookie):
    """备用接口 islogin，返回 (status, nickname)；无法判断返回 None。"""
    try:
        body = _http_get(URL_LOGIN, cookie, "https://h5.m.jd.com/", timeout=10, ua=UA_JDAPP)
        _dbg("islogin 原始返回: %s" % body[:200])
    except Exception as e:
        _dbg("islogin 请求异常: %s" % e)
        return None
    text = (body or "").strip()
    # 新版返回 JSON：{"islogin":"1"} 或 {"islogin":1}  —— 之前当成纯文本解析是误判主因之一
    if text.startswith("{"):
        data = _parse_json_loose(text)
        if isinstance(data, dict) and "islogin" in data:
            flag = str(data.get("islogin"))
            if flag == "1":
                return ("valid", "")
            if flag == "0":
                return ("invalid", "")
        return None
    # 老版返回纯文本 "1" / "0"（可能带引号）
    text = text.strip('"').strip("'")
    if text == "1":
        return ("valid", "")
    if text == "0":
        return ("invalid", "")
    return None


def check_one(cookie):
    """
    双接口交叉验证，原则：宁可放过，不可误杀。
      - 任一接口判有效  -> valid
      - 两个接口都明确判失效 -> invalid（才允许触发禁用）
      - 其余情况（网络异常/单方失效/无法判断）-> unknown，绝不触发禁用
    """
    r1 = check_by_info(cookie)
    r2 = check_by_login(cookie)
    _dbg("交叉验证: info=%s | islogin=%s" % (r1, r2))
    statuses = [r[0] for r in (r1, r2) if r is not None]
    if "valid" in statuses:
        chosen = r1 if (r1 and r1[0] == "valid") else r2
        return ("valid", chosen[1])
    if len(statuses) == 2 and all(s == "invalid" for s in statuses):
        return ("invalid", "")
    return ("unknown", "")


def account_name(cookie):
    m = re.search(r"pt_pin=([^;]+)", cookie) or re.search(r"pin=([^;]+)", cookie)
    if m:
        try:
            return unquote(m.group(1))[:40]
        except Exception:
            return m.group(1)[:40]
    m = re.search(r"(?:pt_key|wskey)=([^;]{0,8})", cookie)
    return (m.group(1) + "...") if m else "未识别账号"


def split_accounts(value):
    """把一个 JD_COOKIE 值拆成账号列表，保留原始账号片段（& 分隔）。"""
    parts = re.split(r"[&\n]+", value or "")
    accounts = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if "pt_key=" in p or "wskey=" in p:
            accounts.append(p if p.endswith(";") else p + ";")
    return accounts


def normalize_cookie(part):
    """确保单个账号片段以分号结尾。"""
    part = part.strip()
    return part if part.endswith(";") else part + ";"


# ==================================================================
# 二、呆呆面板 API 客户端
# ==================================================================
class DaidaiClient:
    def __init__(self):
        self.base = os.environ.get("DAIDAI_API_BASE", "").rstrip("/")
        self.token = os.environ.get("DAIDAI_TOKEN", "")

    @property
    def available(self):
        return bool(self.base and self.token)

    def api(self, method, path, payload=None, timeout=15):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "ignore")
        except error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")
            raise RuntimeError("%s %s 失败: %s %s" % (method, path, err.code, detail))
        return json.loads(body) if body else None

    def list_envs(self, name):
        query = urlencode({"keyword": name, "all": "1"})
        result = self.api("GET", "/envs?" + query) or {}
        # keyword 是模糊匹配，这里按 name 精确过滤
        return [item for item in (result.get("data") or []) if item.get("name") == name]

    def update_env(self, env_id, **fields):
        return self.api("PUT", "/envs/%s" % env_id, fields)

    def notify_http(self, title, content, **kwargs):
        payload = {"title": title, "content": content}
        payload.update(kwargs)
        return self.api("POST", "/notifications/send", payload)


# ==================================================================
# 三、通知（有效/无效都发，走面板已配置的企业微信渠道）
# ==================================================================
def build_notification(channel):
    """构造面板通知调用参数。channel 为空则广播到默认推送渠道。"""
    opts = {}
    if channel:
        # 纯数字按渠道 ID，wecom 相关按渠道类型，其余按渠道名
        if channel.isdigit():
            opts["channel_id"] = int(channel)
        elif channel in {"wecom_bot", "wecom_app", "wechatwork", "企业微信", "企微"}:
            opts["channel_type"] = "wecom_bot" if channel in {"wecom_bot", "wechatwork"} else "wecom_app"
        else:
            opts["channel_name"] = channel
    return opts


def send_notify(client, title, content, channel=None):
    """优先面板内置 notify 模块；失败则回退 HTTP 接口 / 企业微信 webhook。"""
    sent = []

    # 1) 面板内置 helper（最稳，自动读 DAIDAI_NOTIFY_* 环境变量）
    try:
        scripts_dir = os.environ.get("DAIDAI_SCRIPTS_DIR", "")
        if scripts_dir and scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import notify as _notify  # type: ignore
        low = (channel or "").lower()
        if low in {"wecom_bot", "wechatwork", "企业微信", "企微"}:
            # 青龙兼容函数，精确发到企业微信机器人渠道
            _notify.wecom_bot(title, content)
        elif low == "wecom_app":
            _notify.wecom_app(title, content)
        elif channel and channel.isdigit():
            _notify.send(title, content, channel_id=int(channel))
        elif channel:
            _notify.send(title, content, channel_name=channel)
        else:
            # 不指定 -> 广播到面板「默认推送」渠道（含你已配好的企业微信）
            _notify.send(title, content)
        sent.append("面板 notify 模块")
    except Exception:
        pass

    if sent:
        return sent

    # 2) HTTP 接口（面板内注入了 DAIDAI_TOKEN 时可用）
    if client.available:
        try:
            client.notify_http(title, content, **build_notification(channel))
            sent.append("HTTP /notifications/send")
            return sent
        except Exception:
            pass

    # 3) 非面板环境：企业微信机器人 webhook 直发
    webhook = os.environ.get("WECOM_WEBHOOK_URL", "")
    if webhook:
        try:
            payload = {"msgtype": "text", "text": {"content": title + "\n\n" + content}}
            req = request.Request(
                webhook,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with request.urlopen(req, timeout=15) as resp:
                resp.read()
            sent.append("企业微信 webhook")
        except Exception:
            pass

    return sent


# ==================================================================
# 四、失效禁用
# ==================================================================
def backup_disabled(records):
    """把被移除/禁用的账号写到本地 jsonl，便于误操作后恢复。"""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), BACKUP_FILE)
        with open(path, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return path
    except Exception:
        return None


def apply_disable(client, env_records, dry_run):
    """
    对含失效账号的环境变量条目执行禁用。
    env_records: [{env_id, name, original_value, accounts:[...], invalid:[...]}]
    返回动作描述列表。
    """
    actions = []
    backup = []

    for rec in env_records:
        invalid_set = set(rec["invalid"])
        accounts = rec["accounts"]
        valid = [a for a in accounts if a not in invalid_set]
        env_id = rec["env_id"]

        if not valid:
            # 全部失效 -> 整条禁用，value 保留
            action = "禁用整条 %s(id=%s)：全部 %d 个账号失效" % (
                rec["name"], env_id, len(accounts))
            if not dry_run:
                try:
                    client.update_env(env_id, enabled=False)
                except Exception as exc:
                    action += " [失败: %s]" % exc
            actions.append(action)
            backup.append({
                "time": datetime.now().isoformat(timespec="seconds"),
                "action": "disable_env",
                "env_id": env_id,
                "name": rec["name"],
                "value": rec["original_value"],
            })
        else:
            # 部分失效 -> 移除失效账号，写回剩余
            new_value = "&".join(normalize_cookie(a) for a in valid)
            action = "更新 %s(id=%s)：移除 %d 个失效，保留 %d 个" % (
                rec["name"], env_id, len(accounts) - len(valid), len(valid))
            if not dry_run:
                try:
                    client.update_env(env_id, value=new_value, enabled=True)
                except Exception as exc:
                    action += " [失败: %s]" % exc
            actions.append(action)
            backup.append({
                "time": datetime.now().isoformat(timespec="seconds"),
                "action": "remove_invalid",
                "env_id": env_id,
                "name": rec["name"],
                "original_value": rec["original_value"],
                "new_value": new_value,
                "removed": [a for a in accounts if a in invalid_set],
            })

    if backup and not dry_run:
        backup_disabled(backup)
    return actions


# ==================================================================
# 五、主流程
# ==================================================================
def _is_enabled(value):
    """面板 enabled 字段可能是 bool / 0-1 / 字符串，统一判定。缺失视为启用。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no", "disabled", "禁用")
    return bool(value)


def collect_panel_envs(client):
    """从面板 API 收集所有 JD_COOKIE 条目（含已禁用），返回待处理列表。"""
    records = []
    seen_ids = set()
    for name in ENV_NAMES:
        for item in client.list_envs(name):
            env_id = item.get("id")
            if env_id in seen_ids:
                continue
            seen_ids.add(env_id)
            accounts = split_accounts(item.get("value", ""))
            if accounts:
                enabled = _is_enabled(item.get("enabled"))
                records.append({
                    "env_id": env_id,
                    "name": item.get("name"),
                    "original_value": item.get("value", ""),
                    "enabled": enabled,
                    "accounts": accounts,
                })
    if DEBUG:
        off = [r["name"] for r in records if not r["enabled"]]
        _dbg("读取到 %d 条环境变量，其中已禁用 %d 条：%s" % (len(records), len(off), off))
    return records


def collect_fallback_envs():
    """非面板模式：从环境变量或本地文件读取。"""
    raw = (os.environ.get("JD_COOKIE") or os.environ.get("JD_COOKIES") or "").strip()
    if not raw:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jdCookies.txt")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
    accounts = split_accounts(raw)
    if not accounts:
        return []
    return [{
        "env_id": "local",
        "name": "JD_COOKIE(本地)",
        "original_value": raw,
        "enabled": True,
        "accounts": accounts,
    }]


def build_report(results, total, actions, mode):
    valid = [r for r in results if r["status"] == "valid"]
    invalid = [r for r in results if r["status"] == "invalid"]
    unknown = [r for r in results if r["status"] == "unknown"]
    disabled = [r for r in results if r["status"] == "disabled"]
    lines = [
        "京东 Cookie 检测报告",
        "时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "来源：%s" % ("呆呆面板环境变量" if mode == "panel" else "本地环境变量/文件"),
        "账号总数：%d" % total,
        "✅ 有效：%d" % len(valid),
        "❌ 失效：%d" % len(invalid),
        "⚠️ 异常：%d" % len(unknown),
        "🔒 已禁用(未检测)：%d" % len(disabled),
        "",
    ]
    if valid:
        lines.append("【有效账号】")
        for r in valid:
            nick = (" (%s)" % r["nickname"]) if r["nickname"] else ""
            lines.append("  ✅ %s%s" % (r["name"], nick))
        lines.append("")
    if invalid:
        lines.append("【失效账号】")
        for r in invalid:
            cnt = r.get("fail_count")
            th = r.get("threshold")
            if cnt and th and cnt < th:
                lines.append("  ❌ %s（连续失效 %d/%d 次，暂不禁用）" % (r["name"], cnt, th))
            else:
                lines.append("  ❌ %s" % r["name"])
        lines.append("")
    if unknown:
        lines.append("【检测异常】")
        for r in unknown:
            lines.append("  ⚠️ %s" % r["name"])
        lines.append("")
    if disabled:
        lines.append("【已禁用账号（未检测，仅列出）】")
        for r in disabled:
            env = ""
            if r.get("env_name"):
                env = "（环境变量 %s, id=%s）" % (r["env_name"], r["env_id"])
            lines.append("  🔒 %s%s" % (r["name"], env))
        lines.append("")
    if actions:
        lines.append("【禁用动作】")
        for a in actions:
            lines.append("  · " + a)
        lines.append("")
    if invalid:
        lines.append("说明：仅「双接口确认失效」且「连续失效达阈值」才禁用；首次判失效只记录不禁用。")
    if unknown:
        lines.append("异常账号多为网络抖动/风控，未做禁用；可用 --debug 查看接口原始返回。")
    if disabled:
        lines.append("已禁用账号已在面板停用：本次未检测、不参与统计、不触发禁用；如需检测请先在面板启用该环境变量。")
    return "\n".join(lines), valid, invalid, unknown, disabled


def main():
    parser = argparse.ArgumentParser(description="京东 Cookie 检测 + 失效禁用 + 企业微信通知")
    parser.add_argument("--json", action="store_true", help="JSON 格式输出")
    parser.add_argument("--quiet", action="store_true", help="仅输出失效/异常账号")
    parser.add_argument("--valid-only", action="store_true", help="仅输出有效 cookie 字符串")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不禁用、不通知")
    parser.add_argument("--no-disable", action="store_true", help="不改动环境变量")
    parser.add_argument("--no-notify", action="store_true", help="不推送通知")
    parser.add_argument("--debug", action="store_true", help="打印各接口原始返回，用于定位误判")
    args = parser.parse_args()

    global DEBUG
    DEBUG = args.debug

    client = DaidaiClient()
    mode = "panel" if client.available else "local"

    try:
        delay = float(os.environ.get("JD_CK_CHECK_DELAY", "0.3"))
    except ValueError:
        delay = 0.3

    # 收集待检测的环境变量条目
    if mode == "panel":
        try:
            env_records = collect_panel_envs(client)
        except Exception as exc:
            print("❌ 读取面板环境变量失败：%s" % exc)
            return 2
    else:
        env_records = collect_fallback_envs()

    if not env_records:
        msg = "未读取到 JD_COOKIE：请在面板「环境变量」配置 JD_COOKIE，或放 jdCookies.txt 到脚本目录"
        print(json.dumps({"error": msg}, ensure_ascii=False) if args.json else "❌ " + msg)
        return 2

    # 逐账号检测
    results = []
    flat = []
    for rec in env_records:
        for account in rec["accounts"]:
            flat.append((rec, account))

    for idx, (rec, account) in enumerate(flat):
        name = account_name(account)
        enabled = rec.get("enabled", True)
        if enabled:
            status, nickname = check_one(account)
        else:
            # 已禁用的环境变量条目：照常读取，但不发检测请求；只在报告/通知里列出
            status, nickname = "disabled", ""
            _dbg("%s 所在环境变量已禁用，跳过检测" % name)
        results.append({
            "index": idx + 1,
            "name": name,
            "nickname": nickname,
            "status": status,
            "cookie": account,
            "env_id": rec["env_id"],
            "env_name": rec.get("name"),
            "enabled": enabled,
        })
        if enabled and idx < len(flat) - 1 and delay > 0:
            time.sleep(delay)

    invalid = [r for r in results if r["status"] == "invalid"]
    valid = [r for r in results if r["status"] == "valid"]
    disabled = [r for r in results if r["status"] == "disabled"]   # 已禁用，未检测

    # —— 连续失效确认：只有连续 N 次被判失效才真正禁用 ——
    # 阈值默认 2（即首次判失效只记一次、不禁用；下次仍失效才禁用）。
    # 设 JD_CK_CHECK_FAIL_THRESHOLD=1 可关掉这个缓冲（立即禁用）。
    try:
        threshold = max(1, int(os.environ.get("JD_CK_CHECK_FAIL_THRESHOLD", "2")))
    except ValueError:
        threshold = 2
    state = load_fail_state()
    # 已禁用的账号清掉历史失效计数，避免将来在面板重新启用时被旧计数立即禁用
    for r in disabled:
        state.pop(account_key(r["cookie"]), None)
    pending = []      # 本轮失效但未达阈值，暂不禁用
    confirmed = []    # 连续失效已达阈值，可以禁用
    for r in invalid:
        key = account_key(r["cookie"])
        cnt = int(state.get(key, 0)) + 1
        state[key] = cnt
        r["fail_count"] = cnt
        r["threshold"] = threshold
        if cnt >= threshold:
            confirmed.append(r)
        else:
            pending.append(r)
            _dbg("%s 连续失效 %d/%d，未达阈值，暂不禁用" % (r["name"], cnt, threshold))
    # 有效的账号清零计数（Cookie 恢复后重新计数）
    for r in valid:
        key = account_key(r["cookie"])
        if key in state:
            state.pop(key, None)
    if invalid or valid or disabled:
        save_fail_state(state)

    # 执行禁用（仅对连续失效达阈值的账号）
    actions = []
    want_disable = (
        not args.no_disable
        and os.environ.get("JD_CK_CHECK_DISABLE", "1").strip().lower() not in ("0", "false", "off")
        and mode == "panel"
    )
    if confirmed and want_disable:
        by_env = {}
        for r in confirmed:
            by_env.setdefault(r["env_id"], []).append(r["cookie"])
        targets = []
        for rec in env_records:
            bad = by_env.get(rec["env_id"], [])
            if bad:
                targets.append({
                    "env_id": rec["env_id"],
                    "name": rec["name"],
                    "original_value": rec["original_value"],
                    "accounts": rec["accounts"],
                    "invalid": bad,
                })
        actions = apply_disable(client, targets, dry_run=args.dry_run)

    # 构造报告 + 通知
    report, valid_list, invalid_list, unknown_list, disabled_list = build_report(
        results, len(flat), actions, mode)

    if args.valid_only:
        for r in results:
            if r["status"] == "valid":
                print(r["cookie"])
    elif args.json:
        out = {
            "total": len(flat),
            "valid": len(valid_list),
            "invalid": len(invalid_list),
            "unknown": len(unknown_list),
            "disabled": len(disabled_list),
            "mode": mode,
            "results": [
                dict(
                    {k: r.get(k) for k in ("index", "name", "nickname", "status", "env_id", "enabled")},
                    **({"fail_count": r["fail_count"], "threshold": r["threshold"]}
                       if r["status"] == "invalid" else {})
                )
                for r in results
            ],
            "actions": actions,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("=" * 56)
        print(report)
        print("=" * 56)

    # 通知：有效/无效都推（用户明确要求）
    want_notify = (
        not args.no_notify
        and not args.dry_run
        and os.environ.get("JD_CK_CHECK_NOTIFY", "1").strip().lower() not in ("0", "false", "off")
    )
    if want_notify:
        if invalid_list or unknown_list:
            title = "❌ 京东Cookie检测：%d 失效 / %d 异常" % (len(invalid_list), len(unknown_list))
        else:
            title = "✅ 京东Cookie检测：%d 个账号全部有效" % len(valid_list)
        if disabled_list:
            title += "（另 %d 个已禁用未检测）" % len(disabled_list)
        channel = os.environ.get("JD_CK_CHECK_NOTIFY_CHANNEL", "").strip()
        sent_via = send_notify(client, title, report, channel=channel)
        if sent_via:
            print("[通知] 已发送：" + "、".join(sent_via))
        else:
            print("[通知] 未发送：无可用通知渠道")

    return 1 if (invalid_list or unknown_list) else 0


if __name__ == "__main__":
    sys.exit(main())
