"""汇总 /api/state：后台任务 / 进程 / lamix 定时任务 / 机器 / 探针 / 此刻活动。"""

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
            out.append({"id": tid, "desc": (x.get("description") or "")[:80], "type": x.get("task_type"), "interval": num(x.get("interval_seconds")),
                        "cron": cron, "next": (x.get("next_run") or "")[:19].replace("T", " "), "fired": num(x.get("fired")), "max_fires": num(x.get("max_fires"))})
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
    for pr in cfg.get("probes", []):   # 探针命令来自本机 board_tasks.json（0600，用户自己的）：缓存键含命令摘要，改了命令不会吃旧值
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
    busy = bool(snap.get("busy")) and (now - float(snap.get("updated", 0)) < 120)   # daemon 停了就不算在忙
    return {"busy": busy,
            "busy_since": time.strftime("%H:%M:%S", time.localtime(busy_since)) if (busy and busy_since) else None,
            "busy_elapsed": int(now - busy_since) if (busy and busy_since) else 0,
            "events": events, "turns": turns,
            "last_event_age": int(now - float(events[-1]["at"])) if events else 99999, "source": "daemon"}


def _background_info() -> dict[str, Any]:
    """daemon 提交后台任务时落的说明（~/.lamix/background_tasks.json）；旧任务没有就空。"""
    try:
        p = lamix_dir() / "background_tasks.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def _background(max_rows: int = 20) -> list[dict[str, Any]]:
    """Temporal 后台任务（/background、background_submit 提交的）：只读连接 Temporal 列 workflow，拿运行中的和 10 分钟内刚结束的。
    连不上 / 没启用就返回 []（不能影响 /api/state）。"""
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

        async def _run():
            from temporalio.client import Client
            client = await asyncio.wait_for(Client.connect(address, namespace=namespace), timeout=3)
            rows = []
            now = time.time()
            info = _background_info()
            async for item in client.list_workflows(f'TaskQueue = "{queue}" AND WorkflowType = "AgentTaskWorkflow"', page_size=50):
                st = item.status.name.lower()
                local_start = item.start_time.astimezone() if item.start_time else None
                row = {"task_id": item.id, "status": st, "prompt": "", "started_at": local_start.strftime("%H:%M") if local_start else "",
                       "age": int(now - item.start_time.timestamp()) if item.start_time else None}
                meta = info.get(item.id) or {}
                row["prompt"] = (meta.get("description") or meta.get("prompt") or "")[:90]
                row["platform"] = meta.get("platform", "")
                if st == "running":
                    rows.append(row)
                elif row["age"] is not None and row["age"] < 600 and item.close_time:
                    row["age"] = int(now - item.close_time.timestamp())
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
    bg = _background()
    return {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "tasks": tasks, "background": bg, "processes": plist, "scheduled": _scheduled(), "machine": _machine(procs),
            "ports": ports, "probes": _probes(cfg), "activity": act}
