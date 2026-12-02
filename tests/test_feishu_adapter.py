"""测试 FeishuAdapter - 飞书平台适配器"""
import pytest
from unittest.mock import Mock, MagicMock, patch, PropertyMock
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestMessageDeduplicator:
    """消息去重器测试"""

    def test_first_message_not_duplicate(self):
        """测试首次消息不是重复"""
        from src.platforms.adapters.feishu import MessageDeduplicator
        
        dedup = MessageDeduplicator()
        assert dedup.is_duplicate("msg1") is False

    def test_duplicate_message_detected(self):
        """测试重复消息被检测"""
        from src.platforms.adapters.feishu import MessageDeduplicator
        
        dedup = MessageDeduplicator()
        dedup.mark_processed("msg1")
        
        assert dedup.is_duplicate("msg1") is True
        assert dedup.is_duplicate("msg2") is False

    def test_ttl_expiration(self):
        """测试 TTL 过期"""
        from src.platforms.adapters.feishu import MessageDeduplicator
        
        # 使用极短的 TTL
        dedup = MessageDeduplicator(ttl_seconds=0)
        dedup.mark_processed("msg1")
        
        # 短暂等待后应该过期
        import time
        time.sleep(0.1)
        
        assert dedup.is_duplicate("msg1") is False

    def test_max_size_eviction(self):
        """测试容量上限驱逐"""
        from src.platforms.adapters.feishu import MessageDeduplicator
        
        dedup = MessageDeduplicator(max_size=3)
        
        # 添加 3 个消息
        for i in range(3):
            dedup.mark_processed(f"msg{i}")
        
        # 前 3 个应该都不重复
        for i in range(3):
            assert dedup.is_duplicate(f"msg{i}") is True
        
        # 添加第 4 个，最老的应该被驱逐
        dedup.mark_processed("msg3")
        assert dedup.is_duplicate("msg0") is False
        assert dedup.is_duplicate("msg3") is True


class TestFeishuAdapter:
    """FeishuAdapter 测试"""

    def test_init_requires_config(self):
        """测试初始化需要配置"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        config = {"app_id": "test_id", "app_secret": "test_secret"}
        adapter = FeishuAdapter(config)
        
        assert adapter.app_id == "test_id"
        assert adapter.app_secret == "test_secret"
        assert adapter._stopped is False

    def test_init_missing_app_id(self):
        """测试缺少 app_id 抛出异常"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        with pytest.raises(KeyError):
            FeishuAdapter({"app_secret": "test"})

    def test_init_missing_app_secret(self):
        """测试缺少 app_secret 抛出异常"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        with pytest.raises(KeyError):
            FeishuAdapter({"app_id": "test_id"})

    def test_platform_name(self):
        """测试平台名称"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        adapter = FeishuAdapter({"app_id": "id", "app_secret": "secret"})
        assert adapter.platform == "feishu"

    def test_stopped_flag(self):
        """测试停止标志"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        adapter = FeishuAdapter({"app_id": "id", "app_secret": "secret"})
        
        assert adapter._stopped is False
        adapter._stopped = True
        assert adapter._stopped is True

    def test_strip_think_tags(self):
        """测试移除 think 标签"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        adapter = FeishuAdapter({"app_id": "id", "app_secret": "secret"})
        
        # 测试标准格式
        text = "<think> some thought</think> result"
        assert adapter._strip_think_tags(text) == "result"
        
        # 测试多行格式
        text2 = "<think>\nthought\n</think> result2"
        assert adapter._strip_think_tags(text2) == "result2"
        
        # 测试无标签
        text3 = "plain text"
        assert adapter._strip_think_tags(text3) == "plain text"

    def test_should_use_card(self):
        """测试判断是否使用卡片"""
        from src.platforms.adapters.feishu import FeishuAdapter
        
        # 根据实际实现，检查的是表格分隔线格式
        assert FeishuAdapter._should_use_card("|---|") is True
        assert FeishuAdapter._should_use_card("| --- |") is True
        assert FeishuAdapter._should_use_card("| col1 | col2 |\n|---|") is True
        assert FeishuAdapter._should_use_card("plain text") is False
        assert FeishuAdapter._should_use_card("hello world") is False


