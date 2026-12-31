"""目标（Goal）持久存储、状态机与完成判据（DoD）机器校验器。

核心契约：
1. 目标（Goal）是一等公民，独立于任务（Temporal workflow / 定时任务 / 脱离终端的 shell 链）落盘到
   ~/.lamix/goals.json（可通过 LAMIX_GOALS_STORE 覆盖），采用跨进程文件锁 + 0600 临时文件原子替换。
2. 任务死亡（Terminated / Failed / TimedOut / 进程退出）不等于目标结束；只有 DoD 机器判据通过才允许进入 done。
3. 交付闸门（Delivery Gate）：deliverable=True（或配置了 dod.checks）的目标，在 complete_goal() 与
   GoalReconciler 中均强制执行 evaluate_dod()；未通过时拒绝标记为 done，保留 open/running/retrying 或转入 blocked。
"""

from __future__ import annotations

import glob as glob_mod
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# 目标状态枚举
GOAL_OPEN = "open"
GOAL_RUNNING = "running"
GOAL_RETRYING = "retrying"
GOAL_BLOCKED = "blocked"
GOAL_DONE = "done"
GOAL_CANCELLED = "cancelled"

ACTIVE_GOAL_STATES = frozenset({GOAL_OPEN, GOAL_RUNNING, GOAL_RETRYING})
TERMINAL_GOAL_STATES = frozenset({GOAL_DONE, GOAL_CANCELLED})
ALL_GOAL_STATES = frozenset({
    GOAL_OPEN, GOAL_RUNNING, GOAL_RETRYING, GOAL_BLOCKED, GOAL_DONE, GOAL_CANCELLED,
})

# 任务尝试（Attempt）类型与状态
KIND_TEMPORAL = "temporal"
KIND_SCHEDULED = "scheduled"
KIND_SHELL = "shell"

ATTEMPT_RUNNING = "running"
ATTEMPT_COMPLETED = "completed"
ATTEMPT_COMPLETED_WITHOUT_DOD = "completed_without_dod"
ATTEMPT_TERMINATED = "terminated"
ATTEMPT_FAILED = "failed"
ATTEMPT_TIMED_OUT = "timed_out"
ATTEMPT_CANCELLED = "cancelled"
ATTEMPT_STALLED = "stalled"

DEAD_ATTEMPT_STATES = frozenset({
    ATTEMPT_COMPLETED_WITHOUT_DOD,
    ATTEMPT_TERMINATED,
    ATTEMPT_FAILED,
    ATTEMPT_TIMED_OUT,
    ATTEMPT_CANCELLED,
    ATTEMPT_STALLED,
})

# 不可自动重试的失败签名（命中 1 次即转 blocked 并升级给伙伴）
# 注意：执行器被取消（executor:cancelled）不在此列——只要目标本身未取消/未完成，对账器必须继续盯护并重提。
NON_RETRYABLE_SIGNATURES = frozenset({
    "auth:fatal",
    "env:permission_denied",
    "env:disk_full",
})

SUPPORTED_DOD_CHECK_TYPES = frozenset({
    "file_exists",
    "glob_count",
    "text_match",
    "json_assertion",
    "probe_cmd",
})

DOD_USAGE_EXAMPLE = (
    "正确写法示例：\n"
    'goal_manage(action="create", title="训练唤醒词模型并出评测报告", deliverable=true, dod={\n'
    '  "mode": "all",\n'
    '  "checks": [\n'
    '    {"id": "artifact", "type": "file_exists", "path": "/abs/path/to/output.onnx", "min_bytes": 100},\n'
    '    {"id": "metrics", "type": "json_assertion", "path": "/abs/path/to/metrics.json",\n'
    '     "rules": [{"key_path": "status", "op": "==", "value": "done"}]}\n'
    "  ]\n"
    "})\n"
    "支持的 check type: file_exists（需 path）/ text_match（需 path）/ json_assertion（需 path）/ "
    "glob_count（需 pattern）/ probe_cmd（需 argv 列表）。"
)

_DELIVERABLE_SIGNAL_RE = re.compile(
    r"(训练|模型|报告|评测|评估|拉数据|拉取|数据集|产出|交付|导出|对比|部署|构建|编译|回归|实验|脚本|链路|"
    r"微调|推理|量化|汇总|报表|pipeline|train|eval|report|model|dataset|benchmark|deploy|build|"
    r"\.onnx|\.pt|\.ckpt|\.html|\.json|\.csv|\.parquet|\.pdf)",
    re.IGNORECASE,
)


def looks_like_deliverable_goal(title: str = "", objective: str = "") -> bool:
    """判断标题/目标描述是否具有明显的交付物或长链路任务特征（防止通过 deliverable=false 绕过 DoD）。"""
    text = f"{title or ''}\n{objective or ''}"
    return bool(_DELIVERABLE_SIGNAL_RE.search(text))


