"""background_submit 工具测试：与 /background 共用 Session.submit_background 单一提交路径。

所有提交都 mock 掉：不打真实 Temporal server，不起真实后台线程。
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core import tools as tool_registry
from src.core.session import Session
from src.platforms.background import BackgroundTaskManager, ContextSnapshot
from src.tools import background as background_tool
from src.tools import session as session_tool


@pytest.fixture(autouse=True)
def _restore_current_session():
    """用例会替换「当前 session」，结束后还原，避免污染其它测试。"""
    previous = getattr(session_tool, "_current_session", None)
    yield
    session_tool.set_current_session(previous)


@pytest.fixture
def fake_manager(monkeypatch):
    """PlatformManager 单例换成 mock：后台提交只记录参数，不真的启动。"""
    mgr = MagicMock()
    mgr._background_mgr.start.return_value = "bg_120000_ab12"
    monkeypatch.setattr("src.platforms.manager.PlatformManager._instance", mgr)
    return mgr


def _make_session(channel: str = "feishu", chat_id: str = "oc_chat_1") -> Session:
    """跳过 Session.from_config（不加载技能/LLM），只准备提交路径用到的字段。"""
    session = Session.__new__(Session)
    session.agent = MagicMock()
    session.agent.llm.messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "帮我跑实验"},
        {"role": "assistant", "content": "好的"},
    ]
    session.session_id = "sess_1"
    session.channel = channel
    session._current_chat_id = chat_id
    return session


def _snapshot() -> ContextSnapshot:
    return ContextSnapshot(recent_messages=[{"role": "user", "content": "ctx"}],
                           system_prompt="SYS", session_id="s", channel="feishu", chat_id="c")


class TestBackgroundSubmitTool:
    def test_submits_via_session_with_snapshot_and_description(self, fake_manager):
        session_tool.set_current_session(_make_session())

        result = background_tool.run({"prompt": "下载 20 条样本并转写", "description": "转写实验"})

        assert "bg_120000_ab12" in result and "转写实验" in result
        fake_manager._background_mgr.start.assert_called_once()
        kwargs = fake_manager._background_mgr.start.call_args.kwargs
        assert kwargs["prompt"] == "下载 20 条样本并转写"
        assert kwargs["description"] == "转写实验"
        assert kwargs["platform"] == "feishu" and kwargs["chat_id"] == "oc_chat_1"
        assert kwargs["thread_id"] is None
        snapshot = kwargs["snapshot"]
        assert isinstance(snapshot, ContextSnapshot)
        assert (snapshot.session_id, snapshot.channel, snapshot.chat_id) == ("sess_1", "feishu", "oc_chat_1")
        assert snapshot.system_prompt == "SYS"
        assert snapshot.recent_messages == [
            {"role": "user", "content": "帮我跑实验"},
            {"role": "assistant", "content": "好的"},
        ]

    def test_command_and_tool_share_one_submission_path(self, fake_manager):
        """/background 与工具都只走 Session.submit_background，没有第二套任务构造。"""
        session_tool.set_current_session(_make_session())
        with patch.object(Session, "submit_background", return_value="bg_1") as submit:
            session = background_tool.current_session()
            session._handle_background("下载")
            background_tool.run({"prompt": "下载", "description": "d"})
        assert [c.args[0] for c in submit.call_args_list] == ["下载", "下载"]
        assert submit.call_args_list[0].kwargs == {}
        assert submit.call_args_list[1].kwargs == {"description": "d"}
        fake_manager._background_mgr.start.assert_not_called()  # 整条路径被 mock，没有绕过去直连 manager

    def test_empty_prompt_rejected(self, fake_manager):
        session_tool.set_current_session(_make_session())
        result = background_tool.run({"prompt": "   "})
        assert "[错误]" in result
        fake_manager._background_mgr.start.assert_not_called()

    def test_without_session_rejected(self, fake_manager):
        session_tool.set_current_session(None)
        result = background_tool.run({"prompt": "x"})
        assert "[错误]" in result and "Session" in result
        fake_manager._background_mgr.start.assert_not_called()

    def test_registered_in_tool_table(self, fake_manager):
        """按 lamix 工具表注册：schema 校验通过、归 core 组、dispatch 能走到 runner（含 JSON 字符串参数）。"""
        assert tool_registry.validate_tool_schema(background_tool.BACKGROUND_SUBMIT_SCHEMA) == []
        assert tool_registry._REGISTRY["background_submit"][0]["function"]["name"] == "background_submit"
        assert tool_registry._tool_group("background_submit") == "core"
        session_tool.set_current_session(_make_session())
        result = tool_registry.dispatch("background_submit", json.dumps({"prompt": "p", "description": "d"}))
        assert "bg_120000_ab12" in result

    def test_handle_input_refreshes_current_session(self, fake_manager):
        """多 session 并存时，「当前 session」要是正在处理输入的那个，而不是最后创建的那个。"""
        stale, active = _make_session(chat_id="stale"), _make_session(channel="cli", chat_id="active")
        session_tool.set_current_session(stale)
        with patch("src.core.self_audit.touch_last_active_date"), \
             patch.object(Session, "_run_single", return_value=MagicMock()):
            active.handle_input("跑一下")
        assert background_tool.current_session() is active


class TestBackgroundTaskManagerDescription:
    def test_thread_mode_description_shows_in_list_until_removed(self):
        mgr = BackgroundTaskManager()
        with patch("src.platforms.background.threading"):
            with_desc = mgr.start("很长的任务说明" * 20, "feishu", "c", None, _snapshot(), description="转写实验")
            no_desc = mgr.start("短任务", "feishu", "c", None, _snapshot())
        rows = {r["task_id"]: r for r in mgr.list()}
        assert rows[with_desc]["prompt"] == "转写实验"
        assert rows[no_desc]["prompt"] == "短任务"
        mgr._remove(with_desc)
        assert with_desc not in {r["task_id"] for r in mgr.list()}
        assert with_desc not in mgr._descriptions

    def test_temporal_mode_task_shape_and_description(self):
        """Temporal 模式：任务 dict 与 /background 一致（system + Background context + Task），/tasks 显示 description。"""
        mgr = BackgroundTaskManager()
        mgr.temporal = MagicMock()
        mgr.temporal.submit = AsyncMock()
        mgr.temporal.list = AsyncMock(return_value=[])
        mgr._temporal_call = lambda coro: asyncio.run(coro)  # 测试里没有常驻事件循环

        task_id = mgr.start("下载", "feishu", "oc_1", None, _snapshot(), description="下载实验")

        mgr.temporal.submit.assert_awaited_once()
        task = mgr.temporal.submit.await_args.args[0]
        assert task["task_id"] == task_id and task_id.startswith("bg_")
        assert (task["platform"], task["chat_id"], task["thread_id"]) == ("feishu", "oc_1", None)
        assert task["messages"][0] == {"role": "system", "content": "SYS"}
        assert "Background context:" in task["messages"][1]["content"]
        assert "Task: 下载" in task["messages"][1]["content"]
        assert "description" not in task  # 说明只用于 /tasks 展示，不进模型上下文

        mgr.temporal.list.return_value = [{"task_id": task_id, "status": "running", "prompt": "", "channel": "temporal"}]
        assert mgr.list()[0]["prompt"] == "下载实验"
        # 列表是全量时，顺手清掉已不在列表里的说明
        mgr.temporal.list.return_value = []
        assert mgr.list() == [] and mgr._descriptions == {}


class TestDurableTasksGuard:
    def test_tool_is_session_only(self):
        from src.durable import SESSION_ONLY_TOOLS

        assert "background_submit" in SESSION_ONLY_TOOLS
        assert SESSION_ONLY_TOOLS >= {"session", "activate_tool_group", "task_schedule", "task_list", "task_cancel"}

    def test_tool_subprocess_refuses_to_run_it(self, monkeypatch):
        from src.durable import tool_runner

        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"name": "background_submit", "raw_arguments": "{}"})))
        with pytest.raises(ValueError):
            tool_runner.main()
