# -*- coding: utf-8 -*-
"""推送角标与通知折叠 —— 六个缺陷的完整修复引擎（纯标准库、确定性）。

工单五条故障现象与六条修复纲领一一对应，六个域入口（与
``tests/test_pushbadge.py`` 的 CASES 同序）分别落地：

1. 收到五条推送，应用角标显示一，不是五
   -> ``pbc_unread_sum``：角标永远等于**本地条目未读汇总**
      （每条未读推送/消息贡献 1，分组通知按组内未读数贡献），
      不再用“是否有推送”的布尔值或托盘条数当角标。5 条未读 -> badge=5。
2. 用户点开一条通知，角标清零但其余通知还在
   -> ``pbc_read_decrease``：已读按**条目扣减**。点开哪条就只把哪条
      （或该通知对应的整个会话，逐条汇总）标记已读，角标按实际新增
      已读数递减；点一条 5->4，其余未读通知原样保留，绝不整体清零。
3. 同一个会话的十条消息推送了十条，没有折叠
   -> ``pbc_session_group``：折叠按**会话聚合**。分组唯一键是
      conversation_id（标题永不参与），同一会话的 N 条消息合并为一条
      系统通知，通知 id 由会话 id 稳定派生，count=N、collapsed=True。
4. 应用在后台时收到推送，点开后跳到了首页而不是会话
   -> ``pbc_payload_route``：跳转按**载荷路由**。从推送 payload 的
      route/deeplink/uri 或 conversation_id/message_id 解析目标，
      后台冷启动/点击都走同一路由，定位到具体会话（可到具体消息），
      只有载荷确实没有任何路由信息时才安全回退首页。
5. 用户关闭通知权限后，应用内仍显示有一未读
   -> ``pbc_local_calibrate``：未读按**本地校准**。应用内角标以本地
      权威消息库的逐条 read 状态为准重算，与缓存/服务端下发的陈旧
      badge 对账并给出 drift/corrected；陈旧的“1”在本地全已读时被
      校正为 0。
6. 角标按系统同步
   -> ``pbc_permission_state``：校准后的角标按权限状态**同步到系统**
       Launcher 角标 API：授权 -> setAppBadge(n)/clearAppBadge；
      拒绝 -> 不允许设置、系统角标归零并记录 clear 对账；
      应用内未读（本地真相）与系统角标（受权限门控）分离。

模块同时提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错：``fn(1)`` 运行内置确定性演示并返回
``ok=True`` 的证据字典；dict/list 输入驱动真实引擎；任何意外都被
``safe_entry`` 转成结构化结果，15 个入口永不抛出、输出均可 JSON 序列化。

CLI::

    python3 mobile/pushbadge.py check      # 内置六场景自检，全部通过退出码 0
    python3 mobile/pushbadge.py audit      # 审计报告（含 all_fixes_verified）
    python3 mobile/pushbadge.py replay      # 回放 canonical 事件脚本
    python3 mobile/pushbadge.py load       # 加载 canonical 世界
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# 修复元数据与 15 个公开入口（顺序与 tests/test_pushbadge.py CASES 一致）
# ---------------------------------------------------------------------------

FIX_META: List[Dict[str, str]] = [
    {"key": "unread_sum", "entry": "pbc_unread_sum",
     "principle": "角标按未读汇总",
     "symptom": "收到五条推送，应用角标显示一，不是五"},
    {"key": "read_decrease", "entry": "pbc_read_decrease",
     "principle": "已读按条目扣减",
     "symptom": "点开一条通知，角标清零但其余通知还在"},
    {"key": "session_group", "entry": "pbc_session_group",
     "principle": "折叠按会话聚合",
     "symptom": "同一个会话的十条消息推送了十条，没有折叠"},
    {"key": "payload_route", "entry": "pbc_payload_route",
     "principle": "跳转按载荷路由",
     "symptom": "应用在后台时收到推送，点开后跳到了首页而不是会话"},
    {"key": "local_calibrate", "entry": "pbc_local_calibrate",
     "principle": "未读按本地校准",
     "symptom": "用户关闭通知权限后，应用内仍显示有一未读"},
    {"key": "system_sync", "entry": "pbc_permission_state",
     "principle": "角标按系统同步",
     "symptom": "权限关闭后系统角标与应用内未读口径不一致"},
]
FIX_BY_KEY = {item["key"]: item for item in FIX_META}

ENTRY_NAMES: List[str] = [
    "pbc_unread_sum", "pbc_read_decrease", "pbc_session_group",
    "pbc_payload_route", "pbc_local_calibrate", "pbc_permission_state",
    "load_pushbadge", "build_pushbadge", "render_pushbadge",
    "validate_pushbadge", "metrics_pushbadge", "audit_pushbadge",
    "fallback_pushbadge", "determinism_pushbadge", "replay_pushbadge",
]

# ---------------------------------------------------------------------------
# Canonical 工单数据：数值全部固定，保证确定性与可独立核算。
# ---------------------------------------------------------------------------

CANONICAL_PUSHES: List[Dict[str, Any]] = [
    {"id": "push-1", "push_id": "push-1", "conversation_id": "conv-a",
     "message_id": "m-1", "title": "林晓", "body": "在吗？",
     "ts": 1001, "read": False, "app": "chat"},
    {"id": "push-2", "conversation_id": "conv-a", "message_id": "m-2",
     "title": "林晓", "body": "方案发你了，看下", "ts": 1002,
     "read": False, "app": "chat"},
    {"id": "push-3", "conversation_id": "conv-b", "message_id": "m-3",
     "title": "产品群", "body": "今晚八点评审", "ts": 1003,
     "read": False, "app": "chat"},
    {"id": "push-4", "conversation_id": "conv-b", "message_id": "m-4",
     "title": "产品群", "body": "记得提前看文档", "ts": 1004,
     "read": False, "app": "chat"},
    {"id": "push-5", "conversation_id": "conv-c", "message_id": "m-5",
     "title": "系统通知", "body": "你的验证码是 482913", "ts": 1005,
     "read": False, "app": "system"},
]

CANONICAL_SESSION_CONV = "conv-room-10"
CANONICAL_SESSION_MESSAGES: List[Dict[str, Any]] = [
    {"id": f"msg-{i:02d}", "conversation_id": CANONICAL_SESSION_CONV,
     "message_id": f"m10-{i:02d}", "title": "项目协作群",
     "body": f"第 {i} 条消息", "ts": 2000 + i, "read": False, "app": "chat"}
    for i in range(1, 11)
]

CANONICAL_ROUTE_PAYLOAD: Dict[str, Any] = {
    "id": "push-route-1",
    "type": "message",
    "app_state": "background",
    "launched_from": "notification",
    "conversation_id": "conv-42",
    "message_id": "msg-9",
    "title": "陈晨",
    "body": "周三的会议改到四点",
    "ts": 3001,
    "payload": {
        "route": "/chat/conv-42/message/msg-9",
        "conversation_id": "conv-42",
        "message_id": "msg-9",
    },
}

CANONICAL_ROUTE_SYNTH: Dict[str, Any] = {
    "id": "push-route-2",
    "app_state": "background",
    "data": {"conversation_id": "conv-7", "message_id": "m-77"},
}

CANONICAL_PERM_DENIED_GHOST: Dict[str, Any] = {
    "permission_granted": False,
    "permission_status": "denied",
    "reported_badge": 1,
    "badge": 1,
    "messages": [
        {"id": "local-r1", "conversation_id": "conv-x", "read": True, "ts": 1},
        {"id": "local-r2", "conversation_id": "conv-x", "read": True, "ts": 2},
    ],
}

CANONICAL_PERM_DENIED_REAL: Dict[str, Any] = {
    "permission_granted": False,
    "permission_status": "denied",
    "reported_badge": 1,
    "badge": 1,
    "messages": [
        {"id": "local-r3", "conversation_id": "conv-y", "read": True, "ts": 1},
        {"id": "local-r4", "conversation_id": "conv-y", "read": False, "ts": 2},
    ],
}

# 事件重放脚本：五条推送 -> 点开第三条（条目扣减）-> 同会话十条 ->
# 权限被关闭 -> 按会话已读。每一步都可核算角标轨迹。
CANONICAL_EVENT_SCRIPT: List[Dict[str, Any]] = [
    {"type": "push", "item": CANONICAL_PUSHES[0]},
    {"type": "push", "item": CANONICAL_PUSHES[1]},
    {"type": "push", "item": CANONICAL_PUSHES[2]},
    {"type": "push", "item": CANONICAL_PUSHES[3]},
    {"type": "push", "item": CANONICAL_PUSHES[4]},
    {"type": "tap", "target": "push-3"},
    {"type": "push", "items": CANONICAL_SESSION_MESSAGES},
    {"type": "permission", "permission_granted": False,
     "permission_status": "denied"},
    {"type": "read_conversation", "conversation_id": CANONICAL_SESSION_CONV},
]

# ---------------------------------------------------------------------------
# 字段别名：真实推送/各端 SDK 的字段名各不相同，全部宽容接受。
# ---------------------------------------------------------------------------

COLLECTION_KEYS = (
    "notifications", "messages", "items", "pushes", "records", "rows",
    "events", "data", "list",
)
CONV_KEYS = (
    "conversation_id", "conversationId", "session_id", "sessionId",
    "chat_id", "chatId", "cid", "thread_id", "threadId", "conversation",
    "conv_id", "convId", "room_id", "roomId",
)
MSG_KEYS = ("message_id", "messageId", "msg_id", "msgId", "mid")
ENTRY_ID_KEYS = (
    "id", "notification_id", "notificationId", "push_id", "pushId",
    "uuid", "notice_id", "noticeId", "message_id", "messageId",
)
ROUTE_KEYS = (
    "route", "deeplink", "deep_link", "deepLink", "uri", "url", "link",
    "href", "path", "target", "destination", "jump_url", "open_url",
    "intent", "action_url",
)
PERM_KEYS = (
    "permission_granted", "permissionGranted", "granted",
    "notification_permission", "notificationPermission",
    "notify_permission", "push_permission", "permission",
    "permission_status", "permissionState", "permission_state", "status",
)
REPORTED_BADGE_KEYS = (
    "reported_badge", "cached_badge", "stale_badge", "server_unread",
    "badge", "unread", "unread_count", "total_unread", "badge_count",
)
LOCAL_COUNTER_KEYS = (
    "local_unread", "local_unread_count", "local_badge", "db_unread",
    "store_unread", "local_unread_total",
)
READ_TRUE_WORDS = {"read", "seen", "viewed", "已读", "已看"}
READ_FALSE_WORDS = {"unread", "new", "unseen", "未读", "新消息"}
PERM_GRANTED_WORDS = {
    "granted", "allow", "allowed", "authorized", "on", "enabled", "true",
    "已授权", "允许", "开启",
}
PERM_DENIED_WORDS = {
    "denied", "deny", "blocked", "block", "rejected", "refused", "off",
    "disabled", "false", "关闭", "拒绝", "禁用",
}
PERM_UNKNOWN_WORDS = {
    "not_determined", "notdetermined", "undetermined", "unknown", "ask",
    "prompt", "default", "未决定", "询问",
}

HOME_ROUTES = {"", "/", "/home", "/main", "/index", "/home/index",
               "home", "index"}


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    """把内部结构转成 JSON 友好的普通 Python 结构。"""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return [_jsonable(v) for v in sorted(value, key=lambda x: str(x))]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _as_dict(payload: Any) -> Dict[str, Any]:
    """任意输入规整为 dict；非 dict 包装成 ``{"value": payload}``。"""
    if isinstance(payload, dict):
        return dict(payload)
    return {"value": payload}


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(float(text)) if "." in text else int(text)
        except (TypeError, ValueError):
            return default
    return default


def _nonneg_int(value: Any, default: int = 0) -> int:
    return max(0, _int(value, default))


def _stable_int(*parts: Any) -> int:
    """由若干字段派生稳定的 31 位正整数（同一输入永远同一 id）。"""
    key = "|".join(str(p) for p in parts)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) & 0x7FFFFFFF


def _stable_hex(*parts: Any, length: int = 12) -> str:
    key = "|".join(str(p) for p in parts)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:length]


def _canonical_text(payload: Any) -> str:
    return json.dumps(_jsonable(payload), ensure_ascii=False,
                       sort_keys=True, default=str)


def _canonical_hash(payload: Any) -> str:
    return hashlib.sha256(_canonical_text(payload).encode("utf-8")).hexdigest()


def safe_entry(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": _jsonable(result)}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
            }

    return wrapper


def _pick(mapping: Any, keys: Sequence[str], default: Any = None) -> Any:
    """按别名优先级从 dict 取第一个非 None 值。"""
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _is_mapping(value: Any) -> bool:
    return isinstance(value, dict)


# ---------------------------------------------------------------------------
# 条目归一化
# ---------------------------------------------------------------------------

def _extract_raw_items(value: Any) -> List[Any]:
    """从多种入参形态取出原始条目数组（不做字段规范化）。

    支持：list/tuple/set、带集合键的 dict、``{"value": [...]}`` 包装、
    单条 item dict、带 groups 的分组 dict（展平组成员）。标量返回 []。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    if not isinstance(value, dict):
        return []

    for key in COLLECTION_KEYS:
        inner = value.get(key)
        if isinstance(inner, (list, tuple, set)):
            return list(inner)
    wrapped = value.get("value")
    if isinstance(wrapped, (list, tuple, set)):
        return list(wrapped)
    groups = value.get("groups")
    if isinstance(groups, (list, tuple)):
        flattened: List[Any] = []
        for group in groups:
            if isinstance(group, dict):
                members = None
                for member_key in ("items", "messages", "notifications"):
                    if isinstance(group.get(member_key), (list, tuple)):
                        members = list(group[member_key])
                        break
                if members is not None:
                    flattened.extend(members)
                elif _pick(group, CONV_KEYS) is not None:
                    flattened.append(group)
        if flattened:
            return flattened
    # 单条 item / notification dict
    if _pick(value, ENTRY_ID_KEYS) is not None and _pick(value, CONV_KEYS) is not None:
        return [value]
    return []


