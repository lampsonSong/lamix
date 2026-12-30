"""Temporal 后台任务的 decide 也要把 fallback 模型池交给 Agent（回归测试）。

事故（2026-12-30）：GLM 周限额后，bg_182927_* 两条后台任务第一轮 decide 就以
「所有模型（含 fallback）均调用失败」结束——因为 durable 的 decide 只建了主模型
（Agent(llm, adapter)），Agent.fallback_models 为空，主模型限流即整条链失败，
而交互会话那条路径（session.py build_llm_clients → fallback_models=…）是好的。
"""
from __future__ import annotations

import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))


def _fake_llm(model="primary"):
    return SimpleNamespace(messages=None, model=model)


def _fake_adapter():
    return SimpleNamespace(parse_response=lambda resp: SimpleNamespace(tool_calls=[], content="ok"))


def test_decide_passes_fallback_models(monkeypatch):
    from src.durable import activities as A

    captured = {}

    class FakeAgent:
        def __init__(self, llm, adapter=None, fallback_models=None):
            captured["fallback_models"] = fallback_models
            self.llm = llm
            self.adapter = adapter

        def _chat_with_fallback(self, tools=None):
            msg = SimpleNamespace(model_dump=lambda exclude_none=True: {"role": "assistant", "content": "ok"})
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    def fake_build_llm_clients(config, channel="cli"):
        return (_fake_llm("primary"), _fake_adapter(), "primary", 1000,
                {"primary": {"llm": _fake_llm("primary"), "adapter": _fake_adapter()},
                 "MiniMax-M4": {"llm": _fake_llm("MiniMax-M4"), "adapter": _fake_adapter()}})

    monkeypatch.setattr(A, "_heartbeat_pulse", lambda details=None: nullcontext())
    monkeypatch.setattr(A, "_schemas", lambda final=False: None)
    monkeypatch.setattr("src.core.config.load_config", lambda: {})
    monkeypatch.setattr("src.core.session.build_llm_clients", fake_build_llm_clients)
    monkeypatch.setattr("src.core.agent.Agent", FakeAgent)

    out = A.decide({"channel": "feishu", "messages": [{"role": "user", "content": "hi"}]})

    assert out["content"] == "ok"
    fb = captured["fallback_models"]
    assert len(fb) == 1, "decide 必须把 models[] 里的 fallback 模型交给 Agent（主模型限流/超时要能顺延）"
    assert fb[0][0].model == "MiniMax-M4"
