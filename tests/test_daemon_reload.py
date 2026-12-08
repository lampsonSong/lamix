"""daemon_reload._reload_feishu_adapter 热重载测试：旧 WS 线程必须真正停下再起新 adapter。

背景（2026-12-01）：旧实现只标记 _stopped 不停事件循环；若旧连接已死（SDK 内部重连失败，
线程仍阻塞在 Client.start()），新 adapter 的 run_until_complete 会撞上
"This event loop is already running"，热重载形同虚设。
"""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class _FakeOldAdapter:
    """模拟旧 adapter：WS 线程阻塞在 start()，直到 _stop_ws_loop() 被调用才退出"""

    def __init__(self):
        self._stopped = False
        self._ws_retry_stop = threading.Event()
        self._stop_called = threading.Event()
        self._ws_thread = threading.Thread(target=self._run, daemon=True)
        self._ws_thread.start()

    def _run(self):
        # 阻塞等待"事件循环被停"
        self._stop_called.wait(timeout=5)

    def _stop_ws_loop(self):
        self._stop_called.set()


class _FakeNewAdapter:
    created = []

    def __init__(self, cfg):
        self.cfg = cfg
        self.session_manager = None
        self.started = False
        _FakeNewAdapter.created.append(self)

    def start(self):
        self.started = True


def _make_pm(adapters=None):
    """带 register 的 PlatformManager 替身"""
    pm = SimpleNamespace(_adapters=adapters if adapters is not None else {})
    pm.register = lambda a: pm._adapters.__setitem__(a.platform if hasattr(a, "platform") else "feishu", a)
    return pm


@pytest.fixture
def patched(monkeypatch):
    import src.daemon_reload as dr
    import src.platforms.adapters.feishu as feishu_mod

    _FakeNewAdapter.created.clear()
    monkeypatch.setattr(feishu_mod, "FeishuAdapter", _FakeNewAdapter)
    monkeypatch.setattr(dr, "get_session_manager", lambda cfg: SimpleNamespace(name="mgr"))
    return dr


def test_reload_stops_old_ws_thread_before_starting_new(patched):
    old = _FakeOldAdapter()
    pm = _make_pm({"feishu": old})
    cfg = {"feishu": {"app_id": "cli_new", "app_secret": "new_secret"}}

    patched._reload_feishu_adapter(pm, cfg)

    # 旧 adapter：标记 stopped、停止事件置位、WS 线程已退出、从 manager 移除
    assert old._stopped is True
    assert old._ws_retry_stop.is_set()
    assert old._stop_called.is_set()
    assert not old._ws_thread.is_alive()

    # 新 adapter：用新凭证创建、绑定 session_manager、已启动、替换注册到 manager
    assert len(_FakeNewAdapter.created) == 1
    new = _FakeNewAdapter.created[0]
    assert new.cfg == {"app_id": "cli_new", "app_secret": "new_secret"}
    assert new.session_manager is not None
    assert new.started is True
    assert pm._adapters["feishu"] is new


def test_reload_without_old_adapter_just_creates_new(patched):
    pm = _make_pm()
    cfg = {"feishu": {"app_id": "cli_x", "app_secret": "s"}}

    patched._reload_feishu_adapter(pm, cfg)

    assert len(_FakeNewAdapter.created) == 1
    assert _FakeNewAdapter.created[0].started is True


def test_reload_skips_when_new_config_has_no_credentials(patched):
    old = _FakeOldAdapter()
    pm = _make_pm({"feishu": old})
    try:
        patched._reload_feishu_adapter(pm, {"feishu": {"app_id": "", "app_secret": ""}})
        assert _FakeNewAdapter.created == []
        assert "feishu" not in pm._adapters
        assert not old._ws_thread.is_alive()
    finally:
        old._stop_called.set()


def test_stop_old_ws_tolerates_adapter_without_ws_thread(patched):
    """从未 start() 过的 adapter（无 _ws_thread）不应抛异常"""
    old = SimpleNamespace(_ws_retry_stop=threading.Event(), _stop_ws_loop=lambda: None,
                          _ws_thread=None)
    patched._stop_old_feishu_ws(old)  # 不抛即通过


# ── _reload_llm_clients：热重载不能丢对话历史、不能跨 session 共享客户端 ──────────────
# 背景（2026-12-08 10:47）：config.yaml 改动触发热重载，旧实现把同一个新 LLMClient 赋给所有
# session 并重置 messages=[system]，正在跑的工具回合随后追加的 tool 结果成了孤立消息被删，
# 发给模型的 messages 只剩 system → MiniMax 400 chat content is empty (2013) / GLM 400
# messages 参数非法 → 所有模型 fatal →「所有模型（含 fallback）均调用失败」。

class _FakeLLM:
    """与 LLMClient 在 set_system_context / migrate_from 上语义一致的替身（不建 OpenAI 客户端）"""

    def __init__(self, model, channel="feishu"):
        self.model = model
        self.channel = channel
        self.messages = []

    def set_system_context(self):
        self.messages = [{"role": "system", "content": f"system:{self.model}"}]

    def migrate_from(self, source):
        history = [m for m in source.messages if m.get("role") != "system"]
        if self.messages and self.messages[0].get("role") == "system":
            self.messages = [self.messages[0]] + history
        else:
            self.messages = list(source.messages)


