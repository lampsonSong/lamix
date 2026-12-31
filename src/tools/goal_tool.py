"""目标管理工具（goal_manage）：让主会话与后台任务都能创建目标、绑定执行手段、校验 DoD 与走交付闸门。

同时暴露 TOOL_SCHEMA / TOOL_RUNNER 别名：既可在 src/core/tools.py 核心注册表挂载，
也可放入 ~/.lamix/memory/skills/goal-driven/scripts/goal_manage.py 由 load_skill_scripts() 动态加载。
"""

from __future__ import annotations

import json
from typing import Any

from src.core.goals import (
    KIND_SCHEDULED,
    KIND_SHELL,
    KIND_TEMPORAL,
    evaluate_dod,
    format_goals_report,
    get_goal_store,
)

GOAL_MANAGE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "goal_manage",
        "description": (
            "管理持久化目标（Goal）及其机器可检查的完成判据（DoD）。"
            "伙伴设定交付型目标（出报告/训模型/拉数据/长链路）时，必须先 create 目标与 dod，再把后台任务、"
            "定时任务或脱离终端的 shell 链 bind_task 到该 goal_id；交付前用 check_dod / complete 过交付闸门。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "bind_task", "check_dod", "complete", "list", "get", "resume", "cancel"],
                    "description": "操作类型",
                },
                "goal_id": {
                    "type": "string",
                    "description": "目标 ID（create 时可选自定义，其余单目标操作必填）",
                },
                "title": {
                    "type": "string",
                    "description": "目标一句话标题（create 时必填）",
                },
                "objective": {
                    "type": "string",
                    "description": "完整目标要求与背景说明（供自动窄任务重提使用）",
                },
                "deliverable": {
                    "type": "boolean",
                    "description": "是否为交付型目标（交付型目标未通过 DoD 严禁标记 done）",
                },
                "dod": {
                    "type": "object",
                    "description": (
                        "机器检查的完成判据：{mode: 'all'|'any', checks: [...]}。"
                        "支持 type: file_exists | text_match | json_assertion | glob_count | probe_cmd"
                    ),
                },
                "prerequisite_dod": {
                    "type": "object",
                    "description": "可选：前置数据/模型产物 DoD；全部通过后 reconciler 自动触发 delivery_prompt 收尾任务",
                },
                "delivery_prompt": {
                    "type": "string",
                    "description": "可选：前置产物齐备后自动执行的最终汇总/交付任务说明",
                },
                "deadline_at": {
                    "type": "string",
                    "description": "可选：截止时间（ISO-8601，如 '2026-12-31T09:30:00+08:00'），超时未达标将自动告警",
                },
                "max_retries": {
                    "type": "integer",
                    "description": "自动重提总次数上限（默认 3）",
                },
                "max_same_reason_retries": {
                    "type": "integer",
                    "description": "同一原因连续失败停止阈值（默认 2）",
                },
                "task_id": {
                    "type": "string",
                    "description": "bind_task 时绑定的任务标识（如 bg_xxx、定时任务 ID 或 shell 链名称）",
                },
                "kind": {
                    "type": "string",
                    "enum": [KIND_TEMPORAL, KIND_SCHEDULED, KIND_SHELL],
                    "description": "bind_task 时的任务路径类型",
                },
                "slot": {
                    "type": "string",
                    "description": "子任务槽位标识（如 'sec1_2', 'sec3', 'train'）",
                },
                "pid": {
                    "type": "integer",
                    "description": "kind='shell' 时脱离终端进程的 PID",
                },
                "cmd_regex": {
                    "type": "string",
                    "description": "kind='shell' 时进程命令行正则（防止 PID 复用误判）",
                },
                "log_path": {
                    "type": "string",
                    "description": "kind='shell' 时进度日志路径",
                },
                "done_regex": {
                    "type": "string",
                    "description": "kind='shell' 时日志完成标记正则（如 'FBANK_TRAIN_DONE'）",
                },
                "fail_regex": {
                    "type": "string",
                    "description": "kind='shell' 时日志失败标记正则（如 'FBANK_FAILED'）",
                },
                "stall_timeout_sec": {
                    "type": "integer",
                    "description": "kind='shell' 时日志无更新判定卡死的秒数（如 1800）",
                },
                "note": {
                    "type": "string",
                    "description": "resume / cancel / complete 时的补充说明或阻塞原因",
                },
            },
            "required": ["action"],
        },
    },
}


def current_owner_context() -> dict[str, Any]:
    """从当前活跃 Session 或 config.yaml 提取负责通知通道（channel / chat_id / sender_id）。"""
    owner: dict[str, Any] = {"channel": "feishu", "chat_id": "", "sender_id": "", "thread_id": None}
    try:
        from src.tools import session as session_tool
        sess = getattr(session_tool, "_current_session", None)
        if sess is not None:
            owner["channel"] = getattr(sess, "channel", None) or "feishu"
            owner["chat_id"] = getattr(sess, "chat_id", None) or getattr(sess, "current_chat_id", None) or ""
            owner["sender_id"] = getattr(sess, "sender_id", None) or ""
            owner["thread_id"] = getattr(sess, "thread_id", None)
    except Exception:  # noqa: BLE001
        pass

    if not owner["chat_id"] or not owner["sender_id"]:
        try:
            from src.core.config import load_config
            fcfg = (load_config() or {}).get("feishu") or {}
            owner["chat_id"] = owner["chat_id"] or (fcfg.get("owner_chat_id") or "").strip()
            owner["sender_id"] = owner["sender_id"] or (fcfg.get("user_open_id") or "").strip()
        except Exception:  # noqa: BLE001
            pass
    return owner


