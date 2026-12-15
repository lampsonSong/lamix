"""后台任务提交工具：助手自己把长任务交给后台执行。

与聊天命令 /background 走同一条提交路径（Session.submit_background → BackgroundTaskManager.start），
不另造任务结构：Temporal 启用时落 workflow，否则线程模式；完成后结果发回发起会话。
"""

from __future__ import annotations

from typing import Any

BACKGROUND_SUBMIT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "background_submit",
        "description": (
            "把一个任务提交到后台执行，与用户输入 /background 完全等价：继承当前对话上下文，"
            "由独立 Agent 在后台跑，完成后自动把结果发回当前会话；提交后立即返回 task_id，不阻塞当前对话。"
            "适用于耗时长的任务（下载/处理数据、训练、批量推理、有依赖的多步链路）。"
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
            },
            "required": ["prompt"],
        },
    },
}


def current_session():
    """正在处理当前输入的 Session（Session.handle_input 每轮刷新）；没有则 None。"""
    from src.tools import session as session_tool

    return getattr(session_tool, "_current_session", None)


def run(params: dict[str, Any]) -> str:
    """提交后台任务，返回给助手的确认文本。"""
    prompt = (params.get("prompt") or "").strip()
    if not prompt:
        return "[错误] prompt 不能为空"
    description = (params.get("description") or "").strip()

    session = current_session()
    if session is None or not hasattr(session, "submit_background"):
        return "[错误] 当前没有活跃的 Session，无法提交后台任务"

    task_id = session.submit_background(prompt, description=description)
    label = description or prompt[:60] + ("..." if len(prompt) > 60 else "")
    return (
        f"✅ 后台任务已提交\n"
        f"Task ID: {task_id}\n"
        f'"{label}"\n\n'
        f"完成后结果会自动发回当前会话，告诉用户任务已在后台跑、等通知即可。"
        f"/tasks 可查看，/cancel {task_id} 可取消。"
    )
