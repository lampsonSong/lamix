"""Agent 单元测试（Mock LLM，不发真实请求）。"""

from unittest.mock import MagicMock, patch

import pytest

from src.core.agent import Agent
from src.core.adapters.base import (
    LLMFatalError,
    LLMRateLimitError,
    LLMRetryableError,
)


def _make_agent(**kwargs):
    """创建一个 mock 依赖的 Agent 实例。"""
    mock_llm = MagicMock()
    mock_llm.messages = []
    mock_adapter = MagicMock()
    return Agent(llm=mock_llm, adapter=mock_adapter, **kwargs), mock_llm, mock_adapter


class TestAgentInit:
    """测试 Agent 初始化。"""

    def test_agent_init(self):
        agent, _, _ = _make_agent()
        assert agent.skills == {}
        assert agent.skill_index is None
        assert agent.max_tool_rounds == 30

    def test_agent_init_custom_max_rounds(self):
        agent, _, _ = _make_agent(max_tool_rounds=10)
        assert agent.max_tool_rounds == 10

    def test_agent_init_fallback_models(self):
        fb_llm = MagicMock()
        fb_adapter = MagicMock()
        agent, _, _ = _make_agent(fallback_models=[(fb_llm, fb_adapter)])
        assert len(agent.fallback_models) == 1


class TestAgentSetContext:
    """测试 Agent.set_context 方法。"""

    def test_set_context_calls_llm(self):
        agent, mock_llm, _ = _make_agent()
        agent.set_context()
        mock_llm.set_system_context.assert_called_once_with()


class TestAgentSwitchLLM:
    """测试 Agent.switch_llm 方法。"""

    def test_switch_llm(self):
        agent, mock_llm1, _ = _make_agent()
        mock_llm2 = MagicMock()
        mock_adapter2 = MagicMock()

        agent.switch_llm(new_llm=mock_llm2, new_adapter=mock_adapter2)

        assert agent.llm is mock_llm2
        assert agent.adapter is mock_adapter2
        mock_llm2.set_system_context.assert_called_once_with()
        mock_llm2.migrate_from.assert_called_once_with(mock_llm1)

    def test_switch_llm_with_compaction_config(self):
        from src.core.compaction import CompactionConfig

        agent, _, _ = _make_agent()
        mock_llm2 = MagicMock()
        mock_adapter2 = MagicMock()
        new_config = CompactionConfig(trigger_threshold=0.5, context_window=8000)

        agent.switch_llm(new_llm=mock_llm2, new_adapter=mock_adapter2, compaction_config=new_config)
        assert agent._compaction_config is new_config


class TestAgentRefreshTools:
    """测试 Agent.refresh_tools 方法。"""

    def test_refresh_tools(self):
        agent, _, _ = _make_agent()
        agent.refresh_tools()
        assert agent._tools is not None


class TestAgentEstimateContextTokens:
    """测试 _estimate_context_tokens 方法。"""

    def test_estimate_tokens(self):
        agent, mock_llm, _ = _make_agent()
        mock_llm.messages = [
            {"role": "system", "content": "A" * 400},
            {"role": "user", "content": "B" * 400},
        ]
        tokens = agent._estimate_context_tokens()
        assert tokens > 0

    def test_estimate_tokens_empty(self):
        agent, mock_llm, _ = _make_agent()
        mock_llm.messages = []
        tokens = agent._estimate_context_tokens()
        assert tokens == 0


class TestAgentInterrupt:
    """测试中断机制。"""

    def test_request_and_check_interrupt(self):
        from src.core.interrupt import AgentInterrupted

        agent, mock_llm, _ = _make_agent()
        mock_llm.messages = [{"role": "user", "content": "test"}]

        agent.request_interrupt()
        assert agent._interrupted is True

        with pytest.raises(AgentInterrupted):
            agent.check_interrupt()

    def test_clear_interrupt_state(self):
        agent, _, _ = _make_agent()
        agent._interrupted = True
        agent.clear_interrupt_state()
        assert agent._interrupted is False


class TestAgentMaybeCompact:
    """测试 maybe_compact 方法。"""

    def test_no_compaction_without_config(self):
        agent, _, _ = _make_agent()
        result = agent.maybe_compact()
        assert result is None