def validate_dod_spec(dod: Any) -> tuple[bool, str]:
    """校验 dod 结构与 checks 必填字段，防止空壳 dod 绕过机器校验。"""
    if not isinstance(dod, dict):
        return False, "dod 必须为对象（dict），且包含非空 checks 列表"
    mode = str(dod.get("mode") or "all").strip().lower()
    if mode not in ("all", "any"):
        return False, f"dod.mode 只能是 'all' 或 'any'，当前为 {mode!r}"
    checks = dod.get("checks")
    if not isinstance(checks, list) or not checks:
        return False, "dod.checks 必须为至少包含 1 条校验项的非空列表"
    for idx, chk in enumerate(checks):
        if not isinstance(chk, dict):
            return False, f"dod.checks[{idx}] 必须为对象（dict）"
        ctype = str(chk.get("type") or "file_exists").strip()
        if ctype not in SUPPORTED_DOD_CHECK_TYPES:
            return False, f"dod.checks[{idx}] 使用了不支持的 type={ctype!r}"
        if ctype in ("file_exists", "text_match", "json_assertion"):
            if not str(chk.get("path") or "").strip():
                return False, f"dod.checks[{idx}] (type={ctype}) 缺少非空 'path'"
        elif ctype == "glob_count":
            if not str(chk.get("pattern") or "").strip():
                return False, f"dod.checks[{idx}] (type=glob_count) 缺少非空 'pattern'"
        elif ctype == "probe_cmd":
            argv = chk.get("argv")
            if not isinstance(argv, list) or not argv:
                return False, f"dod.checks[{idx}] (type=probe_cmd) 缺少非空 'argv' 列表"
            bad = [x for x in argv if not isinstance(x, str) or not x.strip()]
            if bad:
                return False, (f"dod.checks[{idx}] (type=probe_cmd) 的 argv 元素必须是非空字符串，"
                               f"非法元素：{bad[:3]!r}")
    return True, ""

DEFAULT_POLICY: dict[str, int] = {
    "max_retries": 3,
    "max_same_reason_retries": 2,
    "base_backoff_sec": 60,
    "max_backoff_sec": 900,
}


def now_iso(dt: datetime | None = None) -> str:
    """生成带本地时区的 ISO-8601 时间戳（秒级精度）。"""
    target = dt if dt is not None else datetime.now().astimezone()
    if target.tzinfo is None:
        target = target.astimezone()
    return target.isoformat(timespec="seconds")


def parse_iso(raw: str | None) -> datetime | None:
    """解析 ISO-8601 时间字符串为 timezone-aware datetime。"""
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
        return dt if dt.tzinfo is not None else dt.astimezone()
    except ValueError:
        return None


# ── 失败原因指纹归一化（供连续同因熔断判据使用）──────────────────────────────

_VOLATILE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bbg_\d{6}_[0-9a-f]{4,8}\b"), "<bg_id>"),
    (re.compile(r"\bpid[=\s:]+\d+\b", re.IGNORECASE), "pid=<n>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<addr>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b\d{5,}\b"), "<num>"),
)


def normalize_failure_reason(reason: str | None) -> str:
    """将原始失败原因映射为确定性签名，剥离时间戳/PID/task_id/字节数等易变字段。"""
    raw = (reason or "").strip()
    if not raw:
        return "unknown:empty"
    low = raw.lower()
    if "workflow history size exceeds limit" in low or "history_size" in low:
        return "temporal:history_size_exceeded"
    if "toolsideeffectuncertain" in low:
        return "tool:side_effect_uncertain"
    if "reached max_steps" in low:
        return "workflow:max_steps_reached"
    if "cancelled" in low or "canceled" in low:
        return "executor:cancelled"
    if "permissionerror" in low or "permission denied" in low or "operation not permitted" in low:
        return "env:permission_denied"
    if "no space left on device" in low:
        return "env:disk_full"
    if "401" in low or "invalid api key" in low or "authentication" in low:
        return "auth:fatal"
    if "所有模型（含 fallback）均调用失败" in raw or "all models failed" in low:
        return "llm:all_models_failed"
    if low.startswith("workflow_completed_but_dod_unmet:"):
        suffix = raw.split(":", 1)[1].strip()
        return f"dod_unmet:{suffix[:80]}"
    if low.startswith("shell_log_stalled"):
        return "shell:log_stalled"
    if low.startswith("shell_exited_dod_unmet"):
        return "shell:exited_dod_unmet"
    if low.startswith("scheduled_task_expired_dod_unmet"):
        return "scheduled:expired_dod_unmet"

    first_line = raw.splitlines()[0].strip()
    for rx, repl in _VOLATILE_PATTERNS:
        first_line = rx.sub(repl, first_line)
    return f"err:{first_line[:80]}"


