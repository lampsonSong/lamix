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
