# -*- coding: utf-8 -*-
"""pairwise-push-badge-collapse 六个真实故障场景的行为测试。

不依赖仓库自带的 15 条冒烟契约：这里按工单五条现象 + 六条修复纲领
重新构造场景、独立核算数值，并覆盖生命周期流水线、脏输入容错与 CLI。
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import mobile.pushbadge as mod


REPO = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO / "mobile" / "pushbadge.py"


def push(pid, conv, mid=None, read=False, ts=0, title="t", body="m"):
    return {
        "id": pid, "conversation_id": conv, "message_id": mid or f"{pid}-m",
        "title": title, "body": body, "ts": ts, "read": read, "app": "chat",
    }


# ---------------------------------------------------------------------------
# 0. 内置全套自检（104 项）必须全绿
# ---------------------------------------------------------------------------

def test_run_all_scenarios_all_met():
    report = mod.run_all_scenarios()
    assert report["all_checks_met"] is True, report["failed_checks"]
    assert report["all_fixes_verified"] is True
    assert report["check_count"] >= 90
    assert report["passed_count"] == report["check_count"]
    assert set(report["fixes"]) == {
        "unread_sum", "read_decrease", "session_group", "payload_route",
        "local_calibrate", "system_sync"}
    assert all(f["ok"] for f in report["fixes"].values())


@pytest.mark.parametrize("name", mod.ENTRY_NAMES)
def test_entry_f1_is_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True
    json.dumps(mod._jsonable(result), ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# 修复 1：角标按未读汇总（五条推送 -> 5，不是 1）
# ---------------------------------------------------------------------------

def test_five_pushes_badge_is_five_not_one():
    pushes = [push(f"p{i}", f"c{i % 3}", ts=i) for i in range(1, 6)]
    r = mod.pbc_unread_sum(pushes)
    assert r["badge"] == 5
    assert r["unread_count"] == 5
    assert r["item_count"] == 5
    # 旧的布尔式口径只会给出 1
    assert mod._legacy_boolean_badge(mod.normalize_items(pushes)) == 1


def test_unread_sum_accepts_wrapped_payloads_and_counters():
    pushes = [push("p1", "c1"), push("p2", "c1", read=True)]
    assert mod.pbc_unread_sum({"notifications": pushes})["badge"] == 1
    assert mod.pbc_unread_sum({"messages": pushes})["badge"] == 1
    assert mod.pbc_unread_sum({"unread": 7})["badge"] == 7
    assert mod.pbc_unread_sum({"server_unread": {"a": 2, "b": 3}})["badge"] == 5
    assert mod.pbc_unread_sum(4)["badge"] == 4
    assert mod.pbc_unread_sum([])["badge"] == 0


def test_unread_sum_counts_group_weights():
    groups_like = [
        {"id": "g1", "conversation_id": "c1", "unread_count": 10},
        {"id": "g2", "conversation_id": "c2", "unread_count": 2, "read": False},
    ]
    # 分组形态经 normalize 后按权重汇总
    r = mod.pbc_unread_sum(groups_like)
    assert r["badge"] == 12


# ---------------------------------------------------------------------------
# 修复 2：已读按条目扣减（点一条 5->4，其余通知还在）
# ---------------------------------------------------------------------------

def test_tap_one_notification_decrements_by_one_only():
    pushes = mod.CANONICAL_PUSHES
    r = mod.pbc_read_decrease(pushes, "push-3")
    assert r["before_badge"] == 5
    assert r["badge"] == 4
    assert r["decreased"] == 1
    assert r["marked_ids"] == ["push-3"]
    assert r["item_count"] == 5  # 没有删除任何通知
    assert r["remaining_unread_ids"] == ["push-1", "push-2", "push-4", "push-5"]
    tapped = next(i for i in r["items"] if i["id"] == "push-3")
    assert tapped["read"] is True
    # 其余四条仍是未读
    assert sum(1 for i in r["items"] if not i["read"]) == 4


def test_tap_does_not_zero_badge_while_others_remain():
    r = mod.pbc_read_decrease(mod.CANONICAL_PUSHES, "push-1")
    assert r["badge"] == 4 and r["all_read"] is False


def test_read_decrease_idempotent_and_unknown_target_noop():
    once = mod.pbc_read_decrease(mod.CANONICAL_PUSHES, "push-2")
    twice = mod.pbc_read_decrease(once["items"], "push-2")
    assert twice["decreased"] == 0 and twice["badge"] == 4
    missing = mod.pbc_read_decrease(mod.CANONICAL_PUSHES, "ghost")
    assert missing["badge"] == 5 and missing["decreased"] == 0


def test_conversation_tap_decrements_per_items():
    r = mod.pbc_read_decrease(mod.CANONICAL_PUSHES, "conv-b", scope="conversation")
    assert r["badge"] == 3
    assert r["decreased"] == 2
    assert set(r["marked_ids"]) == {"push-3", "push-4"}


def test_embedded_mark_read_event_shape():
    payload = {"notifications": mod.CANONICAL_PUSHES,
               "action": "mark_read", "id": "push-5"}
    r = mod.pbc_read_decrease(payload)
    assert r["badge"] == 4 and r["marked_ids"] == ["push-5"]


def test_sequential_reads_walk_badge_down():
    items = mod.CANONICAL_PUSHES
    badge = 5
    for pid in ("push-1", "push-2", "push-3", "push-4", "push-5"):
        r = mod.pbc_read_decrease(items, pid)
        items = r["items"]
        badge -= 1
        assert r["badge"] == badge
    assert mod.pbc_read_decrease(items)["badge"] == 0


# ---------------------------------------------------------------------------
# 修复 3：折叠按会话聚合（同会话十条 -> 一条折叠通知 count=10）
# ---------------------------------------------------------------------------

def test_ten_messages_same_session_collapse_to_one_notification():
    r = mod.pbc_session_group(mod.CANONICAL_SESSION_MESSAGES)
    assert r["group_count"] == 1
    assert r["tray_notification_count"] == 1
    g = r["groups"][0]
    assert g["conversation_id"] == "conv-room-10"
    assert g["count"] == 10
    assert g["unread_count"] == 10
    assert g["collapsed"] is True
    assert len(g["items"]) == 10  # 完整保留，不做 last-N 截断
    assert r["notifications"][0]["count"] == 10
    assert r["notifications"][0]["id"] == g["notification_id"]


def test_notification_id_stable_per_conversation():
    a = mod.pbc_session_group(mod.CANONICAL_SESSION_MESSAGES)
    b = mod.pbc_session_group(list(reversed(mod.CANONICAL_SESSION_MESSAGES)))
    assert a["groups"][0]["notification_id"] == b["groups"][0]["notification_id"]
    assert isinstance(a["groups"][0]["notification_id"], int)


def test_grouping_key_is_conversation_not_title():
    notes = [
        push("n1", "session-A", title="同一个标题", ts=1),
        push("n2", "session-B", title="同一个标题", ts=2),
        push("n3", "session-A", title="新标题", ts=3),
    ]
    r = mod.pbc_session_group(notes)
    assert {g["conversation_id"] for g in r["groups"]} == {"session-A", "session-B"}
    a = next(g for g in r["groups"] if g["conversation_id"] == "session-A")
    assert a["count"] == 2 and a["title"] == "新标题"  # 展示取最新


# ---------------------------------------------------------------------------
# 修复 4：跳转按载荷路由（后台点击 -> 会话/消息，不是首页）
# ---------------------------------------------------------------------------

def test_background_push_tap_routes_to_conversation_from_payload():
    r = mod.pbc_payload_route(mod.CANONICAL_ROUTE_PAYLOAD)
    assert r["app_state"] == "background"
    assert r["conversation_id"] == "conv-42"
    assert r["message_id"] == "msg-9"
    assert r["target"] == "message"
    assert "conv-42" in r["route"] and "msg-9" in r["route"]
    assert r["route"] != "/" and r["is_home"] is False
    assert r["routed"] is True
    assert r["uri"] == "chat://conversation/conv-42/message/msg-9"
    assert r["background_payload_preserved"] is True


def test_route_synthesized_from_conversation_id():
    r = mod.pbc_payload_route(mod.CANONICAL_ROUTE_SYNTH)
    assert r["route"] == "/chat/conv-7/message/m-77"
    assert r["uri"] == "chat://conversation/conv-7/message/m-77"


def test_nested_payload_wrappers_and_deeplink_strings():
    r1 = mod.pbc_payload_route({"notification": {"payload": {
        "conversation_id": "conv-9"}}})
    assert r1["route"] == "/chat/conv-9"
    r2 = mod.pbc_payload_route({"deeplink": "chat://conversation/c-5/message/m-2"})
    assert r2["conversation_id"] == "c-5" and r2["message_id"] == "m-2"
    assert "c-5" in r2["route"]


def test_route_falls_back_home_only_without_payload():
    r = mod.pbc_payload_route({"app_state": "background"})
    assert r["route"] == "/" and r["is_home"] is True and r["routed"] is False
    assert mod.pbc_payload_route(1)["is_home"] is True


# ---------------------------------------------------------------------------
# 修复 5：未读按本地校准（权限关闭后的陈旧 1 被本地真相校正）
# ---------------------------------------------------------------------------

def test_stale_one_calibrated_to_zero_from_local_store():
    r = mod.pbc_local_calibrate(mod.CANONICAL_PERM_DENIED_GHOST)
    assert r["calibrated_badge"] == 0
    assert r["badge"] == 0
    assert r["reported_badge"] == 1
    assert r["drift"] == 1
    assert r["corrected"] is True
    assert r["calibration_source"] == "local_items"


def test_real_local_unread_survives_permission_off():
    r = mod.pbc_local_calibrate(mod.CANONICAL_PERM_DENIED_REAL)
    assert r["calibrated_badge"] == 1
    assert r["corrected"] is False


def test_calibrate_counters_and_maps():
    assert mod.pbc_local_calibrate({"unread": 3})["badge"] == 3
    assert mod.pbc_local_calibrate(
        {"local_unread": 0, "cached_badge": 4})["badge"] == 0
    r = mod.pbc_local_calibrate({"conversations": {"a": 2, "b": 3}})
    assert r["badge"] == 5 and r["by_conversation"] == {"a": 2, "b": 3}


# ---------------------------------------------------------------------------
# 修复 6：角标按系统同步（权限门控 + set/clear）
# ---------------------------------------------------------------------------

def test_permission_denied_syncs_system_badge_to_zero():
    r = mod.pbc_permission_state(mod.CANONICAL_PERM_DENIED_GHOST)
    assert r["permission_state"] == "denied"
    assert r["permission_granted"] is False
    assert r["system_badge"] == 0
    assert r["in_app_badge"] == 0
    assert any(c["api"] == "clearAppBadge" for c in r["platform_calls"])


def test_permission_denied_real_unread_keeps_inapp_but_not_system():
    r = mod.pbc_permission_state(mod.CANONICAL_PERM_DENIED_REAL)
    assert r["in_app_badge"] == 1
    assert r["system_badge"] == 0
    assert r["sync_allowed"] is False


def test_permission_granted_sets_system_badge():
    r = mod.pbc_permission_state(
        {"permission_granted": True, "messages": mod.CANONICAL_PUSHES})
    assert r["permission_state"] == "granted"
    assert r["system_badge"] == 5
    assert r["sync_action"] == "set_badge"
    assert r["platform_calls"][0] == {"api": "setAppBadge", "value": 5}

    zero = mod.pbc_permission_state({"permission_granted": True, "badge": 0})
    assert zero["sync_action"] == "clear_badge"
    assert zero["platform_calls"][0]["api"] == "clearAppBadge"


def test_permission_status_string_and_sink_injection():
    r = mod.pbc_permission_state({"permission_status": "blocked", "badge": 3})
    assert r["permission_state"] == "denied" and r["system_badge"] == 0

    calls = []

    def sink(api, kwargs):
        calls.append((api, kwargs))

    out = mod.pbc_permission_state(
        {"permission_granted": True, "badge": 2, "sink": sink})
    assert calls == [("setAppBadge", {"value": 2})]
    assert out["sink_results"] == [None]


# ---------------------------------------------------------------------------
# 生命周期流水线
# ---------------------------------------------------------------------------

def test_load_dict_json_string_file_and_corrupt(tmp_path):
    store = mod.load_pushbadge({"messages": mod.CANONICAL_PUSHES})
    assert store["raw_count"] == 5
    as_json = mod.load_pushbadge(json.dumps({"messages": mod.CANONICAL_PUSHES}))
    assert as_json["raw_count"] == 5 and as_json["source_kind"] == "json_string"

    path = tmp_path / "state.json"
    path.write_text(json.dumps({"messages": mod.CANONICAL_PUSHES}), encoding="utf-8")
    from_file = mod.load_pushbadge(str(path))
    assert from_file["source_kind"] == "json_file" and from_file["raw_count"] == 5

    bad = mod.load_pushbadge("not-json{")
    assert bad["raw_count"] == 0 and bad["parse_error"]


def test_build_render_validate_metrics_pipeline():
    plan = mod.build_pushbadge(
        {"messages": mod.CANONICAL_PUSHES, "permission_granted": True})
    assert plan["badge"] == 5
    assert plan["group_count"] == 3
    assert plan["tray_notification_count"] == 3
    assert plan["system_badge"] == 5

    view = mod.render_pushbadge(plan)
    assert view["unread_count"] == 5
    assert len(view["groups"]) == 3
    assert all(g["jump"]["conversation_id"] for g in view["groups"])
    # 折叠场景渲染为一个组、10 行完整消息
    folded = mod.render_pushbadge({"messages": mod.CANONICAL_SESSION_MESSAGES})
    assert folded["group_count"] == 1
    assert len(folded["groups"][0]["items"]) == 10

    validation = mod.validate_pushbadge(plan)
    assert validation["valid"] is True and validation["errors"] == []

    # 篡改计划中的角标/组未读数 -> 不变量校验必须失败
    broken = json.loads(json.dumps(plan, default=str))
    broken["badge"] = 999
    broken["groups"][0]["unread_count"] = 999
    bad = mod.validate_pushbadge(broken)
    assert bad["valid"] is False
    assert bad["error_count"] >= 1
    assert "badge_equals_unread_sum" in bad["errors"]

    metrics = mod.metrics_pushbadge(plan)
    assert metrics["unread_count"] == 5
    assert metrics["conversation_count"] == 3
    assert metrics["per_conversation"]["conv-b"]["unread"] == 2
    # conv-a、conv-b 各有两条 -> 两个折叠组；conv-c 单条不折叠
    assert metrics["folded_group_count"] == 2
    assert metrics["max_group_size"] == 2

    # 脏输入/负数计数也安全返回结构化结果
    junk_report = mod.validate_pushbadge({"unread": -3, "messages": "nope"})
    assert isinstance(junk_report, dict) and "checks" in junk_report


def test_audit_includes_canonical_and_pipeline():
    report = mod.audit_pushbadge({"messages": mod.CANONICAL_PUSHES})
    assert report["all_fixes_verified"] is True
    assert report["passed_count"] == report["check_count"]
    assert report["pipeline"]["valid"] is True
    smoke = mod.audit_pushbadge(1)
    assert isinstance(smoke, dict) and smoke["ok"] is True


def test_fallback_is_safe_empty_and_junk_never_raises():
    fb = mod.fallback_pushbadge("down")
    assert fb["degraded"] is True and fb["badge"] == 0 and fb["groups"] == []
    junk = [1, None, "x", object(), [1, 2], {"a": object()}, (1, "x", object())]
    for name in mod.ENTRY_NAMES:
        fn = getattr(mod, name)
        for arg in junk:
            out = fn(arg) if not isinstance(arg, tuple) else fn(*arg)
            assert isinstance(out, dict)
            json.dumps(mod._jsonable(out), ensure_ascii=False, default=str)


def test_determinism_stable_under_shuffle():
    a = mod.determinism_pushbadge(mod.CANONICAL_DETERMINISM_PAYLOAD)
    assert a["deterministic"] is True and len(a["signature"]) == 64
    shuffled = {"messages": list(reversed(mod.CANONICAL_PUSHES))
                + list(reversed(mod.CANONICAL_SESSION_MESSAGES))}
    b = mod.determinism_pushbadge(shuffled)
    assert b["signature"] == a["signature"]


def test_replay_trajectory_matches_work_order_numbers():
    rep = mod.replay_pushbadge(mod.CANONICAL_EVENT_SCRIPT)
    badges = [row["badge"] for row in rep["trace"]]
    assert badges[5] == 5          # 五条推送后
    assert rep["trace"][6]["badge"] == 4  # 点开 push-3
    assert rep["trace"][7]["group_count"] == 4  # 新增同会话十条后共 4 组
    assert rep["trace"][8]["system_badge"] == 0  # 权限关闭
    assert rep["final"]["badge"] == 4             # 会话已读后
    again = mod.replay_pushbadge(mod.CANONICAL_EVENT_SCRIPT)
    assert json.dumps(rep["trace"], sort_keys=True) == \
        json.dumps(again["trace"], sort_keys=True)


# ---------------------------------------------------------------------------
# 调用形态兼容性：位置/关键字/混合传参都应工作
# ---------------------------------------------------------------------------

def test_keyword_and_mixed_call_shapes():
    assert mod.pbc_unread_sum(messages=[
        push("a", "c1"), push("b", "c1")])["badge"] == 2
    g = mod.pbc_session_group(messages=[push("a", "c1"), push("b", "c1")])
    assert g["tray_notification_count"] == 1
    rd = mod.pbc_read_decrease(
        notifications=[push("n1", "c1"), push("n2", "c1")],
        notification_id="n1")
    assert rd["badge"] == 1 and rd["marked_ids"] == ["n1"]
    assert mod.pbc_local_calibrate(messages=[push("x", "c1", read=True)])[
        "badge"] == 0
    assert mod.pbc_permission_state(permission_granted=True, badge=3)[
        "system_badge"] == 3
    rt = mod.pbc_payload_route(route="/chat/zzz", conversation_id="zzz")
    assert rt["target"] == "conversation" and rt["conversation_id"] == "zzz"
    merged = mod.pbc_unread_sum([push("a", "c1")], [push("b", "c2")])
    assert merged["badge"] == 2
    assert merged["by_conversation"] == {"c1": 1, "c2": 1}


# ---------------------------------------------------------------------------
# CLI：平台可能执行的命令
# ---------------------------------------------------------------------------

def test_cli_check_exit_zero():
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "check"],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr + proc.stdout[-2000:]
    assert "104/104 checks passed" in proc.stdout


def test_cli_audit_and_replay_emit_json():
    for cmd in ("audit", "replay", "load"):
        proc = subprocess.run(
            [sys.executable, str(MODULE_PATH), cmd],
            capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, (cmd, proc.stderr, proc.stdout[-1000:])
        data = json.loads(proc.stdout)
        assert isinstance(data, dict)


def test_cli_unknown_command_rc2():
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), "frobnicate"],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2
    assert json.loads(proc.stderr)["ok"] is False
