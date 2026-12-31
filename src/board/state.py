"""汇总 /api/state：目标层（goals）/ 后台任务 / 进程 / lamix 定时任务 / 机器 / 探针 / 此刻活动。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from src.board import activity as activity_mod
from src.board.activity import lamix_dir
from src.board.tasks import collect_tasks, load_config, sh

_PROBES: dict[str, tuple[float, str, str]] = {}
_PROBES_LOCK = threading.Lock()

# 已完成后台任务在看板保留 10 分钟；失败/被杀（terminated/failed/timed_out）保留 24 小时，绝不瞬间消失
COMPLETED_RETENTION_SEC = 600
ABNORMAL_RETENTION_SEC = 86400


def _goals() -> list[dict[str, Any]]:
    """目标层快照（~/.lamix/goals.json）：展示所有未完结目标及 24h 内完成的目标。"""
    try:
        from src.core.goals import GoalStore, list_goals_for_board
        store = GoalStore(lamix_dir() / "goals.json")
        return list_goals_for_board(store=store, recent_done_sec=86400)
    except Exception:  # noqa: BLE001
        return []


def _scheduled() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        d = json.loads((lamix_dir() / "scheduled_tasks.json").read_text(encoding="utf-8"))
        stasks = d.get("tasks", {})
        items = stasks.items() if isinstance(stasks, dict) else [(x.get("task_id") or x.get("id") or "?", x) for x in stasks]

        def num(v: Any) -> int | None:
            try:
                return int(float(v))
            except Exception:  # noqa: BLE001
                return None

        for tid, x in items:
            if not isinstance(x, dict):
                continue
            cron = ""
            if x.get("task_type") == "cron":
                cron = f"{num(x.get('cron_hour'))!s}:{int(num(x.get('cron_minute')) or 0):02d} {x.get('cron_day_of_week') or ''}".strip()
            func_args = x.get("func_args") or {}
            out.append({
                "id": tid,
                "desc": (x.get("description") or "")[:80],
                "type": x.get("task_type"),
                "interval": num(x.get("interval_seconds")),
                "cron": cron,
                "next": (x.get("next_run") or "")[:19].replace("T", " "),
                "fired": num(x.get("fired")),
                "max_fires": num(x.get("max_fires")),
                "goal_id": func_args.get("_goal_id") if isinstance(func_args, dict) else None,
            })
    except Exception:  # noqa: BLE001
        pass
    return out


def _machine(procs: list[str]) -> dict[str, Any]:
    mp = sh(["memory_pressure"])
    m = re.search(r"System-wide memory free percentage: (\d+)%", mp)
    sw = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", sh(["sysctl", "vm.swapusage"]))
    top_mem = []
    def rss(l: str) -> int:
        p = l.split()
        return int(p[2]) if len(p) > 2 and p[2].isdigit() else 0
    for l in sorted(procs, key=rss, reverse=True)[:5]:
        p = l.split(None, 4)
        if len(p) == 5:
            top_mem.append({"mem_mb": round(int(p[2]) / 1024), "cmd": p[4][:70]})
    return {"free_pct": int(m.group(1)) if m else None, "swap_used_gb": round(float(sw.group(2)) / 1024, 1) if sw else None,
            "swap_total_gb": round(float(sw.group(1)) / 1024, 1) if sw else None, "load": [round(x, 2) for x in os.getloadavg()], "top_mem": top_mem}


def _probes(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for pr in cfg.get("probes", []):
        label, cmd, cache = pr.get("label", "probe"), pr.get("cmd", ""), int(pr.get("cache_sec", 300))
        if not cmd or not isinstance(cmd, str):
            continue
        key = f"{label}|{hashlib.sha1(cmd.encode()).hexdigest()[:12]}"
        with _PROBES_LOCK:
            hit = _PROBES.get(key)
        if hit and time.time() - hit[0] < max(10, cache):
            out.append({"label": label, "value": hit[1], "checked_at": hit[2]})
            continue
        val = sh(["bash", "-c", cmd], timeout=20).strip().splitlines()
        v = (val[-1] if val else "unknown")[:40]
        checked = time.strftime("%H:%M")
        with _PROBES_LOCK:
            _PROBES[key] = (time.time(), v, checked)
        out.append({"label": label, "value": v, "checked_at": checked})
    return out


def _activity_fallback() -> dict[str, Any]:
    """daemon 还没带 activity hooks（旧版本 / 没重启）时，退回解析守护日志尾部。"""
    log = lamix_dir() / "logs" / "daemon_error.log"
    rx = re.compile(r"^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2}) \[([^\]]+)\] \w+: (.*)$")
    events: list[dict[str, Any]] = []
    if log.is_file():
        try:
            with open(log, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 400_000))
                lines = f.read().decode("utf-8", errors="replace").splitlines()
            for l in lines:
                m = rx.match(l)
                if not m:
                    continue
                hm, src, msg = m.groups()
                kind = text = None
                if "消息已入队" in msg:
                    kind, text = "recv", "收到新消息，排队处理"
                elif "dispatch" in msg and "tool_loop" in msg:
                    mm = re.match(r"tool_loop round (\d+): dispatch (\w+)\((.*)", msg)
                    if mm:
                        kind, text = "tool", activity_mod.tool_text(mm.group(2), mm.group(3))
                elif "finish (no tool_calls)" in msg:
                    kind, text = "turn_finish", "回复完成"
                elif "消息发送成功" in msg:
                    kind, text = "sent", "回复已发到飞书"
                elif "[后台反思] 沉淀完成" in msg:
                    kind, text = "reflect", "记忆沉淀：" + msg.split("沉淀完成:", 1)[-1].strip()[:70]
                if kind:
                    events.append({"ts": hm, "at": 0.0, "kind": kind, "text": text})
        except Exception:  # noqa: BLE001
            pass
    events = events[-40:]
    busy, since = False, None
    last_finish = max((i for i, e in enumerate(events) if e["kind"] in ("turn_finish", "sent")), default=-1)
    for i, e in enumerate(events):
        if i > last_finish and e["kind"] in ("tool", "turn_start", "recv"):
            busy, since = True, e["ts"]
            break
    now = time.time()
    def age(hm: str) -> int:
        try:
            return int(now - time.mktime(time.strptime(time.strftime("%Y-%m-%d ") + hm, "%Y-%m-%d %H:%M:%S")))
        except Exception:  # noqa: BLE001
            return 99999
    turns = []
    try:
        rows = [json.loads(l) for l in open(lamix_dir() / "metrics.jsonl", encoding="utf-8") if l.strip()][-6:]
        for r in reversed(rows):
            turns.append({"ts": time.strftime("%H:%M", time.localtime(r.get("timestamp", 0))), "channel": r.get("channel"), "duration": round(r.get("duration") or 0),
                          "tools": r.get("tool_call_count"), "preview": (r.get("input_preview") or "").replace("\n", " ")[:60]})
    except Exception:  # noqa: BLE001
        pass
    return {"busy": busy, "busy_since": since, "busy_elapsed": age(since) if busy else 0, "events": [e for e in events if age(e["ts"]) < 1800][-10:],
            "turns": turns, "last_event_age": age(events[-1]["ts"]) if events else 99999, "source": "log"}


def _activity() -> dict[str, Any]:
    snap = activity_mod.read_snapshot(max_age=90)
    if not snap:
        return _activity_fallback()
    now = time.time()
    events = [e for e in snap.get("events", []) if now - float(e.get("at", 0)) < 1800][-10:]
    turns = []
    for t in snap.get("turns", [])[:6]:
        turns.append({"ts": t.get("ts"), "channel": t.get("channel"), "duration": t.get("duration"), "tools": t.get("tools"), "preview": t.get("preview", "")})
    busy_since = snap.get("busy_since")
    busy = bool(snap.get("busy")) and (now - float(snap.get("updated", 0)) < 120)
    return {"busy": busy,
            "busy_since": time.strftime("%H:%M:%S", time.localtime(busy_since)) if (busy and busy_since) else None,
            "busy_elapsed": int(now - busy_since) if (busy and busy_since) else 0,
            "events": events, "turns": turns,
            "last_event_age": int(now - float(events[-1]["at"])) if events else 99999, "source": "daemon"}


def _background_info() -> dict[str, Any]:
    """daemon 提交后台任务时落的说明与对账回写终态（~/.lamix/background_tasks.json）。"""
    try:
        p = lamix_dir() / "background_tasks.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def _should_display_closed_bg(
    status: str,
    closed_age: int | None,
    goal_id: str | None,
    active_goal_ids: set[str],
) -> bool:
    """决定已结束的 Temporal workflow 是否仍在看板展示（独立纯函数便于单测）。

    修复旧版严重 bug：旧版用 start_time 算 age < 600，导致跑了 21 分钟后被 Terminated 的任务
    在死亡瞬间 age=1260 >= 600 直接从看板消失！
    现在统一按 close_time 算 closed_age：
    - 关联目标尚未完成（goal_id in active_goal_ids）→ 始终保留展示；
    - 异常终态（terminated / failed / timed_out）→ 保留 24 小时；
    - 正常完成 / 主动取消 → 保留 10 分钟。
    """
    if status == "continued_as_new":
        return False
    if goal_id and goal_id in active_goal_ids:
        return True
    if closed_age is None:
        return False
    if status in ("terminated", "failed", "timed_out"):
        return closed_age < ABNORMAL_RETENTION_SEC
    return closed_age < COMPLETED_RETENTION_SEC


def _background(max_rows: int = 20, active_goal_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Temporal 后台任务：列运行中、10 分钟内正常结束、24 小时内异常结束或关联未完结目标的任务。"""
    try:
        import asyncio
        from src.core.config import load_config
        cfg = load_config() or {}
        tcfg = cfg.get("temporal") or {}
        if not tcfg.get("enabled", True):
            return []
        address = tcfg.get("address", "localhost:7233")
        namespace = tcfg.get("namespace", "default")
        queue = tcfg.get("task_queue", "lamix-background")
        open_goals = active_goal_ids or set()

        async def _run():
            from temporalio.client import Client
            client = await asyncio.wait_for(Client.connect(address, namespace=namespace), timeout=3)
            rows = []
            now = time.time()
            info = _background_info()
            async for item in client.list_workflows(f'TaskQueue = "{queue}" AND WorkflowType = "AgentTaskWorkflow"', page_size=50):
                st = item.status.name.lower()
                local_start = item.start_time.astimezone() if item.start_time else None
                meta = info.get(item.id) or {}
                gid = meta.get("goal_id")
                elapsed = int(now - item.start_time.timestamp()) if item.start_time else None
                closed_age = int(now - item.close_time.timestamp()) if item.close_time else None
                row = {
                    "task_id": item.id,
                    "status": st,
                    "goal_id": gid,
                    "close_reason": meta.get("close_reason") or "",
                    "prompt": (meta.get("description") or meta.get("prompt") or "")[:90],
                    "platform": meta.get("platform", ""),
                    "started_at": local_start.strftime("%H:%M") if local_start else "",
                    "age": elapsed if st == "running" else closed_age,
                }
                if st == "running":
                    rows.append(row)
                elif _should_display_closed_bg(st, closed_age, gid, open_goals):
                    rows.append(row)
                if len(rows) >= max_rows:
                    break
            return rows
        return asyncio.run(_run())
    except Exception:  # noqa: BLE001
        return []


