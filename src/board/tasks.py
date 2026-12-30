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

LOG_WHITELIST: tuple[str, ...] = ()   # /api/log 只允许任务清单里声明过的日志（allowed_logs()；日志里可能有敏感内容）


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


def sh(cmd: list[str], timeout: float = 5) -> str:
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
        if kind in ("progress", "last_group"):
            # 只在日志还在写的时候显示（3 分钟内有更新）：阶段跑完后留下的最后一行不是「卡住」，别再当进度展示
            if time.time() - p.stat().st_mtime > 180:
                return ""
            m = re.search(rx, last) if r else None
            if not m:
                return ""
            return f"{m.group(1)}/{m.group(2)}" if kind == "progress" else m.group(1)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _last_pos(path: str | None, pattern: str | None) -> int:
    """日志里最后一个命中行的行号（-1 = 没有）。同一文件里 done / fail 谁后出现谁算，不信时间戳（同秒 / 无时间戳时会偏）。"""
    if not path or not pattern or not Path(path).is_file():
        return -1
    try:
        rx = re.compile(pattern)
    except re.error:
        return -1
    pos, i = -1, 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for l in f:
                if rx.search(l):
                    pos = i
                i += 1
    except Exception:  # noqa: BLE001
        pass
    return pos


def valid_task(t: Any) -> bool:
    """配置条目校验：必须是 dict、有 id、正则都能编译；坏条目跳过而不是把整个看板打挂。"""
    if not isinstance(t, dict) or not t.get("id"):
        return False
    try:
        for k in ("running", "done", "fail", "active"):
            if t.get(k):
                re.compile(t[k])
        for c in t.get("counters", []):
            if len(c) > 3 and c[3]:
                re.compile(c[3])
        for item in t.get("phase", []):
            rx = item[1] if len(item) == 3 else item[0]
            re.compile(rx)
    except re.error:
        return False
    return True


def task_state(t: dict[str, Any], procs: list[str]) -> tuple[str, str]:
    """状态优先级：进程活着 → running（常驻 → resident）；否则按日志终态（后出现的算）；常驻服务掉线 → failed；planned 只在还没开始时算。"""
    alive = [p for p in procs if t.get("running") and re.search(t["running"], p)]
    if alive:
        return ("resident" if t.get("resident") else "running"), _phase(t)
    if t.get("resident"):
        if t.get("port"):
            return ("resident" if _port_up(int(t["port"])) else "failed"), ""
        return "waiting", ""
    log = t.get("progress_log")
    p_done, p_fail = _last_pos(log, t.get("done")), _last_pos(log, t.get("fail"))
    if p_done >= 0 or p_fail >= 0:
        st = "failed" if p_fail > p_done else "done"
    else:
        st = "planned" if t.get("planned") else "waiting"
    return st, _phase(t)


def _phase(t: dict[str, Any]) -> str:
    phase, phase_ts = "", ""
    for item in t.get("phase", []):
        logp, rx, label = (item if len(item) == 3 else (t.get("progress_log"), item[0], item[1]))
        ms = latest_markers(logp, rx, 1)
        if ms:
            m = re.match(r"\[(\d{4}-\d{2}-\d{2} (\d{2}:\d{2}))", ms[0])
            phase, phase_ts = label, (m.group(2) if m else "")
    return (f"{phase_ts} {phase}".strip() if phase else "")


_PORTS_CACHE: tuple[float, str] = (0.0, "")


def _listening() -> str:
    global _PORTS_CACHE
    if time.time() - _PORTS_CACHE[0] > 30:
        _PORTS_CACHE = (time.time(), sh(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]))
    return _PORTS_CACHE[1]


def _port_up(port: int) -> bool:
    return bool(re.search(rf":{port}\b", _listening()))


def allowed_logs(cfg: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for t in cfg.get("tasks", []):
        if valid_task(t) and t.get("enabled", True):
            for p in ([t.get("progress_log")] if t.get("progress_log") else []) + list(t.get("logs", [])):
                try:
                    out.add(str(Path(p).resolve()))
                except Exception:  # noqa: BLE001
                    pass
    return out


def collect_tasks(cfg: dict[str, Any], procs: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    tasks, ports = [], []
    for t in cfg.get("tasks", []):
        if not t.get("enabled", True) or not valid_task(t):
            continue
        st, phase = task_state(t, procs)
        rows = []
        for c in t.get("counters", []):
            if len(c) >= 3:
                try:
                    rows.append({"label": c[0], "value": counter(c[1], c[2], c[3] if len(c) > 3 else None)})
                except Exception:  # noqa: BLE001
                    rows.append({"label": c[0], "value": ""})
        logs = []
        for lp in t.get("logs", []):
            try:
                tl = tail(lp, 6)
            except Exception:  # noqa: BLE001
                tl = []
            if tl:
                logs.append({"path": lp, "tail": tl})
        running_rx = t.get("running") or "$^"
        tasks.append({"id": t["id"], "group": t.get("group", ""), "title": t.get("title", t["id"]), "desc": t.get("desc", ""), "status": st, "phase": phase,
                      "markers": latest_markers(t.get("progress_log"), t.get("active") or "$^", 5), "counters": rows, "logs": logs,
                      "procs": [p[:140] for p in procs if re.search(running_rx, p)][:6]})
        if t.get("port"):
            try:
                up = _port_up(int(t["port"]))
            except Exception:  # noqa: BLE001
                up = False
            ports.append({"port": t["port"], "title": t.get("title", ""), "up": up})
    return tasks, ports