def consecutive_same_failures(attempts: list[dict[str, Any]], signature: str) -> int:
    """统计 attempts 尾部（按轮次/尝试顺序）连续出现相同 reason_signature 的失败次数。"""
    if not signature:
        return 0
    count = 0
    seen_waves: set[str] = set()
    for att in reversed(attempts):
        st = att.get("status")
        if st == ATTEMPT_RUNNING:
            continue
        if st == ATTEMPT_COMPLETED:
            # 同一并行波次里的另一子任务成功，不打断当前波次的失败签名；跨波次成功则打断
            continue
        sig = att.get("reason_signature") or normalize_failure_reason(att.get("reason"))
        wave_key = str(att.get("wave", att.get("attempt_id", "")))
        if sig == signature:
            if wave_key not in seen_waves:
                seen_waves.add(wave_key)
                count += 1
        else:
            break
    return count


# ── DoD（Definition of Done）机器检查器 ───────────────────────────────────────


@dataclass
class CheckItemResult:
    check_id: str
    check_type: str
    passed: bool
    detail: str


@dataclass
class DoDResult:
    passed: bool
    passed_count: int
    total_count: int
    summary: str
    checked_at: str
    items: list[CheckItemResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "passed_count": self.passed_count,
            "total_count": self.total_count,
            "summary": self.summary,
            "checked_at": self.checked_at,
            "items": [asdict(i) for i in self.items],
        }

    @property
    def unmet_ids(self) -> list[str]:
        return [i.check_id for i in self.items if not i.passed]

    @property
    def passed_ids(self) -> list[str]:
        return [i.check_id for i in self.items if i.passed]


def _resolve_key_path(obj: Any, key_path: str) -> tuple[bool, Any]:
    """按点分路径（如 'strict.recall' 或 'items.0.score'）取值。"""
    cur = obj
    for part in key_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return False, None
    return True, cur


def _compare_rule(found: bool, actual: Any, op: str, expected: Any) -> tuple[bool, str]:
    if op == "exists":
        ok = found and actual is not None
        return ok, ("exists" if ok else "key missing or null")
    if not found:
        return False, "key missing"
    try:
        if op == "==":
            return actual == expected, f"actual={actual!r}, expected == {expected!r}"
        if op == "!=":
            return actual != expected, f"actual={actual!r}, expected != {expected!r}"
        if op == ">=":
            ok = isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual >= expected
            return ok, f"actual={actual!r}, expected >= {expected!r}"
        if op == ">":
            ok = isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual > expected
            return ok, f"actual={actual!r}, expected > {expected!r}"
        if op == "<=":
            ok = isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual <= expected
            return ok, f"actual={actual!r}, expected <= {expected!r}"
        if op == "<":
            ok = isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual < expected
            return ok, f"actual={actual!r}, expected < {expected!r}"
        if op == "in":
            ok = expected is not None and actual in expected
            return ok, f"actual={actual!r}, expected in {expected!r}"
        if op == "len>=":
            ok = hasattr(actual, "__len__") and len(actual) >= int(expected)
            return ok, f"len={len(actual) if hasattr(actual, '__len__') else 'N/A'}, expected >= {expected}"
    except Exception as exc:  # noqa: BLE001
        return False, f"compare error: {exc}"
    return False, f"unsupported op: {op}"


def _check_freshness(path: Path, check: dict[str, Any], goal_created_at: str | None) -> tuple[bool, str]:
    cutoff_raw = check.get("modified_after")
    if not cutoff_raw and check.get("fresh_only"):
        cutoff_raw = goal_created_at
    if not cutoff_raw:
        return True, ""
    cutoff = parse_iso(cutoff_raw)
    if cutoff is None:
        return True, ""
    mtime = path.stat().st_mtime
    # 允许 1 秒文件系统秒级截断误差
    if mtime + 1.0 < cutoff.timestamp():
        mtime_iso = datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")
        return False, f"stale artifact (mtime={mtime_iso} < cutoff={cutoff_raw})"
    return True, ""


