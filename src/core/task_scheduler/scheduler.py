"""APScheduler 封装：任务注册、生命周期管理、持久化（含睡眠补触发与目标交付闸门）。"""

from __future__ import annotations

import json
import logging
import os
import threading
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

from src.core.task_scheduler.triggers import (
    TaskConfig,
    TaskType,
    prompt_has_taskid_literal,
)

logger = logging.getLogger(__name__)

# 机器睡眠唤醒容忍窗口：APScheduler 默认 misfire_grace_time=1s，睡眠超过 1s 就会静默吞掉任务；
# 设为 3600s（1 小时）配合 coalesce=True，唤醒后立即合并补执行一次。
MISFIRE_GRACE_SECONDS = 3600
# daemon 停机/重启期间错过的 delayed 任务补触发窗口（24 小时内补跑，超期无关联活跃目标才丢弃）。
DELAYED_CATCHUP_WINDOW_SECONDS = 86400


class TaskScheduler:
    """基于 APScheduler 的统一定时任务调度器。

    2026-10-11 增强：监控任务 max_fires 自停 + 注册期 prompt 字面量检查
    2026-12-31 增强：misfire_grace_time 防睡眠丢任务 + 重启过期 delayed 补触发 + 目标交付闸门拦截
    """

    def __init__(self, store_path: str | Path | None = None) -> None:
        """store_path：持久化文件；None → 环境变量 LAMIX_SCHEDULER_STORE → ~/.lamix/scheduled_tasks.json。
        只持久化 prompt 模式任务（func 闭包不可序列化；func 任务由 daemon 启动代码重新注册）。
        """
        self._store_path_override = store_path
        executors = {
            "default": ThreadPoolExecutor(max_workers=4),
        }
        job_defaults = {
            "coalesce": True,                          # 错过的合并为一次
            "max_instances": 1,                        # 同一任务不并发
            "misfire_grace_time": MISFIRE_GRACE_SECONDS,
        }
        self._scheduler = BackgroundScheduler(
            executors=executors,
            job_defaults=job_defaults,
        )
        self._session = None  # agent session，prompt 任务需要
        self._store_lock = threading.Lock()  # store 文件 read-modify-write 互斥
        self._fire_counts: dict[str, int] = {}  # task_id → 已触发次数（max_fires 自停用）

    def set_session(self, session) -> None:
        """设置 agent session 引用，供 prompt 模式任务使用。"""
        self._session = session

    def get_session(self):
        """返回当前 agent session 引用（未设置时为 None）。"""
        return self._session

    def start(self) -> None:
        """启动调度器。daemon 启动时调用。"""
        if not self._scheduler.running:
            self._scheduler.start()
            logger.info("[task_scheduler] 调度器已启动")
        self._restore_persisted()

    def shutdown(self, wait: bool = True) -> None:
        """停止调度器。daemon 退出时调用。"""
        if self._scheduler.running:
            self._scheduler.shutdown(wait=wait)
        logger.info("[task_scheduler] 调度器已停止")

    def schedule(self, config: TaskConfig) -> str:
        """注册任务，返回 task_id。如果已存在则替换。"""
        if config.prompt and not prompt_has_taskid_literal(config.prompt, config.task_id):
            logger.warning(
                f"[task_scheduler] prompt 任务 {config.task_id} 缺少 task_id 字面量，"
                f"弱模型可能跳 task_cancel。建议把 task_id 字面量写进 prompt。"
                f"（cron-monitor-lifecycle skill 纪律）"
            )

        if config.max_fires > 0:
            self._fire_counts[config.task_id] = 0

        func = _wrap_callback(config, None, self)

        if config.task_type == TaskType.DELAYED:
            run_date = datetime.now().astimezone() + timedelta(seconds=config.trigger_seconds)
            self._scheduler.add_job(
                func,
                trigger="date",
                run_date=run_date,
                id=config.task_id,
                name=config.description or config.task_id,
                replace_existing=True,
                kwargs=config.func_args,
            )
        elif config.task_type == TaskType.INTERVAL:
            self._scheduler.add_job(
                func,
                trigger="interval",
                seconds=config.interval_seconds,
                id=config.task_id,
                name=config.description or config.task_id,
                replace_existing=True,
                kwargs=config.func_args,
            )
        elif config.task_type == TaskType.CRON:
            cron_kwargs: dict[str, Any] = {}
            if config.cron_hour is not None:
                cron_kwargs["hour"] = config.cron_hour
            if config.cron_minute is not None:
                cron_kwargs["minute"] = config.cron_minute
            if config.cron_day_of_week is not None:
                cron_kwargs["day_of_week"] = config.cron_day_of_week

            self._scheduler.add_job(
                func,
                trigger="cron",
                id=config.task_id,
                name=config.description or config.task_id,
                replace_existing=True,
                kwargs=config.func_args,
                **cron_kwargs,
            )
        else:
            raise ValueError(f"不支持的任务类型: {config.task_type}")

        if config.prompt:
            next_run = None
            try:
                job = self._scheduler.get_job(config.task_id)
                next_run = job.next_run_time.isoformat() if job is not None and getattr(job, "next_run_time", None) else None
            except Exception:  # noqa: BLE001
                next_run = None
            if next_run is None and config.task_type == TaskType.DELAYED:
                next_run = (datetime.now().astimezone() + timedelta(seconds=config.trigger_seconds)).isoformat()
            self._store_set(config, next_run)
        logger.info(
            f"[task_scheduler] 注册任务: {config.task_id} ({config.task_type.value})"
            + (f" max_fires={config.max_fires}" if config.max_fires else "")
        )
        return config.task_id

    # ── 持久化 ────────────────────────────────────────────────────────────────
    def _store_path(self) -> Path:
        return Path(self._store_path_override or os.environ.get("LAMIX_SCHEDULER_STORE") or (Path.home() / ".lamix" / "scheduled_tasks.json"))

    def _store_load(self) -> dict:
        try:
            data = json.loads(self._store_path().read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
                return data
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[task_scheduler] 持久化文件损坏，忽略并重建: {e}")
        return {"version": 1, "tasks": {}}

    def _store_save(self, data: dict) -> None:
        path = self._store_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    def _store_set(self, config: TaskConfig, next_run: str | None) -> None:
        entry = {
            "task_type": config.task_type.value, "prompt": config.prompt, "description": config.description,
            "func_args": config.func_args, "trigger_seconds": config.trigger_seconds, "interval_seconds": config.interval_seconds,
            "cron_hour": config.cron_hour, "cron_minute": config.cron_minute, "cron_day_of_week": config.cron_day_of_week,
            "max_fires": config.max_fires, "fired": self._fire_counts.get(config.task_id, 0), "next_run": next_run,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
        }
        with self._store_lock:
            data = self._store_load()
            data["tasks"][config.task_id] = entry
            self._store_save(data)

    def _store_update(self, task_id: str, **fields) -> None:
        with self._store_lock:
            data = self._store_load()
            if task_id in data["tasks"]:
                data["tasks"][task_id].update(fields)
                self._store_save(data)

    def _store_remove(self, task_id: str) -> None:
        with self._store_lock:
            data = self._store_load()
            if task_id in data["tasks"]:
                del data["tasks"][task_id]
                self._store_save(data)

    def _restore_persisted(self) -> None:
        """daemon 启动时把持久化的 prompt 任务重新注册。

        修复旧版漏洞：停机/睡眠期间刚过期的 DELAYED 任务不再直接静默删除；
        只要在 24h 补触发窗口内（或关联了未完结的 Goal），启动后 2 秒内立即补触发。
        """
        data = self._store_load()
        restored = catchup = dropped = 0
        for task_id, e in list(data["tasks"].items()):
            try:
                if not e.get("prompt"):
                    raise ValueError("no prompt")
                if self._scheduler.get_job(task_id) is not None:
                    continue
                tt = TaskType(e["task_type"])
                func_args = dict(e.get("func_args") or {})
                cfg = TaskConfig(
                    task_id=task_id, task_type=tt, prompt=e["prompt"], description=e.get("description") or "",
                    func_args=func_args, trigger_seconds=int(e.get("trigger_seconds") or 0),
                    interval_seconds=int(e.get("interval_seconds") or 0), cron_hour=e.get("cron_hour"), cron_minute=e.get("cron_minute"),
                    cron_day_of_week=e.get("cron_day_of_week"), max_fires=int(e.get("max_fires") or 0),
                )
                if tt is TaskType.DELAYED:
                    nr = _parse_next_run(e.get("next_run"))
                    if nr is None:
                        self._store_remove(task_id)
                        dropped += 1
                        continue
                    now_tz = datetime.now(nr.tzinfo)
                    run_at = nr
                    if nr <= now_tz:
                        overdue_sec = (now_tz - nr).total_seconds()
                        active_goal = _has_active_bound_goal(func_args.get("_goal_id"))
                        if overdue_sec <= DELAYED_CATCHUP_WINDOW_SECONDS or active_goal:
                            run_at = now_tz + timedelta(seconds=2)
                            cfg.prompt = (
                                f"[系统补触发：该延时任务原定 {nr.isoformat(timespec='seconds')}，因 daemon 重启/系统睡眠延迟 "
                                f"{int(overdue_sec)}s 后补执行]\n\n{cfg.prompt}"
                            )
                            catchup += 1
                        else:
                            self._store_remove(task_id)
                            dropped += 1
                            continue
                    func = _wrap_callback(cfg, None, self)
                    self._scheduler.add_job(
                        func, trigger="date", run_date=run_at, id=task_id,
                        name=cfg.description or task_id, replace_existing=True, kwargs=cfg.func_args,
                    )
                    if cfg.max_fires > 0:
                        self._fire_counts[task_id] = int(e.get("fired") or 0)
                else:
                    self.schedule(cfg)
                    if cfg.max_fires > 0:
                        self._fire_counts[task_id] = int(e.get("fired") or 0)
                        self._store_update(task_id, fired=self._fire_counts[task_id])
                restored += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[task_scheduler] 恢复任务 {task_id} 失败，丢弃: {exc}")
                self._store_remove(task_id)
                dropped += 1
        logger.info(
            f"[task_scheduler] 恢复持久化任务 {restored} 个（其中过期补触发 {catchup} 个），丢弃 {dropped} 个 → {self._store_path()}"
        )

    def _after_fire(self, task_id: str, max_fires: int) -> bool:
        """任务触发后回调：递增计数并刷新持久化 next_run，到达上限返回 True 让 wrapper 自取消。"""
        cur = self._fire_counts.get(task_id, 0) + 1
        self._fire_counts[task_id] = cur
        next_iso = None
        try:
            job = self._scheduler.get_job(task_id)
            if job is not None and getattr(job, "next_run_time", None):
                next_iso = job.next_run_time.isoformat()
        except Exception:  # noqa: BLE001
            pass
        fields: dict[str, Any] = {"fired": cur}
        if next_iso:
            fields["next_run"] = next_iso
        self._store_update(task_id, **fields)
        if max_fires > 0 and cur >= max_fires:
            logger.info(f"[task_scheduler] 任务 {task_id} 已触发 {cur}/{max_fires} 次，自动取消")
            return True
        return False

    def cancel(self, task_id: str) -> bool:
        """取消任务，返回是否成功。同时清理 max_fires 计数。"""
        existed = self._scheduler.get_job(task_id) is not None or task_id in self._store_load()["tasks"]
        try:
            self._scheduler.remove_job(task_id)
        except Exception:
            pass
        self._fire_counts.pop(task_id, None)
        self._store_remove(task_id)
        if not existed:
            return False
        logger.info(f"[task_scheduler] 取消任务: {task_id}")
        return True

    def list_tasks(self) -> list[dict]:
        """列出所有任务（含下次触发时间）。"""
        jobs = self._scheduler.get_jobs()
        persisted = set(self._store_load()["tasks"])
        result = []
        for job in jobs:
            entry: dict[str, Any] = {
                "task_id": job.id,
                "name": job.name,
                "next_run": str(job.next_run_time) if job.next_run_time else None,
                "trigger": str(job.trigger),
                "persisted": job.id in persisted,
            }
            fired = self._fire_counts.get(job.id)
            if fired is not None:
                entry["fired"] = fired
            result.append(entry)
        return result

    def get_job(self, task_id: str):
        """获取单个 job 对象。"""
        return self._scheduler.get_job(task_id)


def _has_active_bound_goal(goal_id: Any) -> bool:
    if not goal_id or not isinstance(goal_id, str):
        return False
    try:
        from src.core.goals import TERMINAL_GOAL_STATES, get_goal_store
        g = get_goal_store().get_goal(goal_id)
        return bool(g and g.get("status") not in TERMINAL_GOAL_STATES)
    except Exception:  # noqa: BLE001
        return False


def _parse_next_run(raw: str | None) -> datetime | None:
    """持久化的 next_run → 本地时区 aware 时间（naive 当本地时间）；空返回 None。"""
    if not raw:
        return None
    nr = datetime.fromisoformat(raw)
    return nr if nr.tzinfo is not None else nr.astimezone()


def _check_scheduled_delivery_gate_before(config: TaskConfig) -> tuple[bool, str]:
    """执行绑定了 goal_id 的定时 prompt 前校验前置 DoD。

    返回 (allow_llm_turn,effective_prompt)。若前置产物（prerequisite_dod）尚未就绪且为一次性汇总任务，
    直接在 Python 层短路拦截，严禁注入 LLM 产出「部分未完成」的假交付报告！
    """
    gid = (config.func_args or {}).get("_goal_id")
    if not gid or not config.prompt:
        return True, config.prompt
    try:
        from src.core.goals import evaluate_dod, get_goal_store
        goal = get_goal_store().get_goal(str(gid))
        if not goal:
            return True, config.prompt
        prereq = goal.get("prerequisite_dod")
        if prereq and isinstance(prereq, dict) and prereq.get("checks"):
            pre_res = evaluate_dod(prereq, goal_created_at=goal.get("created_at"))
            if not pre_res.passed and config.task_type == TaskType.DELAYED:
                logger.warning(
                    "[task_scheduler] 交付闸门前置拦截 %s (goal=%s): %s",
                    config.task_id, gid, pre_res.summary,
                )
                return False, pre_res.summary

        dod = goal.get("dod") or {}
        if dod.get("checks"):
            dod_res = evaluate_dod(dod, goal_created_at=goal.get("created_at"))
            if not dod_res.passed:
                gate_header = (
                    f"[系统交付闸门硬约束：当前任务绑定目标 {gid} ({goal.get('title')})，"
                    f"此刻机器检测 {dod_res.summary}。\n"
                    f"你必须先补齐真实产物使全部 DoD 通过；若无法在本轮补齐，严禁向伙伴发送把缺口标为"
                    f"『未完成/待补』的交付报告！]\n\n"
                )
                return True, gate_header + config.prompt
    except Exception as exc:  # noqa: BLE001
        logger.debug("[task_scheduler] 交付闸门预检跳过: %s", exc)
    return True, config.prompt


def _check_scheduled_delivery_gate_after(config: TaskConfig) -> tuple[bool, str]:
    """定时任务跑完后对交付型目标做终验：若 DoD 仍未满足，拦截外发残缺回复并移交对账器。"""
    gid = (config.func_args or {}).get("_goal_id")
    if not gid or config.task_type != TaskType.DELAYED:
        return True, ""
    try:
        from src.core.goals import get_goal_store
        store = get_goal_store()
        goal = store.get_goal(str(gid))
        if not goal or not (goal.get("deliverable") or (goal.get("dod") or {}).get("checks")):
            return True, ""
        ok, res, _ = store.complete_goal(str(gid))
        if ok:
            return True, ""
        return False, res.summary
    except Exception as exc:  # noqa: BLE001
        logger.debug("[task_scheduler] 交付闸门后检跳过: %s", exc)
        return True, ""


def _wrap_callback(config: TaskConfig, session, scheduler: TaskScheduler | None = None) -> Callable:
    """包装任务函数，加入回调、交付闸门和错误处理。"""

    def wrapped(**kwargs):
        try:
            if config.prompt:
                sess = session if session is not None else (scheduler.get_session() if scheduler is not None else None)
                if sess is None:
                    logger.error(f"[task_scheduler] 任务 {config.task_id} 需要session但未设置")
                    return "[错误] session 未设置"

                allow_turn, effective_prompt = _check_scheduled_delivery_gate_before(config)
                if not allow_turn:
                    # 前置产物未齐备：触发对账器重提/告警，不跑虚假汇总
                    try:
                        from src.core.goal_reconciler import get_reconciler
                        get_reconciler().reconcile_goal(str(config.func_args.get("_goal_id")))
                    except Exception as rec_exc:  # noqa: BLE001
                        logger.warning("[task_scheduler] 触发对账器失败: %s", rec_exc)
                    return f"[交付闸门拦截] {effective_prompt}"

                logger.info(f"[task_scheduler] 触发 prompt 任务: {config.task_id}")
                result = sess.handle_input(effective_prompt)
            else:
                # func 模式：直接调用 Python 函数（不传内部 _goal_id）
                clean_kwargs = {k: v for k, v in kwargs.items() if k != "_goal_id"}
                result = config.func(**clean_kwargs)

            gate_ok, gate_gap = _check_scheduled_delivery_gate_after(config)
            if not gate_ok:
                logger.warning(
                    "[task_scheduler] 交付闸门拦截定时任务 %s 的残缺交付回复: %s",
                    config.task_id, gate_gap,
                )
                try:
                    from src.core.goal_reconciler import get_reconciler
                    get_reconciler().reconcile_goal(str(config.func_args.get("_goal_id")))
                except Exception as rec_exc:  # noqa: BLE001
                    logger.warning("[task_scheduler] 交付拦截后触发对账失败: %s", rec_exc)
                return f"[交付闸门拦截] {gate_gap}"

            if config.on_done:
                try:
                    config.on_done(result)
                except Exception as e:
                    logger.warning(f"[task_scheduler] on_done 回调失败: {e}")
            elif config.prompt and getattr(result, "reply", ""):
                _default_notify(config, result)
        except Exception as e:
            logger.error(
                f"[task_scheduler] 任务 {config.task_id} 执行失败: {e}\n"
                f"{traceback.format_exc()}"
            )
            if config.on_error:
                try:
                    config.on_error(e)
                except Exception as callback_err:
                    logger.warning(f"[task_scheduler] on_error 回调失败: {callback_err}")
        finally:
            if config.task_type == TaskType.DELAYED and scheduler is not None:
                scheduler._store_remove(config.task_id)
            elif config.prompt and scheduler is not None and config.max_fires == 0:
                # 周期性任务刷新持久化 next_run
                scheduler._after_fire(config.task_id, 0)
            if config.max_fires > 0 and scheduler is not None:
                if scheduler._after_fire(config.task_id, config.max_fires):
                    threading.Timer(0.1, lambda: scheduler.cancel(config.task_id)).start()

    wrapped.__name__ = config.func.__name__ if config.func else config.task_id
    return wrapped


def _default_notify(config: TaskConfig, result: Any) -> None:
    """on_done 未设置时，自动把 prompt 任务的 LLM 回复推送给用户。"""
    reply = getattr(result, "reply", "")
    if not reply:
        return
    text = f"[定时任务 {config.task_id}]\n\n{reply}"
    try:
        from src.daemon_boot import _notify_user
        from src.core.config import load_config
        _notify_user(text, config=load_config())
        logger.info(f"[task_scheduler] 默认外发成功: {config.task_id}")
    except Exception as e:
        logger.warning(f"[task_scheduler] 默认外发失败 ({config.task_id}): {e}")