class TestAgentOnToolProgress:
    """测试 _on_tool_progress 回调。"""

    def test_on_tool_progress_with_callback(self):
        agent, _, _ = _make_agent()
        events = []
        agent.progress_callback = lambda e: events.append(e)
        agent._on_tool_progress(round_num=1, tool_name="shell", args='{"command": "ls"}', result="file1")
        assert len(events) == 1

    def test_on_tool_progress_without_callback(self):
        agent, _, _ = _make_agent()
        agent.progress_callback = None
        agent._on_tool_progress(round_num=1, tool_name="shell", args='{}', result="ok")


class TestAgentRun:
    """测试 Agent.run 方法。

    直接 mock _run_tool_loop 避免陷入复杂的内部 tool loop，
    tool loop 内部逻辑在集成测试中覆盖。
    """

    @patch("src.core.agent._session_store")
    def test_run_simple_response(self, _mock_ss):
        """测试直接返回回复。"""
        agent, mock_llm, _ = _make_agent()

        with patch.object(Agent, "_run_tool_loop", return_value="Hello!"):
            result = agent.run("Hi!")

        assert result == "Hello!"
        mock_llm.add_user_message.assert_called_once_with("Hi!")

    @patch("src.core.agent._session_store")
    def test_run_with_interrupt(self, _mock_ss):
        """测试中断时抛出 AgentInterrupted。"""
        from src.core.interrupt import AgentInterrupted

        agent, mock_llm, _ = _make_agent()

        with patch.object(Agent, "_run_tool_loop", side_effect=AgentInterrupted(progress_summary="interrupted")):
            with pytest.raises(AgentInterrupted):
                agent.run("Do something")

    @patch("src.core.agent._session_store")
    def test_run_returns_string(self, _mock_ss):
        """测试 run 返回字符串。"""
        agent, _, _ = _make_agent()

        with patch.object(Agent, "_run_tool_loop", return_value="response text"):
            result = agent.run("test")

        assert isinstance(result, str)
        assert result == "response text"

    @patch("src.core.agent._session_store")
    def test_run_adds_user_message(self, _mock_ss):
        """测试 run 把用户输入加入消息历史。"""
        agent, mock_llm, _ = _make_agent()

        with patch.object(Agent, "_run_tool_loop", return_value="ok"):
            agent.run("my input")

        mock_llm.add_user_message.assert_called_once_with("my input")


class TestAgentRunToolLoop:
    """测试 _run_tool_loop 的核心循环逻辑。

    通过 mock _chat_with_fallback（内部第一步）来控制循环，
    避免触发真实的 LLM 调用和 trace 写入。
    """

    def test_tool_loop_returns_on_no_tool_calls(self):
        """LLM 不返回工具调用时直接结束。"""
        agent, mock_llm, mock_adapter = _make_agent()
        mock_llm.messages = [{"role": "system", "content": "S"}]

        # mock parse_response 返回无工具调用
        mock_parsed = MagicMock()
        mock_parsed.content = "final answer"
        mock_parsed.tool_calls = []
        mock_parsed.finish_reason = "stop"
        mock_adapter.parse_response.return_value = mock_parsed

        # mock _chat_with_fallback 返回一个 response
        mock_resp = MagicMock()
        mock_resp.usage.total_tokens = 50
        mock_resp.usage.prompt_tokens = 50
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.model_dump.return_value = {"role": "assistant", "content": "final answer"}

        with patch.object(Agent, "_chat_with_fallback", return_value=mock_resp), \
             patch("src.core.agent.tool_registry.validate_tool_schema", return_value=[]):
            result = agent._run_tool_loop()

        assert result == "final answer"


