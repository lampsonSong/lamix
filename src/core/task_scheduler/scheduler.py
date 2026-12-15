"""APScheduler 封装：任务注册、生命周期管理、持久化。"""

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


class TaskScheduler:
    """基于 APScheduler 的统一定时任务调度器。

    2026-10-11 增强：监控任务 max_fires 自停 + 注册期 prompt 字面量检查
    （cron-monitor-lifecycle skill 落地，60519 教训：弱模型跳过 task_cancel）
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
            "coalesce": True,       # 错过的合并为一次
            "max_instances": 1,     # 同一任务不并发
        }
        self._scheduler = BackgroundScheduler(
            executors=executors,
            job_defaults=job_defaults,
        )
        self._session = None  # agent session，prompt 任务需要
        self._store_lock = threading.Lock()  # store 文件 read-modify-write 互斥（任务线程与主线程会并发写）
        self._fire_counts: dict[str, int] = {}  # task_id → 已触发次数（max_fires 自停用）

    def set_session(self, session) -> None:
        """设置 agent session 引用，供 prompt 模式任务使用。"""
        self._session = session

    def get_session(self):
        """返回当前 agent session 引用（未设置时为 None）。"""
        return self._session

    def start(self) -> None:
        """启动调度器。daemon 启动时调用。"""
        self._scheduler.start()
        logger.info("[task_scheduler] 调度器已启动")
        self._restore_persisted()

    def shutdown(self, wait: bool = True) -> None:
        """停止调度器。daemon 退出时调用。"""
        self._scheduler.shutdown(wait=wait)
        logger.info("[task_scheduler] 调度器已停止")

    def schedule(self, config: TaskConfig) -> str:
        """注册任务，返回 task_id。如果已存在则替换。

        2026-10-11 新增：
        - max_fires > 0 时包装 callback 计数自停
        - prompt 模式任务检查 task_id 字面量（缺失则 warning，不阻塞）
        """
        # 注册期 prompt 检查（cron-monitor-lifecycle skill）
        if config.prompt and not prompt_has_taskid_literal(config.prompt, config.task_id):
            logger.warning(
                f"[task_scheduler] prompt 任务 {config.task_id} 缺少 task_id 字面量，"
                f"弱模型可能跳 task_cancel。建议把 task_id 字面量写进 prompt。"
                f"（cron-monitor-lifecycle skill 纪律）"
            )

        # max_fires 计数初始化（replace_existing 时清零旧计数）
        if config.max_fires > 0:
            self._fire_counts[config.task_id] = 0

        func = _wrap_callback(config, None, self)  # session 触发时再取 scheduler.get_session()，注册时不固化

        if config.task_type == TaskType.DELAYED:
            run_date = datetime.now() + timedelta(seconds=config.trigger_seconds)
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
            # 调度器未启动时 get_job 返回的 pending job 没有 next_run_time（旧测试直接 schedule 不 start），此时 delayed 自己算
            next_run = None
            try:
                job = self._scheduler.get_job(config.task_id)
                next_run = job.next_run_time.isoformat() if job is not None and getattr(job, "next_run_time", None) else None
            except Exception:  # noqa: BLE001
                next_run = None
            if next_run is None and config.task_type == TaskType.DELAYED:
                next_run = (datetime.now() + timedelta(seconds=config.trigger_seconds)).isoformat()
            self._store_set(config, next_run)
        logger.info(
            f"[task_scheduler] 注册任务: {config.task_id} ({config.task_type.value})"
            + (f" max_fires={config.max_fires}" if config.max_fires else "")
        )
        return config.task_id

    # ── 持久化（2026-12-15：daemon 重启后定时任务不再丢）────────────────────────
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
        os.chmod(tmp, 0o600)  # prompt 里可能带路径/链接，与日志同档收紧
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
        """daemon 启动时把持久化的 prompt 任务重新注册。delayed 已过期的丢弃。"""
        data = self._store_load()
        restored = dropped = 0
        for task_id, e in list(data["tasks"].items()):
            try:
                if not e.get("prompt"):
                    raise ValueError("no prompt")
                if self._scheduler.get_job(task_id) is not None:
                    continue  # 已经在跑（start 前注册的 pending job），别用持久化定义覆盖掉带 on_done 的原任务
                tt = TaskType(e["task_type"])
                cfg = TaskConfig(
                    task_id=task_id, task_type=tt, prompt=e["prompt"], description=e.get("description") or "",
                    func_args=e.get("func_args") or {}, trigger_seconds=int(e.get("trigger_seconds") or 0),
                    interval_seconds=int(e.get("interval_seconds") or 0), cron_hour=e.get("cron_hour"), cron_minute=e.get("cron_minute"),
                    cron_day_of_week=e.get("cron_day_of_week"), max_fires=int(e.get("max_fires") or 0),
                )
                if tt is TaskType.DELAYED:
                    # 运行中的调度器写出的 next_run 带时区，和 datetime.now() 直接比较会 TypeError → 必须统一到同一时区
                    nr = _parse_next_run(e.get("next_run"))
                    if nr is None or nr <= datetime.now(nr.tzinfo):
                        self._store_remove(task_id); dropped += 1; continue
                    func = _wrap_callback(cfg, None, self)
                    self._scheduler.add_job(func, trigger="date", run_date=nr, id=task_id, name=cfg.description or task_id, replace_existing=True, kwargs=cfg.func_args)
                    if cfg.max_fires > 0:
                        self._fire_counts[task_id] = int(e.get("fired") or 0)
                else:
                    self.schedule(cfg)  # 会重新写一遍定义
                    if cfg.max_fires > 0:
                        self._fire_counts[task_id] = int(e.get("fired") or 0)
                        self._store_update(task_id, fired=self._fire_counts[task_id])
                restored += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[task_scheduler] 恢复任务 {task_id} 失败，丢弃: {exc}")
                self._store_remove(task_id); dropped += 1
        # 注意：不能把开头 load 的 data 整体 save 回去——上面 schedule() 已写入新的 next_run/fired，整体回写会把它们覆盖成旧值
        logger.info(f"[task_scheduler] 恢复持久化任务 {restored} 个，丢弃 {dropped} 个 → {self._store_path()}")

    def _after_fire(self, task_id: str, max_fires: int) -> bool:
        """任务触发后回调（由 _wrap_callback 调用）：递增计数，到达上限返回 True 让 wrapper 自取消。

        返回 True 表示已达上限，调用方应取消任务。
        """
        cur = self._fire_counts.get(task_id, 0) + 1
        self._fire_counts[task_id] = cur
        self._store_update(task_id, fired=cur)
        if max_fires > 0 and cur >= max_fires:
            logger.info(
                f"[task_scheduler] 任务 {task_id} 已触发 {cur}/{max_fires} 次，自动取消"
            )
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
        self._store_remove(task_id)  # 即使 job 已不在（如 delayed 已触发），也要清掉持久化定义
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
            # max_fires 任务附带计数
            fired = self._fire_counts.get(job.id)
            if fired is not None:
                entry["fired"] = fired
            result.append(entry)
        return result

    def get_job(self, task_id: str):
        """获取单个 job 对象。"""
        return self._scheduler.get_job(task_id)


def _parse_next_run(raw: str | None) -> datetime | None:
    """持久化的 next_run → 本地时区 aware 时间（naive 当本地时间）；空返回 None，坏字符串抛 ValueError 由调用方丢弃。"""
    if not raw:
        return None
    nr = datetime.fromisoformat(raw)
    return nr if nr.tzinfo is not None else nr.astimezone()


def _wrap_callback(config: TaskConfig, session, scheduler: TaskScheduler | None = None) -> Callable:
    """包装任务函数，加入回调和错误处理。

    2026-10-11 增强：当 config.max_fires > 0 时，每次执行后递增计数，
    到达上限后自动调 scheduler.cancel（cron-monitor-lifecycle skill）。
    """

    def wrapped(**kwargs):
        try:
            if config.prompt:
                # prompt 模式：注入 session 让 agent 执行。session 在触发时解析（启动早期恢复的任务注册时 session 可能还没设置）
                sess = session if session is not None else (scheduler.get_session() if scheduler is not None else None)
                if sess is None:
                    logger.error(f"[task_scheduler] 任务 {config.task_id} 需要session但未设置")
                    return "[错误] session 未设置"
                logger.info(f"[task_scheduler] 触发 prompt 任务: {config.task_id}")
                result = sess.handle_input(config.prompt)
            else:
                # func 模式：直接调用 Python 函数
                result = config.func(**kwargs)

            if config.on_done:
                try:
                    config.on_done(result)
                except Exception as e:
                    logger.warning(f"[task_scheduler] on_done 回调失败: {e}")
            elif config.prompt and getattr(result, "reply", ""):
                # on_done 未设置时：自动把 prompt 任务结果推送给用户
                # 解决监控任务跑完无人告知的 bug（结果被 return 给 APScheduler 后丢弃）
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
                scheduler._store_remove(config.task_id)  # 一次性任务触发完就没有了
            # max_fires 自停检查（finally 里跑确保异常也算一次触发）
            if config.max_fires > 0 and scheduler is not None:
                if scheduler._after_fire(config.task_id, config.max_fires):
                    # 异步取消避免 APScheduler 内部状态冲突
                    threading.Timer(0.1, lambda: scheduler.cancel(config.task_id)).start()

    wrapped.__name__ = config.func.__name__ if config.func else config.task_id
    return wrapped


def _default_notify(config: TaskConfig, result: Any) -> None:
    """on_done 未设置时，自动把 prompt 任务的 LLM 回复推送给用户。

    复用 daemon_boot._notify_user 的 fallback 链：
    1. session.partial_sender（活动飞书 session 优先）
    2. 飞书直发（owner_chat_id / user_open_id）
    3. print 兜底

    推迟 import 避免启动顺序耦合。
    """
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