def collect_state() -> dict[str, Any]:
    cfg = load_config()
    procs = sh(["ps", "-eo", "pid,pcpu,rss,etime,command"]).splitlines()[1:]
    tasks, ports = collect_tasks(cfg, procs)
    pats = [(r, lbl) for r, lbl in cfg.get("proc_labels", [])] + [(t["running"], t.get("title", t["id"])) for t in cfg.get("tasks", []) if t.get("running") and t.get("enabled", True)]
    plist = []
    for l in procs:
        parts = l.split(None, 4)
        if len(parts) < 5:
            continue
        pid, cpu, rss, et, cmd = parts
        for rx, label in pats:
            try:
                if re.search(rx, cmd):
                    plist.append({"pid": pid, "label": label, "cpu": cpu, "mem_mb": round(int(rss) / 1024), "elapsed": et, "cmd": cmd[:120]})
                    break
            except re.error:
                continue
    try:
        act = _activity()
    except Exception as exc:  # noqa: BLE001
        act = {"busy": False, "busy_since": None, "busy_elapsed": 0, "events": [], "turns": [], "last_event_age": 99999, "error": type(exc).__name__}
    goals = _goals()
    active_gids = {str(g["goal_id"]) for g in goals if g.get("status") not in ("done", "cancelled")}
    bg = _background(active_goal_ids=active_gids)
    return {
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "goals": goals,
        "tasks": tasks,
        "background": bg,
        "processes": plist,
        "scheduled": _scheduled(),
        "machine": _machine(procs),
        "ports": ports,
        "probes": _probes(cfg),
        "activity": act,
    }