class TestSendWithRetry:
    """_send_with_retry 重试逻辑测试：传输错误重试 / 业务错误不重试"""

    def _adapter(self):
        from src.platforms.adapters.feishu import FeishuAdapter
        # _send_with_retry 不依赖实例状态，绕过需要 config 的 __init__
        return object.__new__(FeishuAdapter)

    def test_transport_error_retries_then_none(self):
        """传输错误（ConnectionResetError）重试 max_retries 次后返回 None"""
        from unittest.mock import patch
        adapter = self._adapter()
        calls = []

        def flaky():
            calls.append(1)
            raise ConnectionResetError(54, "Connection reset by peer")

        with patch("src.platforms.adapters.feishu.time.sleep") as mock_sleep:
            result = adapter._send_with_retry(flaky, max_retries=2)  # 默认 base_interval=1.5

        assert result is None
        assert len(calls) == 3  # 1 次初始 + 2 次重试
        assert mock_sleep.call_count == 2
        # 指数退避：base_interval * 2^attempt → 1.5 * 2^0=1.5, 1.5 * 2^1=3.0
        assert [c.args[0] for c in mock_sleep.call_args_list] == [1.5, 3.0]

    def test_api_error_no_retry(self):
        """FeishuAPIError 业务错误立即抛出，不 sleep 不重试"""
        from unittest.mock import patch
        from src.feishu.client import FeishuAPIError
        adapter = self._adapter()
        calls = []

        def biz_error():
            calls.append(1)
            raise FeishuAPIError("feishu api error: code=230002 msg=Bot/User can NOT be out of the chat")

        with patch("src.platforms.adapters.feishu.time.sleep") as mock_sleep:
            with pytest.raises(FeishuAPIError):
                adapter._send_with_retry(biz_error, max_retries=2, base_interval=0)

        assert len(calls) == 1  # 只调用 1 次，未重试
        assert mock_sleep.call_count == 0

    def test_api_error_not_caught_by_oserror_branch(self):
        """FeishuAPIError 不是 OSError 子类（防止回归为可重试异常）"""
        from src.feishu.client import FeishuAPIError
        assert not issubclass(FeishuAPIError, OSError)
        assert issubclass(FeishuAPIError, RuntimeError)  # 兼容既有 except RuntimeError

    def test_success_passthrough(self):
        """正常返回原样透传，不 sleep"""
        from unittest.mock import patch
        adapter = self._adapter()

        with patch("src.platforms.adapters.feishu.time.sleep") as mock_sleep:
            result = adapter._send_with_retry(lambda: "msg_id_123")

        assert result == "msg_id_123"
        assert mock_sleep.call_count == 0


