"""lamix 此刻在干什么：进程内登记 → 原子写 ~/.lamix/activity.json（0600，给 board 服务 / 桌面小部件读）。

hooks 一律走 try/except：任何异常都不能影响主流程。
事件种类：recv（收到消息排队）/ turn_start（开始一轮，带 turn_id）/ tool（调用工具）/ finish（回复生成完）/ sent（已发出去）/ reflect（记忆沉淀）/ turn_finish（一轮结束）
busy 判定：有未结束的轮次，或最后一次工具调用 / 开始之后还没结束（10 分钟内）。
落盘节流 1 秒，但被节流的最后一次更新会由 Timer 补写；文本一律先脱敏（src.core.redact）。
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

_LOCK = threading.RLock()   # 可重入：_add / _write 持锁时还会调 _is_busy（同一线程再拿锁）
_EVENTS: deque[dict[str, Any]] = deque(maxlen=120)
_TURNS: deque[dict[str, Any]] = deque(maxlen=10)
_ACTIVE: set[int] = set()           # 未结束的轮次 id
_NEXT_ID = 0
_LAST_TOOL_AT: float = 0.0          # 最后一次工具调用 / 开始（用于没有 collector 时的 busy）
_LAST_FINISH_AT: float = 0.0        # 最后一次回复完成 / 发出：之后的工具调用才算忙
_LAST_WRITE = 0.0
_PENDING: threading.Timer | None = None
BUSY_TOOL_TTL = 600.0               # 只有工具事件、没有 turn_finish 时，最多认为忙 10 分钟


def lamix_dir() -> Path:
    from src.core import config as _c  # 动态取，测试可 patch
    return Path(_c.LAMIX_DIR)


def _redact(text: str) -> str:
    try:
        from src.core.redact import redact_text
        return redact_text(text)
    except Exception:  # noqa: BLE001
        return text


def _short(value: Any, n: int = 70) -> str:
    s = str(value or "").replace("\n", " ").replace("\\n", " ").strip()
    return s[:n]


_ARG_KEY = r'"(command|path|text|content|prompt|name|query|pattern|task_id|image_path)":\s*"((?:[^"\\]|\\.)*)'


def tool_text(name: str, raw_args: Any) -> str:
    """dispatch 的工具名 + 参数 → 一句话预览（取 command / path / text 等第一个有值的字段；日志里的参数可能被截断，用正则兜底）。"""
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
        except Exception:  # noqa: BLE001
            m = re.search(_ARG_KEY, str(raw_args or ""))
            return f"{label}：{_short(m.group(2))}" if m else label
    if isinstance(d, dict):
        for k in ("command", "path", "text", "content", "prompt", "name", "query", "pattern", "task_id", "image_path"):
            if d.get(k):
                arg = _short(d[k])
                break
    return f"{label}：{arg}" if arg else label


def _is_busy(now: float) -> tuple[bool, float | None]:
    with _LOCK:
        starts = [t.get("at", now) for t in _TURNS if t.get("id") in _ACTIVE]
        if starts:
            return True, min(starts)
        if _LAST_TOOL_AT > _LAST_FINISH_AT and now - _LAST_TOOL_AT < BUSY_TOOL_TTL:
            return True, _LAST_TOOL_AT
    return False, None


def _write(force: bool = False) -> None:
    global _LAST_WRITE, _PENDING
    now = time.monotonic()
    with _LOCK:
        if not force and now - _LAST_WRITE < 1.0:   # 节流：工具连发时最多每秒写一次，但最后一次要补写
            if _PENDING is None:
                _PENDING = threading.Timer(1.0, _write, kwargs={"force": True})
                _PENDING.daemon = True
                _PENDING.start()
            return
        _LAST_WRITE = now
        _PENDING = None
        busy, since = _is_busy(time.time())
        snap = {
            "updated": time.time(),
            "busy": busy,
            "busy_since": since,
            "busy_elapsed": int(time.time() - since) if (busy and since) else 0,
            "events": list(_EVENTS)[-40:],
            "turns": list(_TURNS),
        }
        _write_file(snap)


def _write_file(snap: dict[str, Any]) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("LAMIX_BOARD_TEST_WRITE"):
        return   # 跑测试时别的用例会触发 hooks，别把「这一轮失败了」写进真实的 ~/.lamix/activity.json
    p = lamix_dir() / "activity.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(snap, ensure_ascii=False))
    os.replace(tmp, p)
    os.chmod(p, 0o600)


def _add(kind: str, text: str, **extra: Any) -> None:
    global _LAST_TOOL_AT, _LAST_FINISH_AT
    with _LOCK:
        now = time.time()
        _EVENTS.append({"ts": time.strftime("%H:%M:%S"), "date": time.strftime("%Y-%m-%d"), "at": now, "kind": kind, "text": _redact(text), **extra})
        if kind in ("tool", "turn_start", "recv"):
            _LAST_TOOL_AT = now
        elif kind in ("turn_finish", "sent", "finish"):
            _LAST_FINISH_AT = now
        _write(kind in ("turn_finish", "sent", "finish", "turn_start"))


# ---------------------------------------------------------------- 对外 hooks（都吞异常）
def record(kind: str, text: str, **extra: Any) -> None:
    try:
        _add(kind, text, **extra)
    except Exception:  # noqa: BLE001
        pass


def tool(name: str, raw_args: Any) -> None:
    record("tool", tool_text(name, raw_args), tool=name)


def turn_start(channel: str, preview: str, session_id: str = "") -> int | None:
    """开始一轮；返回 turn_id（给 turn_finish 用）。"""
    global _NEXT_ID
    try:
        with _LOCK:
            _NEXT_ID += 1
            tid = _NEXT_ID
            _TURNS.appendleft({"id": tid, "ts": time.strftime("%H:%M"), "at": time.time(), "channel": channel, "preview": _redact(_short(preview, 60)),
                               "duration": None, "session_id": session_id})
            _ACTIVE.add(tid)
        record("turn_start", f"开始处理（{channel}）：{_short(preview, 50)}", channel=channel, turn_id=tid)
        return tid
    except Exception:  # noqa: BLE001
        return None


def turn_finish(duration: float, tool_calls: int, success: bool = True, turn_id: int | None = None) -> None:
    """一轮结束；按 turn_id 归属（多轮交错时不串），没给 id 就结束最早开始的那一轮。"""
    try:
        with _LOCK:
            if turn_id is None or turn_id not in _ACTIVE:
                tid = min(_ACTIVE) if _ACTIVE else None
            else:
                tid = turn_id
            if tid is not None:
                _ACTIVE.discard(tid)
                for t in _TURNS:
                    if t.get("id") == tid:
                        t["duration"] = round(duration)
                        t["tools"] = tool_calls
                        break
        record("turn_finish", f"回复完成（{round(duration)} 秒，{tool_calls} 次工具调用）" if success else f"这一轮失败了（{round(duration)} 秒）", turn_id=tid)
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
