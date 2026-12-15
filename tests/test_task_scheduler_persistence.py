"""TaskScheduler 持久化测试：prompt 任务定义落盘、daemon 重启后恢复、取消删档、过期 delayed 跳过、session 触发时解析。"""

import json
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from src.core.task_scheduler.triggers import TaskConfig, TaskType
from src.core.task_scheduler.scheduler import TaskScheduler


@pytest.fixture(autouse=True)
def _isolated_store(monkeypatch, tmp_path):
    """所有调度器测试都用临时 store，绝不碰 ~/.lamix/scheduled_tasks.json。"""
    monkeypatch.setenv("LAMIX_SCHEDULER_STORE", str(tmp_path / "store.json"))
    return tmp_path / "store.json"


def _prompt_cfg(task_id, **kw):
    kw.setdefault("interval_seconds", 3600)
    return TaskConfig(task_id=task_id, task_type=TaskType.INTERVAL, prompt=f"检查进度，task_id={task_id}", **kw)


class TestPersistence:
    def test_prompt_task_persisted_and_restored(self):
        s = TaskScheduler()
        s.schedule(_prompt_cfg("persist_me", description="demo"))
        # 新 daemon：新实例 + start() 即恢复
        s2 = TaskScheduler()
        s2.set_session(MagicMock())
        s2.start()
        ids = [t["task_id"] for t in s2.list_tasks()]
        s2.shutdown(wait=False)
        assert "persist_me" in ids

    def test_restored_prompt_is_identical(self):
        s = TaskScheduler(); cfg = _prompt_cfg("same_prompt", max_fires=3); s.schedule(cfg)
        s2 = TaskScheduler(); s2.set_session(MagicMock()); s2.start()
        job = s2.get_job("same_prompt")
        assert job is not None
        # prompt 字面量能从持久化文件读回
        store = json.loads(open(s2._store_path()).read())
        assert store["tasks"]["same_prompt"]["prompt"] == cfg.prompt
        assert store["tasks"]["same_prompt"]["max_fires"] == 3
        s2.shutdown(wait=False)

    def test_cancel_removes_from_store(self):
        s = TaskScheduler(); s.set_session(MagicMock()); s.schedule(_prompt_cfg("gone")); s.start()
        assert s.cancel("gone") is True
        s.shutdown(wait=False)
        assert "gone" not in json.loads(open(s._store_path()).read())["tasks"]

    def test_func_task_not_persisted(self):
        s = TaskScheduler(); s.schedule(TaskConfig(task_id="func_only", task_type=TaskType.INTERVAL, interval_seconds=60, func=lambda: None))
        path = s._store_path()
        assert not path.exists() or "func_only" not in json.loads(path.read_text())["tasks"]

    def test_delayed_in_past_dropped_on_restore(self):
        store = {"version": 1, "tasks": {"old_delayed": {"task_type": "delayed", "prompt": "x", "next_run": (datetime.now() - timedelta(days=1)).isoformat(), "max_fires": 0}}}
        open(TaskScheduler()._store_path(), "w").write(json.dumps(store))
        s = TaskScheduler(); s.set_session(MagicMock()); s.start()
        assert s.get_job("old_delayed") is None
        s.shutdown(wait=False)
        assert "old_delayed" not in json.loads(open(s._store_path()).read())["tasks"]

    def test_delayed_in_future_restored_with_original_run_time(self):
        run_at = datetime.now() + timedelta(hours=2)
        store = {"version": 1, "tasks": {"soon": {"task_type": "delayed", "prompt": "x", "next_run": run_at.isoformat(), "max_fires": 0}}}
        open(TaskScheduler()._store_path(), "w").write(json.dumps(store))
        s = TaskScheduler(); s.set_session(MagicMock()); s.start()
        job = s.get_job("soon")
        assert job is not None and abs((job.next_run_time.replace(tzinfo=None) - run_at).total_seconds()) < 5
        s.shutdown(wait=False)

    def test_fired_count_persisted_and_max_fires_autocancel_after_restore(self):
        store = {"version": 1, "tasks": {"counting": {"task_type": "interval", "prompt": "x", "interval_seconds": 1, "max_fires": 2, "fired": 1}}}
        open(TaskScheduler()._store_path(), "w").write(json.dumps(store))
        s = TaskScheduler(); sess = MagicMock(); sess.handle_input.return_value = ""; s.set_session(sess); s.start()
        time.sleep(1.6)  # 第二次触发 → 达到 max_fires → 自动取消
        s.shutdown(wait=False)
        assert sess.handle_input.call_count == 1
        time.sleep(0.3)
        assert "counting" not in json.loads(open(s._store_path()).read())["tasks"]

    def test_session_resolved_at_fire_time(self):
        """注册时没 session，之后才 set_session：触发时仍能拿到（daemon 启动早期恢复的场景）。"""
        s = TaskScheduler()
        s.schedule(TaskConfig(task_id="late_session", task_type=TaskType.DELAYED, trigger_seconds=1, prompt="hi"))
        sess = MagicMock(); sess.handle_input.return_value = ""
        s.set_session(sess)  # 注册之后才设置
        s.start()
        time.sleep(1.8)
        s.shutdown(wait=False)
        sess.handle_input.assert_called_once_with("hi")

    def test_corrupt_store_does_not_break_start(self):
        open(TaskScheduler()._store_path(), "w").write("{not json")
        s = TaskScheduler(); s.set_session(MagicMock()); s.start()
        assert s.list_tasks() == []
        s.shutdown(wait=False)

    def test_restore_does_not_overwrite_fresh_next_run(self):
        """回归：恢复时 schedule() 已写入新的 next_run / fired，收尾不能拿开头读到的旧 data 整体回写。"""
        stale = (datetime.now() - timedelta(hours=3)).isoformat()
        store = {"version": 1, "tasks": {"iv": {"task_type": "interval", "prompt": "x", "interval_seconds": 600, "max_fires": 5, "fired": 2, "next_run": stale}}}
        open(TaskScheduler()._store_path(), "w").write(json.dumps(store))
        s = TaskScheduler(); s.set_session(MagicMock()); s.start()
        entry = json.loads(open(s._store_path()).read())["tasks"]["iv"]
        s.shutdown(wait=False)
        assert entry["fired"] == 2  # 计数延续
        nr = datetime.fromisoformat(entry["next_run"])
        assert nr > (datetime.now(nr.tzinfo) if nr.tzinfo else datetime.now())  # 是恢复后新算的时间，不是旧的过去时刻

    def test_delayed_registered_while_running_survives_restart(self):
        """回归：运行中的调度器给出的 next_run 带 tzinfo，恢复时的比较不能因此抛 TypeError 把任务丢掉。"""
        s = TaskScheduler(); s.set_session(MagicMock()); s.start()
        s.schedule(TaskConfig(task_id="running_delayed", task_type=TaskType.DELAYED, trigger_seconds=3600, prompt="hi task_id=running_delayed"))
        s.shutdown(wait=False)
        raw = json.loads(open(TaskScheduler()._store_path()).read())["tasks"]["running_delayed"]["next_run"]
        assert raw.endswith("+08:00")  # aware，和真实 daemon 一致
        s2 = TaskScheduler(); s2.set_session(MagicMock()); s2.start()
        try:
            assert s2.get_job("running_delayed") is not None
            assert "running_delayed" in json.loads(open(s2._store_path()).read())["tasks"]
        finally:
            s2.shutdown(wait=False)

    def test_store_file_is_private(self):
        import stat
        s = TaskScheduler(); s.schedule(_prompt_cfg("perm_check"))
        s.shutdown(wait=False) if s._scheduler.running else None
        assert stat.S_IMODE(s._store_path().stat().st_mode) == 0o600

    def test_concurrent_schedule_keeps_all_tasks(self):
        import threading as _th
        s = TaskScheduler(); s.set_session(MagicMock()); s.start()
        ths = [_th.Thread(target=s.schedule, args=(_prompt_cfg(f"par_{i}", interval_seconds=7200),)) for i in range(8)]
        [t.start() for t in ths]; [t.join() for t in ths]
        s.shutdown(wait=False)
        saved = json.loads(open(s._store_path()).read())["tasks"]
        assert {f"par_{i}" for i in range(8)} <= set(saved)
