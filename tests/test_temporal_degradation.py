"""Temporal 是可选依赖：缺失或启动失败都不能拖垮 daemon。

历史事故（2026-12-15）：temporalio 没装进当前解释器 → PlatformManager.run() 里
直接 ImportError → daemon 启动即死 → watchdog 每 20 秒重启一次 → 飞书彻底不回复。
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))


class _FakeBackgroundMgr:
    temporal = None
    temporal_loop = None


def _make_pm():
    from src.platforms.manager import PlatformManager

    with patch("src.platforms.manager.get_session_manager") as mock_sm:
        with patch("src.platforms.manager.BackgroundTaskManager") as mock_btm:
            mock_sm.return_value = Mock()
            btm = Mock()
            btm.instance.return_value = btm
            mock_btm.return_value = btm
            pm = PlatformManager({"temporal": {"enabled": True}})
    pm._background_mgr = _FakeBackgroundMgr()
    return pm


def test_missing_temporalio_degrades_instead_of_crashing():
    pm = _make_pm()
    # sys.modules[name] = None → import 时抛 ImportError
    with patch.dict(sys.modules, {"src.durable.runtime": None}):
        asyncio.run(pm._start_temporal({"enabled": True}))
    assert pm._background_mgr.temporal is None


def test_temporal_runtime_failure_degrades_instead_of_crashing():
    class _Boom:
        def __init__(self, config):
            raise RuntimeError("temporal server down")

    stub = types.ModuleType("src.durable.runtime")
    stub.TemporalRuntime = _Boom

    pm = _make_pm()
    with patch.dict(sys.modules, {"src.durable.runtime": stub}):
        asyncio.run(pm._start_temporal({"enabled": True}))
    assert pm._background_mgr.temporal is None