class TestAgentChatWithFallbackChain:
    """_chat_with_fallback 全链路重试（2026-12-01 GLM 超时中断任务后补）。"""

    @staticmethod
    def _resp():
        r = MagicMock()
        r.usage = None
        r.choices = [MagicMock(finish_reason="stop", message=MagicMock(content="ok", tool_calls=None))]
        return r

    def _agent(self, fallback_models=None):
        agent, mock_llm, mock_adapter = _make_agent(fallback_models=fallback_models or [])
        mock_llm.model = "glm-5.4"
        mock_llm.base_url = "https://primary"
        mock_adapter.parse_response.return_value = MagicMock(finish_reason="stop")
        agent.session_id = None
        return agent, mock_adapter

    @staticmethod
    def _fb(name="MiniMax-M3.1-Flash", base_url="https://fb"):
        fb_llm = MagicMock()
        fb_llm.model = name
        fb_llm.base_url = base_url
        fb_adapter = MagicMock()
        fb_adapter.parse_response.return_value = MagicMock(finish_reason="stop")
        return fb_llm, fb_adapter

    def test_primary_timeout_switches_to_fallback(self):
        agent, mock_adapter = self._agent()
        fb_llm, fb_adapter = self._fb()
        agent.fallback_models = [(fb_llm, fb_adapter)]
        mock_adapter.chat.side_effect = LLMRetryableError("LLM 请求超时（glm-5.4）")
        fb_adapter.chat.return_value = self._resp()

        with patch.object(Agent, "FULL_CHAIN_BACKOFF", (0, 0)), \
             patch("time.sleep") as sleep:
            result = agent._chat_with_fallback()

        assert result is fb_adapter.chat.return_value
        assert mock_adapter.chat.call_count == 1          # 主模型不原地重试
        assert fb_adapter.chat.call_count == 1
        assert sleep.call_count == 0                      # fallback 成功无需退避
        assert agent._fallback_cache_model == "MiniMax-M3.1-Flash"

    def test_primary_uses_aligned_timeout(self):
        agent, mock_adapter = self._agent()
        mock_adapter.chat.return_value = self._resp()
        agent._chat_with_fallback()
        assert mock_adapter.chat.call_args.kwargs["timeout"] == Agent.PRIMARY_TIMEOUT
        assert Agent.PRIMARY_TIMEOUT == 90

    def test_timeout_without_fallback_retries_chain_then_raises(self):
        agent, mock_adapter = self._agent()
        mock_adapter.chat.side_effect = LLMRetryableError("LLM 请求超时（glm-5.4）")

        with patch.object(Agent, "FULL_CHAIN_BACKOFF", (0, 0)), \
             patch("time.sleep") as sleep, pytest.raises(LLMFatalError, match="已尝试 3 轮"):
            agent._chat_with_fallback()

        assert mock_adapter.chat.call_count == 3          # 1 轮 + 2 次退避重试
        assert sleep.call_count == 2

    def test_second_chain_cycle_recovers(self):
        """第 1 轮主模型超时 + fallback 限流；第 2 轮主模型恢复。"""
        agent, mock_adapter = self._agent()
        fb_llm, fb_adapter = self._fb()
        agent.fallback_models = [(fb_llm, fb_adapter)]
        ok = self._resp()
        mock_adapter.chat.side_effect = [LLMRetryableError("LLM 请求超时"), ok]
        fb_adapter.chat.side_effect = LLMRateLimitError("API 频率限制")

        with patch.object(Agent, "FULL_CHAIN_BACKOFF", (0, 0)), \
             patch("time.sleep") as sleep:
            result = agent._chat_with_fallback()

        assert result is ok
        assert mock_adapter.chat.call_count == 2
        assert fb_adapter.chat.call_count == 1

    def test_fatal_errors_do_not_retry(self):
        """主模型 403 + fallback 401：全是 deterministic 失败，只跑 1 轮。"""
        agent, mock_adapter = self._agent()
        fb_llm, fb_adapter = self._fb()
        agent.fallback_models = [(fb_llm, fb_adapter)]
        mock_adapter.chat.side_effect = LLMFatalError("权限不足（glm-5.4）", status_code=403)
        fb_adapter.chat.side_effect = LLMFatalError("认证失败（MiniMax）", status_code=401)

        with patch.object(Agent, "FULL_CHAIN_BACKOFF", (0, 0)), \
             patch("time.sleep") as sleep, pytest.raises(LLMFatalError, match="已尝试 1 轮"):
            agent._chat_with_fallback()

        assert mock_adapter.chat.call_count == 1
        assert fb_adapter.chat.call_count == 1
        assert sleep.call_count == 0

    def test_fatal_primary_skipped_in_later_cycle(self):
        """主模型 403（fatal）+ fallback 超时 → 第 2 轮跳过主模型，只重试 fallback。"""
        agent, mock_adapter = self._agent()
        fb_llm, fb_adapter = self._fb()
        agent.fallback_models = [(fb_llm, fb_adapter)]
        mock_adapter.chat.side_effect = LLMFatalError("权限不足（glm-5.4）", status_code=403)
        ok = self._resp()
        fb_adapter.chat.side_effect = [LLMRetryableError("LLM 请求超时"), ok]

        with patch.object(Agent, "FULL_CHAIN_BACKOFF", (0, 0)), \
             patch("time.sleep") as sleep:
            result = agent._chat_with_fallback()

        assert result is ok
        assert mock_adapter.chat.call_count == 1          # 第 2 轮跳过 fatal 的主模型
        assert fb_adapter.chat.call_count == 2
        assert sleep.call_count == 1

    def test_400_tool_call_error_raises_without_fallback(self):
        agent, mock_adapter = self._agent()
        fb_llm, fb_adapter = self._fb()
        agent.fallback_models = [(fb_llm, fb_adapter)]
        mock_adapter.chat.side_effect = LLMFatalError(
            "请求参数错误（glm-5.4）：Error code: 400 - messages 参数非法 tool_call", status_code=400
        )

        with patch.object(Agent, "FULL_CHAIN_BACKOFF", (0, 0)), \
             patch("time.sleep") as sleep, pytest.raises(LLMFatalError, match="400"):
            agent._chat_with_fallback()

        assert fb_adapter.chat.call_count == 0
        assert sleep.call_count == 0