def run_goal_manage(params: dict[str, Any]) -> str:
    action = (params.get("action") or "").strip()
    store = get_goal_store()

    if action == "create":
        title = (params.get("title") or "").strip()
        if not title:
            return "[错误] create 需要提供 title"
        dod = params.get("dod")
        deliverable = params.get("deliverable")
        if deliverable and (not isinstance(dod, dict) or not dod.get("checks")):
            return "[错误] 交付型目标（deliverable=true）必须同时提供至少一条可机器检查的 dod.checks"

        policy: dict[str, int] = {}
        if params.get("max_retries") is not None:
            policy["max_retries"] = int(params["max_retries"])
        if params.get("max_same_reason_retries") is not None:
            policy["max_same_reason_retries"] = int(params["max_same_reason_retries"])

        goal = store.create_goal(
            title=title,
            goal_id=params.get("goal_id"),
            objective=params.get("objective") or title,
            dod=dod,
            prerequisite_dod=params.get("prerequisite_dod"),
            delivery_prompt=params.get("delivery_prompt") or "",
            deliverable=deliverable,
            deadline_at=params.get("deadline_at"),
            owner=current_owner_context(),
            policy=policy or None,
        )
        n_checks = len((goal.get("dod") or {}).get("checks") or [])
        return (
            f"✅ 目标已持久化: {goal['goal_id']}\n"
            f"标题: {goal['title']}\n"
            f"状态: {goal['status']} | 交付型: {goal['deliverable']} | DoD 检查项: {n_checks} 条\n"
            f"下一步: 提交任务时传入 goal_id='{goal['goal_id']}'（或用 bind_task 绑定 shell 链）。"
        )

    if action == "bind_task":
        gid = (params.get("goal_id") or "").strip()
        tid = (params.get("task_id") or "").strip()
        if not gid or not tid:
            return "[错误] bind_task 需要同时提供 goal_id 和 task_id"
        kind = (params.get("kind") or KIND_SHELL).strip()
        try:
            goal = store.bind_task(
                gid,
                task_id=tid,
                kind=kind,
                slot=(params.get("slot") or "main").strip(),
                description=(params.get("title") or params.get("note") or tid),
                pid=int(params["pid"]) if params.get("pid") is not None else None,
                cmd_regex=params.get("cmd_regex"),
                log_path=params.get("log_path"),
                done_regex=params.get("done_regex"),
                fail_regex=params.get("fail_regex"),
                stall_timeout_sec=int(params["stall_timeout_sec"]) if params.get("stall_timeout_sec") is not None else None,
            )
        except KeyError as exc:
            return f"[错误] {exc}"
        return f"✅ 已将任务 {tid} (kind={kind}) 绑定到目标 {gid}（当前状态: {goal['status']}）"

    if action == "check_dod":
        gid = (params.get("goal_id") or "").strip()
        goal = store.get_goal(gid)
        if goal is None:
            return f"[错误] 目标 '{gid}' 不存在"
        res = evaluate_dod(goal.get("dod"), goal_created_at=goal.get("created_at"))
        store.update_goal(gid, lambda g: g.update({"last_dod_result": res.to_dict()}))
        lines = [f"目标 {gid} ({goal['title']}) DoD 检查结果: {'✅ 通过' if res.passed else '❌ 未通过'}", res.summary]
        for item in res.items:
            mark = "✓" if item.passed else "✗"
            lines.append(f"  [{mark}] {item.check_id} ({item.check_type}): {item.detail}")
        return "\n".join(lines)

    if action == "complete":
        gid = (params.get("goal_id") or "").strip()
        if not gid:
            return "[错误] complete 需要提供 goal_id"
        try:
            ok, res, goal = store.complete_goal(gid, blocker_if_unmet=params.get("note"))
        except KeyError as exc:
            return f"[错误] {exc}"
        if ok:
            return f"✅ 交付闸门通过！目标 {gid} ({goal['title']}) 已标记为 done。\n{res.summary}"
        details = "\n".join(f"  - {i.check_id}: {i.detail}" for i in res.items if not i.passed)
        return (
            f"⛔ 交付闸门拦截：目标 {gid} 的 DoD 尚未满足，禁止标记为 done，也禁止把缺口标成『未完成』向伙伴交差！\n"
            f"当前目标状态: {goal['status']}\n"
            f"未满足项:\n{details}"
        )

    if action == "list":
        return format_goals_report(store=store, include_done=True)

    if action == "get":
        gid = (params.get("goal_id") or "").strip()
        goal = store.get_goal(gid)
        if goal is None:
            return f"[错误] 目标 '{gid}' 不存在"
        return json.dumps(goal, ensure_ascii=False, indent=2)

    if action == "resume":
        gid = (params.get("goal_id") or "").strip()
        try:
            goal = store.resume_goal(gid, note=params.get("note") or "")
        except KeyError as exc:
            return f"[错误] {exc}"
        return f"✅ 目标 {gid} 已解除阻塞（status={goal['status']}），对账循环将继续推进。"

    if action == "cancel":
        gid = (params.get("goal_id") or "").strip()
        try:
            goal = store.cancel_goal(gid, reason=params.get("note") or "cancelled")
        except KeyError as exc:
            return f"[错误] {exc}"
        return f"⚪ 目标 {gid} 已取消（status={goal['status']}）。"

    return f"[错误] 未知 action: {action}"


# 兼容 skill_scripts 动态工具加载规范（def TOOL_RUNNER(params: dict) -> str）
TOOL_SCHEMA = GOAL_MANAGE_SCHEMA


def TOOL_RUNNER(params: dict[str, Any]) -> str:
    return run_goal_manage(params)