class TestCardAckDedup:
    """汇报卡片后的短确认回复去重（防"卡片+纯文本"双发，2026-10-25）"""

    def test_ack_reply_skipped_after_card(self):
        """发过卡片 + 短确认回复 → 应跳过自动推送"""
        from src.platforms.adapters.feishu import FeishuAdapter

        with patch("src.platforms.adapters.feishu.card_recently_sent", return_value=True):
            assert FeishuAdapter._is_card_ack_reply("已完成，详见上方卡片") is True
            assert FeishuAdapter._is_card_ack_reply("状态已发群") is True
            assert FeishuAdapter._is_card_ack_reply("汇报已发，等结果就行") is True

    def test_long_reply_not_skipped(self):
        """发过卡片但回复较长（真实内容）→ 照常推送"""
        from src.platforms.adapters.feishu import FeishuAdapter

        long_reply = "详见上方卡片。" + "补充说明" * 20
        with patch("src.platforms.adapters.feishu.card_recently_sent", return_value=True):
            assert FeishuAdapter._is_card_ack_reply(long_reply) is False

    def test_short_reply_without_pointer_not_skipped(self):
        """发过卡片但回复无指向语（如真问答收尾）→ 照常推送"""
        from src.platforms.adapters.feishu import FeishuAdapter

        with patch("src.platforms.adapters.feishu.card_recently_sent", return_value=True):
            assert FeishuAdapter._is_card_ack_reply("好的我知道了") is False

    def test_no_recent_card_not_skipped(self):
        """没发过卡片 → 永不跳过（纯问答轮不受影响）"""
        from src.platforms.adapters.feishu import FeishuAdapter

        with patch("src.platforms.adapters.feishu.card_recently_sent", return_value=False):
            assert FeishuAdapter._is_card_ack_reply("已发群") is False
            assert FeishuAdapter._is_card_ack_reply("详见上方卡片") is False


class TestCardSentMark:
    """client 侧卡片时间戳标记"""

    def test_mark_and_query(self):
        """标记后查询为 True，且窗口过期后为 False"""
        from src.feishu import client as feishu_client

        feishu_client.mark_card_sent()
        assert feishu_client.card_recently_sent(window_seconds=120.0) is True
        # 极小窗口 = 立即过期
        assert feishu_client.card_recently_sent(window_seconds=0.0) is False

    def test_default_not_sent(self):
        """从未发过卡片（默认时间戳 0）→ False"""
        import src.feishu.client as feishu_client

        old = feishu_client._last_card_sent_ts
        try:
            feishu_client._last_card_sent_ts = 0.0
            assert feishu_client.card_recently_sent() is False
        finally:
            feishu_client._last_card_sent_ts = old