class TestSanitizeToolMessageOrder:
    """2026-12-29：tool result 必须紧跟它的 tool_call、顺序一致（MiniMax 400 2013），占位 result 不能再 append 到末尾。"""

    @staticmethod
    def _call(tid):
        return {"role": "assistant", "content": "", "tool_calls": [{"id": tid, "type": "function", "function": {"name": "x", "arguments": "{}"}}]}

    @staticmethod
    def _res(tid, text="ok"):
        return {"role": "tool", "tool_call_id": tid, "content": text}

    def test_valid_sequence_untouched(self):
        agent, llm, _ = _make_agent()
        llm.messages = [{"role": "user", "content": "u"}, self._call("a"), self._res("a"), {"role": "assistant", "content": "done"}]
        agent._sanitize_tool_messages()
        assert [m.get("tool_call_id") for m in llm.messages if m["role"] == "tool"] == ["a"]
        assert llm.messages[2]["role"] == "tool"

    def test_missing_result_inserted_right_after_call(self):
        agent, llm, _ = _make_agent()
        llm.messages = [{"role": "user", "content": "u"}, self._call("a"), {"role": "assistant", "content": "next"}, self._call("b"), self._res("b")]
        agent._sanitize_tool_messages()
        roles = [(m["role"], m.get("tool_call_id")) for m in llm.messages]
        assert roles == [("user", None), ("assistant", None), ("tool", "a"), ("assistant", None), ("assistant", None), ("tool", "b")], roles

    def test_result_out_of_order_is_moved(self):
        agent, llm, _ = _make_agent()
        # a 的 result 被夹在别的消息后面
        llm.messages = [self._call("a"), {"role": "user", "content": "插话"}, self._res("a")]
        agent._sanitize_tool_messages()
        assert [m["role"] for m in llm.messages] == ["assistant", "tool", "user"]
        assert llm.messages[1]["tool_call_id"] == "a"

    def test_orphan_result_removed_and_order_kept(self):
        agent, llm, _ = _make_agent()
        llm.messages = [self._res("zzz"), self._call("a"), self._res("a")]
        agent._sanitize_tool_messages()
        assert [m.get("tool_call_id") for m in llm.messages if m["role"] == "tool"] == ["a"]

    def test_multi_call_results_follow_call_order(self):
        agent, llm, _ = _make_agent()
        llm.messages = [self._call("a"), self._call("b"), self._res("b"), self._res("a")]
        agent._sanitize_tool_messages()
        seq = [(m["role"], m.get("tool_call_id")) for m in llm.messages if m["role"] != "user"]
        assert seq == [("assistant", None), ("tool", "a"), ("assistant", None), ("tool", "b")], seq
