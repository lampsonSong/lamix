"""目标管理工具（goal_manage）：让主会话与后台任务都能创建目标、绑定执行手段、校验 DoD 与走交付闸门。

同时暴露 TOOL_SCHEMA / TOOL_RUNNER 别名：既可在 src/core/tools.py 核心注册表挂载，
也可放入 ~/.lamix/memory/skills/goal-driven/scripts/goal_manage.py 由 load_skill_scripts() 动态加载。
"""

from __future__ import annotations

import json
from typing import Any

from src.core.goals import (
    DOD_USAGE_EXAMPLE,
    KIND_SCHEDULED,
    KIND_SHELL,
    KIND_TEMPORAL,
    GoalStore,
    evaluate_dod,
    format_goals_report,
    get_goal_store,
    looks_like_deliverable_goal,
    validate_dod_spec,
)

GOAL_MANAGE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "goal_manage",
        "description": (
            "管理持久化目标（Goal）及其机器可检查的完成判据（DoD）。"
            "【硬规则】凡涉及交付物或长耗时链路（出报告/训模型/拉数据/评测/部署），必须先 create(deliverable=true, dod={...}) "
            "登记至少一条可机器校验的 dod.checks，严禁用 deliverable=false 或空 dod 绕过；"
            "再把后台任务、定时任务或脱离终端的 shell 链 bind_task 到该 goal_id；"
            "目标未 done/cancelled 前禁止 task_cancel 取消绑定执行器；交付前用 check_dod / complete 过交付闸门。"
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
                    "description": (
                        "是否为交付型目标（默认为 true 且必填 dod.checks；交付型或含产出/训练/报告/评测特征的目标严禁设 false 绕过 DoD）"
                    ),
                },
                "dod": {
                    "type": "object",
                    "description": (
                        "机器检查的完成判据（create 交付型目标时必填）：{mode: 'all'|'any', checks: [...]}。"
                        "支持 type: file_exists（path）/ text_match（path）/ json_assertion（path, rules）/ "
                        "glob_count（pattern）/ probe_cmd（argv）"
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


def check_task_cancel_guard(
    task_id: str,
    *,
    store: GoalStore | None = None,
    force: bool = False,
    reason: str = "",
) -> tuple[bool, str]:
    """task_cancel 目标护栏：拦截取消仍绑定在未完成 Goal 上的执行器，并识别反复手动接管模式。

    返回 (allowed, message)：
    - 若 task_id 未绑定任何活跃（非 done/cancelled）目标，返回 (True, "")；
    - 若绑定了未完成目标且 force=False，拒绝取消并记录手动取消尝试；
    - 若同一目标累计取消尝试 >= 2 次，额外触发「反复手动取消执行器/手动轮询」强告警。
    """
    tid = (task_id or "").strip()
    if not tid:
        return True, ""

    st = store or get_goal_store()
    active_goals = st.find_active_goals_for_task(tid)
    if not active_goals:
        return True, ""

    goal_lines: list[str] = []
    max_cancel_count = 0
    for g in active_goals:
        gid = str(g.get("goal_id") or "")
        cnt, updated = st.record_cancel_attempt(gid, tid, blocked=(not force), note=reason)
        max_cancel_count = max(max_cancel_count, cnt)
        target = updated or g
        dod_summary = (target.get("last_dod_result") or {}).get("summary") or ""
        if not dod_summary:
            n_checks = len((target.get("dod") or {}).get("checks") or [])
            dod_summary = f"DoD 检查项 {n_checks} 条未通过" if n_checks else "尚未完结"
        goal_lines.append(
            f"  - {gid} ({target.get('title', gid)}) | status={target.get('status')} | {dod_summary}"
        )

    repeated_alert = ""
    if max_cancel_count >= 2:
        repeated_alert = (
            f"\n🚨 [反复手动接管告警] 检测到对同一未完成目标已连续 {max_cancel_count} 次尝试手动取消执行器！"
            "严禁通过「取消定时/后台执行器 + shell/sleep 手动轮询」接管长任务——模型离线或跨会话会立即断链。"
            "请保持执行器由 daemon 60s 对账器托管；若执行策略有误，请更新目标/绑定新执行器而非删掉看护。"
        )

    if not force:
        msg = (
            f"⛔ [目标护栏拦截] 拒绝取消任务 '{tid}'：该执行器仍绑定在未完成目标上：\n"
            + "\n".join(goal_lines)
            + "\n原因：目标尚未达到 done 或 cancelled，严禁手动取消绑定执行器或改为会话内 shell/sleep 轮询。"
            "\n合规操作：\n"
            "  1) 保持执行器运行，交由 daemon 60s 对账器自动盯存活与窄任务重提；\n"
            "  2) 若目标确实不再需要，请先调用 goal_manage(action='cancel', goal_id='<目标ID>') 取消目标，再执行 task_cancel。"
            + repeated_alert
        )
        return False, msg

    warn = (
        f"⚠️ [目标护栏强警告] 你强制取消了仍绑定在未完成目标上的执行器 '{tid}'：\n"
        + "\n".join(goal_lines)
        + "\n对账器不会停止盯护该目标，下一轮将按策略重新派发执行器。"
        + repeated_alert
    )
    return True, warn


def install_task_cancel_guard() -> bool:
    """将目标护栏挂载到 task_scheduler_tool.run_cancel（覆盖 task_cancel 与 task_schedule(cancel)，幂等）。"""
    try:
        from src.tools import task_scheduler_tool as tst
    except Exception:  # noqa: BLE001
        return False

    orig = getattr(tst, "run_cancel", None)
    if orig is None:
        return False
    if getattr(orig, "_lamix_goal_cancel_guard", False):
        return True

    def _guarded_run_cancel(params: dict[str, Any]) -> str:
        task_id = (params.get("task_id") or "").strip()
        if task_id:
            allowed, msg = check_task_cancel_guard(
                task_id,
                force=bool(params.get("force", False)),
                reason=str(params.get("reason") or params.get("note") or ""),
            )
            if not allowed:
                return msg
            if msg:
                return f"{msg}\n{orig(params)}"
        return orig(params)

    _guarded_run_cancel._lamix_goal_cancel_guard = True  # type: ignore[attr-defined]
    _guarded_run_cancel._lamix_orig_run_cancel = orig  # type: ignore[attr-defined]
    tst.run_cancel = _guarded_run_cancel
    return True


def run_goal_manage(params: dict[str, Any]) -> str:
    action = (params.get("action") or "").strip()
    store = get_goal_store()

    if action == "create":
        title = (params.get("title") or "").strip()
        if not title:
            return "[错误] create 需要提供 title"
        objective = (params.get("objective") or title).strip()
        raw_gid = (params.get("goal_id") or "").strip()
        existing = store.get_goal(raw_gid) if raw_gid else None
        existing_has_dod = bool(existing and (existing.get("dod") or {}).get("checks"))

        dod = params.get("dod")
        deliverable = params.get("deliverable")

        if dod is not None:
            dod_ok, dod_err = validate_dod_spec(dod)
            if not dod_ok:
                return f"[错误] dod 格式无效：{dod_err}\n{DOD_USAGE_EXAMPLE}"
            has_valid_dod = True
        else:
            has_valid_dod = False

        if not has_valid_dod and not existing_has_dod:
            if deliverable is True:
                return (
                    "[错误] 交付型目标（deliverable=true）必须提供至少一条可机器校验的 dod.checks。\n"
                    f"{DOD_USAGE_EXAMPLE}"
                )
            if deliverable is None:
                return (
                    "[错误] 创建目标必须提供至少一条可机器校验的 dod.checks（默认按交付型目标校验；"
                    "禁止通过省略 deliverable 或 dod 创建空壳目标）。\n"
                    f"{DOD_USAGE_EXAMPLE}"
                )
            if deliverable is False and looks_like_deliverable_goal(title, objective):
                return (
                    "[错误] 检测到交付物/长耗时链路任务特征，禁止通过 deliverable=false 绕过 DoD 校验！"
                    "请改为 deliverable=true 并提供可机器校验的 dod.checks。\n"
                    f"{DOD_USAGE_EXAMPLE}"
                )

        policy: dict[str, int] = {}
        if params.get("max_retries") is not None:
            policy["max_retries"] = int(params["max_retries"])
        if params.get("max_same_reason_retries") is not None:
            policy["max_same_reason_retries"] = int(params["max_same_reason_retries"])

        goal = store.create_goal(
            title=title,
            goal_id=raw_gid or None,
            objective=objective,
            dod=dod,
            prerequisite_dod=params.get("prerequisite_dod"),
            delivery_prompt=params.get("delivery_prompt") or "",
            deliverable=deliverable,
            deadline_at=params.get("deadline_at"),
            owner=current_owner_context(),
            policy=policy or None,
        )
        n_checks = len((goal.get("dod") or {}).get("checks") or [])
        warn_line = ""
        if n_checks == 0:
            warn_line = (
                "\n⚠️ 警告：当前目标未配置 dod.checks，对账器无法自动验收完成态；"
                "若该任务会产生文件/指标/日志完成标记，请尽快补充 dod.checks。"
            )
        return (
            f"✅ 目标已持久化: {goal['goal_id']}\n"
            f"标题: {goal['title']}\n"
            f"状态: {goal['status']} | 交付型: {goal['deliverable']} | DoD 检查项: {n_checks} 条{warn_line}\n"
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
        cancel_warn = ""
        if int(goal.get("manual_cancel_count") or 0) >= 2:
            cancel_warn = (
                f"\n⚠️ 提醒：该目标此前已记录 {goal['manual_cancel_count']} 次手动取消执行器尝试，"
                "请保持新绑定的执行器由对账器持续托管，严禁再次手动取消并改用 shell/sleep 轮询。"
            )
        return f"✅ 已将任务 {tid} (kind={kind}) 绑定到目标 {gid}（当前状态: {goal['status']}）{cancel_warn}"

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


# 模块加载时自动挂载 task_cancel 目标护栏（tools.py 启动即导入本模块）
install_task_cancel_guard()
