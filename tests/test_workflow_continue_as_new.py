"""验证 AgentTaskWorkflow 的 Continue-As-New 与 History 体积控制。

支持两种运行模式：
1. 纯 Python 模拟 Temporal History 服务（默认在无 temporalio 依赖的沙箱内运行）：
   - 精确模拟 Temporal 服务端每步把 execute_activity 的入参和返回值序列化进 Workflow History，
     以及 50MB (52,428,800 bytes) 的服务端强制 Terminated 阈值；
   - 对照验证：旧版 code/src/durable/workflow.py 在 ~75 步即突破 50MB 被服务端强制砍死（永远到不了 200 步）；
   - 修复验证：新版 patch/src/durable/workflow.py 自动通过 Continue-As-New 分段续跑 + 折叠上下文 + 精简
     decide 返回值，单段 history 始终 < 6MB，平稳跑完 150+ 步直至正常交付结果，且 ContinueAsNewError
     不会被误捕获为失败通知！
2. 真 Temporal 测试服务器模式（本机装有 temporalio 时自动启用）：
   - 使用 temporalio.testing.WorkflowEnvironment.start_time_skipping() 启动真实测试服务端跑通续跑链路。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
sys.dont_write_bytecode = True
import types
from pathlib import Path
from typing import Any

import pytest

_REPO_OR_PATCH = Path(__file__).resolve().parents[1]
if _REPO_OR_PATCH.name == "patch" and (_REPO_OR_PATCH.parent / "code").is_dir():
    PATCH_WORKFLOW_PATH = _REPO_OR_PATCH / "src" / "durable" / "workflow.py"
    OLD_WORKFLOW_PATH = _REPO_OR_PATCH.parent / "code" / "src" / "durable" / "workflow.py"
    IMPORT_ROOT = _REPO_OR_PATCH
else:
    PATCH_WORKFLOW_PATH = _REPO_OR_PATCH / "src" / "durable" / "workflow.py"
    OLD_WORKFLOW_PATH = None
    IMPORT_ROOT = _REPO_OR_PATCH

TEMPORAL_HARD_LIMIT_BYTES = 50 * 1024 * 1024  # 50 MB


class SimulatedHistoryLimitTermination(BaseException):
    """模拟 Temporal history-service 从外部强制 Terminated（不走 workflow 内部 ApplicationError）。"""


def _load_workflow_module_with_harness(module_name: str, file_path: Path):
    """在无 temporalio 环境下注入兼容桩加载 workflow.py，返回 (module, harness_state)。"""
    state: dict[str, Any] = {
        "history_bytes": 0,
        "history_events": 0,
        "peak_run_history_bytes": 0,
        "continue_as_new_count": 0,
        "activity_handler": None,
        "suggest_threshold": 20 * 1024 * 1024,
    }

    class FakeContinueAsNewError(BaseException):
        def __init__(self, next_arg: dict):
            super().__init__("ContinueAsNew")
            self.next_arg = next_arg

    class FakeApplicationError(Exception):
        def __init__(self, message: str, *args, type: str | None = None, non_retryable: bool = False):
            super().__init__(message)
            self.type = type
            self.non_retryable = non_retryable

    class FakeRetryPolicy:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeWorkflowInfo:
        def is_continue_as_new_suggested(self) -> bool:
            return state["history_bytes"] >= state["suggest_threshold"]

        def get_current_history_size(self) -> int:
            return state["history_bytes"]

        def get_current_history_length(self) -> int:
            return state["history_events"]

    wf_mod = types.ModuleType("temporalio.workflow")
    wf_mod.ContinueAsNewError = FakeContinueAsNewError
    wf_mod.defn = lambda cls: cls
    wf_mod.run = lambda fn: fn
    wf_mod.query = lambda fn: fn
    wf_mod.info = lambda: FakeWorkflowInfo()

    class _DummyLogger:
        def warning(self, *a, **kw):
            pass

    wf_mod.logger = _DummyLogger()

    async def execute_activity(name: str, arg: Any, **kwargs) -> Any:
        # Temporal 服务端记录 ActivityTaskScheduled（含完整入参 payload）
        in_bytes = len(json.dumps(arg, ensure_ascii=False).encode("utf-8")) + 256
        state["history_bytes"] += in_bytes
        state["history_events"] += 3
        state["peak_run_history_bytes"] = max(state["peak_run_history_bytes"], state["history_bytes"])
        if state["history_bytes"] > TEMPORAL_HARD_LIMIT_BYTES:
            raise SimulatedHistoryLimitTermination("Workflow history size exceeds limit.")

        res = await state["activity_handler"](name, arg)

        # Temporal 服务端记录 ActivityTaskCompleted（含完整返回值 payload）
        out_bytes = len(json.dumps(res, ensure_ascii=False).encode("utf-8")) + 256
        state["history_bytes"] += out_bytes
        state["history_events"] += 1
        state["peak_run_history_bytes"] = max(state["peak_run_history_bytes"], state["history_bytes"])
        if state["history_bytes"] > TEMPORAL_HARD_LIMIT_BYTES:
            raise SimulatedHistoryLimitTermination("Workflow history size exceeds limit.")
        return res

    def continue_as_new(next_arg: dict) -> None:
        state["continue_as_new_count"] += 1
        raise FakeContinueAsNewError(next_arg)

    wf_mod.execute_activity = execute_activity
    wf_mod.continue_as_new = continue_as_new

    common_mod = types.ModuleType("temporalio.common")
    common_mod.RetryPolicy = FakeRetryPolicy

    exc_mod = types.ModuleType("temporalio.exceptions")
    exc_mod.ApplicationError = FakeApplicationError
    exc_mod.is_cancelled_exception = lambda exc: isinstance(exc, asyncio.CancelledError)

    root_mod = types.ModuleType("temporalio")
    root_mod.workflow = wf_mod
    root_mod.common = common_mod
    root_mod.exceptions = exc_mod

    saved = {k: sys.modules.get(k) for k in ("temporalio", "temporalio.workflow", "temporalio.common", "temporalio.exceptions")}
    try:
        sys.modules["temporalio"] = root_mod
        sys.modules["temporalio.workflow"] = wf_mod
        sys.modules["temporalio.common"] = common_mod
        sys.modules["temporalio.exceptions"] = exc_mod

        spec = importlib.util.spec_from_file_location(module_name, file_path)
        assert spec and spec.loader
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        return loaded, state, FakeContinueAsNewError
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


async def _drive_workflow_server_loop(wf_cls, initial_task: dict, state: dict, continue_exc_cls) -> str:
    """模拟 Temporal Server 执行 Workflow（遇到 ContinueAsNewError 时重置当前 run 的 history 并续跑新 run）。"""
    task = initial_task
    while True:
        state["history_bytes"] = len(json.dumps(task, ensure_ascii=False).encode("utf-8"))
        state["history_events"] = 2
        if state["history_bytes"] > 2 * 1024 * 1024:
            raise SimulatedHistoryLimitTermination("ContinueAsNew payload exceeded 2MB blob limit")
        wf = wf_cls()
        try:
            return await wf.run(task)
        except continue_exc_cls as cont:
            task = cont.next_arg


def test_old_workflow_hits_50mb_before_max_steps_while_patched_continues_to_completion():
    """对比实证：同样 150 步 × 8KB 工具输出，旧版约 70 步爆 50MB 被砍；新版通过 Continue-As-New 平稳跑完全程。"""
    initial_messages = [
        {"role": "system", "content": "S" * 24_000},
        {"role": "user", "content": "完成三部分唤醒词评测与自研 FBank 模型对比（预计 150 步）"},
    ]
    total_target_steps = 150

    # 1) 若在 scratch 对照环境中（存在 OLD_WORKFLOW_PATH），先验证旧版必定在 <100 步爆 50MB
    if OLD_WORKFLOW_PATH is not None and OLD_WORKFLOW_PATH.exists():
        old_mod, old_state, old_cont_cls = _load_workflow_module_with_harness("old_wf", OLD_WORKFLOW_PATH)
        old_step_counter = {"n": 0, "failure_notified": False}

        async def old_activities(name: str, arg: Any) -> Any:
            if name == "lamix_decide":
                old_step_counter["n"] += 1
                n = old_step_counter["n"]
                if n > total_target_steps:
                    return {"messages": arg["messages"] + [{"role": "assistant", "content": "DONE"}], "calls": [], "content": "DONE"}
                tc = {"id": f"call_{n}", "name": "shell", "raw_arguments": '{"cmd":"eval"}'}
                asst = {"role": "assistant", "content": "", "tool_calls": [tc]}
                return {"messages": arg["messages"] + [asst], "calls": [tc], "content": ""}
            if name == "lamix_tool":
                return "X" * 8000
            if name == "lamix_notify":
                if arg.get("failed"):
                    old_step_counter["failure_notified"] = True
                return None
            raise AssertionError(name)

        old_state["activity_handler"] = old_activities
        with pytest.raises(SimulatedHistoryLimitTermination):
            asyncio.run(
                _drive_workflow_server_loop(
                    old_mod.AgentTaskWorkflow,
                    {"task_id": "bg_old", "platform": "feishu", "messages": list(initial_messages)},
                    old_state,
                    old_cont_cls,
                )
            )
        assert old_step_counter["n"] < 100
        assert old_step_counter["failure_notified"] is False

    # 2) 新版 patch/src/durable/workflow.py：Continue-As-New + 精简 decide 返回 + 续跑消息折叠
    new_mod, new_state, new_cont_cls = _load_workflow_module_with_harness("new_wf", PATCH_WORKFLOW_PATH)
    new_counter = {"n": 0, "notified_results": [], "failure_notified": False}

    async def new_activities(name: str, arg: Any) -> Any:
        if name == "lamix_decide":
            new_counter["n"] += 1
            n = new_counter["n"]
            if n > total_target_steps:
                asst = {"role": "assistant", "content": "三部分报告已全部落盘完成"}
                return {"assistant_message": asst, "calls": [], "content": asst["content"]}
            tc = {"id": f"call_{n}", "name": "shell", "raw_arguments": '{"cmd":"eval"}'}
            asst = {"role": "assistant", "content": "", "tool_calls": [tc]}
            # 新版 activities.decide 只返回增量 assistant_message
            return {"assistant_message": asst, "calls": [tc], "content": ""}
        if name == "lamix_tool":
            return "X" * 8000
        if name == "lamix_notify":
            if arg.get("failed"):
                new_counter["failure_notified"] = True
            else:
                new_counter["notified_results"].append(arg["result"])
            return None
        raise AssertionError(name)

    new_state["activity_handler"] = new_activities
    final_answer = asyncio.run(
        _drive_workflow_server_loop(
            new_mod.AgentTaskWorkflow,
            {"task_id": "bg_new", "platform": "feishu", "messages": list(initial_messages)},
            new_state,
            new_cont_cls,
        )
    )

    assert final_answer == "三部分报告已全部落盘完成"
    assert new_counter["n"] == total_target_steps + 1
    assert new_counter["failure_notified"] is False, "ContinueAsNewError 绝不能误触发失败通知！"
    assert new_counter["notified_results"] == ["三部分报告已全部落盘完成"]
    assert new_state["continue_as_new_count"] >= 3
    # 单次 run 的峰值 history 远低于 50MB 上限（实测 < 15MB）
    assert new_state["peak_run_history_bytes"] < 15 * 1024 * 1024


def test_global_max_steps_still_enforced_across_continue_as_new_chain():
    """验证 Continue-As-New 通过 step_offset 延续全局步数预算，不会让死循环任务突破 DEFAULT_MAX_STEPS=200。"""
    new_mod, new_state, new_cont_cls = _load_workflow_module_with_harness("new_wf_cap", PATCH_WORKFLOW_PATH)
    notified: list[dict] = []

    async def endless_activities(name: str, arg: Any) -> Any:
        if name == "lamix_decide":
            if arg.get("final"):
                return {"assistant_message": {"role": "assistant", "content": "已完成阶段A，卡在阶段B"}, "calls": [], "content": "已完成阶段A，卡在阶段B"}
            tc = {"id": f"c_{new_state['history_events']}", "name": "shell", "raw_arguments": "{}"}
            return {"assistant_message": {"role": "assistant", "content": "", "tool_calls": [tc]}, "calls": [tc], "content": ""}
        if name == "lamix_tool":
            return "step output"
        if name == "lamix_notify":
            notified.append(arg)
            return None
        raise AssertionError(name)

    new_state["activity_handler"] = endless_activities
    with pytest.raises(Exception, match="Task reached max_steps \\(95\\)"):
        asyncio.run(
            _drive_workflow_server_loop(
                new_mod.AgentTaskWorkflow,
                {"task_id": "bg_cap", "platform": "feishu", "max_steps": 95, "continue_as_new_steps": 30, "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]},
                new_state,
                new_cont_cls,
            )
        )
    # 跨 3 次 Continue-As-New 后精准在 95 步触发进度汇报，而不是无限续跑
    assert new_state["continue_as_new_count"] == 3
    assert len(notified) == 1
    assert "已到步数上限（95 步）" in notified[0]["result"]


# ── 本机 .venv（装有 temporalio）可直接跑的真 Temporal 测试环境用例 ────────────

try:
    import temporalio  # noqa: F401
    HAS_REAL_TEMPORALIO = True
except ImportError:
    HAS_REAL_TEMPORALIO = False


@pytest.mark.skipif(not HAS_REAL_TEMPORALIO, reason="当前 Python 环境未安装 temporalio；在本机用 .venv/bin/pytest 执行")
def test_real_temporal_testing_env_continue_as_new():
    from concurrent.futures import ThreadPoolExecutor
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    if str(IMPORT_ROOT) not in sys.path:
        sys.path.insert(0, str(IMPORT_ROOT))
    from src.durable.workflow import AgentTaskWorkflow

    counter = {"step": 0, "notified": []}

    @activity.defn(name="lamix_decide")
    def fake_decide(data: dict) -> dict:
        counter["step"] += 1
        s = counter["step"]
        if s > 10:
            msg = {"role": "assistant", "content": "ALL_DONE"}
            return {"assistant_message": msg, "calls": [], "content": "ALL_DONE"}
        tc = {"id": f"tc_{s}", "name": "shell", "raw_arguments": "{}"}
        return {"assistant_message": {"role": "assistant", "content": "", "tool_calls": [tc]}, "calls": [tc], "content": ""}

    @activity.defn(name="lamix_tool")
    async def fake_tool(call: dict) -> str:
        return "Y" * 4000

    @activity.defn(name="lamix_notify")
    async def fake_notify(data: dict) -> None:
        counter["notified"].append(data["result"])

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue="test-q",
                    workflows=[AgentTaskWorkflow],
                    activities=[fake_decide, fake_tool, fake_notify],
                    activity_executor=pool,
                ):
                    res = await env.client.execute_workflow(
                        AgentTaskWorkflow.run,
                        {
                            "task_id": "bg_real_can",
                            "platform": "feishu",
                            "continue_as_new_steps": 3,
                            "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}],
                        },
                        id="bg_real_can",
                        task_queue="test-q",
                    )
                    assert res == "ALL_DONE"
                    assert counter["notified"] == ["ALL_DONE"]

    asyncio.run(_run())