class TestWsRunnerRetry:
    """WS 线程静默死亡修复（2026-12-01）：Client.start() 抛异常 → 指数退避重建，不再无声失联"""

    @staticmethod
    def _wait_until(pred, timeout: float = 3.0) -> bool:
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def _make(self, monkeypatch, *, fail_times: int, block_after: bool,
              retry_base: float = 0.02, dead_threshold: float = 0.1):
        """构造 adapter，lark.ws.Client 换成替身，退避/巡检常量缩到毫秒级"""
        import asyncio
        import threading
        import lark_oapi as lark
        import src.platforms.adapters.feishu as feishu_mod
        from src.platforms.adapters.feishu import FeishuAdapter

        class FakeWS:
            """替身 lark.ws.Client：前 fail_times 次 start() 抛异常，之后阻塞在 release 上"""

            release = threading.Event()
            total_calls = 0
            created = []

            def __init__(self, *a, **kw):
                self.calls = 0
                self._conn = None
                type(self).created.append(self)

            def start(self):
                self.calls += 1
                type(self).total_calls += 1
                t = type(self)
                if t.total_calls <= t.fail_times:
                    raise RuntimeError("1000040345: app_id or app_secret is invalid")
                if t.block_after:
                    # 消费后清掉，避免下一个实例立刻穿透
                    if t.release.wait():
                        t.release.clear()
                    raise RuntimeError("Event loop stopped before Future completed.")

        FakeWS.fail_times = fail_times
        FakeWS.block_after = block_after
        monkeypatch.setattr(lark.ws, "Client", FakeWS)
        monkeypatch.setattr(feishu_mod, "_WS_RETRY_BASE", retry_base)
        monkeypatch.setattr(feishu_mod, "_WS_RETRY_MAX", retry_base * 2)
        monkeypatch.setattr(feishu_mod, "_WS_WATCH_INTERVAL", 0.02)
        monkeypatch.setattr(feishu_mod, "_WS_DEAD_THRESHOLD", dead_threshold)
        adapter = FeishuAdapter({"app_id": "id", "app_secret": "secret"})
        return adapter, FakeWS, asyncio

    def test_retries_then_stops_when_marked_stopped(self, monkeypatch, caplog):
        """start() 一直抛异常 → 反复重建重试并打 ERROR；_stopped=True 后停止重试"""
        import logging
        caplog.set_level(logging.ERROR, logger="src.platforms.adapters.feishu")
        adapter, FakeWS, _ = self._make(monkeypatch, fail_times=10**9, block_after=False)

        adapter.start()
        try:
            assert self._wait_until(lambda: FakeWS.total_calls >= 3), "应有多次重试"
            assert "WebSocket 线程异常退出" in caplog.text
            assert "app_id or app_secret" in caplog.text
            adapter._stopped = True
            adapter._ws_thread.join(timeout=3)
            assert not adapter._ws_thread.is_alive()
            assert FakeWS.total_calls <= 4, "标记 stopped 后不应继续重建"
        finally:
            adapter._stopped = True
            adapter._ws_retry_stop.set()

    def test_recovers_after_transient_failure(self, monkeypatch):
        """首次失败、重试成功（start() 阻塞运行）→ _ws_client 指向重建后的实例"""
        adapter, FakeWS, _ = self._make(monkeypatch, fail_times=1, block_after=True)

        adapter.start()
        try:
            assert self._wait_until(lambda: len(FakeWS.created) >= 2), "失败后应重建 client"
            assert adapter._ws_client is FakeWS.created[1]
            assert adapter._ws_thread.is_alive()
        finally:
            FakeWS.release.set()  # 让阻塞中的 start() 返回异常，走正常停止路径
            adapter._stopped = True
            adapter._ws_retry_stop.set()
            adapter._ws_thread.join(timeout=3)

    def test_shutdown_interrupts_backoff_wait(self, monkeypatch):
        """退避等待中收到 shutdown → 线程立刻退出，不会等完整个退避时长"""
        adapter, FakeWS, asyncio = self._make(
            monkeypatch, fail_times=10**9, block_after=False, retry_base=10.0
        )

        adapter.start()
        try:
            assert self._wait_until(lambda: adapter._ws_in_backoff), "应进入退避等待"
            asyncio.run(adapter.shutdown(timeout=3))
            assert not adapter._ws_thread.is_alive()
        finally:
            adapter._stopped = True
            adapter._ws_retry_stop.set()

    def test_watchdog_forces_rebuild_when_no_conn(self, monkeypatch, caplog):
        """线程活着但 _conn 长期为 None → 巡检停掉事件循环 → _ws_runner 重建 client"""
        import logging
        from src.platforms.adapters.feishu import FeishuAdapter
        caplog.set_level(logging.ERROR, logger="src.platforms.adapters.feishu")
        adapter, FakeWS, _ = self._make(monkeypatch, fail_times=0, block_after=True)

        stop_calls = []

        def fake_stop_loop():
            stop_calls.append(1)
            if len(stop_calls) == 1:
                FakeWS.release.set()  # 模拟 loop.stop() 让阻塞的 start() 抛异常

        monkeypatch.setattr(FeishuAdapter, "_stop_ws_loop", staticmethod(fake_stop_loop))

        adapter.start()
        try:
            assert self._wait_until(lambda: len(FakeWS.created) >= 2), "巡检应触发重建"
            assert "强制重建连接" in caplog.text
            # 重建后的第二个实例阻塞运行，线程存活；fake 的后续 stop 不再 release，故不穿透
            import time
            time.sleep(0.15)
            assert len(FakeWS.created) == 2
            assert adapter._ws_client is FakeWS.created[1]
            assert adapter._ws_thread.is_alive()
        finally:
            adapter._stopped = True
            adapter._ws_retry_stop.set()
            FakeWS.release.set()
            adapter._ws_thread.join(timeout=3)
            adapter._ws_watch_thread.join(timeout=3)
