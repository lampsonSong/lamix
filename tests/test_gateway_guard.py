"""lamix gateway stop / restart 守卫：有后台任务（Temporal RUNNING）在跑时拒绝，--force 豁免。

历史事故（2026-12-30）：为启用看板 hooks 做 `lamix gateway restart`，正撞上后台调研任务在跑
一条 shell 工具；worker 只等 5s 就取消活动，新 daemon 接手后 ToolSideEffectUncertain
（副作用不明不重跑）→ 任务直接失败，10 分钟调研白跑。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


# ── running_task_ids（查询层）────────────────────────────────────────────────

class TestRunningTaskIds:
    def test_disabled_returns_empty(self):
        from src.durable.running import running_task_ids
        assert running_task_ids({"temporal": {"enabled": False}}) == []
        assert running_task_ids({}) == []

    def test_enabled_lists_running(self):
        from src.durable import running as mod

        async def fake_query(address, namespace, task_queue):
            assert (address, namespace, task_queue) == ("localhost:7233", "default", "lamix-background")
            return ["bg_1", "bg_2"]

        with patch.object(mod, "_query", fake_query):
            assert mod.running_task_ids({"temporal": {"enabled": True}}) == ["bg_1", "bg_2"]

    def test_query_error_returns_empty(self):
        from src.durable import running as mod

        async def boom(*a, **k):
            raise ConnectionError("temporal down")

        with patch.object(mod, "_query", boom):
            assert mod.running_task_ids({"temporal": {"enabled": True}}) == []


# ── _running_background_tasks（CLI 侧：缺 temporalio 时借 .venv 子进程）────────

class TestCliRunningTasks:
    def test_in_process(self):
        from src import cli
        with patch("src.durable.running.running_task_ids", return_value=["bg_x"]):
            assert cli._running_background_tasks() == ["bg_x"]

    def test_no_temporalio_no_venv_python_means_empty(self, monkeypatch):
        from src import cli
        monkeypatch.setattr("importlib.util.find_spec", lambda name: None)  # 当前解释器缺 temporalio
        monkeypatch.setitem(sys.modules, "src.durable.running", None)  # import 即 ImportError
        with patch.object(cli, "source_python", return_value=None):
            assert cli._running_background_tasks() == []

    def test_no_temporalio_falls_back_to_venv_subprocess(self, monkeypatch):
        from src import cli
        monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
        fake = subprocess.CompletedProcess(args=[], returncode=0, stdout='["bg_sub"]\n', stderr="")
        with patch.object(cli, "source_python", return_value="/fake/.venv/bin/python"), \
             patch.object(subprocess, "run", return_value=fake) as run:
            assert cli._running_background_tasks() == ["bg_sub"]
        assert "src.durable.running" in run.call_args.args[0][2]

    def test_subprocess_failure_means_empty(self, monkeypatch):
        from src import cli
        monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
        fake = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")
        with patch.object(cli, "source_python", return_value="/fake/.venv/bin/python"), \
             patch.object(subprocess, "run", return_value=fake):
            assert cli._running_background_tasks() == []


# ── 守卫 + stop / restart 行为 ───────────────────────────────────────────────

class TestGuard:
    def test_running_tasks_refuse(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=["bg_1"]), \
             pytest.raises(SystemExit) as e:
            cli._guard_running_background_tasks("restart", force=False)
        assert e.value.code == 2

    def test_force_bypasses(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=["bg_1"]) as q:
            assert cli._guard_running_background_tasks("restart", force=True) is None
        q.assert_not_called()

    def test_no_tasks_passes(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=[]):
            assert cli._guard_running_background_tasks("stop", force=False) is None

    def test_restart_refuses_and_does_not_stop(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=["bg_1"]), \
             patch.object(cli, "gateway_stop") as stop, patch.object(cli, "gateway_start") as start, \
             pytest.raises(SystemExit) as e:
            cli.gateway_restart()
        assert e.value.code == 2
        stop.assert_not_called()
        start.assert_not_called()

    def test_restart_force_proceeds(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=["bg_1"]), \
             patch.object(cli, "gateway_stop") as stop, patch.object(cli, "gateway_start") as start:
            cli.gateway_restart(force=True)
        stop.assert_called_once_with(guard=False)  # 守卫只查一次
        start.assert_called_once()

    def test_restart_without_tasks_proceeds(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=[]), \
             patch.object(cli, "_guard_boot_tasks"), \
             patch.object(cli, "gateway_stop") as stop, patch.object(cli, "gateway_start"):
            cli.gateway_restart()
        stop.assert_called_once_with(guard=False)

    def test_stop_refuses_when_running(self):
        from src import cli
        with patch.object(cli, "_running_background_tasks", return_value=["bg_1"]), \
             patch.object(cli, "_unload_launchd_if_needed") as unload, \
             pytest.raises(SystemExit) as e:
            cli.gateway_stop()
        assert e.value.code == 2
        unload.assert_not_called()  # 拒绝时不能碰任何进程


# ── 命令行参数 ──────────────────────────────────────────────────────────────

class TestParser:
    def test_restart_force_flag(self):
        from src.cli import _build_parser
        args = _build_parser().parse_args(["gateway", "restart", "--force"])
        assert args.gateway_action == "restart" and args.force is True
        args = _build_parser().parse_args(["gateway", "restart"])
        assert args.force is False

    def test_stop_force_flag(self):
        from src.cli import _build_parser
        args = _build_parser().parse_args(["gateway", "stop", "--force"])
        assert args.gateway_action == "stop" and args.force is True
        args = _build_parser().parse_args(["gateway", "stop"])
        assert args.force is False


# ── boot task 守卫（2026-12-31 新增）─────────────────────────────────────────

class TestBootTaskGuard:
    def test_missing_file_refuses(self, tmp_path):
        from src import cli
        with pytest.raises(SystemExit) as e:
            cli._guard_boot_tasks(force=False, path=tmp_path / "boot_tasks.json")
        assert e.value.code == 2

    def test_empty_list_refuses(self, tmp_path):
        from src import cli
        p = tmp_path / "boot_tasks.json"
        p.write_text("[]", encoding="utf-8")
        with pytest.raises(SystemExit) as e:
            cli._guard_boot_tasks(force=False, path=p)
        assert e.value.code == 2

    def test_invalid_json_refuses(self, tmp_path):
        from src import cli
        p = tmp_path / "boot_tasks.json"
        p.write_text("{oops", encoding="utf-8")
        with pytest.raises(SystemExit) as e:
            cli._guard_boot_tasks(force=False, path=p)
        assert e.value.code == 2

    def test_blank_task_refuses(self, tmp_path):
        from src import cli
        p = tmp_path / "boot_tasks.json"
        p.write_text('[{"task": "   "}]', encoding="utf-8")
        with pytest.raises(SystemExit) as e:
            cli._guard_boot_tasks(force=False, path=p)
        assert e.value.code == 2

    def test_valid_task_passes(self, tmp_path):
        from src import cli
        p = tmp_path / "boot_tasks.json"
        p.write_text('[{"task": "验证改动"}]', encoding="utf-8")
        assert cli._guard_boot_tasks(force=False, path=p) is None
        assert len(cli._pending_boot_tasks(p)) == 1

    def test_force_bypasses(self, tmp_path):
        from src import cli
        assert cli._guard_boot_tasks(force=True, path=tmp_path / "nope.json") is None

    def test_restart_refuses_without_boot_task(self, tmp_path, monkeypatch):
        from src import cli
        monkeypatch.setattr(cli, "_BOOT_TASKS_PATH", tmp_path / "boot_tasks.json")
        with patch.object(cli, "_running_background_tasks", return_value=[]), \
             patch.object(cli, "gateway_stop") as stop, patch.object(cli, "gateway_start") as start, \
             pytest.raises(SystemExit) as e:
            cli.gateway_restart()
        assert e.value.code == 2
        stop.assert_not_called()
        start.assert_not_called()

    def test_restart_proceeds_with_boot_task(self, tmp_path, monkeypatch):
        from src import cli
        p = tmp_path / "boot_tasks.json"
        p.write_text('[{"task": "验证改动"}]', encoding="utf-8")
        monkeypatch.setattr(cli, "_BOOT_TASKS_PATH", p)
        with patch.object(cli, "_running_background_tasks", return_value=[]), \
             patch.object(cli, "gateway_stop") as stop, patch.object(cli, "gateway_start") as start:
            cli.gateway_restart()
        stop.assert_called_once_with(guard=False)
        start.assert_called_once()