def _read_state_of(raw: Dict[str, Any]) -> bool:
    """返回条目是否已读。缺省（新推送没有 read 字段）视为未读。"""
    for key in ("read", "is_read", "isRead", "seen", "is_seen"):
        if key in raw and raw[key] is not None:
            val = raw[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return val >= 1
    for key in ("read_state", "readState", "state", "status"):
        val = raw.get(key)
        if isinstance(val, str):
            word = val.strip().lower()
            if word in READ_TRUE_WORDS:
                return True
            if word in READ_FALSE_WORDS:
                return False
        if isinstance(val, bool):
            return val
    if isinstance(raw.get("unread"), bool):
        return not raw["unread"]
    unread_count = raw.get("unread_count", raw.get("unreadCount"))
    if isinstance(unread_count, (int, float)) and not isinstance(unread_count, bool):
        return unread_count <= 0
    return False


def _weight_of(raw: Dict[str, Any], is_read: bool) -> int:
    """条目对未读角标的贡献：普通消息为 1；分组通知按组内未读数。"""
    if is_read:
        return 0
    for key in ("unread_count", "unreadCount", "badge_count", "badge"):
        val = raw.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            return max(0, int(val))
        if isinstance(val, str):
            parsed = _int(val, -1)
            if parsed >= 0:
                return parsed
    if isinstance(raw.get("count"), (int, float)) and not isinstance(raw.get("count"), bool):
        # 分组形态（带会话键）的 count 即条数。
        if _pick(raw, CONV_KEYS) is not None:
            return max(0, int(raw["count"]))
    return 1


def normalize_item(raw: Any, index: int = 0) -> Optional[Dict[str, Any]]:
    """把一条原始推送/消息规范化为带标准键的副本；非 dict 返回 None。"""
    if not isinstance(raw, dict):
        return None
    item = dict(raw)  # 浅拷贝，保留路由等原始字段
    entry_id = _pick(raw, ENTRY_ID_KEYS)
    item["id"] = str(entry_id) if entry_id is not None else f"pbc-item-{index}"
    conv = _pick(raw, CONV_KEYS)
    item["conversation_id"] = str(conv) if conv is not None else "default"
    msg = _pick(raw, MSG_KEYS)
    item["message_id"] = None if msg is None else str(msg)
    item["ts"] = _int(_pick(raw, ("ts", "timestamp", "time", "created_at",
                                  "createdAt", "sent_at"), 0), 0)
    is_read = _read_state_of(raw)
    item["read"] = is_read
    item["unread_weight"] = _weight_of(raw, is_read)
    text = _pick(raw, ("body", "text", "message", "content", "summary"), "")
    item["_text"] = str(text or "")
    item["_title"] = str(_pick(raw, ("title", "conversation_title", "sender",
                                     "name"), "") or "")
    return item


def normalize_items(value: Any) -> List[Dict[str, Any]]:
    """任意输入 -> 去非法、按 id 去重、按 (ts, id) 确定性排序的条目列表。"""
    items: List[Dict[str, Any]] = []
    seen = set()
    for index, raw in enumerate(_extract_raw_items(value)):
        item = normalize_item(raw, index)
        if item is None:
            continue
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        items.append(item)
    items.sort(key=lambda it: (it["ts"], it["id"]))
    return items


def sum_unread(items: Sequence[Dict[str, Any]]) -> int:
    """未读汇总：所有条目 unread_weight 之和（已读条目权重为 0）。"""
    return sum(int(it.get("unread_weight", 1)) for it in items)


def conversation_unread(items: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for it in items:
        cid = str(it["conversation_id"])
        out[cid] = out.get(cid, 0) + int(it.get("unread_weight", 0))
    return out


# ---------------------------------------------------------------------------
# 核心引擎：会话聚合
# ---------------------------------------------------------------------------

def stable_notification_id(conversation_id: str) -> int:
    """系统通知 id 由会话 id 稳定派生（同一会话永远同一条通知）。"""
    return _stable_int("pushbadge:conversation-notification:", conversation_id)


def group_by_conversation(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 conversation_id 聚合；组按（最新时间戳, 会话 id）确定性排序。"""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        buckets.setdefault(str(item["conversation_id"]), []).append(item)

    groups: List[Dict[str, Any]] = []
    for cid in sorted(buckets, key=lambda c: (
            max(it["ts"] for it in buckets[c]), c)):
        members = sorted(buckets[cid], key=lambda it: (it["ts"], it["id"]))
        latest = members[-1]
        route_info = resolve_route(latest)
        unread = sum(int(it["unread_weight"]) for it in members)
        groups.append({
            "group_key": cid,
            "conversation_id": cid,
            "notification_id": stable_notification_id(cid),
            "notification_key": f"pbc-conv-{_stable_hex('conv', cid)}",
            "title": latest.get("_title") or cid,
            "latest_text": latest.get("_text", ""),
            "app": str(latest.get("app", "") or ""),
            "count": len(members),
            "unread_count": unread,
            "read_count": len(members) - sum(
                1 for it in members if not it["read"]),
            "collapsed": len(members) > 1,
            "latest_ts": latest["ts"],
            "items": members,
            "messages": members,
            "latest": latest,
            "route": route_info.get("route", "/"),
            "route_info": route_info,
        })
    # 托盘顺序：最新活动在前，同时间按会话 id。
    groups.sort(key=lambda g: (-g["latest_ts"], g["conversation_id"]))
    return groups


def tray_notification(group: Dict[str, Any]) -> Dict[str, Any]:
    """把聚合组投影成一条系统通知描述（折叠后每个会话只有一条）。"""
    return {
        "id": group["notification_id"],
        "notification_id": group["notification_id"],
        "notification_key": group["notification_key"],
        "conversation_id": group["conversation_id"],
        "title": group["title"],
        "text": group["latest_text"],
        "body": group["latest_text"],
        "count": group["count"],
        "unread_count": group["unread_count"],
        "collapsed": group["collapsed"],
        "ts": group["latest_ts"],
        "route": group["route"],
        "intent": {
            "route": group["route"],
            "params": {
                "conversation_id": group["conversation_id"],
                "message_id": group["latest"].get("message_id"),
            },
        },
    }


# ---------------------------------------------------------------------------
# 核心引擎：载荷路由
# ---------------------------------------------------------------------------

def _merge_route_sources(source: Any) -> Dict[str, Any]:
    """合并顶层与嵌套 payload/data/extras/notification/message 中的路由字段。

    嵌套层先并入，顶层字段覆盖；同时把各层里的路由字符串收集到
    ``_route_candidates`` 供多形态载荷兜底。
    """
    merged: Dict[str, Any] = {}
    candidates: List[str] = []

    def absorb(mapping: Any, depth: int = 0) -> None:
        if not isinstance(mapping, dict) or depth > 4:
            return
        for key, value in mapping.items():
            if isinstance(value, dict):
                if key in ("payload", "data", "extras", "extra",
                           "notification", "message", "aps", "params"):
                    absorb(value, depth + 1)
                elif key in ROUTE_KEYS:
                    sub = _route_value(value)
                    if sub:
                        candidates.append(sub)
            elif isinstance(value, str) and key in ROUTE_KEYS and value.strip():
                candidates.append(value.strip())
            elif key in ROUTE_KEYS and isinstance(value, (int, float)):
                candidates.append(str(value))
        # 顶层标量字段并入（浅层）
        for key, value in mapping.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                merged.setdefault(key, value)
            elif isinstance(value, dict) and key in (
                    "params", "query", "arguments"):
                if isinstance(value, dict):
                    merged.setdefault(key, dict(value))

    if isinstance(source, dict):
        absorb(source)
        # 顶层键优先覆盖合并视图
        for key, value in source.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                merged[key] = value
    return {"merged": merged, "candidates": candidates}


def _route_value(value: Any) -> str:
    """路由字段值可能是字符串，也可能是 {route/target/...} dict。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        inner = _pick(value, ROUTE_KEYS)
        if isinstance(inner, str) and inner.strip():
            return inner.strip()
    return ""


def _normalize_route_string(route: str, cid: Optional[str],
                            mid: Optional[str],
                            params: Dict[str, Any]) -> str:
    route = route.strip()
    # 模板占位符替换：{conversation_id} / :conversation_id
    values = {"conversation_id": cid or "", "cid": cid or "",
              "session_id": cid or "", "chat_id": cid or "",
              "message_id": mid or "", "mid": mid or ""}
    values.update({str(k): str(v) for k, v in params.items()
                   if v is not None})

    def repl_brace(match: Any) -> str:
        return str(values.get(match.group(1), match.group(0)))

    route = re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", repl_brace, route)
    route = re.sub(r":([a-zA-Z_][a-zA-Z0-9_]*)",
                   lambda m: str(values.get(m.group(1), m.group(0))), route)
    if "://" in route:
        return route
    if route and not route.startswith("/"):
        route = "/" + route
    return route or "/"


def _route_kind(route: str, cid: Optional[str], mid: Optional[str]) -> str:
    bare = route.split("?", 1)[0].split("#", 1)[0]
    if "://" in bare:
        host_path = bare.split("://", 1)[1]
        path = host_path.split("/", 1)[1] if "/" in host_path else ""
    else:
        path = bare
    segments = [seg for seg in path.split("/") if seg]
    if mid is not None and any(str(mid) == seg for seg in segments):
        return "message"
    if cid is not None and any(str(cid) == seg for seg in segments):
        return "message" if mid is not None else "conversation"
    if path.strip("/") in HOME_ROUTES or not segments:
        return "home"
    return "page"


def _deep_uri_for(route: str, cid: Optional[str], mid: Optional[str]) -> str:
    if "://" in route:
        return route
    path = route.split("?", 1)[0].split("#", 1)[0]
    if path.startswith("/chat/"):
        return "chat://conversation" + path[len("/chat"):]
    if cid is not None:
        suffix = f"/{cid}" + (f"/message/{mid}" if mid else "")
        return f"chat://conversation{suffix}"
    return route


_ROUTE_ID_PATTERNS = (
    re.compile(r"(?:^|/)chat(?:/conversation)?/([^/]+)(?:/message/([^/]+))?$"),
    re.compile(r"(?:^|/)conversation/([^/]+)(?:/message/([^/]+))?$"),
    re.compile(r"(?:^|/)session(?:_id)?/([^/]+)(?:/message/([^/]+))?$"),
    re.compile(r"(?:^|/)messages?/([^/]+)$"),
)


def _ids_from_route(route: str) -> Tuple[Optional[str], Optional[str]]:
    """从路由/深链字符串里兜底解析 (conversation_id, message_id)。"""
    text = route or ""
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("?", 1)[0].split("#", 1)[0]
    for pattern in _ROUTE_ID_PATTERNS:
        match = pattern.search(text)
        if match:
            cid = match.group(1)
            mid = match.group(2) if match.lastindex and match.lastindex >= 2 else None
            return cid, mid
    return None, None


def resolve_route(source: Any) -> Dict[str, Any]:
    """从推送载荷解析跳转目标；永不抛异常、永不返回 None。"""
    try:
        bundle = _merge_route_sources(source)
        merged = bundle["merged"]
        candidates = bundle["candidates"]

        cid = _pick(merged, CONV_KEYS)
        cid = str(cid) if cid is not None else None
        mid = _pick(merged, MSG_KEYS)
        mid = str(mid) if mid is not None else None

        params: Dict[str, Any] = {}
        for key in ("params", "query", "arguments"):
            val = merged.get(key)
            if isinstance(val, dict):
                params.update({str(k): v for k, v in val.items()})
        if cid is not None:
            params.setdefault("conversation_id", cid)
        if mid is not None:
            params.setdefault("message_id", mid)

        explicit = ""
        for key in ROUTE_KEYS:
            val = merged.get(key)
            found = _route_value(val)
            if found:
                explicit = found
                break
        if not explicit and candidates:
            explicit = candidates[0]

        if explicit:
            route = _normalize_route_string(explicit, cid, mid, params)
            synthesized = False
            route_source = "payload"
        elif cid is not None:
            route = f"/chat/{cid}" + (f"/message/{mid}" if mid else "")
            synthesized = True
            route_source = "conversation_id"
        else:
            route = "/"
            synthesized = False
            route_source = "fallback_home"

        # 结构化字段缺失时，从路由/深链字符串本身兜底解析会话与消息 id。
        if cid is None or mid is None:
            route_cid, route_mid = _ids_from_route(route)
            if cid is None:
                cid = route_cid
            if mid is None:
                mid = route_mid
            if cid is not None:
                params.setdefault("conversation_id", cid)
            if mid is not None:
                params.setdefault("message_id", mid)

        kind = _route_kind(route, cid, mid)
        uri = _deep_uri_for(route, cid, mid)
        is_home = kind == "home"
        return {
            "route": route,
            "path": route.split("?", 1)[0],
            "uri": uri,
            "deeplink": uri,
            "deep_link": uri,
            "url": route if "://" in route else uri,
            "target": kind,
            "destination": route,
            "anchor": "message" if kind == "message" else (
                "conversation" if kind == "conversation" else kind),
            "conversation_id": cid,
            "message_id": mid,
            "params": _jsonable(params),
            "routed": not is_home,
            "is_home": is_home,
            "synthesized": synthesized,
            "route_source": route_source,
            "payload_honored": not is_home,
        }
    except Exception as exc:  # noqa: BLE001 - 路由必须安全回退
        return {
            "route": "/", "path": "/", "uri": None, "deeplink": None,
            "deep_link": None, "url": "/", "target": "home",
            "destination": "/", "anchor": "home",
            "conversation_id": None, "message_id": None, "params": {},
            "routed": False, "is_home": True, "synthesized": False,
            "route_source": "error_fallback", "payload_honored": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


# ---------------------------------------------------------------------------
# 核心引擎：本地校准与权限/系统同步
# ---------------------------------------------------------------------------

def permission_state_of(data: Any) -> Tuple[str, bool]:
    """归一化通知权限状态 -> (granted|denied|undetermined, granted_bool)。

    缺省按已授权处理（与“没有权限字段的普通业务输入”兼容）；
    只有明确的拒绝/未知词才改变门控。
    """
    if not isinstance(data, dict):
        return "granted", True
    raw = _pick(data, PERM_KEYS)
    if isinstance(raw, dict):
        raw = _pick(raw, ("state", "status", "permission", "granted"), raw)
    if isinstance(raw, bool):
        return ("granted", True) if raw else ("denied", False)
    if raw is None:
        return "granted", True
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return ("granted", True) if raw >= 1 else ("denied", False)
    word = str(raw).strip().lower()
    if word in PERM_GRANTED_WORDS:
        return "granted", True
    if word in PERM_DENIED_WORDS:
        return "denied", False
    if word in PERM_UNKNOWN_WORDS:
        return "undetermined", False
    # 无法识别的字符串：保守视为未授权（同步门控关闭），但不报错。
    return "undetermined", False


def calibrate_unread(payload: Any) -> Dict[str, Any]:
    """以本地权威数据重算未读，与陈旧上报值对账。"""
    data = _as_dict(payload)
    items = normalize_items(payload)

    local_value: Optional[int] = None
    source = "empty"
    by_conv: Dict[str, int] = {}

    if items:
        local_value = sum_unread(items)
        by_conv = conversation_unread(items)
        source = "local_items"

    if local_value is None:
        counter = _pick(data, LOCAL_COUNTER_KEYS)
        if counter is not None:
            local_value = _nonneg_int(counter)
            source = "local_counters"

    if local_value is None:
        conv_map = data.get("conversations")
        if isinstance(conv_map, dict) and conv_map:
            total = 0
            for cid, val in conv_map.items():
                if isinstance(val, dict):
                    val = _pick(val, ("unread", "unread_count", "badge"), 0)
                n = _nonneg_int(val)
                by_conv[str(cid)] = n
                total += n
            local_value = total
            source = "local_conversation_map"

    reported = None
    for key in REPORTED_BADGE_KEYS:
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, dict):
                reported = sum(_nonneg_int(v) for v in val.values())
            elif isinstance(val, (list, tuple)):
                reported = sum(_nonneg_int(v) for v in val)
            else:
                reported = _nonneg_int(val, -1)
                if reported < 0:
                    reported = None
            if reported is not None:
                break

    if local_value is None:
        if reported is not None:
            local_value = reported
            source = "reported_fallback"
        else:
            local_value = 0
            source = "empty"

    drift = (reported - local_value) if reported is not None else None
    corrected = reported is not None and reported != local_value
    perm_state, perm_granted = permission_state_of(data)
    return {
        "calibrated_badge": local_value,
        "badge": local_value,
        "unread_count": local_value,
        "local_unread": local_value,
        "reported_badge": reported,
        "drift": drift,
        "corrected": corrected,
        "calibration_source": source,
        "by_conversation": by_conv,
        "permission_state": perm_state,
        "permission_granted": perm_granted,
    }


def sync_system_badge(badge: int, permission_state: str,
                      sink: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """把校准角标同步到系统 Launcher 角标 API（纯模型 + 可选注入 sink）。"""
    value = _nonneg_int(badge)
    calls: List[Dict[str, Any]] = []
    sink_results: List[Any] = []

    def emit(api: str, **kwargs: Any) -> None:
        call = {"api": api, **kwargs}
        calls.append(call)
        if callable(sink):
            try:
                sink_results.append(_jsonable(sink(api, kwargs)))
            except Exception as exc:  # noqa: BLE001 - sink 故障不影响主流程
                sink_results.append({"sink_error": f"{type(exc).__name__}: {exc}"})

    if permission_state == "granted":
        if value > 0:
            emit("setAppBadge", value=value)
            action = "set_badge"
        else:
            emit("clearAppBadge")
            action = "clear_badge"
        return {
            "permission_state": "granted",
            "sync_allowed": True,
            "sync_action": action,
            "system_badge": value,
            "synced": True,
            "platform_calls": calls,
            "sink_results": sink_results,
        }

    if permission_state == "denied":
        # 权限被关闭：系统侧不允许再设置角标；对账动作是清除残留角标。
        emit("clearAppBadge", value=0, reason="notification_permission_denied",
             allowed=False)
        return {
            "permission_state": "denied",
            "sync_allowed": False,
            "sync_action": "clear_badge_permission_denied",
            "system_badge": 0,
            "synced": True,
            "sync_gated": True,
            "platform_calls": calls,
            "sink_results": sink_results,
        }

    # undetermined：授权态未知，不碰系统角标，等待权限回调。
    return {
        "permission_state": "undetermined",
        "sync_allowed": False,
        "sync_action": "skip_permission_unknown",
        "system_badge": 0,
        "synced": False,
        "sync_gated": True,
        "platform_calls": calls,
        "sink_results": sink_results,
    }


# ---------------------------------------------------------------------------
# 六个领域入口（与测试 CASES 同序）
# ---------------------------------------------------------------------------

@safe_entry
def pbc_unread_sum(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """角标按未读汇总：返回所有未读条目的权重之和。

    入参可以是推送/消息列表，或带 ``messages/notifications/items/pushes``
    集合键的 dict，也可以是 ``{"unread": n}`` 之类的计数、
    ``{会话: 未读数}`` 映射或裸整数；集合也可经关键字传入。
    """
    items = _items_from_call(payload, args, kwargs)

    if items:
        badge = sum_unread(items)
        source = "local_items"
        by_conv = conversation_unread(items)
        item_count = len(items)
    else:
        cal = calibrate_unread(payload if payload is not None else kwargs)
        badge = cal["badge"]
        source = cal["calibration_source"]
        by_conv = cal["by_conversation"]
        item_count = 0
        if isinstance(payload, (int, float)) and not isinstance(payload, bool):
            badge = _nonneg_int(payload)
            source = "scalar_count"
        elif isinstance(payload, str):
            parsed = _int(payload, -1)
            if parsed >= 0:
                badge = parsed
                source = "scalar_count"

    return {
        "entry": "pbc_unread_sum",
        "principle": FIX_BY_KEY["unread_sum"]["principle"],
        "badge": badge,
        "badge_count": badge,
        "unread": badge,
        "unread_count": badge,
        "total_unread": badge,
        "sum": badge,
        "item_count": item_count,
        "by_conversation": by_conv,
        "source": source,
        "legacy_boolean_badge": 1 if item_count and badge > 0 else 0,
    }


@safe_entry
def pbc_read_decrease(state: Any = None, target: Any = None,
                      *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """已读按条目扣减：把命中的条目标记已读，角标按实际扣减量下降。

    ``state`` 为条目列表或带集合键的存储 dict；``target`` 为要已读的
    条目 id（id/notification_id/message_id 任一别名）或会话 id。
    也支持 ``pbc_read_decrease(payload_dict)``，其中 dict 自带
    ``action="mark_read"`` 与 ``id``，或带 ``read_ids/mark_read`` 列表。
    """
    if state is None and args:
        state = args[0]
    if state is None:
        for key in COLLECTION_KEYS:
            if isinstance(kwargs.get(key), (list, tuple)):
                state = kwargs[key]
                break

    raw_state = state
    items = normalize_items(state)

    targets: List[Any] = []
    if target is not None:
        targets.append(target)
    for arg in args[1:]:
        if not isinstance(arg, (list, tuple, dict)) or isinstance(arg, dict):
            targets.append(arg)
    for key in ("notification_id", "notificationId", "message_id",
                "messageId", "read_id", "id"):
        if key in kwargs and kwargs[key] is not None:
            val = kwargs[key]
            if isinstance(val, (list, tuple)):
                targets.extend(val)
            else:
                targets.append(val)

    embedded_lists: List[Any] = []
    if isinstance(raw_state, dict):
        for key in ("read_ids", "readIds", "mark_read", "mark_read_ids",
                    "read_notifications"):
            val = raw_state.get(key)
            if isinstance(val, (list, tuple)):
                embedded_lists.extend(val)
        action = str(raw_state.get("action", raw_state.get("type", ""))).lower()
        if action in ("read", "mark_read", "marked_read", "tap", "open",
                     "click"):
            for key in ("id", "notification_id", "message_id", "target"):
                if raw_state.get(key) is not None:
                    targets.append(raw_state[key])
                    break
    targets.extend(embedded_lists)

    scope = str(kwargs.get("scope", "item") or "item").lower()
    conv_hint = kwargs.get("conversation_id", kwargs.get("session_id"))
    if conv_hint is not None:
        targets.append({"conversation_id": conv_hint})

    before = sum_unread(items)
    marked_ids: List[str] = []
    marked_conversations: List[str] = []
    seen_marked = set()

    def mark_item(it: Dict[str, Any]) -> None:
        if not it["read"]:
            it["read"] = True
            it["unread_weight"] = 0
            if it["id"] not in seen_marked:
                seen_marked.add(it["id"])
                marked_ids.append(it["id"])

    for t in targets:
        if isinstance(t, dict):
            tid = _pick(t, ENTRY_ID_KEYS)
            cid = _pick(t, CONV_KEYS)
        else:
            tid, cid = t, None
        tid_str = str(tid) if tid is not None else None
        cid_str = str(cid) if cid is not None else None

        entry_matches = []
        if tid_str is not None:
            entry_matches = [
                it for it in items
                if str(it["id"]) == tid_str
                or str(it.get("message_id") or "") == tid_str
                or str(it.get("notification_id") or "") == tid_str
            ]
        if entry_matches:
            for it in entry_matches:
                mark_item(it)
            continue

        conv_value = cid_str
        if conv_value is None and tid_str is not None and scope == "conversation":
            conv_value = tid_str
        if conv_value is None and tid_str is not None and not _looks_like_entry_id(
                items, tid_str):
            # 目标值既不是条目 id，就按会话键处理（点开的是聚合通知）。
            conv_value = tid_str
        if conv_value is not None:
            conv_matches = [it for it in items
                            if it["conversation_id"] == str(conv_value)]
            if conv_matches:
                marked_conversations.append(str(conv_value))
                for it in conv_matches:
                    mark_item(it)

    after = sum_unread(items)
    decreased = before - after
    remaining_unread_ids = [it["id"] for it in items if not it["read"]]
    return {
        "entry": "pbc_read_decrease",
        "principle": FIX_BY_KEY["read_decrease"]["principle"],
        "before_badge": before,
        "badge": after,
        "new_badge": after,
        "unread_count": after,
        "decreased": decreased,
        "delta": -decreased,
        "marked_ids": marked_ids,
        "read_ids": marked_ids,
        "marked_conversations": sorted(set(marked_conversations)),
        "remaining_unread_ids": remaining_unread_ids,
        "items": _jsonable(items),
        "notifications": _jsonable(items),
        "all_read": after == 0,
        "item_count": len(items),
        "note": "按实际标记的条目逐条扣减，未命中目标时为空操作",
    }


def _looks_like_entry_id(items: Sequence[Dict[str, Any]], value: str) -> bool:
    return any(str(it["id"]) == value for it in items)


@safe_entry
def pbc_session_group(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """折叠按会话聚合：同 conversation_id 的消息合并为一条系统通知。"""
    items = _items_from_call(payload, args, kwargs)
    groups = group_by_conversation(items)
    notifications = [tray_notification(g) for g in groups]
    folded_items = sum(g["count"] for g in groups if g["collapsed"])
    return {
        "entry": "pbc_session_group",
        "principle": FIX_BY_KEY["session_group"]["principle"],
        "groups": _jsonable(groups),
        "notifications": _jsonable(notifications),
        "group_count": len(groups),
        "tray_notification_count": len(notifications),
        "raw_item_count": len(items),
        "folded_item_count": folded_items,
        "collapsed_group_count": sum(1 for g in groups if g["collapsed"]),
        "max_group_size": max((g["count"] for g in groups), default=0),
        "collapsed": bool(groups and all(g["collapsed"] for g in groups)),
        "group_key_field": "conversation_id",
    }


def _merge_items(a: List[Dict[str, Any]], b: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    merged = {it["id"]: it for it in a}
    for it in b:
        merged.setdefault(it["id"], it)
    return sorted(merged.values(), key=lambda it: (it["ts"], it["id"]))


def _items_from_call(payload: Any, args: Sequence[Any],
                     kwargs: Dict[str, Any]) -> List[Dict[str, Any]]:
    """汇总一次入口调用中所有位置/关键字给出的条目集合（兼容多种调用形态）。"""
    items = normalize_items(payload)
    for arg in args:
        if isinstance(arg, (list, tuple, dict)):
            items = _merge_items(items, normalize_items(arg))
    for key, value in kwargs.items():
        if key in ("sink", "app_state", "notification", "reason", "scope"):
            continue
        if isinstance(value, (list, tuple, dict)):
            items = _merge_items(items, normalize_items(value))
    return items


@safe_entry
def pbc_payload_route(payload: Any = None, notification: Any = None,
                       app_state: Optional[str] = None,
                       *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """跳转按载荷路由：从推送载荷解析目标会话/消息，后台点击也不回首页。"""
    source: Dict[str, Any] = {}
    if isinstance(notification, dict):
        source.update(notification)
    if isinstance(payload, dict):
        # payload 字段优先于 notification 同名字段
        source.update(payload)
    elif payload is not None and not isinstance(payload, (list, tuple)):
        source.setdefault("value", payload)
    for key, value in kwargs.items():
        if key in ("sink",):
            continue
        if value is not None:
            source.setdefault(key, value)

    route = resolve_route(source if source else payload)
    state = app_state or kwargs.get("app_state") or _pick(source, (
        "app_state", "appState", "state"), None)
    if isinstance(state, str):
        state = state.strip().lower()
        if state not in ("foreground", "background", "unknown"):
            state = "background" if state in ("bg", "back") else state
    route["entry"] = "pbc_payload_route"
    route["principle"] = FIX_BY_KEY["payload_route"]["principle"]
    route["app_state"] = state if isinstance(state, str) else "unknown"
    route["opened_from"] = _pick(source, ("launched_from", "launch_source",
                                         "from", "source"), "notification")
    route["background_payload_preserved"] = (
        route["payload_honored"] and route["app_state"] in ("background", "unknown"))
    return route


@safe_entry
def pbc_local_calibrate(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """未读按本地校准：本地消息库 read 状态为准，对账陈旧角标。"""
    source = payload
    if source is None and kwargs:
        source = kwargs
    cal = calibrate_unread(source)
    cal["entry"] = "pbc_local_calibrate"
    cal["principle"] = FIX_BY_KEY["local_calibrate"]["principle"]
    cal["calibrated"] = True
    return cal


@safe_entry
def pbc_permission_state(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """角标按系统同步：按通知权限门控，把校准未读同步到系统角标 API。"""
    source = payload if payload is not None else kwargs
    data = _as_dict(source)
    perm_state, perm_granted = permission_state_of(data)

    cal = calibrate_unread(data)
    in_app_badge = cal["badge"]
    override = _pick(data, ("sync_badge", "system_badge_value",
                            "sync_value"), None)
    badge_value = _nonneg_int(override, in_app_badge) if override is not None \
        else in_app_badge

    sink = (kwargs.get("sink") or data.get("sink")
            or data.get("badge_sink") or data.get("system_badge_sink"))
    sync = sync_system_badge(badge_value, perm_state,
                              sink if callable(sink) else None)

    result: Dict[str, Any] = {
        "entry": "pbc_permission_state",
        "principle": FIX_BY_KEY["system_sync"]["principle"],
        "permission_state": perm_state,
        "permission_granted": perm_granted,
        "in_app_badge": in_app_badge,
        "local_calibration": {
            "calibrated_badge": cal["calibrated_badge"],
            "reported_badge": cal["reported_badge"],
            "drift": cal["drift"],
            "corrected": cal["corrected"],
            "calibration_source": cal["calibration_source"],
        },
        "badge": sync["system_badge"],
        "system_badge": sync["system_badge"],
        "sync_allowed": sync["sync_allowed"],
        "sync_action": sync["sync_action"],
        "synced": sync["synced"],
        "sync_gated": sync.get("sync_gated", False),
        "platform_calls": _jsonable(sync["platform_calls"]),
    }
    if sync.get("sink_results"):
        result["sink_results"] = _jsonable(sync["sink_results"])
    return result


# ---------------------------------------------------------------------------
# 生命周期流水线：load -> build -> render -> validate -> metrics -> audit
# ---------------------------------------------------------------------------

def _events_from(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, dict) and isinstance(value.get("events"), list):
        raw_events = value["events"]
    elif isinstance(value, list):
        raw_events = value
    else:
        raw_events = []
    return [e for e in raw_events if isinstance(e, dict)]


def _resolve_store(payload: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any],
                                          List[Dict[str, Any]]]:
    """把任意输入解析为 (规范化条目, 配置, 事件)。"""
    if payload is None:
        return [], {}, []
    if isinstance(payload, (list, tuple)):
        return normalize_items(payload), {}, []
    if not isinstance(payload, dict):
        return normalize_items(payload), {}, []

    if isinstance(payload.get("items"), list):
        items = normalize_items(payload["items"])
        config = payload.get("config")
        config = dict(config) if isinstance(config, dict) else {
            k: v for k, v in payload.items()
            if k not in ("items", "events")}
        return items, config, _events_from(payload)

    items = normalize_items(payload)
    config = {k: v for k, v in payload.items()
              if k not in COLLECTION_KEYS and k != "events"}
    if isinstance(payload.get("config"), dict):
        config.update(payload["config"])
    return items, config, _events_from(payload)


@safe_entry
def load_pushbadge(source: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """加载原始推送/存储：支持 dict、list、JSON 字符串、JSON 文件路径。

    损坏/不可解析的输入回退为空存储，不抛异常。
    """
    source_kind = "empty"
    parse_error: Optional[str] = None
    parsed: Any = source

    if isinstance(source, str):
        text = source
        candidate = Path(source)
        try:
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
                source_kind = "json_file"
        except OSError as exc:
            parse_error = f"read_file:{type(exc).__name__}"
        try:
            parsed = json.loads(text)
            if source_kind != "json_file":
                source_kind = "json_string"
        except ValueError as exc:
            parse_error = f"json:{getattr(exc, 'msg', str(exc))}"
            parsed = None
            source_kind = "unparsable_string"
    elif isinstance(source, (list, tuple)):
        source_kind = "list"
    elif isinstance(source, dict):
        source_kind = "dict"
    elif source is None:
        source_kind = "none"
    else:
        source_kind = type(source).__name__

    items, config, events = _resolve_store(parsed)
    return {
        "entry": "load_pushbadge",
        "ok": True,
        "source_kind": source_kind,
        "parse_error": parse_error,
        "items": _jsonable(items),
        "events": _jsonable(events),
        "config": _jsonable(config),
        "raw_count": len(items),
        "event_count": len(events),
    }


def build_plan(payload: Any) -> Dict[str, Any]:
    """构建角标/通知计划（供 build/render/validate/metrics/audit 复用）。"""
    items, config, events = _resolve_store(payload)
    groups = group_by_conversation(items)
    notifications = [tray_notification(g) for g in groups]
    badge = sum_unread(items)

    perm_source = payload if isinstance(payload, dict) else config
    perm_state, perm_granted = permission_state_of(perm_source)
    sync = sync_system_badge(badge, perm_state)

    by_conv = conversation_unread(items)
    return {
        "schema_version": SCHEMA_VERSION,
        "items": items,
        "groups": groups,
        "notifications": notifications,
        "badge": badge,
        "unread_count": badge,
        "read_count": len(items) - sum(1 for it in items if it["read"]),
        "total_items": len(items),
        "group_count": len(groups),
        "tray_notification_count": len(notifications),
        "by_conversation": by_conv,
        "permission_state": perm_state,
        "permission_granted": perm_granted,
        "system": sync,
        "system_badge": sync["system_badge"],
        "config": config,
        "events": events,
    }


@safe_entry
def build_pushbadge(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """构建通知计划：汇总未读 -> 会话聚合 -> 本地校准 -> 权限/系统同步。"""
    plan = build_plan(payload)
    return {
        "entry": "build_pushbadge",
        "ok": True,
        **_jsonable({k: v for k, v in plan.items() if k != "items"}),
        "items": _jsonable(plan["items"]),
    }


def _is_plan(value: Any) -> bool:
    return (isinstance(value, dict) and "groups" in value
            and "badge" in value and "system" in value
            and isinstance(value.get("groups"), list))


@safe_entry
def render_pushbadge(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """渲染 UI 视图模型：角标 + 折叠会话组 + 每条通知的载荷跳转目标。"""
    if _is_plan(payload):
        plan = payload
        # 经由 JSON 往返的 plan 中 groups 仍带 items/messages。
    else:
        plan = build_plan(payload)

    view_groups: List[Dict[str, Any]] = []
    tray_rows: List[Dict[str, Any]] = []
    for group in plan["groups"]:
        route_info = group.get("route_info") or resolve_route(
            group.get("latest") or group)
        rows = []
        for item in group.get("items", group.get("messages", [])):
            jump = resolve_route(item)
            rows.append({
                "id": item.get("id"),
                "conversation_id": item.get("conversation_id"),
                "message_id": item.get("message_id"),
                "title": item.get("_title") or group.get("title", ""),
                "text": item.get("_text", ""),
                "ts": item.get("ts", 0),
                "read": bool(item.get("read", False)),
                "jump": jump,
            })
        view_group = {
            "conversation_id": group["conversation_id"],
            "group_key": group["group_key"],
            "notification_id": group["notification_id"],
            "title": group["title"],
            "collapsed": bool(group["collapsed"]),
            "count": group["count"],
            "unread_count": group["unread_count"],
            "all_read": group["unread_count"] == 0,
            "route": group["route"],
            "jump": route_info,
            "items": rows,
        }
        view_groups.append(view_group)
        tray_rows.append({
            "notification_id": group["notification_id"],
            "conversation_id": group["conversation_id"],
            "title": group["title"],
            "text": group["latest_text"],
            "count": group["count"],
            "unread_count": group["unread_count"],
            "collapsed": group["collapsed"],
            "route": group["route"],
            "jump": route_info,
        })

    return {
        "entry": "render_pushbadge",
        "ok": True,
        "degraded": False,
        "badge": plan["badge"],
        "in_app_badge": plan["badge"],
        "system_badge": plan["system_badge"],
        "permission_state": plan["permission_state"],
        "permission_granted": plan["permission_granted"],
        "group_count": len(view_groups),
        "notification_count": len(tray_rows),
        "total_message_count": plan["total_items"],
        "unread_count": plan["unread_count"],
        "groups": _jsonable(view_groups),
        "notifications": _jsonable(tray_rows),
        "items": _jsonable([row for g in view_groups for row in g["items"]]),
    }


@safe_entry
def validate_pushbadge(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """校验六条不变量：角标汇总、组键唯一、id 稳定、计数一致、路由、系统同步。

    传入 build/render 产出的计划 dict 时直接校验该计划（可检出被篡改的
    视图）；传入原始载荷时先构建计划再校验。
    """
    plan = payload if _is_plan(payload) else build_plan(payload)
    checks: List[Dict[str, Any]] = []
    errors: List[str] = []

    def check(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": _jsonable(detail)})
        if not ok:
            errors.append(name)

    badge = plan["badge"]
    check("badge_non_negative_int",
          isinstance(badge, int) and badge >= 0, badge)
    check("badge_equals_unread_sum",
          badge == sum(g["unread_count"] for g in plan["groups"]),
          {"badge": badge, "group_unread_sum": sum(g["unread_count"] for g in plan["groups"])})

    cids = [g["conversation_id"] for g in plan["groups"]]
    check("group_conversation_keys_unique", len(cids) == len(set(cids)), cids)

    ids = [it["id"] for it in plan["items"]]
    check("item_ids_unique", len(ids) == len(set(ids)), ids)

    for g in plan["groups"]:
        check(f"group_count_consistent:{g['conversation_id']}",
              g["count"] == len(g["items"])
              and g["unread_count"] == sum(it["unread_weight"] for it in g["items"]),
              {"count": g["count"], "items": len(g["items"]),
               "unread": g["unread_count"]})
        check(f"notification_id_stable:{g['conversation_id']}",
              g["notification_id"] == stable_notification_id(g["conversation_id"]),
              g["notification_id"])
        route_ok = (g["route"] != "/" and g["conversation_id"] in g["route"])
        check(f"route_uses_payload_conversation:{g['conversation_id']}",
              route_ok, g["route"])

    if plan["permission_state"] == "granted":
        check("system_badge_matches_local_badge_when_granted",
              plan["system_badge"] == badge,
              {"system_badge": plan["system_badge"], "badge": badge})
    else:
        check("system_badge_zero_when_permission_not_granted",
              plan["system_badge"] == 0,
              {"permission_state": plan["permission_state"],
               "system_badge": plan["system_badge"]})

    valid = not errors
    return {
        "entry": "validate_pushbadge",
        "ok": valid,
        "valid": valid,
        "errors": errors,
        "error_count": len(errors),
        "checks": checks,
        "check_count": len(checks),
    }


@safe_entry
def metrics_pushbadge(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """统计推送/未读/折叠/会话分布与系统同步口径。"""
    plan = build_plan(payload)
    per_conversation: Dict[str, Dict[str, int]] = {}
    for cid, n in plan["by_conversation"].items():
        group = next((g for g in plan["groups"]
                      if g["conversation_id"] == cid), None)
        per_conversation[cid] = {
            "unread": n,
            "total": group["count"] if group else n,
            "collapsed": bool(group["collapsed"]) if group else False,
        }
    return {
        "entry": "metrics_pushbadge",
        "ok": True,
        "total_items": plan["total_items"],
        "push_count": plan["total_items"],
        "unread_count": plan["unread_count"],
        "read_count": plan["read_count"],
        "badge": plan["badge"],
        "in_app_badge": plan["badge"],
        "system_badge": plan["system_badge"],
        "permission_state": plan["permission_state"],
        "conversation_count": plan["group_count"],
        "group_count": plan["group_count"],
        "tray_notification_count": plan["tray_notification_count"],
        "folded_group_count": sum(1 for g in plan["groups"] if g["collapsed"]),
        "max_group_size": max((g["count"] for g in plan["groups"]), default=0),
        "largest_conversation": max(
            (g["conversation_id"] for g in plan["groups"]),
            key=lambda c: next(g["count"] for g in plan["groups"]
                              if g["conversation_id"] == c),
            default=None),
        "per_conversation": per_conversation,
    }


@safe_entry
def audit_pushbadge(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """审计：跑六项修复的 canonical 自检；若给了真实载荷再附流水线审计。"""
    report = run_all_scenarios()
    pipeline: Optional[Dict[str, Any]] = None
    if payload is not None and not isinstance(payload, (int, float, str)) or \
            isinstance(payload, dict):
        try:
            validation = validate_pushbadge(payload)
            metrics = metrics_pushbadge(payload)
            pipeline = {
                "valid": validation.get("valid"),
                "errors": validation.get("errors", []),
                "metrics": metrics,
            }
        except Exception as exc:  # noqa: BLE001
            pipeline = {"valid": False, "errors": [f"audit_pipeline:{exc}"]}

    return {
        "entry": "audit_pushbadge",
        "ok": report["all_checks_met"],
        "all_checks_met": report["all_checks_met"],
        "all_fixes_verified": report["all_fixes_verified"],
        "check_count": report["check_count"],
        "passed_count": report["passed_count"],
        "failed_checks": report["failed_checks"],
        "fixes": report["fixes"],
        "scenario_checks": report["checks"],
        "pipeline": _jsonable(pipeline),
    }


@safe_entry
def fallback_pushbadge(payload: Any = None, reason: Optional[str] = None,
                      *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """降级路径：任一阶段不可用时返回安全空态（角标 0、无通知、不崩溃）。"""
    if reason is None and isinstance(payload, str):
        reason = payload
    return {
        "entry": "fallback_pushbadge",
        "ok": True,
        "degraded": True,
        "reason": str(reason) if reason is not None else "safe_empty_state",
        "badge": 0,
        "in_app_badge": 0,
        "system_badge": 0,
        "permission_state": "unknown",
        "groups": [],
        "notifications": [],
        "items": [],
        "metrics": {
            "total_items": 0, "unread_count": 0, "conversation_count": 0,
            "group_count": 0, "tray_notification_count": 0,
        },
    }


CANONICAL_DETERMINISM_PAYLOAD: Dict[str, Any] = {
    "permission_granted": True,
    "messages": CANONICAL_PUSHES + CANONICAL_SESSION_MESSAGES,
}


@safe_entry
def determinism_pushbadge(payload: Any = None, *args: Any,
                          **kwargs: Any) -> Dict[str, Any]:
    """确定性检查：同一输入跑两遍构建，结果必须完全一致且签名稳定。"""
    source = payload
    if source is None or (isinstance(source, (int, float, str))
                          and not isinstance(source, bool)):
        source = CANONICAL_DETERMINISM_PAYLOAD
    plan_a = build_plan(source)
    plan_b = build_plan(source)
    core_a = {"badge": plan_a["badge"],
              "groups": [{"cid": g["conversation_id"], "n": g["count"],
                          "unread": g["unread_count"],
                          "nid": g["notification_id"]}
                         for g in plan_a["groups"]]}
    core_b = {"badge": plan_b["badge"],
              "groups": [{"cid": g["conversation_id"], "n": g["count"],
                          "unread": g["unread_count"],
                          "nid": g["notification_id"]}
                         for g in plan_b["groups"]]}
    signature = _canonical_hash(core_a)
    return {
        "entry": "determinism_pushbadge",
        "ok": True,
        "deterministic": core_a == core_b and signature == _canonical_hash(core_b),
        "equal": _jsonable(plan_a) == _jsonable(plan_b),
        "signature": signature,
        "run_count": 2,
        "core": _jsonable(core_a),
        "first": _jsonable(plan_a),
        "second": _jsonable(plan_b),
    }


# ---------------------------------------------------------------------------
# 事件重放
# ---------------------------------------------------------------------------

def _replay_events(events: Sequence[Dict[str, Any]],
                   config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    items: List[Dict[str, Any]] = []
    config = dict(config or {})
    by_id: Dict[str, Dict[str, Any]] = {}
    trace: List[Dict[str, Any]] = []

    def snapshot(step: int, action: str) -> Dict[str, Any]:
        badge = sum_unread(items)
        perm_state, _ = permission_state_of(config)
        sync = sync_system_badge(badge, perm_state)
        groups = group_by_conversation(items)
        return {
            "step": step,
            "action": action,
            "badge": badge,
            "unread_count": badge,
            "system_badge": sync["system_badge"],
            "permission_state": perm_state,
            "group_count": len(groups),
            "tray_notification_count": len(groups),
            "item_count": len(items),
        }

    trace.append(snapshot(0, "init"))
    for index, raw_event in enumerate(events, start=1):
        event = raw_event if isinstance(raw_event, dict) else {}
        etype = str(event.get("type", event.get("action", "unknown"))).lower()

        if etype in ("push", "receive", "add", "message", "deliver"):
            added: List[Any] = []
            if isinstance(event.get("item"), dict):
                added.append(event["item"])
            if isinstance(event.get("notification"), dict):
                added.append(event["notification"])
            if isinstance(event.get("message"), dict):
                added.append(event["message"])
            if isinstance(event.get("items"), (list, tuple)):
                added.extend(event["items"])
            if not added and (_pick(event, ENTRY_ID_KEYS) is not None
                              and _pick(event, CONV_KEYS) is not None):
                added.append(event)
            for raw_item in added:
                norm = normalize_item(raw_item, index)
                if norm is not None:
                    by_id[norm["id"]] = norm
            items = sorted(by_id.values(), key=lambda it: (it["ts"], it["id"]))

        elif etype in ("tap", "click", "open", "read", "mark_read"):
            target = event.get("target", event.get("id",
                                event.get("notification_id",
                                           event.get("message_id"))))
            if target is not None:
                res = pbc_read_decrease(items, target,
                                        scope=event.get("scope", "item"))
                items = normalize_items(res["items"])
                by_id = {it["id"]: it for it in items}

        elif etype in ("read_conversation", "mark_conversation_read",
                       "conversation_read"):
            cid = event.get("conversation_id", event.get("session_id",
                                                         event.get("cid")))
            if cid is not None:
                res = pbc_read_decrease(items, {"conversation_id": str(cid)})
                items = normalize_items(res["items"])
                by_id = {it["id"]: it for it in items}

        elif etype in ("permission", "set_permission", "permission_change"):
            for key in ("permission_granted", "permission_status",
                        "permission_state", "granted"):
                if key in event and event[key] is not None:
                    config[key] = event[key]

        elif etype in ("clear", "dismiss", "remove", "delete"):
            target = event.get("target", event.get("notification_id",
                                                   event.get("id")))
            if target is not None:
                by_id.pop(str(target), None)
                items = sorted(by_id.values(), key=lambda it: (it["ts"], it["id"]))

        trace.append(snapshot(index, etype))

    groups = group_by_conversation(items)
    final_badge = sum_unread(items)
    perm_state, _ = permission_state_of(config)
    final_sync = sync_system_badge(final_badge, perm_state)
    return {
        "trace": trace,
        "final": {
            "items": _jsonable(items),
            "groups": _jsonable(groups),
            "badge": final_badge,
            "system_badge": final_sync["system_badge"],
            "permission_state": perm_state,
            "config": _jsonable(config),
        },
    }


@safe_entry
def replay_pushbadge(payload: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """重放事件流（推送/点击已读/会话已读/权限变更/清除），输出角标轨迹。"""
    if payload is None:
        events = CANONICAL_EVENT_SCRIPT
        config: Dict[str, Any] = {}
    elif isinstance(payload, dict) and isinstance(payload.get("events"), list):
        events = payload["events"]
        cfg = payload.get("config")
        config = dict(cfg) if isinstance(cfg, dict) else {
            k: v for k, v in payload.items() if k != "events"}
    elif isinstance(payload, (list, tuple)):
        events = list(payload)
        config = {}
    else:
        events = CANONICAL_EVENT_SCRIPT
        config = {}
    result = _replay_events(events, config)
    result["entry"] = "replay_pushbadge"
    result["event_count"] = len(events)
    return result


# ---------------------------------------------------------------------------
# 内置六场景自检：独立核算工单数值，供 audit / CLI / 外部自检复用。
# ---------------------------------------------------------------------------

def _legacy_boolean_badge(items: Sequence[Dict[str, Any]]) -> int:
    """旧缺陷路径的典型口径：只要有推送角标就显示 1（布尔式角标）。"""
    return 1 if items else 0


def run_all_scenarios() -> Dict[str, Any]:
    """按工单六条故障现象构造场景并独立核算，返回完整检查报告。

    带重入守卫：自检的契约扫描会经公开入口调用 ``audit_pushbadge``，
    而 audit 又会跑本套件；重入时返回空报告，由最外层调用产出完整报告。
    """
    global _SCENARIO_DEPTH
    if _SCENARIO_DEPTH > 0:
        return {"checks": [], "check_count": 0, "passed_count": 0,
                "failed_checks": [], "all_checks_met": True,
                "all_fixes_verified": True, "fixes": {}}
    _SCENARIO_DEPTH += 1
    try:
        return _run_all_scenarios_impl()
    finally:
        _SCENARIO_DEPTH -= 1


_SCENARIO_DEPTH = 0


def _run_all_scenarios_impl() -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    def check(name: str, cond: bool, detail: Any = None) -> None:
        checks.append({"name": name, "ok": bool(cond),
                       "detail": _jsonable(detail)})

    # ---- 0. 入口契约：15 个入口 fn(1) -> dict 且 ok；垃圾参数不抛 ----
    for name in ENTRY_NAMES:
        fn = globals()[name]
        try:
            r = fn(1)
            ok = isinstance(r, dict) and r.get("ok") is True
        except Exception as exc:  # noqa: BLE001
            r = {"raised": f"{type(exc).__name__}: {exc}"}
            ok = False
        check(f"contract:{name}(1)", ok, str(r)[:200])

    junk_args: List[Tuple[Any, ...]] = [
        (), (None,), ("garbage",), (object(),), ([1, 2],),
        ({"x": object()},), (1, "str", object()),
    ]
    for name in ENTRY_NAMES:
        fn = globals()[name]
        safe = True
        for args in junk_args:
            try:
                out = fn(*args)
                if not isinstance(out, dict):
                    safe = False
                json.dumps(_jsonable(out), ensure_ascii=False, default=str)
            except Exception as exc:  # noqa: BLE001
                safe = False
                check(f"junk:{name}:{args!r}", False,
                      f"{type(exc).__name__}: {exc}")
        check(f"junk-tolerant:{name}", safe)

    # ---- 1. 角标按未读汇总：5 条推送 -> 5（旧布尔口径只给 1）----
    r1 = pbc_unread_sum(CANONICAL_PUSHES)
    check("unread_sum: five pushes -> badge 5", r1["badge"] == 5, r1["badge"])
    check("unread_sum: unread_count alias 5", r1["unread_count"] == 5)
    check("unread_sum: item_count 5", r1["item_count"] == 5)
    check("unread_sum: by_conversation totals",
          r1["by_conversation"] == {"conv-a": 2, "conv-b": 2, "conv-c": 1},
          r1["by_conversation"])
    check("unread_sum: dict payload with pushes key",
          pbc_unread_sum({"pushes": CANONICAL_PUSHES})["badge"] == 5)
    check("unread_sum: legacy boolean path reports 1 (the bug)",
          _legacy_boolean_badge(normalize_items(CANONICAL_PUSHES)) == 1)
    check("unread_sum: empty -> 0", pbc_unread_sum([])["badge"] == 0)

    # ---- 2. 已读按条目扣减：点一条 5->4，其余保留 ----
    r2 = pbc_read_decrease(CANONICAL_PUSHES, "push-3")
    check("read_decrease: before 5", r2["before_badge"] == 5, r2["before_badge"])
    check("read_decrease: after 4", r2["badge"] == 4, r2["badge"])
    check("read_decrease: decreased exactly 1", r2["decreased"] == 1,
          r2["decreased"])
    check("read_decrease: marked only push-3", r2["marked_ids"] == ["push-3"],
          r2["marked_ids"])
    check("read_decrease: all five items still present",
          r2["item_count"] == 5)
    check("read_decrease: remaining unread are the other four",
          r2["remaining_unread_ids"] == ["push-1", "push-2", "push-4", "push-5"],
          r2["remaining_unread_ids"])
    tapped = next(it for it in r2["items"] if it["id"] == "push-3")
    check("read_decrease: tapped item persisted read=True", tapped["read"] is True)
    check("read_decrease: repeat read is idempotent (-0)",
          pbc_read_decrease(r2["items"], "push-3")["decreased"] == 0)
    check("read_decrease: unknown target is no-op",
          pbc_read_decrease(CANONICAL_PUSHES, "nope")["badge"] == 5)
    r2c = pbc_read_decrease(CANONICAL_PUSHES, "conv-b", scope="conversation")
    check("read_decrease: conversation tap decrements per items (5->3)",
          r2c["badge"] == 3 and r2c["decreased"] == 2
          and set(r2c["marked_ids"]) == {"push-3", "push-4"},
          {"badge": r2c["badge"], "marked": r2c["marked_ids"]})
    r2e = pbc_read_decrease(
        {"notifications": CANONICAL_PUSHES, "action": "mark_read",
         "id": "push-1"})
    check("read_decrease: embedded event dict marks by id",
          r2e["badge"] == 4 and r2e["marked_ids"] == ["push-1"],
          {"badge": r2e["badge"], "marked": r2e["marked_ids"]})
    check("read_decrease: never resets whole badge to zero while others unread",
          r2["badge"] > 0 and len(r2["remaining_unread_ids"]) == 4)

    # ---- 3. 折叠按会话聚合：同会话 10 条 -> 1 条通知 count=10 ----
    r3 = pbc_session_group(CANONICAL_SESSION_MESSAGES)
    check("session_group: one group for ten messages",
          r3["group_count"] == 1, r3["group_count"])
    check("session_group: one tray notification (not ten)",
          r3["tray_notification_count"] == 1,
          r3["tray_notification_count"])
    g3 = r3["groups"][0]
    check("session_group: conversation key",
          g3["conversation_id"] == CANONICAL_SESSION_CONV)
    check("session_group: count 10", g3["count"] == 10, g3["count"])
    check("session_group: unread_count 10", g3["unread_count"] == 10)
    check("session_group: collapsed flag", g3["collapsed"] is True)
    check("session_group: all ten members retained (no truncation)",
          len(g3["items"]) == 10)
    check("session_group: stable notification id across calls",
          pbc_session_group(CANONICAL_SESSION_MESSAGES)["groups"][0][
              "notification_id"] == g3["notification_id"])
    check("session_group: tray id equals group notification id",
          r3["notifications"][0]["id"] == g3["notification_id"])
    mixed = [
        {"id": "a1", "conversation_id": "S-A", "title": "同名标题", "ts": 1},
        {"id": "b1", "conversation_id": "S-B", "title": "同名标题", "ts": 2},
        {"id": "a2", "conversation_id": "S-A", "title": "新标题", "ts": 3},
    ]
    r3m = pbc_session_group(mixed)
    check("session_group: same title different conversation -> 2 groups",
          r3m["group_count"] == 2, [g["conversation_id"] for g in r3m["groups"]])
    check("session_group: same conversation merges despite title change",
          next(g for g in r3m["groups"] if g["conversation_id"] == "S-A")["count"] == 2)
    shuffled = list(reversed(CANONICAL_SESSION_MESSAGES))
    check("session_group: shuffle yields same stable id/count",
          pbc_session_group(shuffled)["groups"][0]["notification_id"]
          == g3["notification_id"]
          and pbc_session_group(shuffled)["groups"][0]["count"] == 10)

    # ---- 4. 跳转按载荷路由：后台推送点击 -> 会话/消息，不是首页 ----
    r4 = pbc_payload_route(CANONICAL_ROUTE_PAYLOAD)
    check("route: conversation extracted",
          r4["conversation_id"] == "conv-42", r4["conversation_id"])
    check("route: message extracted", r4["message_id"] == "msg-9")
    check("route: targets message", r4["target"] == "message", r4["target"])
    check("route: route points into conversation",
          "conv-42" in r4["route"] and "msg-9" in r4["route"], r4["route"])
    check("route: not home", r4["is_home"] is False and r4["route"] != "/")
    check("route: payload honored in background",
          r4["app_state"] == "background" and r4["payload_honored"] is True
          and r4["background_payload_preserved"] is True,
          {"app_state": r4["app_state"], "route": r4["route"]})
    check("route: deep uri scheme",
          r4["uri"] == "chat://conversation/conv-42/message/msg-9", r4["uri"])
    r4s = pbc_payload_route(CANONICAL_ROUTE_SYNTH)
    check("route: synthesize /chat route from conversation_id only",
          r4s["route"] == "/chat/conv-7/message/m-77"
          and r4s["target"] == "message", r4s["route"])
    r4n = pbc_payload_route({"app_state": "background",
                             "notification": {"payload": {
                                 "conversation_id": "conv-9"}}})
    check("route: nested notification.payload wrapper resolved",
          r4n["conversation_id"] == "conv-9" and r4n["route"] == "/chat/conv-9",
          r4n["route"])
    r4h = pbc_payload_route({"app_state": "foreground", "visible_page": "/home"})
    check("route: no payload route -> safe home fallback",
          r4h["is_home"] is True and r4h["route"] == "/"
          and r4h["routed"] is False, r4h["route"])
    # 核心回归：后台 + 载荷必须路由到会话（旧实现跳首页）
    check("route regression: background tap never lands home with payload",
          pbc_payload_route(CANONICAL_ROUTE_PAYLOAD)["route"] != "/")

    # ---- 5. 未读按本地校准：权限关闭后的陈旧 1 被本地真相校正 ----
    r5 = pbc_local_calibrate(CANONICAL_PERM_DENIED_GHOST)
    check("calibrate: ghost stale 1 with all-read local store -> 0",
          r5["calibrated_badge"] == 0 and r5["badge"] == 0,
          {"cal": r5["calibrated_badge"], "reported": r5["reported_badge"]})
    check("calibrate: drift +1 and corrected",
          r5["drift"] == 1 and r5["corrected"] is True, r5["drift"])
    check("calibrate: source is local_items",
          r5["calibration_source"] == "local_items")
    r5b = pbc_local_calibrate(CANONICAL_PERM_DENIED_REAL)
    check("calibrate: real local unread survives permission off -> 1",
          r5b["calibrated_badge"] == 1 and r5b["corrected"] is False,
          r5b["calibrated_badge"])
    check("calibrate: bare unread counter accepted",
          pbc_local_calibrate({"unread": 3})["badge"] == 3)
    check("calibrate: local counters override cached badge",
          pbc_local_calibrate({"local_unread": 0, "cached_badge": 4})[
              "badge"] == 0)

    # ---- 6. 角标按系统同步：权限门控 + set/clear ----
    r6 = pbc_permission_state(CANONICAL_PERM_DENIED_GHOST)
    check("sync: denied state normalized",
          r6["permission_state"] == "denied"
          and r6["permission_granted"] is False)
    check("sync: denied -> system badge 0",
          r6["system_badge"] == 0 and r6["badge"] == 0, r6["system_badge"])
    check("sync: denied issues clearAppBadge reconciliation",
          any(c.get("api") == "clearAppBadge" for c in r6["platform_calls"]),
          r6["platform_calls"])
    check("sync: in-app badge follows local calibration (0)",
          r6["in_app_badge"] == 0)
    r6b = pbc_permission_state(CANONICAL_PERM_DENIED_REAL)
    check("sync: denied with real unread keeps in-app 1 but system 0",
          r6b["in_app_badge"] == 1 and r6b["system_badge"] == 0
          and r6b["sync_allowed"] is False,
          {"in_app": r6b["in_app_badge"], "sys": r6b["system_badge"]})
    r6g = pbc_permission_state({"permission_granted": True,
                                "messages": CANONICAL_PUSHES})
    check("sync: granted five unread -> setAppBadge(5)",
          r6g["permission_state"] == "granted" and r6g["system_badge"] == 5
          and r6g["sync_action"] == "set_badge"
          and r6g["platform_calls"][0] == {"api": "setAppBadge", "value": 5},
          r6g["platform_calls"])
    r6z = pbc_permission_state({"permission_granted": True, "badge": 0})
    check("sync: granted zero -> clearAppBadge",
          r6z["sync_action"] == "clear_badge"
          and r6z["platform_calls"][0]["api"] == "clearAppBadge")
    r6s = pbc_permission_state({"permission_status": "blocked", "badge": 3})
    check("sync: blocked string status gates sync",
          r6s["permission_state"] == "denied" and r6s["system_badge"] == 0)
    sink_calls: List[Tuple[str, Any]] = []

    def fake_sink(api: str, kwargs: Dict[str, Any]) -> None:
        sink_calls.append((api, kwargs))

    r6k = pbc_permission_state({"permission_granted": True, "badge": 2,
                                "sink": fake_sink})
    check("sync: injected sink receives setAppBadge(2)",
          sink_calls == [("setAppBadge", {"value": 2})]
          and r6k.get("sink_results") is not None, sink_calls)

    # ---- 7. 生命周期流水线 ----
    loaded = load_pushbadge(json.dumps({"messages": CANONICAL_PUSHES},
                                       ensure_ascii=False))
    check("lifecycle: load JSON string",
          loaded["source_kind"] == "json_string" and loaded["raw_count"] == 5)
    check("lifecycle: load corrupt string -> empty store no raise",
          load_pushbadge("not-json{")["raw_count"] == 0)
    plan = build_pushbadge({"messages": CANONICAL_PUSHES,
                            "permission_granted": True})
    check("lifecycle: build badge 5 / 3 groups / 11 tray? no: 3 tray",
          plan["badge"] == 5 and plan["group_count"] == 3
          and plan["tray_notification_count"] == 3,
          {"badge": plan["badge"], "groups": plan["group_count"]})
    view = render_pushbadge(plan)
    check("lifecycle: render view unread 5 and 3 group views",
          view["unread_count"] == 5 and len(view["groups"]) == 3
          and len(view["notifications"]) == 3)
    check("lifecycle: every rendered row carries a non-home jump",
          all(g["jump"]["conversation_id"] for g in view["groups"]))
    validation = validate_pushbadge(plan)
    check("lifecycle: validate plan all invariants pass",
          validation["valid"] is True and validation["error_count"] == 0,
          validation["errors"])
    metrics = metrics_pushbadge(plan)
    check("lifecycle: metrics distributions",
          metrics["unread_count"] == 5 and metrics["conversation_count"] == 3
          and metrics["per_conversation"]["conv-b"]["unread"] == 2,
          metrics["per_conversation"])
    audited = audit_pushbadge({"messages": CANONICAL_PUSHES})
    check("lifecycle: audit runs canonical + pipeline",
          audited["all_fixes_verified"] is True
          and audited["pipeline"]["valid"] is True,
          audited["failed_checks"])
    fb = fallback_pushbadge("backend-down")
    check("lifecycle: fallback is degraded zero state",
          fb["degraded"] is True and fb["badge"] == 0
          and fb["groups"] == [] and fb["reason"] == "backend-down")
    det = determinism_pushbadge(CANONICAL_DETERMINISM_PAYLOAD)
    check("lifecycle: determinism stable signature (64 hex) and equal runs",
          det["deterministic"] is True and len(det["signature"]) == 64,
          det["signature"])
    det_shuffle = determinism_pushbadge(
        {"messages": list(reversed(CANONICAL_PUSHES))
         + list(reversed(CANONICAL_SESSION_MESSAGES))})
    check("lifecycle: determinism signature invariant under shuffle",
          det_shuffle["signature"] == det["signature"])
    rep = replay_pushbadge(CANONICAL_EVENT_SCRIPT)
    traj = rep["trace"]
    badges = [row["badge"] for row in traj]
    check("replay: badge trajectory reaches 5 after five pushes",
          5 in badges and badges[5] == 5, badges)
    tap_row = traj[6]  # step 6 = tap push-3
    check("replay: tap step decrements 5 -> 4",
          tap_row["badge"] == 4 and tap_row["action"] == "tap",
          tap_row)
    check("replay: ten same-conv pushes collapse to one group",
          traj[7]["group_count"] == 4,  # conv-a/b/c + room-10
          [(r["step"], r["action"], r["group_count"]) for r in traj])
    perm_row = traj[8]
    check("replay: permission denied step syncs system badge to 0",
          perm_row["permission_state"] == "denied"
          and perm_row["system_badge"] == 0, perm_row)
    final_row = traj[-1]
    check("replay: final conversation-read clears room group unread",
          rep["final"]["badge"] == 4  # 4 standalone unread after push-3 read
          and final_row["badge"] == 4,
          {"final_badge": rep["final"]["badge"], "traj": badges})
    rep2 = replay_pushbadge(CANONICAL_EVENT_SCRIPT)
    check("replay: twice identical",
          _canonical_hash(rep["trace"]) == _canonical_hash(rep2["trace"]))

    failed = [c["name"] for c in checks if not c["ok"]]
    fixes = {}
    for meta in FIX_META:
        related = [c for c in checks if c["name"].startswith(meta["key"])
                   or _fix_check_prefix(meta["key"], c["name"])]
        fixes[meta["key"]] = {
            "entry": meta["entry"],
            "principle": meta["principle"],
            "symptom": meta["symptom"],
            "checks": len(related),
            "ok": all(c["ok"] for c in related) if related else False,
            "failed": [c["name"] for c in related if not c["ok"]],
        }
    all_fixes = all(f["ok"] for f in fixes.values())
    return {
        "checks": checks,
        "check_count": len(checks),
        "passed_count": len(checks) - len(failed),
        "failed_checks": failed,
        "all_checks_met": not failed,
        "all_fixes_verified": all_fixes and not failed,
        "fixes": fixes,
    }


def _fix_check_prefix(key: str, name: str) -> bool:
    mapping = {
        "unread_sum": ("unread_sum",),
        "read_decrease": ("read_decrease",),
        "session_group": ("session_group",),
        "payload_route": ("route:",),
        "local_calibrate": ("calibrate:",),
        "system_sync": ("sync:",),
    }
    return name.startswith(mapping.get(key, (key,))[0])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_report(report: Dict[str, Any]) -> int:
    for check in report["checks"]:
        mark = "[PASS]" if check["ok"] else "[FAIL]"
        line = f"{mark} {check['name']}"
        if not check["ok"] and check.get("detail") not in (None, "", []):
            line += f" :: {check['detail']}"
        print(line)
    print(f"\n{report['passed_count']}/{report['check_count']} checks passed; "
          f"all_fixes_verified={report['all_fixes_verified']}")
    for key, fix in report["fixes"].items():
        print(f"  - {key} ({fix['principle']}): "
              f"{'OK' if fix['ok'] else 'FAIL ' + str(fix['failed'])}")
    return 0 if report["all_checks_met"] else 1


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "check"
    if command in ("check", "selftest", "test"):
        return _print_report(run_all_scenarios())
    if command == "audit":
        print(json.dumps(audit_pushbadge(1), ensure_ascii=False, indent=2,
                         default=str))
        return 0
    if command == "replay":
        print(json.dumps(replay_pushbadge(1), ensure_ascii=False, indent=2,
                         default=str))
        return 0
    if command == "load":
        print(json.dumps(load_pushbadge({"messages": CANONICAL_PUSHES}),
                         ensure_ascii=False, indent=2, default=str))
        return 0
    print(json.dumps({"ok": False, "error": f"unknown command: {command}",
                      "commands": ["check", "audit", "replay", "load"]},
                     ensure_ascii=False), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
