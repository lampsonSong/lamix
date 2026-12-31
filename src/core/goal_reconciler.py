"""进程内目标对账循环（GoalReconciler）：不依赖 LLM 自觉，周期性对齐「目标 ↔ 在跑任务 ↔ 磁盘产物」。

职责：
1. 探测三条长任务路径的真实存活与终态原因：
   - Temporal 后台任务（Client.get_workflow_handle(task_id).describe() + fetch_history()，并回写 background_tasks.json）
   - APScheduler 定时/延时任务（scheduler.get_job(task_id) + scheduled_tasks.json）
   - 脱离终端的 shell 链（进程存活 + cmd_regex 防 PID 复用 + 进度日志 done/fail 标记 + mtime 卡死检测）
2. 机器检查 DoD（evaluate_dod）：
   - DoD 全部通过 → 标记 done 并通知伙伴；
   - 前置 DoD（prerequisite_dod）通过且配置了 delivery_prompt → 自动派发收尾交付窄任务；
   - 任务虽 COMPLETED 但 DoD 未通过 → 记为 completed_without_dod（拒绝假完成！）。
3. 自动窄任务重提、指数退避、连续同因熔断与升级通知：
   - 指数退避：min(base_backoff_sec * 2^(k-1), max_backoff_sec)，持久化 next_retry_at；
   - 熔断判据：① 不可重试错误 1 次即停；② 同一归一化失败原因连续 N 次（默认 2 次）即停；
              ③ 总重提次数达 max_retries（默认 3 次）即停；④ 超过 deadline_at 仍未满足 DoD 即停；
   - 停下时转入 blocked，写入明确 blocker，并向伙伴负责人通道发送一次性升级告警。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol

from src.core.goals import (
    ACTIVE_GOAL_STATES,
    ATTEMPT_CANCELLED,
    ATTEMPT_COMPLETED,
    ATTEMPT_COMPLETED_WITHOUT_DOD,
    ATTEMPT_FAILED,
    ATTEMPT_RUNNING,
    ATTEMPT_STALLED,
    ATTEMPT_TERMINATED,
    ATTEMPT_TIMED_OUT,
    DEFAULT_POLICY,
    GOAL_BLOCKED,
    GOAL_CANCELLED,
    GOAL_DONE,
    GOAL_OPEN,
    GOAL_RETRYING,
    GOAL_RUNNING,
    KIND_SCHEDULED,
    KIND_SHELL,
    KIND_TEMPORAL,
    NON_RETRYABLE_SIGNATURES,
    DoDResult,
    GoalStore,
    consecutive_same_failures,
    evaluate_dod,
    get_goal_store,
    normalize_failure_reason,
    now_iso,
    parse_iso,
)

logger = logging.getLogger(__name__)


@dataclass
class ProbeStatus:
    """单个任务尝试（Attempt）的实时探测结果。"""
    status: str                  # ATTEMPT_* 常量
    reason: str = ""             # 终态或异常原因（如 "Workflow history size exceeds limit."）
    closed_at: str | None = None


@dataclass
class ReconcileAction:
    """单次对账产出的动作记录（便于日志审计与单测断言）。"""
    goal_id: str
    action: str                  # "noop" | "mark_done" | "schedule_retry" | "resubmit" | "dispatch_delivery" | "escalate_blocked"
    detail: str
    new_status: str
    task_id: str | None = None


class TaskProber(Protocol):
    def probe(self, attempt: dict[str, Any], now: datetime) -> ProbeStatus: ...


class TaskDispatcher(Protocol):
    def dispatch(
        self,
        goal: dict[str, Any],
        prompt: str,
        description: str,
        slot: str,
    ) -> dict[str, Any]: ...


class GoalNotifier(Protocol):
    def notify(self, goal: dict[str, Any], text: str, level: str = "info") -> None: ...


# ── 默认生产环境探测器（Temporal + APScheduler + Shell PID/Log）─────────────


def _update_background_tasks_json(task_id: str, **fields: Any) -> None:
    """回写 ~/.lamix/background_tasks.json 的真实终态与原因，解决原来只写一次永不更新的盲区。"""
    try:
        from src.core.config import LAMIX_DIR
        path = LAMIX_DIR / "background_tasks.json"
    except Exception:  # noqa: BLE001
        path = Path.home() / ".lamix" / "background_tasks.json"
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        entry = data.setdefault(task_id, {})
        if not isinstance(entry, dict):
            return
        changed = any(entry.get(k) != v for k, v in fields.items() if v is not None)
        if not changed:
            return
        for k, v in fields.items():
            if v is not None:
                entry[k] = v
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[reconciler] 更新 background_tasks.json 跳过: %s", exc)


def _extract_temporal_close_reason(events: Any, status_name: str) -> str:
    """从 Temporal WorkflowHistory 尾部事件提取服务端 Terminated / Failed / TimedOut 根因。"""
    for ev in reversed(list(events or [])):
        term = getattr(ev, "workflow_execution_terminated_event_attributes", None)
        if term is not None and getattr(term, "reason", ""):
            ident = getattr(term, "identity", "")
            return f"{term.reason}" + (f" (by {ident})" if ident else "")
        fail = getattr(ev, "workflow_execution_failed_event_attributes", None)
        if fail is not None and getattr(fail, "failure", None) is not None:
            f_obj = fail.failure
            msg = getattr(f_obj, "message", "") or ""
            cause = getattr(f_obj, "cause", None)
            while cause is not None and getattr(cause, "message", ""):
                msg = f"{msg} <- {cause.message}" if msg else cause.message
                cause = getattr(cause, "cause", None)
            if msg:
                return msg[:500]
        tout = getattr(ev, "workflow_execution_timed_out_event_attributes", None)
        if tout is not None:
            return "Workflow execution timed out"
        canc = getattr(ev, "workflow_execution_canceled_event_attributes", None)
        if canc is not None:
            return "Workflow execution canceled"
    return f"Temporal workflow ended with status={status_name}"


class DefaultTaskProber:
    """生产探测器：查 Temporal visibility/describe、APScheduler 内存+落盘状态、本地进程与日志。"""

    def __init__(self, config_loader: Callable[[], dict[str, Any]] | None = None) -> None:
        self._load_config = config_loader

    def _get_config(self) -> dict[str, Any]:
        if self._load_config is not None:
            return self._load_config() or {}
        from src.core.config import load_config
        return load_config() or {}

    def probe(self, attempt: dict[str, Any], now: datetime) -> ProbeStatus:
        kind = attempt.get("kind", KIND_TEMPORAL)
        if kind == KIND_TEMPORAL:
            return self._probe_temporal(attempt, now)
        if kind == KIND_SCHEDULED:
            return self._probe_scheduled(attempt, now)
        if kind == KIND_SHELL:
            return self._probe_shell(attempt, now)
        return ProbeStatus(ATTEMPT_FAILED, reason=f"unknown attempt kind: {kind}", closed_at=now_iso(now))

    def _probe_temporal(self, attempt: dict[str, Any], now: datetime) -> ProbeStatus:
        task_id = str(attempt.get("task_id") or attempt.get("attempt_id") or "")
        cfg = self._get_config()
        tcfg = cfg.get("temporal") or {}
        if not tcfg.get("enabled", True):
            return ProbeStatus(ATTEMPT_RUNNING)
        address = tcfg.get("address", "localhost:7233")
        namespace = tcfg.get("namespace", "default")

        async def _query() -> ProbeStatus:
            from temporalio.client import Client
            client = await asyncio.wait_for(Client.connect(address, namespace=namespace), timeout=4.0)
            handle = client.get_workflow_handle(task_id)
            desc = await asyncio.wait_for(handle.describe(), timeout=4.0)
            st_name = desc.status.name.upper()
            close_iso = desc.close_time.astimezone().isoformat(timespec="seconds") if desc.close_time else now_iso(now)

            if st_name in ("RUNNING", "CONTINUED_AS_NEW"):
                return ProbeStatus(ATTEMPT_RUNNING)
            if st_name == "COMPLETED":
                _update_background_tasks_json(task_id, status="completed", closed_at=close_iso)
                return ProbeStatus(ATTEMPT_COMPLETED, closed_at=close_iso)

            reason = f"Temporal status={st_name}"
            try:
                hist = await asyncio.wait_for(handle.fetch_history(), timeout=5.0)
                reason = _extract_temporal_close_reason(getattr(hist, "events", []), st_name)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[reconciler] fetch_history(%s) 失败: %s", task_id, exc)

            mapped = {
                "TERMINATED": ATTEMPT_TERMINATED,
                "FAILED": ATTEMPT_FAILED,
                "TIMED_OUT": ATTEMPT_TIMED_OUT,
                "CANCELED": ATTEMPT_CANCELLED,
            }.get(st_name, ATTEMPT_FAILED)
            _update_background_tasks_json(
                task_id, status=mapped, close_reason=reason[:300], closed_at=close_iso,
            )
            return ProbeStatus(mapped, reason=reason, closed_at=close_iso)

        try:
            return asyncio.run(_query())
        except Exception as exc:  # noqa: BLE001
            err_str = str(exc)
            if "not found" in err_str.lower() or "workflow execution not found" in err_str.lower():
                return ProbeStatus(
                    ATTEMPT_FAILED,
                    reason=f"Temporal workflow not found: {task_id}",
                    closed_at=now_iso(now),
                )
            # Temporal 瞬时连不上时不误判任务死亡，留待下一轮 tick
            logger.warning("[reconciler] 查询 Temporal 任务 %s 瞬时异常（暂视为运行中）: %s", task_id, exc)
            return ProbeStatus(ATTEMPT_RUNNING)

    def _probe_scheduled(self, attempt: dict[str, Any], now: datetime) -> ProbeStatus:
        task_id = str(attempt.get("task_id") or "")
        try:
            from src.core.task_scheduler import get_scheduler
            sched = get_scheduler()
            if sched.get_job(task_id) is not None:
                return ProbeStatus(ATTEMPT_RUNNING)
            persisted = sched._store_load().get("tasks", {})
            if task_id in persisted:
                return ProbeStatus(ATTEMPT_RUNNING)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[reconciler] 查询定时任务 %s 异常: %s", task_id, exc)
            return ProbeStatus(ATTEMPT_RUNNING)
        return ProbeStatus(
            ATTEMPT_COMPLETED,
            reason="scheduled_task_finished",
            closed_at=now_iso(now),
        )

    def _probe_shell(self, attempt: dict[str, Any], now: datetime) -> ProbeStatus:
        from src.board.tasks import _last_pos, tail
        from src.core.heartbeat import is_process_alive

        pid = attempt.get("pid")
        cmd_rx = attempt.get("cmd_regex")
        log_path = attempt.get("log_path")
        done_rx = attempt.get("done_regex")
        fail_rx = attempt.get("fail_regex")
        stall_sec = attempt.get("stall_timeout_sec")

        alive = False
        if isinstance(pid, int) and pid > 0 and is_process_alive(pid):
            if cmd_rx:
                try:
                    out = subprocess.run(
                        ["ps", "-p", str(pid), "-o", "command="],
                        capture_output=True, text=True, timeout=5,
                    ).stdout
                    alive = bool(re.search(cmd_rx, out))
                except Exception:  # noqa: BLE001
                    alive = True
            else:
                alive = True
        elif cmd_rx:
            try:
                out = subprocess.run(
                    ["ps", "-eo", "command="],
                    capture_output=True, text=True, timeout=5,
                ).stdout
                alive = any(re.search(cmd_rx, line) for line in out.splitlines())
            except Exception:  # noqa: BLE001
                alive = False

        if alive:
            if log_path and stall_sec and int(stall_sec) > 0 and Path(log_path).expanduser().is_file():
                p = Path(log_path).expanduser()
                idle_sec = now.timestamp() - p.stat().st_mtime
                if idle_sec > int(stall_sec):
                    return ProbeStatus(
                        ATTEMPT_STALLED,
                        reason=f"shell_log_stalled: {p.name} 无更新已达 {int(idle_sec)}s (> {stall_sec}s)",
                        closed_at=now_iso(now),
                    )
            return ProbeStatus(ATTEMPT_RUNNING)

        # 进程已不在：看日志终态标记（与 src/board/tasks.py:165 同一优先级规则）
        lp = str(Path(log_path).expanduser()) if log_path else None
        p_done = _last_pos(lp, done_rx)
        p_fail = _last_pos(lp, fail_rx)
        if p_fail >= 0 and p_fail > p_done:
            last_lines = " | ".join(tail(lp, 3)) if lp else ""
            return ProbeStatus(
                ATTEMPT_FAILED,
                reason=f"shell_failed_marker: {last_lines[:240]}",
                closed_at=now_iso(now),
            )
        if p_done >= 0:
            return ProbeStatus(ATTEMPT_COMPLETED, closed_at=now_iso(now))
        last_lines = " | ".join(tail(lp, 3)) if lp else "process exited"
        return ProbeStatus(
            ATTEMPT_FAILED,
            reason=f"shell_exited_dod_unmet: {last_lines[:240]}",
            closed_at=now_iso(now),
        )


class DefaultTaskDispatcher:
    """生产派发器：优先走 owner Session.submit_background（复用 Temporal + background_tasks.json）。"""

    def __init__(self, config_loader: Callable[[], dict[str, Any]] | None = None) -> None:
        self._load_config = config_loader

    def _get_config(self) -> dict[str, Any]:
        if self._load_config is not None:
            return self._load_config() or {}
        from src.core.config import load_config
        return load_config() or {}

    def dispatch(
        self,
        goal: dict[str, Any],
        prompt: str,
        description: str,
        slot: str,
    ) -> dict[str, Any]:
        cfg = self._get_config()
        owner = goal.get("owner") or {}
        channel = owner.get("channel") or "feishu"
        sender_id = owner.get("sender_id") or (cfg.get("feishu") or {}).get("user_open_id") or "default"

        try:
            from src.core.session_manager import get_session_manager
            mgr = get_session_manager(cfg)
            session = mgr.get_or_create(channel, sender_id)
            if hasattr(session, "submit_background"):
                task_id = session.submit_background(prompt, description=description)
                _update_background_tasks_json(task_id, goal_id=goal["goal_id"], status="running")
                return {"task_id": task_id, "kind": KIND_TEMPORAL, "slot": slot}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[reconciler] Session.submit_background 不可用，尝试直连 Temporal: %s", exc)

        # Fallback：直连 Temporal Server 提交 AgentTaskWorkflow（不依赖内存 Session）
        tcfg = cfg.get("temporal") or {}
        task_id = f"bg_{time.strftime('%H%M%S')}_{uuid.uuid4().hex[:4]}"
        chat_id = owner.get("chat_id") or (cfg.get("feishu") or {}).get("owner_chat_id") or ""
        from src.core.prompt_builder import PromptBuilder
        sys_prompt = PromptBuilder(channel=channel).build()
        task_payload = {
            "task_id": task_id,
            "platform": channel,
            "chat_id": chat_id,
            "thread_id": owner.get("thread_id"),
            "max_steps": 120,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt},
            ],
        }

        async def _start() -> None:
            from temporalio.client import Client
            from src.durable.workflow import AgentTaskWorkflow
            client = await Client.connect(
                tcfg.get("address", "localhost:7233"),
                namespace=tcfg.get("namespace", "default"),
            )
            await client.start_workflow(
                AgentTaskWorkflow.run,
                task_payload,
                id=task_id,
                task_queue=tcfg.get("task_queue", "lamix-background"),
            )

        asyncio.run(_start())
        _update_background_tasks_json(
            task_id,
            description=description,
            prompt=prompt[:200],
            platform=channel,
            goal_id=goal["goal_id"],
            status="running",
            submitted_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        return {"task_id": task_id, "kind": KIND_TEMPORAL, "slot": slot}


class DefaultGoalNotifier:
    """生产通知器：优先按 goal.owner.chat_id 直发飞书，回退到 daemon_boot._notify_user。"""

    def __init__(self, config_loader: Callable[[], dict[str, Any]] | None = None) -> None:
        self._load_config = config_loader

    def notify(self, goal: dict[str, Any], text: str, level: str = "info") -> None:
        cfg = self._load_config() if self._load_config else None
        if cfg is None:
            try:
                from src.core.config import load_config
                cfg = load_config() or {}
            except Exception:  # noqa: BLE001
                cfg = {}

        owner = goal.get("owner") or {}
        chat_id = (owner.get("chat_id") or "").strip()
        feishu_cfg = cfg.get("feishu") or {}
        app_id = (feishu_cfg.get("app_id") or "").strip()
        app_secret = (feishu_cfg.get("app_secret") or "").strip()
        if chat_id and app_id and app_secret:
            try:
                from src.feishu.client import FeishuClient
                client = FeishuClient(app_id=app_id, app_secret=app_secret)
                client.send_message(receive_id=chat_id, text=text, receive_id_type="chat_id")
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("[reconciler] 按 goal chat_id 飞书直发失败，回退 _notify_user: %s", exc)

        from src.daemon_boot import _notify_user
        _notify_user(text, config=cfg)


# ── 窄任务重提 Prompt 构造器 ─────────────────────────────────────────────────


def build_narrow_retry_prompt(
    goal: dict[str, Any],
    dod_result: DoDResult,
    last_reason: str,
    retry_num: int,
    max_retries: int,
) -> str:
    """按磁盘上已完成的 DoD 子项与剩余缺口生成窄任务 Prompt（跳过已完成部分，防重跑与超限）。"""
    passed_lines = [
        f"  - [已达标，禁止重跑覆盖] {i.check_id}: {i.detail}"
        for i in dod_result.items if i.passed
    ]
    unmet_lines = [
        f"  - [待补齐缺口] {i.check_id} ({i.check_type}): {i.detail}"
        for i in dod_result.items if not i.passed
    ]
    dod_json = json.dumps(goal.get("dod") or {}, ensure_ascii=False, indent=2)

    parts = [
        f"【目标驱动自动重提 #{retry_num}/{max_retries}】",
        f"Goal ID: {goal['goal_id']}",
        f"目标标题: {goal['title']}",
        f"目标说明: {goal.get('objective') or goal['title']}",
        f"上次任务未达成原因: {last_reason or '未知异常退出'}",
        "",
    ]
    if passed_lines:
        parts.append("1. 已落盘达标的子产物（检查无误后直接复用，不要重复重跑）：")
        parts.extend(passed_lines)
        parts.append("")
    if unmet_lines:
        parts.append("2. 本次窄任务唯一目标——仅补齐以下未达标的 DoD 缺口：")
        parts.extend(unmet_lines)
        parts.append("")
    parts.extend([
        "3. 完整完成判据（DoD JSON）：",
        dod_json,
        "",
        "4. 执行硬约束：",
        "  - 先检查磁盘已有文件与在跑进程，避免对外部系统产生重复副作用；",
        "  - shell 输出一律 head/tail 关键行（≤40 行），中间结论每步落盘；",
        "  - 若需启动 >5 分钟的训练/拉取长进程，用 nohup 脱离终端并调 goal_manage(action='bind_task', kind='shell', ...) 登记 PID 与日志；",
        "  - 严禁手写 shell + sleep 循环轮询、严禁 task_cancel 取消绑定在本目标上的执行器；",
        "  - 遇可恢复故障（如重启实例/重试失败步骤）按策略自动执行，禁止中途停下来向用户请示授权；",
        "  - 严禁把未完成项标成『未完成/TBD』交差——交付闸门会机器校验上述全部 DoD。",
    ])
    if int(goal.get("manual_cancel_count") or 0) > 0 or "cancel" in (last_reason or "").lower():
        parts.append(
            "  - ⚠️ 特别警示：该目标的执行器此前被取消过；严禁再次取消执行器或改为手动轮询，请保持由对账器托管直至 DoD 全部通过。"
        )
    if goal.get("delivery_prompt") and not goal.get("prerequisite_dod"):
        parts.extend(["", f"5. 产物齐备后的交付要求：{goal['delivery_prompt']}"])
    return "\n".join(parts)


def compute_backoff_seconds(retry_num: int, policy: dict[str, Any]) -> int:
    """指数退避：retry_num=1 -> base, 2 -> 2*base, 3 -> 4*base，封顶 max_backoff_sec。"""
    base = max(1, int(policy.get("base_backoff_sec", DEFAULT_POLICY["base_backoff_sec"])))
    cap = max(base, int(policy.get("max_backoff_sec", DEFAULT_POLICY["max_backoff_sec"])))
    return min(cap, base * (2 ** max(0, retry_num - 1)))


# ── GoalReconciler 核心控制循环 ──────────────────────────────────────────────


class GoalReconciler:
    """进程内周期性目标对账器（纯 Python 状态机，零 LLM 依赖）。"""

    def __init__(
        self,
        store: GoalStore | None = None,
        prober: TaskProber | None = None,
        dispatcher: TaskDispatcher | None = None,
        notifier: GoalNotifier | None = None,
    ) -> None:
        self.store = store or get_goal_store()
        self.prober = prober or DefaultTaskProber()
        self.dispatcher = dispatcher or DefaultTaskDispatcher()
        self.notifier = notifier or DefaultGoalNotifier()

    def reconcile_all(self, now: datetime | None = None) -> list[ReconcileAction]:
        cur_now = (now or datetime.now().astimezone())
        if cur_now.tzinfo is None:
            cur_now = cur_now.astimezone()
        actions: list[ReconcileAction] = []
        for g in self.store.list_goals(include_terminal=False):
            gid = g.get("goal_id")
            if not gid:
                continue
            try:
                actions.append(self.reconcile_goal(gid, now=cur_now))
            except Exception as exc:  # noqa: BLE001
                logger.error("[reconciler] 对账目标 %s 异常: %s", gid, exc, exc_info=True)
        return actions

    def reconcile_goal(self, goal_id: str, now: datetime | None = None) -> ReconcileAction:
        cur_now = (now or datetime.now().astimezone())
        if cur_now.tzinfo is None:
            cur_now = cur_now.astimezone()
        ts = now_iso(cur_now)

        goal = self.store.get_goal(goal_id)
        if goal is None:
            return ReconcileAction(goal_id, "noop", "goal not found", GOAL_CANCELLED)
        status = goal.get("status", GOAL_OPEN)
        if status in (GOAL_DONE, GOAL_CANCELLED):
            return ReconcileAction(goal_id, "noop", f"already {status}", status)

        # Step 1: 先对所有仍标为 running 的 attempt 做真实状态探测
        attempts = list(goal.get("attempts") or [])
        running_before = [a for a in attempts if a.get("status") == ATTEMPT_RUNNING]
        still_running: list[dict[str, Any]] = []
        newly_ended: list[dict[str, Any]] = []
        cancelled_task_ids = {
            str(ev.get("task_id") or "")
            for ev in (goal.get("cancel_events") or [])
            if ev.get("task_id")
        }

        for att in running_before:
            probe = self.prober.probe(att, cur_now)
            if probe.status == ATTEMPT_RUNNING:
                still_running.append(att)
            else:
                # 若定时看护任务被手动取消后从调度器消失，识别为 executor_manually_cancelled 而非正常完成
                if (
                    probe.status == ATTEMPT_COMPLETED
                    and att.get("kind") == KIND_SCHEDULED
                    and str(att.get("task_id") or "") in cancelled_task_ids
                ):
                    att["status"] = ATTEMPT_CANCELLED
                    att["closed_at"] = probe.closed_at or ts
                    att["reason"] = "scheduled_executor_manually_cancelled"
                    att["reason_signature"] = normalize_failure_reason(att["reason"])
                else:
                    att["status"] = probe.status
                    att["closed_at"] = probe.closed_at or ts
                    if probe.reason:
                        att["reason"] = probe.reason
                        att["reason_signature"] = normalize_failure_reason(probe.reason)
                newly_ended.append(att)

        # Step 2: 机器检查 DoD 落盘状态（即使处于 blocked，若后台脱离进程补齐了产物也能自动解锁完成！）
        dod = goal.get("dod") or {}
        has_dod_checks = bool(dod.get("checks"))
        dod_result = evaluate_dod(dod, goal_created_at=goal.get("created_at"))

        # 特殊情形：仅限 background_submit 自动创建的非交付型单次追踪目标（auto_created=True 且非定时看护任务），
        # 未声明 dod.checks 时才以绑定任务 COMPLETED 为完成判据；显式创建的目标或定时看护任务消失绝不自动标 done
        implicit_done = (
            not has_dod_checks
            and not goal.get("deliverable")
            and bool(goal.get("auto_created"))
            and bool(attempts)
            and not still_running
            and all(
                a.get("status") == ATTEMPT_COMPLETED and a.get("kind") != KIND_SCHEDULED
                for a in attempts[-1:]
            )
        )

        if (has_dod_checks and dod_result.passed) or implicit_done:
            notify_needed = not bool(goal.get("notified_done_at"))

            def _mark_done(g: dict[str, Any]) -> None:
                g["attempts"] = attempts
                g["last_dod_result"] = dod_result.to_dict()
                g["status"] = GOAL_DONE
                g["blocker"] = None
                g["next_retry_at"] = None
                g["completed_at"] = g.get("completed_at") or ts
                g["notified_done_at"] = g.get("notified_done_at") or ts

            updated = self.store.update_goal(goal_id, _mark_done, now=cur_now) or goal
            # 对显式声明了 DoD 的交付目标（或曾经历自动重提才恢复完成的目标）发送达成通知；
            # 普通无 DoD 后台任务本身已由 AgentTaskWorkflow 的 lamix_notify 发过回复，不重复刷屏
            if notify_needed and (has_dod_checks or int(updated.get("retry_count", 0)) > 0):
                self.notifier.notify(
                    updated,
                    f"✅ 目标已达成交付判据\nGoal: {updated['title']} ({goal_id})\n{dod_result.summary}",
                    level="done",
                )
            return ReconcileAction(goal_id, "mark_done", dod_result.summary, GOAL_DONE)

        # 若目标已处于 blocked 且产物仍未齐备：保持静默（不重复轰炸伙伴）
        if status == GOAL_BLOCKED:
            if newly_ended:
                self.store.update_goal(
                    goal_id,
                    lambda g: g.update({"attempts": attempts, "last_dod_result": dod_result.to_dict()}),
                    now=cur_now,
                )
            return ReconcileAction(goal_id, "noop", "still blocked", GOAL_BLOCKED)

        # Step 3: 任务返回 COMPLETED 但 DoD 仍未通过（或非隐式完成目标的定时看护任务消失）→ 交付闸门拦截！
        for att in newly_ended:
            if att.get("status") == ATTEMPT_COMPLETED:
                if has_dod_checks:
                    unmet_key = ",".join(sorted(dod_result.unmet_ids)) or "deliverable_dod_missing"
                    reason = f"workflow_completed_but_dod_unmet: {unmet_key} ({dod_result.summary})"
                elif att.get("kind") == KIND_SCHEDULED:
                    reason = "scheduled_task_expired_dod_unmet: scheduled executor disappeared before goal completion"
                else:
                    reason = "workflow_completed_but_dod_unmet: deliverable_dod_missing"
                att["status"] = ATTEMPT_COMPLETED_WITHOUT_DOD
                att["reason"] = reason
                att["reason_signature"] = normalize_failure_reason(reason)

        # Step 4: 检查前置 DoD（prerequisite_dod）是否已全部满足，可触发收尾汇总交付任务
        prereq = goal.get("prerequisite_dod")
        if (
            prereq
            and isinstance(prereq, dict)
            and prereq.get("checks")
            and goal.get("delivery_prompt")
            and not goal.get("delivery_dispatched")
            and not still_running
        ):
            prereq_res = evaluate_dod(prereq, goal_created_at=goal.get("created_at"))
            if prereq_res.passed:
                delivery_prompt = (
                    f"【目标收尾交付：{goal['title']} ({goal_id})】\n"
                    f"前置产物校验已全部通过（{prereq_res.summary}）。\n"
                    f"请立即完成最终交付步骤：\n{goal['delivery_prompt']}\n\n"
                    f"最终交付完成判据（严禁出现未完成/缺口）：\n"
                    f"{json.dumps(dod, ensure_ascii=False, indent=2)}"
                )
                dispatched = self.dispatcher.dispatch(
                    goal,
                    prompt=delivery_prompt,
                    description=f"[交付收尾] {goal['title']}"[:80],
                    slot="delivery",
                )
                new_tid = dispatched["task_id"]

                def _record_delivery(g: dict[str, Any]) -> None:
                    g["attempts"] = attempts
                    g["delivery_dispatched"] = True
                    g["last_dod_result"] = dod_result.to_dict()

                self.store.update_goal(goal_id, _record_delivery, now=cur_now)
                self.store.bind_task(
                    goal_id,
                    task_id=new_tid,
                    kind=dispatched.get("kind", KIND_TEMPORAL),
                    slot="delivery",
                    description=f"[交付收尾] {goal['title']}"[:80],
                    prompt=delivery_prompt,
                    now=cur_now,
                )
                return ReconcileAction(
                    goal_id, "dispatch_delivery", "prerequisite DoD passed; dispatched final delivery",
                    GOAL_RUNNING, task_id=new_tid,
                )

        # Step 5: 检查截止时间（deadline_at）——超时仍未完成绝不静默，立即转 blocked 并向伙伴告警
        deadline_dt = parse_iso(goal.get("deadline_at"))
        if deadline_dt is not None and cur_now >= deadline_dt:
            blocker = f"已超过截止时间 {goal['deadline_at']}，{dod_result.summary}"
            return self._escalate_blocked(goal_id, attempts, dod_result, blocker, cur_now)

        # Step 6: 若仍有绑定任务健康运行中，更新 DoD 快照后继续等待
        if still_running:
            def _keep_running(g: dict[str, Any]) -> None:
                g["attempts"] = attempts
                g["status"] = GOAL_RUNNING
                g["last_dod_result"] = dod_result.to_dict()

            self.store.update_goal(goal_id, _keep_running, now=cur_now)
            return ReconcileAction(
                goal_id, "noop",
                f"{len(still_running)} task(s) running; {dod_result.summary}",
                GOAL_RUNNING,
            )

        # Step 7: 没有任何任务在跑，且 DoD 未达成！
        # 7a. 若还没有绑定过任何任务且目标刚建立（open），没有可重提模板则保持 open
        if not attempts and status == GOAL_OPEN:
            self.store.update_goal(
                goal_id, lambda g: g.update({"last_dod_result": dod_result.to_dict()}), now=cur_now,
            )
            return ReconcileAction(goal_id, "noop", "open goal awaiting initial task", GOAL_OPEN)

        policy = {**DEFAULT_POLICY, **(goal.get("policy") or {})}
        max_retries = int(policy["max_retries"])
        max_same = int(policy["max_same_reason_retries"])
        retry_count = int(goal.get("retry_count") or 0)

        last_failed = next(
            (a for a in reversed(attempts) if a.get("status") != ATTEMPT_COMPLETED),
            attempts[-1] if attempts else {},
        )
        last_reason = str(last_failed.get("reason") or "task exited without satisfying DoD")
        last_sig = str(last_failed.get("reason_signature") or normalize_failure_reason(last_reason))

        # 7b. 若尚未进入 retrying（即本轮刚发现所有在跑任务都死了），先做熔断判据并排定退避时间
        if status != GOAL_RETRYING:
            if last_sig in NON_RETRYABLE_SIGNATURES:
                blocker = f"命中不可自动重试错误 ({last_sig}): {last_reason}"
                return self._escalate_blocked(goal_id, attempts, dod_result, blocker, cur_now, last_reason, last_sig)

            # 执行器被手动取消（executor:cancelled）不触发连续同因早停：只要目标本身未取消/未完成，
            # 对账器必须继续盯护并按 max_retries 上限自动重提，防止调用方手动关掉执行器导致目标失管。
            same_count = consecutive_same_failures(attempts, last_sig)
            if last_sig != "executor:cancelled" and same_count >= max_same:
                blocker = f"同一原因连续失败 {same_count} 次 ({last_sig}): {last_reason}"
                return self._escalate_blocked(goal_id, attempts, dod_result, blocker, cur_now, last_reason, last_sig)

            if retry_count >= max_retries:
                blocker = f"已达自动重提上限 ({retry_count}/{max_retries})，最后失败: {last_reason}"
                return self._escalate_blocked(goal_id, attempts, dod_result, blocker, cur_now, last_reason, last_sig)

            next_retry_num = retry_count + 1
            backoff_sec = compute_backoff_seconds(next_retry_num, policy)
            next_retry_dt = cur_now + timedelta(seconds=backoff_sec)
            next_retry_iso = now_iso(next_retry_dt)

            def _enter_retrying(g: dict[str, Any]) -> None:
                g["attempts"] = attempts
                g["status"] = GOAL_RETRYING
                g["next_retry_at"] = next_retry_iso
                g["last_failure_reason"] = last_reason[:500]
                g["last_failure_signature"] = last_sig
                g["last_dod_result"] = dod_result.to_dict()

            updated = self.store.update_goal(goal_id, _enter_retrying, now=cur_now) or goal
            self.notifier.notify(
                updated,
                (
                    f"⚠️ 目标关联任务异常退出，已排入自动重提\n"
                    f"Goal: {updated['title']} ({goal_id})\n"
                    f"失败任务: {last_failed.get('task_id', '?')} ({last_failed.get('status', '?')})\n"
                    f"原因: {last_reason[:240]}\n"
                    f"当前进度: {dod_result.summary}\n"
                    f"动作: {backoff_sec}s 后自动执行第 {next_retry_num}/{max_retries} 次窄任务重提"
                ),
                level="warn",
            )
            return ReconcileAction(
                goal_id, "schedule_retry",
                f"backoff {backoff_sec}s until {next_retry_iso} (reason={last_sig})",
                GOAL_RETRYING,
            )

        # 7c. 已处于 GOAL_RETRYING：检查退避计时器是否到期
        next_retry_dt = parse_iso(goal.get("next_retry_at"))
        if next_retry_dt is not None and cur_now < next_retry_dt:
            return ReconcileAction(
                goal_id, "noop",
                f"waiting backoff until {goal['next_retry_at']}",
                GOAL_RETRYING,
            )

        # 退避到期：再次校验重试上限后派发窄任务
        if retry_count >= max_retries:
            blocker = f"已达自动重提上限 ({retry_count}/{max_retries})，最后失败: {last_reason}"
            return self._escalate_blocked(goal_id, attempts, dod_result, blocker, cur_now, last_reason, last_sig)

        new_retry_num = retry_count + 1
        new_wave = int(goal.get("current_wave") or 0) + 1
        if has_dod_checks:
            narrow_prompt = build_narrow_retry_prompt(
                goal, dod_result, last_reason, new_retry_num, max_retries,
            )
        else:
            orig_prompt = last_failed.get("prompt") or goal.get("objective") or goal["title"]
            narrow_prompt = (
                f"【自动重提 #{new_retry_num}/{max_retries}（上次因 {last_reason[:160]} 中断）】\n"
                f"请先检查磁盘与进程中上次已完成的部分，只补做剩余步骤：\n\n{orig_prompt}"
            )
        desc = f"[重提#{new_retry_num}] {goal['title']}"[:80]
        dispatched = self.dispatcher.dispatch(goal, prompt=narrow_prompt, description=desc, slot=f"retry_{new_retry_num}")
        new_tid = dispatched["task_id"]

        def _bump_retry(g: dict[str, Any]) -> None:
            g["attempts"] = attempts
            g["retry_count"] = new_retry_num
            g["current_wave"] = new_wave
            g["next_retry_at"] = None
            g["last_dod_result"] = dod_result.to_dict()

        self.store.update_goal(goal_id, _bump_retry, now=cur_now)
        self.store.bind_task(
            goal_id,
            task_id=new_tid,
            kind=dispatched.get("kind", KIND_TEMPORAL),
            slot=f"retry_{new_retry_num}",
            description=desc,
            prompt=narrow_prompt,
            wave=new_wave,
            now=cur_now,
        )
        return ReconcileAction(
            goal_id, "resubmit",
            f"resubmitted retry #{new_retry_num}/{max_retries} as {new_tid}",
            GOAL_RUNNING, task_id=new_tid,
        )

    def _escalate_blocked(
        self,
        goal_id: str,
        attempts: list[dict[str, Any]],
        dod_result: DoDResult,
        blocker: str,
        cur_now: datetime,
        last_reason: str | None = None,
        last_sig: str | None = None,
    ) -> ReconcileAction:
        ts = now_iso(cur_now)

        def _set_blocked(g: dict[str, Any]) -> None:
            g["attempts"] = attempts
            g["status"] = GOAL_BLOCKED
            g["blocker"] = blocker[:500]
            g["next_retry_at"] = None
            if last_reason:
                g["last_failure_reason"] = last_reason[:500]
            if last_sig:
                g["last_failure_signature"] = last_sig
            g["last_dod_result"] = dod_result.to_dict()
            g["escalated_at"] = g.get("escalated_at") or ts

        prev = self.store.get_goal(goal_id) or {}
        already_escalated = bool(prev.get("escalated_at")) and prev.get("status") == GOAL_BLOCKED
        updated = self.store.update_goal(goal_id, _set_blocked, now=cur_now) or prev

        if not already_escalated:
            passed_str = ", ".join(dod_result.passed_ids) or "无"
            unmet_str = "\n".join(
                f"  - {i.check_id}: {i.detail}" for i in dod_result.items if not i.passed
            ) or "  - （未声明子项或任务直接失败）"
            msg = (
                f"🚨 目标受阻升级（需伙伴/主会话介入，未发送残缺交付）\n"
                f"Goal: {updated.get('title', goal_id)} ({goal_id})\n"
                f"卡点: {blocker}\n"
                f"已达标项: {passed_str}\n"
                f"未达标缺口:\n{unmet_str}\n"
                f"恢复方式: 排障后可让助手调用 goal_manage(action='resume', goal_id='{goal_id}')"
            )
            self.notifier.notify(updated, msg, level="escalate")

        return ReconcileAction(goal_id, "escalate_blocked", blocker, GOAL_BLOCKED)


_default_reconciler: GoalReconciler | None = None
_reconcile_lock_obj = None


def get_reconciler() -> GoalReconciler:
    global _default_reconciler
    if _default_reconciler is None:
        _default_reconciler = GoalReconciler()
    return _default_reconciler


def run_reconcile_tick() -> list[ReconcileAction]:
    """供 daemon TaskScheduler 每 60s 周期调用及启动后立即调用的线程安全入口。"""
    import threading
    global _reconcile_lock_obj
    if _reconcile_lock_obj is None:
        _reconcile_lock_obj = threading.Lock()
    if not _reconcile_lock_obj.acquire(blocking=False):
        return []
    try:
        actions = get_reconciler().reconcile_all()
        active = [a for a in actions if a.action != "noop"]
        if active:
            logger.info("[reconciler] 本轮产出 %d 项动作: %s", len(active), [(a.goal_id, a.action, a.new_status) for a in active])
        return actions
    finally:
        _reconcile_lock_obj.release()