class _FakeAgent:
    """只借用真实 Agent.switch_llm / _clear_fallback_cache，其余不带"""

    def __init__(self, llm, fallback_models=None):
        self.llm = llm
        self.adapter = ("adapter", llm.model)
        self.fallback_models = fallback_models or []
        self._fallback_cache_model = "MiniMax-OLD"
        self._fallback_cache_llm = llm
        self._fallback_cache_adapter = None
        self._fallback_cache_until = 1e12

    switch_llm = None  # 在测试里绑定真实实现
    _clear_fallback_cache = None


def _bind_real_agent_methods():
    from src.core.agent import Agent

    _FakeAgent.switch_llm = Agent.switch_llm
    _FakeAgent._clear_fallback_cache = Agent._clear_fallback_cache


def _fake_build_llm_clients(config, channel="cli"):
    """每次调用返回一套全新对象，记录 channel；主模型名取自 config 以便断言"""
    name = config["llm"].get("name")
    primary = _FakeLLM(name, channel)
    fb = _FakeLLM(config["models"][0]["name"], channel)
    clients = {
        name: {"llm": primary, "adapter": ("adapter", name), "context_window": 4096},
        fb.model: {"llm": fb, "adapter": ("adapter", fb.model), "context_window": 4096},
    }
    return primary, clients[name]["adapter"], name, 4096, clients


@pytest.fixture
def reload_env(monkeypatch):
    import src.core.session as session_mod

    _bind_real_agent_methods()
    calls = []
    real = _fake_build_llm_clients

    def build(config, channel="cli"):
        calls.append(channel)
        return real(config, channel)

    monkeypatch.setattr(session_mod, "build_llm_clients", build)
    monkeypatch.setattr(session_mod, "_build_compaction_config",
                        lambda config, model_context_window: ("compaction", model_context_window))
    return calls


def _make_session(sid, channel):
    """模拟一个正跑到一半的会话：system + user + assistant(tool_calls)，tool 结果还没追加"""
    old = _FakeLLM("glm-OLD", channel)
    old.set_system_context()
    old.messages.append({"role": "user", "content": f"hello-{sid}"})
    old.messages.append({"role": "assistant", "content": None,
                         "tool_calls": [{"id": f"call_{sid}", "type": "function",
                                         "function": {"name": "shell", "arguments": "{}"}}]})
    agent = _FakeAgent(old, fallback_models=[(_FakeLLM("fb-OLD"), None)])
    return SimpleNamespace(session_id=sid, agent=agent, llm_clients={}, _current_model_name="glm-OLD",
                           channel=channel)


def test_reload_llm_clients_keeps_history_and_builds_per_session(reload_env):
    import threading

    import src.daemon_reload as dr

    s1 = _make_session("s1", "feishu")
    s2 = _make_session("s2", "feishu")
    mgr = SimpleNamespace(_lock=threading.Lock(), _sessions={"s1": s1, "s2": s2}, _cli_session=None)
    cfg = {"llm": {"name": "glm-NEW"}, "models": [{"name": "MiniMax-NEW"}]}

    dr._reload_llm_clients(mgr, cfg)

    # 每个 session 单独 build 一套，且沿用各自 channel（不再统一成 cli）
    assert reload_env == ["feishu", "feishu"]

    for s, other in ((s1, s2), (s2, s1)):
        msgs = s.agent.llm.messages
        # system prompt 已按新模型重建
        assert msgs[0] == {"role": "system", "content": "system:glm-NEW"}
        # 对话历史完整迁移：user + assistant(tool_calls) 都在
        assert [m["role"] for m in msgs[1:]] == ["user", "assistant"]
        assert msgs[1]["content"] == f"hello-{s.session_id}"
        assert msgs[2]["tool_calls"][0]["id"] == f"call_{s.session_id}"
        # 跨 session 不共享同一个客户端对象
        assert s.agent.llm is not other.agent.llm
        assert s.agent.llm is not s.agent.fallback_models[0][0]
        assert s.llm_clients["glm-NEW"]["llm"] is s.agent.llm
        assert s._current_model_name == "glm-NEW"
        # fallback 池与 compaction 配置换成新的，旧 fallback 缓存清掉
        assert [m.model for m, _ in s.agent.fallback_models] == ["MiniMax-NEW"]
        assert s.agent._fallback_cache_model == ""
        assert s.agent._fallback_cache_llm is None
        assert s.agent._compaction_config == ("compaction", 4096)
        assert s.agent.adapter == ("adapter", "glm-NEW")

    # 事故复现：热重载后，正在跑的工具回合追加 tool 结果 —— 不再是孤立消息
    s1.agent.llm.messages.append({"role": "tool", "tool_call_id": "call_s1", "content": "ok"})
    ids = {tc["id"] for m in s1.agent.llm.messages
           for tc in (m.get("tool_calls") or [])}
    assert "call_s1" in ids
    # 发给模型的 messages 不可能只剩 system
    assert sum(1 for m in s1.agent.llm.messages if m.get("role") != "system") >= 3


def test_reload_llm_clients_failure_in_one_session_does_not_break_others(reload_env):
    import threading

    import src.daemon_reload as dr

    good = _make_session("good", "feishu")
    bad = _make_session("bad", "feishu")
    bad.agent = None  # 触发该 session 的重建异常
    mgr = SimpleNamespace(_lock=threading.Lock(), _sessions={"bad": bad, "good": good}, _cli_session=None)

    dr._reload_llm_clients(mgr, {"llm": {"name": "glm-NEW"}, "models": [{"name": "MiniMax-NEW"}]})

    assert good.agent.llm.model == "glm-NEW"
    assert [m["role"] for m in good.agent.llm.messages[1:]] == ["user", "assistant"]
    assert bad._current_model_name == "glm-OLD"  # 失败的 session 保持原状
