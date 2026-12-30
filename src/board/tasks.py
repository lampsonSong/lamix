"""后台任务声明与状态计算（给 board 服务 / 桌面小部件）。

任务清单在 ~/.lamix/board_tasks.json（用户可改，`lamix board edit` 打开）：
{
  "tasks": [{
    "id": "xp-v3-train", "group": "小派", "title": "…", "desc": "…",
    "progress_log": "/tmp/oww_xiaopai_v3/progress.log",      # 进度日志（可无）
    "done": "XP_V3_TRAIN_DONE", "fail": "XP_V3_FAILED", "active": "XP_V3_",   # 标记正则
    "phase": [["XP_V3_POS", "提正样本特征"], ["/tmp/x/other.log", "MARK", "别的日志里的阶段"]],   # (正则, 标签) 或 (日志, 正则, 标签)
    "running": "oww_run_xp_v3|oww_xp\\.py (train|pos)",      # 进程名正则（活着 = 运行中）
    "counters": [["提特征", "/tmp/x/pos.log", "progress", "(\\d+)/(\\d+) clips"]],   # [标签, 文件, lines|count|exists|json_pos|progress|last_group, 正则?]
    "logs": ["/tmp/x/progress.log"],                         # 可展开的日志
    "port": 8765, "planned": false, "resident": false, "enabled": true
  }],
  "probes": [{"label": "H20 实例", "cmd": "…", "cache_sec": 300}]   # 可选：外部状态探针（输出一行）
}
状态：running / done / failed / waiting / planned / resident。resident（常驻服务）不算任务，掉线才算 failed。
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from src.board.activity import lamix_dir

LOG_WHITELIST = ("/tmp/",)   # /api/log 只允许这些前缀（日志里可能有敏感内容，只给本机看板）


def config_path() -> Path:
    return lamix_dir() / "board_tasks.json"


DEFAULT_CONFIG: dict[str, Any] = {
    "_comment": "lamix board 的任务清单：加后台任务就往 tasks 里加一条（字段说明见 src/board/tasks.py 顶部）；probes 是外部状态探针。lamix board edit 打开本文件。",
    "tasks": [],
    "probes": [],
}


def load_config() -> dict[str, Any]:
    p = config_path()
    if not p.exists():
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return dict(DEFAULT_CONFIG)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return dict(DEFAULT_CONFIG)
    cfg.setdefault("tasks", [])
    cfg.setdefault("probes", [])
    return cfg


def sh(cmd: list[str], timeout: float = 20) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:  # noqa: BLE001
        return ""


def tail(path: str, n: int = 8, width: int = 220) -> list[str]:
    p = Path(path)
    if not p.is_file():
        return []
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 200_000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for l in lines[-n:]:
        out.append(re.sub(r"\x1b\[[0-9;]*m", "", l)[:width])
    return out


def latest_markers(path: str | None, pattern: str | None, n: int = 4) -> list[str]:
    if not path or not pattern or not Path(path).is_file():
        return []
    try:
        rx = re.compile(pattern)
    except re.error:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            hits = [l.rstrip("\n")[:220] for l in f if rx.search(l)]
    except Exception:  # noqa: BLE001
        return []
    return hits[-n:]


def _ts(line: str) -> str:
    m = re.match(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]", line)
    return m.group(1) if m else ""


def counter(path: str, kind: str, rx: str | None) -> str:
    p = Path(path)
    if kind == "exists":
        return "1" if p.exists() else ""
    if not p.is_file():
        return ""
    try:
        if kind == "lines":
            return str(sum(1 for _ in open(p, encoding="utf-8", errors="replace")))
        if kind == "json_pos":
            return str(json.load(open(p, encoding="utf-8")).get("n_train_pos", ""))
        r = re.compile(rx) if rx else None
        last = ""
        n = 0
        with open(p, encoding="utf-8", errors="replace") as f:
            for l in f:
                if r and r.search(l):
                    n += 1
                    last = l
        if kind == "count":
            return str(n)
        if kind == "progress":
            m = re.search(rx, last) if r else None
            return f"{m.group(1)}/{m.group(2)}" if m else ""
        if kind == "last_group":
            m = re.search(rx, last) if r else None
            return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""
    return ""


def task_state(t: dict[str, Any], procs: list[str]) -> tuple[str, str]:
    st = "planned" if t.get("planned") else "waiting"
    alive = [p for p in procs if t.get("running") and re.search(t["running"], p)]
    fail = latest_markers(t.get("progress_log"), t.get("fail") or "$^", 1)
    done = latest_markers(t.get("progress_log"), t.get("done") or "$^", 1)
    if done:
        st = "failed" if (fail and _ts(fail[0]) > _ts(done[0])) else "done"
    if fail and not done:
        st = "failed"
    if alive and st != "failed":
        st = "resident" if t.get("resident") else "running"
    elif t.get("resident") and not alive:
        st = "failed" if (t.get("port") and not _port_up(t["port"])) else ("waiting" if not t.get("port") else "failed")
    phase, phase_ts = "", ""
    for item in t.get("phase", []):
        logp, rx, label = (item if len(item) == 3 else (t.get("progress_log"), item[0], item[1]))
        ms = latest_markers(logp, rx, 1)
        if ms:
            m = re.match(r"\[(\d{4}-\d{2}-\d{2} (\d{2}:\d{2}))", ms[0])
            phase, phase_ts = label, (m.group(2) if m else "")
    return st, (f"{phase_ts} {phase}".strip() if phase else "")


_PORTS_CACHE: tuple[float, str] = (0.0, "")


def _listening() -> str:
    global _PORTS_CACHE
    if time.time() - _PORTS_CACHE[0] > 30:
        _PORTS_CACHE = (time.time(), sh(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]))
    return _PORTS_CACHE[1]


def _port_up(port: int) -> bool:
    return bool(re.search(rf":{port}\b", _listening()))


def collect_tasks(cfg: dict[str, Any], procs: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    tasks, ports = [], []
    for t in cfg.get("tasks", []):
        if not t.get("enabled", True):
            continue
        st, phase = task_state(t, procs)
        rows = [{"label": c[0], "value": counter(c[1], c[2], c[3] if len(c) > 3 else None)} for c in t.get("counters", []) if len(c) >= 3]
        logs = []
        for lp in t.get("logs", []):
            tl = tail(lp, 6)
            if tl:
                logs.append({"path": lp, "tail": tl})
        tasks.append({"id": t["id"], "group": t.get("group", ""), "title": t.get("title", t["id"]), "desc": t.get("desc", ""), "status": st, "phase": phase,
                      "markers": latest_markers(t.get("progress_log"), t.get("active") or "$^", 5), "counters": rows, "logs": logs,
                      "procs": [p[:140] for p in procs if t.get("running") and re.search(t["running"], p)][:6]})
        if t.get("port"):
            ports.append({"port": t["port"], "title": t.get("title", ""), "up": _port_up(t["port"])})
    return tasks, ports