def _eval_single_check(check: dict[str, Any], idx: int, goal_created_at: str | None) -> CheckItemResult:
    cid = str(check.get("id") or f"check_{idx + 1}")
    ctype = str(check.get("type") or "file_exists").strip()

    try:
        if ctype == "file_exists":
            raw_path = str(check.get("path") or "").strip()
            if not raw_path:
                return CheckItemResult(cid, ctype, False, "missing 'path'")
            p = Path(raw_path).expanduser()
            min_bytes = int(check.get("min_bytes", 1))
            if not p.is_file():
                return CheckItemResult(cid, ctype, False, f"file not found: {p}")
            size = p.stat().st_size
            if size < min_bytes:
                return CheckItemResult(cid, ctype, False, f"file too small ({size}B < {min_bytes}B): {p}")
            fresh_ok, fresh_msg = _check_freshness(p, check, goal_created_at)
            if not fresh_ok:
                return CheckItemResult(cid, ctype, False, f"{fresh_msg}: {p}")
            return CheckItemResult(cid, ctype, True, f"ok ({size}B): {p.name}")

        if ctype == "glob_count":
            pattern = str(Path(str(check.get("pattern") or "")).expanduser())
            min_count = int(check.get("min_count", 1))
            min_file_bytes = int(check.get("min_file_bytes", 1))
            matches = [
                Path(m) for m in glob_mod.glob(pattern, recursive=True)
                if Path(m).is_file() and Path(m).stat().st_size >= min_file_bytes
            ]
            if len(matches) < min_count:
                return CheckItemResult(
                    cid, ctype, False,
                    f"matched {len(matches)} valid files (< {min_count}, min_bytes={min_file_bytes}) for {pattern}",
                )
            return CheckItemResult(cid, ctype, True, f"ok ({len(matches)} >= {min_count} files)")

        if ctype == "text_match":
            raw_path = str(check.get("path") or "").strip()
            p = Path(raw_path).expanduser()
            if not p.is_file():
                return CheckItemResult(cid, ctype, False, f"file not found: {p}")
            min_bytes = int(check.get("min_bytes", 1))
            size = p.stat().st_size
            if size < min_bytes:
                return CheckItemResult(cid, ctype, False, f"file too small ({size}B < {min_bytes}B): {p}")
            fresh_ok, fresh_msg = _check_freshness(p, check, goal_created_at)
            if not fresh_ok:
                return CheckItemResult(cid, ctype, False, f"{fresh_msg}: {p}")
            content = p.read_text(encoding="utf-8", errors="replace")
            for pat in check.get("must_contain") or []:
                if not re.search(str(pat), content, flags=re.MULTILINE):
                    return CheckItemResult(cid, ctype, False, f"missing required pattern {pat!r} in {p.name}")
            for pat in check.get("must_not_contain") or []:
                m = re.search(str(pat), content, flags=re.MULTILINE)
                if m:
                    return CheckItemResult(
                        cid, ctype, False,
                        f"forbidden gap marker {m.group(0)!r} (pattern {pat!r}) found in {p.name}",
                    )
            return CheckItemResult(cid, ctype, True, f"ok ({p.name}, {size}B)")

        if ctype == "json_assertion":
            raw_path = str(check.get("path") or "").strip()
            p = Path(raw_path).expanduser()
            if not p.is_file():
                return CheckItemResult(cid, ctype, False, f"json file not found: {p}")
            fresh_ok, fresh_msg = _check_freshness(p, check, goal_created_at)
            if not fresh_ok:
                return CheckItemResult(cid, ctype, False, f"{fresh_msg}: {p}")
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                return CheckItemResult(cid, ctype, False, f"invalid JSON in {p.name}: {exc}")
            for rule in check.get("rules") or []:
                kp = str(rule.get("key_path") or "")
                op = str(rule.get("op") or "exists")
                val = rule.get("value")
                found, actual = _resolve_key_path(payload, kp) if kp else (True, payload)
                ok, msg = _compare_rule(found, actual, op, val)
                if not ok:
                    return CheckItemResult(cid, ctype, False, f"{p.name}[{kp}] failed ({msg})")
            return CheckItemResult(cid, ctype, True, f"ok ({p.name}, {len(check.get('rules') or [])} rules)")

        if ctype == "probe_cmd":
            argv = check.get("argv")
            if not isinstance(argv, list) or not argv:
                return CheckItemResult(cid, ctype, False, "probe_cmd requires non-empty 'argv' list")
            timeout_sec = min(int(check.get("timeout_sec", 15)), 60)
            cwd = str(Path(check["cwd"]).expanduser()) if check.get("cwd") else None
            expect_exit = int(check.get("expect_exit", 0))
            proc = subprocess.run(
                [str(a) for a in argv],
                capture_output=True, text=True, timeout=timeout_sec, cwd=cwd,
            )
            if proc.returncode != expect_exit:
                err_tail = (proc.stderr or proc.stdout or "").strip()[-160:]
                return CheckItemResult(
                    cid, ctype, False,
                    f"exit={proc.returncode} (!= {expect_exit}): {err_tail}",
                )
            stdout_rx = check.get("stdout_regex")
            if stdout_rx and not re.search(str(stdout_rx), proc.stdout or "", flags=re.MULTILINE):
                return CheckItemResult(cid, ctype, False, f"stdout did not match {stdout_rx!r}")
            return CheckItemResult(cid, ctype, True, "probe_cmd passed")

        return CheckItemResult(cid, ctype, False, f"unknown check type: {ctype}")
    except Exception as exc:  # noqa: BLE001
        return CheckItemResult(cid, ctype, False, f"check error: {exc}")


