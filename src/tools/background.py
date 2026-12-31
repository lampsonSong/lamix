"""后台任务提交工具：助手自己把长任务交给后台执行（默认目标驱动版）。

与聊天命令 /background 走同一条提交路径（Session.submit_background → BackgroundTaskManager.start），
不另造任务结构：Temporal 启用时落 workflow，否则线程模式；完成后结果发回发起会话。

目标驱动硬钩子（2026-12-31）：
- 传入 goal_id 时，自动将新提交的 task_id 绑定到该持久化 Goal；
- 未传 goal_id 时，自动在 ~/.lamix/goals.json 创建关联追踪 Goal 并绑定 task_id，确保任务被外部
  Terminated / daemon 重启后由 GoalReconciler 自动接手重提或告警，绝不无声消失。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

BACKGROUND_SUBMIT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "background_submit",
        "description": (
            "把一个任务提交到后台执行，与用户输入 /background 完全等价：继承当前对话上下文，"
            "由独立 Agent 在后台跑，完成后自动把结果发回当前会话；提交后立即返回 task_id，不阻塞当前对话。"
            "所有后台任务默认绑定持久化目标（Goal）：建议传入 goal_id 或 dod（可机器检查的产物判据），"
            "任务异常中断后对账器会自动窄任务重提或升级告警。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": (
                        "交给后台 Agent 的完整任务说明，要自包含（目标、输入位置、产出路径、完成判据）；"
                        "后台只能看到本轮及之前的对话，看不到之后的"
                    ),
                },
                "description": {
                    "type": "string",
                    "description": "一句话说明这个任务在做什么（显示在 /tasks 列表里，方便用户辨认）",
                },
                "goal_id": {
                    "type": "string",
                    "description": "关联的持久化目标 ID（多个并行子任务应共享同一个 goal_id；不传则自动创建追踪目标）",
                },
                "goal_title": {
                    "type": "string",
                    "description": "新建目标时的标题（默认取 description）",
                },
                "dod": {
                    "type": "object",
                    "description": "可选：机器检查的完成判据 {mode: 'all', checks: [{id, type, path, ...}]}",
                },
                "prerequisite_dod": {
                    "type": "object",
                    "description": "可选：前置数据/模型产物 DoD，全部满足后对账器自动触发 delivery_prompt",
                },
                "delivery_prompt": {
                    "type": "string",
                    "description": "可选：前置产物齐备后的最终汇总/交付说明",
                },
                "deliverable": {
                    "type": "boolean",
                    "description": "是否为交付型目标（为 true 时必须满足 dod 才算完成）",
                },
                "deadline_at": {
                    "type": "string",
                    "description": "可选：目标截止时间（ISO-8601，如 '2026-12-31T09:30:00+08:00'）",
                },
                "slot": {
                    "type": "string",
                    "description": "并行子任务槽位名（如 'sec1_2', 'sec3'）",
                },
            },
            "required": ["prompt"],
        },
    },
}


def current_session():
    """正在处理当前输入的 Session（Session.handle_input 每轮刷新）；没有则 None。"""
    from src.tools import session as session_tool

    return getattr(session_tool, "_current_session", None)


def _bind_or_create_goal(task_id: str, prompt: str, description: str, params: dict[str, Any]) -> tuple[str, str]:
    """在 Python 工具层强制落盘/绑定 Goal（不依赖 LLM 记得先调 goal_manage）。"""
    from src.core.goal_reconciler import _update_background_tasks_json
    from src.core.goals import KIND_TEMPORAL, get_goal_store
    from src.tools.goal_tool import current_owner_context

    store = get_goal_store()
    raw_gid = (params.get("goal_id") or "").strip()
    dod = params.get("dod") if isinstance(params.get("dod"), dict) else None
    deliverable = params.get("deliverable")
    slot = (params.get("slot") or "main").strip()
    label = (params.get("goal_title") or description or prompt[:60]).strip()

    if raw_gid:
        existing = store.get_goal(raw_gid)
        if existing is None:
            store.create_goal(
                title=label,
                goal_id=raw_gid,
                objective=prompt,
                dod=dod,
                prerequisite_dod=params.get("prerequisite_dod"),
                delivery_prompt=params.get("delivery_prompt") or "",
                deliverable=deliverable,
                deadline_at=params.get("deadline_at"),
                owner=current_owner_context(),
                auto_created=False,
            )
        elif dod is not None or params.get("deadline_at") or params.get("delivery_prompt"):
            store.create_goal(
                title=existing.get("title") or label,
                goal_id=raw_gid,
                dod=dod,
                prerequisite_dod=params.get("prerequisite_dod"),
                delivery_prompt=params.get("delivery_prompt") or "",
                deliverable=deliverable,
                deadline_at=params.get("deadline_at"),
            )
        gid = raw_gid
    else:
        gid = f"goal_{task_id}"
        store.create_goal(
            title=label,
            goal_id=gid,
            objective=prompt,
            dod=dod,
            prerequisite_dod=params.get("prerequisite_dod"),
            delivery_prompt=params.get("delivery_prompt") or "",
            deliverable=deliverable,
            deadline_at=params.get("deadline_at"),
            owner=current_owner_context(),
            auto_created=(dod is None),
        )

    store.bind_task(
        gid,
        task_id=task_id,
        kind=KIND_TEMPORAL,
        slot=slot,
        description=description or label,
        prompt=prompt,
    )
    _update_background_tasks_json(task_id, goal_id=gid, status="running")

    goal_obj = store.get_goal(gid) or {}
    has_checks = bool((goal_obj.get("dod") or {}).get("checks"))
    hint = ""
    if not has_checks:
        hint = (
            f"\n💡 提示：已自动创建追踪目标 {gid}（无产物 DoD）。若这是交付型目标（报告/模型/数据），"
            f"请补充 goal_manage(action='create', goal_id='{gid}', dod=...) 声明产物判据以启用交付闸门。"
        )
    return gid, hint


def run(params: dict[str, Any]) -> str:
    """提交后台任务，并强制关联持久化 Goal。"""
    prompt = (params.get("prompt") or "").strip()
    if not prompt:
        return "[错误] prompt 不能为空"
    description = (params.get("description") or "").strip()

    if params.get("deliverable") and not (isinstance(params.get("dod"), dict) and params["dod"].get("checks")):
        raw_gid = (params.get("goal_id") or "").strip()
        from src.core.goals import get_goal_store
        existing = get_goal_store().get_goal(raw_gid) if raw_gid else None
        if not existing or not (existing.get("dod") or {}).get("checks"):
            return "[错误] deliverable=true 的交付型任务必须提供可机器检查的 dod.checks（或绑定已配置 dod 的 goal_id）"

    session = current_session()
    if session is None or not hasattr(session, "submit_background"):
        return "[错误] 当前没有活跃的 Session，无法提交后台任务"

    task_id = session.submit_background(prompt, description=description)
    goal_line = ""
    try:
        gid, hint = _bind_or_create_goal(task_id, prompt, description, params)
        goal_line = f"Goal ID: {gid}（对账器已接管，异常中断将自动重提或告警）{hint}\n"
    except Exception as exc:  # noqa: BLE001
        logger.warning("[background_submit] 绑定 Goal 失败（不影响后台任务本身运行）: %s", exc)

    label = description or prompt[:60] + ("..." if len(prompt) > 60 else "")
    return (
        f"✅ 后台任务已提交\n"
        f"Task ID: {task_id}\n"
        f"{goal_line}"
        f'"{label}"\n\n'
        f"完成后结果会自动发回当前会话，告诉用户任务已在后台跑、等通知即可。"
        f"/tasks 可查看，/cancel {task_id} 可取消。"
    )
