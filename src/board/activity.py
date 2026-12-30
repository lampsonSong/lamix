"""lamix 此刻在干什么：进程内登记 → 原子写 ~/.lamix/activity.json（给 board 服务 / 桌面小部件读）。

hooks 一律走 safe()：任何异常都吞掉，绝不能影响主流程。
事件种类：recv（收到消息）/ turn_start（开始一轮）/ tool（调用工具）/ finish（回复生成完）/ sent（已发出去）/ reflect（记忆沉淀）/ bg（后台任务事件）
busy 判定：最后一次 turn_finish / sent 之后还有 tool / turn_start / recv。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_EVENTS: deque[dict[str, Any]] = deque(maxlen=120)
_TURNS: deque[dict[str, Any]] = deque(maxlen=10)
_BUSY_SINCE: float | None = None
_LAST_WRITE = 0.0


def lamix_dir() -> Path:
    from src.core import config as _c  # 动态取，测试可 patch
    return Path(_c.LAMIX_DIR)


def _short(value: Any, n: int = 70) -> str:
    s = str(value or "").replace("\n", " ").replace("\\n", " ").strip()
    return s[:n]


def tool_text(name: str, raw_args: Any) -> str:
    """dispatch 的工具名 + 参数 → 一句话预览（取 command / path / text 等第一个有值的字段）。"""
    names = {"shell": "执行命令", "file_write": "写文件", "file_read": "读文件", "feishu_send": "发飞书", "task_schedule": "注册定时任务",
             "task_cancel": "取消定时任务", "web_search": "搜网页", "skill": "加载技能", "project_context": "读项目记忆", "search": "搜索文件",
             "background_submit": "提交后台任务", "mcp_deja_deja": "查历史会话", "info": "读知识文件", "vision_analyze": "看图"}
    label = names.get(name, name)
    arg = ""
    if isinstance(raw_args, dict):
        d = raw_args
    else:
        try:
            d = json.loads(raw_args) if raw_args else {}
        except Exception:  # noqa: BLE001  日志里的参数可能被截断：直接抓第一个字符串值
            m = re.search(r'"(command|path|text|content|prompt|name|query|pattern|task_id|image_path)":\s*"((?:[^"\\]|\\.)*)', str(raw_args or ""))
            return f"{label}：{m.group(2).replace(chr(92) + 'n', ' ')[:70]}" if m else label
    if isinstance(d, dict):
        for k in ("command", "path", "text", "content", "prompt", "name", "query", "pattern", "task_id", "image_path"):
            if d.get(k):
                arg = _short(d[k])
                break
    return f"{label}：{arg}" if arg else label


def _write(force: bool = False) -> None:
    global _LAST_WRITE
    now = time.time()
    if not force and now - _LAST_WRITE < 1.0:   # 节流：工具连发时最多每秒写一次
        return
    _LAST_WRITE = now
    busy = _BUSY_SINCE is not None
    snap = {
        "updated": now,
        "busy": busy,
        "busy_since": _BUSY_SINCE,
        "busy_elapsed": int(now - _BUSY_SINCE) if busy else 0,
        "events": list(_EVENTS)[-40:],
        "turns": list(_TURNS),
    }
    p = lamix_dir() / "activity.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _add(kind: str, text: str, **extra: Any) -> None:
    global _BUSY_SINCE
    with _LOCK:
        now = time.time()
        _EVENTS.append({"ts": time.strftime("%H:%M:%S"), "at": now, "kind": kind, "text": text, **extra})
        if kind in ("turn_finish", "sent", "finish"):
            _BUSY_SINCE = None
        elif kind in ("tool", "turn_start", "recv", "bg"):
            if _BUSY_SINCE is None:
                _BUSY_SINCE = now
        _write(force=kind in ("turn_finish", "sent", "finish", "turn_start"))


# ---------------------------------------------------------------- 对外 hooks（都带 safe）
def record(kind: str, text: str, **extra: Any) -> None:
    try:
        _add(kind, text, **extra)
    except Exception:  # noqa: BLE001
        pass


def tool(name: str, raw_args: Any) -> None:
    record("tool", tool_text(name, raw_args), tool=name)


def turn_start(channel: str, preview: str, session_id: str = "") -> None:
    try:
        with _LOCK:
            _TURNS.appendleft({"ts": time.strftime("%H:%M"), "at": time.time(), "channel": channel, "preview": _short(preview, 60),
                               "duration": None, "session_id": session_id})
        record("turn_start", f"开始处理（{channel}）：{_short(preview, 50)}", channel=channel)
    except Exception:  # noqa: BLE001
        pass


def turn_finish(duration: float, tool_calls: int, success: bool = True) -> None:
    try:
        with _LOCK:
            if _TURNS:
                _TURNS[0]["duration"] = round(duration)
                _TURNS[0]["tools"] = tool_calls
        record("turn_finish", f"回复完成（{round(duration)} 秒，{tool_calls} 次工具调用）" if success else f"这一轮失败了（{round(duration)} 秒）")
    except Exception:  # noqa: BLE001
        pass


def read_snapshot(max_age: float = 60) -> dict[str, Any] | None:
    """board 服务读：daemon 写的快照，超过 max_age 秒没更新就当没有（daemon 没在跑 / 旧版本）。"""
    try:
        p = lamix_dir() / "activity.json"
        if not p.exists() or time.time() - p.stat().st_mtime > max_age:
            return None
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