def evaluate_dod(dod: dict[str, Any] | None, goal_created_at: str | None = None) -> DoDResult:
    """对目标的 DoD 执行纯 Python 确定性机器检查（零 LLM 主观判断）。"""
    checked_at = now_iso()
    if not dod or not isinstance(dod, dict):
        return DoDResult(True, 0, 0, "no explicit DoD checks", checked_at, [])
    checks = dod.get("checks") or []
    if not checks:
        return DoDResult(True, 0, 0, "no explicit DoD checks", checked_at, [])

    mode = str(dod.get("mode") or "all").lower()
    items = [_eval_single_check(c, idx, goal_created_at) for idx, c in enumerate(checks)]
    passed_count = sum(1 for i in items if i.passed)
    total_count = len(items)
    passed = (passed_count > 0) if mode == "any" else (passed_count == total_count)

    if passed:
        summary = f"DoD 已满足 ({passed_count}/{total_count})"
    else:
        missing = ", ".join(f"{i.check_id}({i.detail})" for i in items if not i.passed)
        summary = f"DoD 未满足 ({passed_count}/{total_count})；缺口: {missing[:300]}"
    return DoDResult(passed, passed_count, total_count, summary, checked_at, items)


# ── GoalStore：跨进程安全持久存储（~/.lamix/goals.json）──────────────────────


def default_goals_path() -> Path:
    override = os.environ.get("LAMIX_GOALS_STORE")
    if override:
        return Path(override).expanduser()
    try:
        from src.core.config import LAMIX_DIR
        return LAMIX_DIR / "goals.json"
    except Exception:  # noqa: BLE001
        return Path.home() / ".lamix" / "goals.json"


