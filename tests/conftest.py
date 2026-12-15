"""全局测试夹具。"""

import pytest


@pytest.fixture(autouse=True)
def _isolated_scheduler_store(monkeypatch, tmp_path):
    """所有测试共用：定时任务持久化文件指向临时目录，绝不写真实的 ~/.lamix/scheduled_tasks.json。"""
    monkeypatch.setenv("LAMIX_SCHEDULER_STORE", str(tmp_path / "scheduled_tasks.json"))
    yield
