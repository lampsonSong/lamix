"""查 Temporal 里还在跑（RUNNING）的后台任务 id。

给 `lamix gateway stop / restart` 做守卫用：有任务在跑时重启 daemon，worker 只等
`graceful_shutdown_timeout`（5s）就取消活动，新 daemon 接手后撞 ToolSideEffectUncertain
（副作用不明的工具不重跑）→ 任务直接失败（2026-12-30 一次重启打断 10 分钟的调研任务）。

查询失败一律按「没有」处理：守卫不能把重启卡死；Temporal 没启用时也返回空。
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


async def _query(address: str, namespace: str, task_queue: str) -> list[str]:
    from temporalio.client import Client

    client = await Client.connect(address, namespace=namespace)
    ids: list[str] = []
    async for wf in client.list_workflows(f"ExecutionStatus='Running' AND TaskQueue='{task_queue}'"):
        ids.append(wf.id)
    return ids


def running_task_ids(config: dict | None = None, timeout: float = 5.0) -> list[str]:
    """RUNNING 的后台任务 id 列表；未启用 / 连不上 / 查询报错 → []。"""
    if config is None:
        from src.core.config import load_config

        config = load_config()
    cfg = (config or {}).get("temporal") or {}
    if not cfg.get("enabled"):
        return []
    try:
        return asyncio.run(
            asyncio.wait_for(
                _query(cfg.get("address", "localhost:7233"),
                       cfg.get("namespace", "default"),
                       cfg.get("task_queue", "lamix-background")),
                timeout,
            )
        )
    except Exception as e:  # noqa: BLE001 - 守卫语义：查不到就当没有
        logger.warning(f"[durable] 查询运行中的后台任务失败（视为没有）: {e}")
        return []