class GoalStore:
    """管理 ~/.lamix/goals.json 的原子读写与目标状态转换。"""

    def __init__(self, store_path: str | Path | None = None) -> None:
        self._path = Path(store_path).expanduser() if store_path else default_goals_path()
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _locked(self):
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self._path.with_suffix(self._path.suffix + ".lock")
            lock_fd = None
            try:
                if fcntl is not None:
                    lock_fd = open(lock_path, "a+", encoding="utf-8")
                    try:
                        os.chmod(lock_path, 0o600)
                    except OSError:
                        pass
                    fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    lock_fd.close()

    def _read_unlocked(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"version": 1, "goals": {}}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("goals"), dict):
                return data
        except Exception as exc:  # noqa: BLE001
            logger.warning("[goals] 读取 %s 失败，忽略并重建: %s", self._path, exc)
        return {"version": 1, "goals": {}}

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(f"{self._path.suffix}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self._path)

    def create_goal(
        self,
        title: str,
        *,
        goal_id: str | None = None,
        objective: str = "",
        dod: dict[str, Any] | None = None,
        prerequisite_dod: dict[str, Any] | None = None,
        delivery_prompt: str = "",
        deliverable: bool | None = None,
        deadline_at: str | None = None,
        owner: dict[str, Any] | None = None,
        policy: dict[str, int] | None = None,
        auto_created: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """创建或幂等更新目标定义。"""
        gid = (goal_id or f"goal_{time.strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}").strip()
        ts = now_iso(now)
        has_checks = bool((dod or {}).get("checks"))
        is_deliverable = deliverable if deliverable is not None else has_checks
        merged_policy = dict(DEFAULT_POLICY)
        if policy:
            for k in DEFAULT_POLICY:
                if policy.get(k) is not None:
                    merged_policy[k] = int(policy[k])

        with self._locked():
            data = self._read_unlocked()
            existing = data["goals"].get(gid)
            if existing:
                # 幂等补充字段，不抹除已有 attempts 与状态
                if title:
                    existing["title"] = title
                if objective:
                    existing["objective"] = objective
                if dod is not None:
                    existing["dod"] = dod
                    if deliverable is None and has_checks:
                        existing["deliverable"] = True
                if prerequisite_dod is not None:
                    existing["prerequisite_dod"] = prerequisite_dod
                if delivery_prompt:
                    existing["delivery_prompt"] = delivery_prompt
                if deadline_at is not None:
                    existing["deadline_at"] = deadline_at
                if owner:
                    existing["owner"] = {**(existing.get("owner") or {}), **owner}
                if policy:
                    existing["policy"] = {**(existing.get("policy") or merged_policy), **policy}
                existing["updated_at"] = ts
                self._write_unlocked(data)
                return existing

            goal: dict[str, Any] = {
                "goal_id": gid,
                "title": title.strip() or gid,
                "objective": (objective or title).strip(),
                "status": GOAL_OPEN,
                "deliverable": bool(is_deliverable),
                "auto_created": bool(auto_created),
                "owner": owner or {"channel": "feishu", "chat_id": "", "sender_id": "", "thread_id": None},
                "dod": dod or {"mode": "all", "checks": []},
                "prerequisite_dod": prerequisite_dod,
                "delivery_prompt": delivery_prompt.strip(),
                "delivery_dispatched": False,
                "deadline_at": deadline_at,
                "policy": merged_policy,
                "retry_count": 0,
                "current_wave": 0,
                "next_retry_at": None,
                "blocker": None,
                "last_failure_reason": None,
                "last_failure_signature": None,
                "last_dod_result": None,
                "manual_cancel_count": 0,
                "cancel_events": [],
                "attempts": [],
                "created_at": ts,
                "updated_at": ts,
                "completed_at": None,
                "escalated_at": None,
                "notified_done_at": None,
            }
            data["goals"][gid] = goal
            self._write_unlocked(data)
            return goal

    def bind_task(
        self,
        goal_id: str,
        *,
        task_id: str,
        kind: str = KIND_TEMPORAL,
        slot: str = "main",
        description: str = "",
        prompt: str = "",
        pid: int | None = None,
        cmd_regex: str | None = None,
        log_path: str | None = None,
        done_regex: str | None = None,
        fail_regex: str | None = None,
        stall_timeout_sec: int | None = None,
        wave: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """将具体执行手段（Temporal workflow / 定时任务 / 脱离终端的 shell 链）绑定到目标。"""
        ts = now_iso(now)
        with self._locked():
            data = self._read_unlocked()
            goal = data["goals"].get(goal_id)
            if goal is None:
                raise KeyError(f"Goal '{goal_id}' 不存在")

            attempt_wave = wave if wave is not None else int(goal.get("current_wave", 0))
            attempt: dict[str, Any] = {
                "attempt_id": task_id,
                "task_id": task_id,
                "kind": kind,
                "slot": slot,
                "wave": attempt_wave,
                "description": description,
                "prompt": prompt[:2000],
                "status": ATTEMPT_RUNNING,
                "reason": None,
                "reason_signature": None,
                "pid": pid,
                "cmd_regex": cmd_regex,
                "log_path": log_path,
                "done_regex": done_regex,
                "fail_regex": fail_regex,
                "stall_timeout_sec": stall_timeout_sec,
                "started_at": ts,
                "closed_at": None,
            }
            # 同 attempt_id 幂等覆盖
            attempts = [a for a in goal.get("attempts", []) if a.get("attempt_id") != task_id]
            attempts.append(attempt)
            goal["attempts"] = attempts
            if goal["status"] in (GOAL_OPEN, GOAL_RETRYING):
                goal["status"] = GOAL_RUNNING
                goal["next_retry_at"] = None
            goal["updated_at"] = ts
            self._write_unlocked(data)
            return goal

    def get_goal(self, goal_id: str) -> dict[str, Any] | None:
        with self._locked():
            return self._read_unlocked()["goals"].get(goal_id)

    def list_goals(self, include_terminal: bool = True) -> list[dict[str, Any]]:
        with self._locked():
            goals = list(self._read_unlocked()["goals"].values())
        if not include_terminal:
            goals = [g for g in goals if g.get("status") not in TERMINAL_GOAL_STATES]
        goals.sort(key=lambda g: g.get("created_at") or "", reverse=True)
        return goals

    def find_active_goals_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """查找所有尚未完结（非 done/cancelled）且绑定了该 task_id 的目标。"""
        tid = (task_id or "").strip()
        if not tid:
            return []
        try:
            if not self._path.exists():
                return []
        except OSError:
            return []
        matched: list[dict[str, Any]] = []
        try:
            with self._locked():
                goals_map = self._read_unlocked()["goals"]
        except OSError:
            goals_map = self._read_unlocked()["goals"]
        for g in goals_map.values():
            if g.get("status") in TERMINAL_GOAL_STATES:
                continue
            attempts = g.get("attempts") or []
            if any(str(a.get("task_id") or "") == tid for a in attempts):
                matched.append(g)
        matched.sort(key=lambda g: g.get("updated_at") or "", reverse=True)
        return matched

    def record_cancel_attempt(
        self,
        goal_id: str,
        task_id: str,
        *,
        blocked: bool = True,
        note: str = "",
        now: datetime | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """记录对未完成目标绑定执行器的手动取消尝试，用于识别「反复取消后手动轮询」模式。"""
        ts = now_iso(now)
        with self._locked():
            data = self._read_unlocked()
            goal = data["goals"].get(goal_id)
            if goal is None:
                return 0, None
            count = int(goal.get("manual_cancel_count") or 0) + 1
            goal["manual_cancel_count"] = count
            events = list(goal.get("cancel_events") or [])
            events.append({
                "task_id": task_id,
                "at": ts,
                "blocked": bool(blocked),
                "note": (note or "")[:200],
            })
            goal["cancel_events"] = events[-20:]
            goal["updated_at"] = ts
            self._write_unlocked(data)
            return count, goal

    def update_goal(self, goal_id: str, mutator, now: datetime | None = None) -> dict[str, Any] | None:
        """在跨进程锁内对单个 goal 执行原地修改函数 mutator(goal_dict)。"""
        ts = now_iso(now)
        with self._locked():
            data = self._read_unlocked()
            goal = data["goals"].get(goal_id)
            if goal is None:
                return None
            mutator(goal)
            goal["updated_at"] = ts
            self._write_unlocked(data)
            return goal

    def complete_goal(
        self,
        goal_id: str,
        *,
        blocker_if_unmet: str | None = None,
        now: datetime | None = None,
    ) -> tuple[bool, DoDResult, dict[str, Any]]:
        """交付闸门（Delivery Gate）：强制通过 evaluate_dod() 才允许将目标置为 done。

        若 DoD 未满足：
        - 绝不允许写入 status='done'（彻底封死「把缺口标成未完成交差」路径）；
        - 若调用方给出 blocker_if_unmet，则置为 'blocked' 并记录卡点；否则保持 open/running。
        """
        ts = now_iso(now)
        with self._locked():
            data = self._read_unlocked()
            goal = data["goals"].get(goal_id)
            if goal is None:
                raise KeyError(f"Goal '{goal_id}' 不存在")

            dod = goal.get("dod") or {}
            checks = dod.get("checks") or []
            if goal.get("deliverable") and not checks:
                # 交付型目标连一条可机器检查的 DoD 都没配置，也不允许空口报完成
                res = DoDResult(
                    passed=False,
                    passed_count=0,
                    total_count=1,
                    summary="交付型目标缺少可机器检查的 dod.checks，禁止空口标记完成",
                    checked_at=ts,
                    items=[CheckItemResult("deliverable_dod_defined", "meta", False, "no dod.checks configured")],
                )
            else:
                res = evaluate_dod(dod, goal_created_at=goal.get("created_at"))

            goal["last_dod_result"] = res.to_dict()
            if res.passed:
                goal["status"] = GOAL_DONE
                goal["blocker"] = None
                goal["next_retry_at"] = None
                goal["completed_at"] = goal.get("completed_at") or ts
                goal["updated_at"] = ts
                self._write_unlocked(data)
                return True, res, goal

            # DoD 未通过：硬拦截！绝不置为 done
            if blocker_if_unmet:
                goal["status"] = GOAL_BLOCKED
                goal["blocker"] = f"{blocker_if_unmet} ({res.summary})"
            elif goal["status"] == GOAL_DONE:
                goal["status"] = GOAL_OPEN
            goal["updated_at"] = ts
            self._write_unlocked(data)
            return False, res, goal

    def resume_goal(self, goal_id: str, note: str = "", now: datetime | None = None) -> dict[str, Any]:
        """人工或主会话排障后解除 blocked，重置连续同因阻塞并允许 reconciler 继续推进。"""
        ts = now_iso(now)
        with self._locked():
            data = self._read_unlocked()
            goal = data["goals"].get(goal_id)
            if goal is None:
                raise KeyError(f"Goal '{goal_id}' 不存在")
            goal["status"] = GOAL_OPEN
            goal["blocker"] = None
            goal["escalated_at"] = None
            goal["next_retry_at"] = None
            # 注入分界标记使新的重试计数重新起算
            goal["retry_count"] = 0
            if note:
                goal["objective"] = f"{goal.get('objective', '')}\n[恢复说明 {ts}] {note}".strip()
            goal["updated_at"] = ts
            self._write_unlocked(data)
            return goal

    def cancel_goal(self, goal_id: str, reason: str = "cancelled by user", now: datetime | None = None) -> dict[str, Any]:
        ts = now_iso(now)
        with self._locked():
            data = self._read_unlocked()
            goal = data["goals"].get(goal_id)
            if goal is None:
                raise KeyError(f"Goal '{goal_id}' 不存在")
            goal["status"] = GOAL_CANCELLED
            goal["blocker"] = reason
            goal["next_retry_at"] = None
            goal["updated_at"] = ts
            self._write_unlocked(data)
            return goal


# ── 全局默认实例与可观测性格式化助手 ─────────────────────────────────────────

_default_store: GoalStore | None = None


def get_goal_store(store_path: str | Path | None = None) -> GoalStore:
    global _default_store
    if store_path is not None:
        return GoalStore(store_path)
    if _default_store is None or _default_store.path != default_goals_path():
        _default_store = GoalStore()
    return _default_store


def list_goals_for_board(store: GoalStore | None = None, recent_done_sec: int = 86400) -> list[dict[str, Any]]:
    """序列化目标层状态供看板 /api/state (src/board/state.py) 展示。"""
    st = store or get_goal_store()
    now_ts = time.time()
    rows: list[dict[str, Any]] = []
    for g in st.list_goals(include_terminal=True):
        status = g.get("status", GOAL_OPEN)
        if status in TERMINAL_GOAL_STATES:
            comp = parse_iso(g.get("completed_at") or g.get("updated_at"))
            if comp and (now_ts - comp.timestamp()) > recent_done_sec:
                continue
        dod_res = g.get("last_dod_result") or {}
        attempts = g.get("attempts") or []
        active_tasks = [a.get("task_id") for a in attempts if a.get("status") == ATTEMPT_RUNNING]
        last_att = attempts[-1] if attempts else {}
        policy = g.get("policy") or DEFAULT_POLICY
        rows.append({
            "goal_id": g.get("goal_id"),
            "title": g.get("title"),
            "status": status,
            "deliverable": bool(g.get("deliverable")),
            "dod_passed": dod_res.get("passed_count", 0),
            "dod_total": dod_res.get("total_count", len((g.get("dod") or {}).get("checks") or [])),
            "dod_summary": dod_res.get("summary") or "",
            "unmet_checks": [
                i.get("check_id") for i in (dod_res.get("items") or []) if not i.get("passed")
            ],
            "active_tasks": active_tasks,
            "last_task_id": last_att.get("task_id"),
            "last_task_status": last_att.get("status"),
            "retry_count": g.get("retry_count", 0),
            "max_retries": policy.get("max_retries", 3),
            "next_retry_at": g.get("next_retry_at"),
            "last_failure_reason": g.get("last_failure_reason"),
            "blocker": g.get("blocker"),
            "deadline_at": g.get("deadline_at"),
            "updated_at": g.get("updated_at"),
        })
    return rows


def format_goals_report(store: GoalStore | None = None, include_done: bool = True) -> str:
    """生成 /tasks 与 goal_manage(list) 共用的「目标层 + 关联任务」可读视图。"""
    rows = list_goals_for_board(store=store)
    if not include_done:
        rows = [r for r in rows if r["status"] not in TERMINAL_GOAL_STATES]
    if not rows:
        return "当前没有登记的目标（Goals）。"

    icons = {
        GOAL_OPEN: "🟡 open",
        GOAL_RUNNING: "🟢 running",
        GOAL_RETRYING: "🟠 retrying",
        GOAL_BLOCKED: "🔴 blocked",
        GOAL_DONE: "✅ done",
        GOAL_CANCELLED: "⚪ cancelled",
    }
    lines = ["【目标层（Goals）】"]
    for r in rows:
        badge = icons.get(r["status"], r["status"])
        dod_tag = f"DoD {r['dod_passed']}/{r['dod_total']}" if r["dod_total"] else "DoD:任务完成"
        retry_tag = f"重试 {r['retry_count']}/{r['max_retries']}"
        line = f"- [{badge}] {r['goal_id']} | {r['title']} ({dod_tag}, {retry_tag})"
        if r["active_tasks"]:
            line += f"\n    在跑任务: {', '.join(str(x) for x in r['active_tasks'])}"
        elif r["last_task_id"]:
            line += f"\n    最近任务: {r['last_task_id']} ({r['last_task_status']})"
        if r["unmet_checks"] and r["status"] != GOAL_DONE:
            line += f"\n    未达标项: {', '.join(str(x) for x in r['unmet_checks'])}"
        if r["blocker"]:
            line += f"\n    卡点(blocker): {r['blocker']}"
        elif r["last_failure_reason"] and r["status"] in (GOAL_RETRYING, GOAL_BLOCKED):
            line += f"\n    上次失败: {r['last_failure_reason'][:160]}"
        if r["next_retry_at"] and r["status"] == GOAL_RETRYING:
            line += f"\n    下次重提: {r['next_retry_at']}"
        if r["deadline_at"]:
            line += f"\n    截止时间: {r['deadline_at']}"
        lines.append(line)
    return "\n".join(lines)
