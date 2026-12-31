"""纯 Python 单测（零 Temporal 依赖）：覆盖 GoalStore、DoD 机器检查、交付闸门、GoalReconciler 状态机/退避/熔断、
看板被杀任务可见性与 TaskScheduler 睡眠/重启过期补触发。
"""

from __future__ import annotations

import json
import shutil
import sys
sys.dont_write_bytecode = True
import tempfile
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

# 自动适配两种目录形态：
# ① scratch/patch/tests/ 独立验证：在系统临时目录将只读 code/src 与补丁 patch/src 合成为完整树（不碰 code/、不污染 scratch 根目录）
# ② 合入 ~/workspace/lamix/tests/ 后直跑：直接测试合入后的仓库根目录
_REPO_OR_PATCH = Path(__file__).resolve().parents[1]
_MERGED_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
if _REPO_OR_PATCH.name == "patch" and (_REPO_OR_PATCH.parent / "code").is_dir():
    _MERGED_TMPDIR = tempfile.TemporaryDirectory(prefix="lamix_goal_verify_")
    _MERGED_ROOT = Path(_MERGED_TMPDIR.name)
    shutil.copytree(_REPO_OR_PATCH.parent / "code" / "src", _MERGED_ROOT / "src", dirs_exist_ok=True)
    shutil.copytree(_REPO_OR_PATCH / "src", _MERGED_ROOT / "src", dirs_exist_ok=True)
    sys.path = [p for p in sys.path if "workspace/lamix" not in p]
    sys.path.insert(0, str(_MERGED_ROOT))
    ACTIVE_SRC_ROOT = _MERGED_ROOT
else:
    ACTIVE_SRC_ROOT = _REPO_OR_PATCH
    if str(ACTIVE_SRC_ROOT) not in sys.path:
        sys.path.insert(0, str(ACTIVE_SRC_ROOT))

# scratch 只读快照未包含 src/board/activity.py 时注入最小桩；在完整 lamix 仓库中直接用真模块
if not (ACTIVE_SRC_ROOT / "src" / "board" / "activity.py").exists():
    _act_stub = types.ModuleType("src.board.activity")
    _act_stub.lamix_dir = lambda: Path.home() / ".lamix"
    _act_stub.read_snapshot = lambda max_age=90: None
    _act_stub.tool_text = lambda name, args: f"{name}({args})"
    sys.modules["src.board.activity"] = _act_stub

from src.board.state import _should_display_closed_bg
from src.core.goal_reconciler import GoalReconciler, ProbeStatus, compute_backoff_seconds
from src.core.goals import (
    ATTEMPT_COMPLETED,
    ATTEMPT_COMPLETED_WITHOUT_DOD,
    ATTEMPT_RUNNING,
    ATTEMPT_TERMINATED,
    GOAL_BLOCKED,
    GOAL_DONE,
    GOAL_OPEN,
    GOAL_RETRYING,
    GOAL_RUNNING,
    KIND_TEMPORAL,
    GoalStore,
    evaluate_dod,
    format_goals_report,
    normalize_failure_reason,
)
from src.core.task_scheduler.scheduler import TaskScheduler
from src.core.task_scheduler.triggers import TaskConfig, TaskType

TZ = timezone(timedelta(hours=8))


class FakeProber:
    def __init__(self) -> None:
        self.states: dict[str, ProbeStatus] = {}

    def set_state(self, task_id: str, status: str, reason: str = "") -> None:
        self.states[task_id] = ProbeStatus(status=status, reason=reason)

    def probe(self, attempt: dict[str, Any], now: datetime) -> ProbeStatus:
        tid = attempt["task_id"]
        return self.states.get(tid, ProbeStatus(status=ATTEMPT_RUNNING))


class FakeDispatcher:
    def __init__(self, prober: FakeProber) -> None:
        self.prober = prober
        self.calls: list[dict[str, Any]] = []
        self._seq = 0

    def dispatch(self, goal: dict[str, Any], prompt: str, description: str, slot: str) -> dict[str, Any]:
        self._seq += 1
        tid = f"bg_retry_{self._seq:02d}"
        self.calls.append({
            "task_id": tid,
            "goal_id": goal["goal_id"],
            "prompt": prompt,
            "description": description,
            "slot": slot,
        })
        self.prober.set_state(tid, ATTEMPT_RUNNING)
        return {"task_id": tid, "kind": KIND_TEMPORAL, "slot": slot}


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, str]] = []

    def notify(self, goal: dict[str, Any], text: str, level: str = "info") -> None:
        self.messages.append((goal["goal_id"], level, text))


# ── 1. 复现并验证昨晚真实事故：外部 Terminated + 交付闸门拦截「未完成」报告 + 窄任务重提闭环 ──


def test_last_night_failure_case_end_to_end(tmp_path: Path):
    store = GoalStore(tmp_path / "goals.json")
    prober = FakeProber()
    dispatcher = FakeDispatcher(prober)
    notifier = FakeNotifier()
    reconciler = GoalReconciler(store=store, prober=prober, dispatcher=dispatcher, notifier=notifier)

    t0 = datetime(2026, 12, 30, 20, 5, 0, tzinfo=TZ)
    sec12_json = tmp_path / "1231_sec1_2_metrics.json"
    sec3_json = tmp_path / "1231_sec3_fbank_metrics.json"
    report_html = tmp_path / "wakeword_compare_20261231.html"

    dod = {
        "mode": "all",
        "checks": [
            {
                "id": "sec1_2_metrics",
                "type": "json_assertion",
                "path": str(sec12_json),
                "rules": [
                    {"key_path": "xiaopai.recall", "op": ">=", "value": 0.0},
                    {"key_path": "xiaozhi.xiaopai_x2.recall", "op": ">=", "value": 0.0},
                ],
            },
            {
                "id": "sec3_fbank_metrics",
                "type": "json_assertion",
                "path": str(sec3_json),
                "rules": [
                    {"key_path": "fbank_custom.recall", "op": ">=", "value": 0.0},
                    {"key_path": "stage", "op": "==", "value": "full_eval"},
                ],
            },
            {
                "id": "final_report_html",
                "type": "text_match",
                "path": str(report_html),
                "min_bytes": 50,
                "must_contain": ["小派", "xiaozhi", "FBank"],
                "must_not_contain": ["未完成", "待补", r"只到\s*smoke"],
            },
        ],
    }

    store.create_goal(
        title="三部分唤醒词对比报告",
        goal_id="goal_wakeword_1231",
        objective="出齐小派/小派小派、xiaozhi对比、自研FBank三部分实测数字并交付HTML报告",
        dod=dod,
        deliverable=True,
        deadline_at="2026-12-31T09:30:00+08:00",
        now=t0,
    )
    store.bind_task("goal_wakeword_1231", task_id="bg_200512_219b", slot="sec1_2", now=t0)
    store.bind_task("goal_wakeword_1231", task_id="bg_200512_9303", slot="sec3", now=t0)
    prober.set_state("bg_200512_219b", ATTEMPT_RUNNING)
    prober.set_state("bg_200512_9303", ATTEMPT_RUNNING)

    # 20:15 第1+2部分落盘，第3部分被 Temporal history-service 强制 Terminated！
    sec12_json.write_text(
        json.dumps({"xiaopai": {"recall": 0.88}, "xiaozhi": {"xiaopai_x2": {"recall": 0.93}}}),
        encoding="utf-8",
    )
    prober.set_state("bg_200512_219b", ATTEMPT_COMPLETED)
    prober.set_state(
        "bg_200512_9303",
        ATTEMPT_TERMINATED,
        reason="Workflow history size exceeds limit. (by history-service)",
    )

    # 20:27 对账器扫描：发现无在跑任务且 DoD 仅 1/3 通过 → 进入 retrying（退避 60s）并发告警通知
    t_kill = datetime(2026, 12, 30, 20, 27, 0, tzinfo=TZ)
    act1 = reconciler.reconcile_goal("goal_wakeword_1231", now=t_kill)
    assert act1.action == "schedule_retry"
    assert act1.new_status == GOAL_RETRYING
    assert any(level == "warn" for _, level, _ in notifier.messages)

    # 退避未到期（+30s）：不提前重提
    act_wait = reconciler.reconcile_goal("goal_wakeword_1231", now=t_kill + timedelta(seconds=30))
    assert act_wait.action == "noop"
    assert len(dispatcher.calls) == 0

    # 退避到期（+61s）：自动重提窄任务，且窄任务 prompt 明确跳过已完成的 sec1_2_metrics，只补缺口！
    act2 = reconciler.reconcile_goal("goal_wakeword_1231", now=t_kill + timedelta(seconds=61))
    assert act2.action == "resubmit"
    assert act2.new_status == GOAL_RUNNING
    assert len(dispatcher.calls) == 1
    retry_prompt = dispatcher.calls[0]["prompt"]
    assert "[已达标，禁止重跑覆盖] sec1_2_metrics" in retry_prompt
    assert "[待补齐缺口] sec3_fbank_metrics" in retry_prompt
    assert "[待补齐缺口] final_report_html" in retry_prompt

    # 验证交付闸门：假如某汇总任务试图写一份含「未完成 / 只到 smoke」的残缺 HTML 并调 complete_goal 交差
    sec3_json.write_text(json.dumps({"fbank_custom": {"recall": 0.75}, "stage": "smoke"}), encoding="utf-8")
    report_html.write_text(
        "<html><body><h1>唤醒词报告</h1><p>小派 0.88, xiaozhi 0.93, FBank: 未完成（只到 smoke）</p></body></html>",
        encoding="utf-8",
    )
    ok_fake, res_fake, g_after_fake = store.complete_goal("goal_wakeword_1231")
    assert ok_fake is False, "交付闸门必须拦截带『未完成/smoke』缺口的假完成！"
    assert g_after_fake["status"] != GOAL_DONE
    assert "sec3_fbank_metrics" in res_fake.unmet_ids
    assert "final_report_html" in res_fake.unmet_ids

    # 窄任务真正跑完 full_eval 并写出无缺口 HTML 报告 → 对账器自动验收置为 done 并通知伙伴
    sec3_json.write_text(json.dumps({"fbank_custom": {"recall": 0.91}, "stage": "full_eval"}), encoding="utf-8")
    report_html.write_text(
        "<html><body><h1>唤醒词完整对比报告</h1><p>小派: 0.88 | xiaozhi: 0.93 | FBank: 0.91</p></body></html>",
        encoding="utf-8",
    )
    prober.set_state(dispatcher.calls[0]["task_id"], ATTEMPT_COMPLETED)
    act3 = reconciler.reconcile_goal("goal_wakeword_1231", now=t_kill + timedelta(minutes=25))
    assert act3.action == "mark_done"
    assert act3.new_status == GOAL_DONE
    assert store.get_goal("goal_wakeword_1231")["status"] == GOAL_DONE
    assert any(level == "done" for _, level, _ in notifier.messages)


# ── 2. 同一失败原因连续 N 次（默认 2 次）熔断停止，绝不无限循环 ──────────────


def test_same_failure_reason_circuit_breaker_stops_infinite_loop(tmp_path: Path):
    store = GoalStore(tmp_path / "goals.json")
    prober = FakeProber()
    dispatcher = FakeDispatcher(prober)
    notifier = FakeNotifier()
    reconciler = GoalReconciler(store=store, prober=prober, dispatcher=dispatcher, notifier=notifier)

    t0 = datetime(2026, 12, 31, 1, 0, 0, tzinfo=TZ)
    target_file = tmp_path / "model.onnx"
    store.create_goal(
        title="训练 FBank 模型",
        goal_id="goal_same_err",
        dod={"mode": "all", "checks": [{"id": "onnx", "type": "file_exists", "path": str(target_file)}]},
        policy={"max_retries": 5, "max_same_reason_retries": 2, "base_backoff_sec": 60, "max_backoff_sec": 900},
        now=t0,
    )
    store.bind_task("goal_same_err", task_id="bg_001", now=t0)

    # 第 1 次失败（带动态 PID 与时间戳）
    prober.set_state("bg_001", ATTEMPT_TERMINATED, reason="Tool bg_001 already ran as pid 12345; ToolSideEffectUncertain")
    a1 = reconciler.reconcile_goal("goal_same_err", now=t0 + timedelta(seconds=10))
    assert a1.new_status == GOAL_RETRYING
    a2 = reconciler.reconcile_goal("goal_same_err", now=t0 + timedelta(seconds=75))
    assert a2.action == "resubmit"
    retry1_tid = a2.task_id
    assert retry1_tid is not None

    # 第 2 次失败：同样是 ToolSideEffectUncertain（哪怕 PID 不同，归一化签名相同！）
    prober.set_state(retry1_tid, ATTEMPT_TERMINATED, reason="Tool shell already ran as pid 98765; ToolSideEffectUncertain")
    a3 = reconciler.reconcile_goal("goal_same_err", now=t0 + timedelta(seconds=120))
    # 尽管 max_retries=5 还没用完，连续 2 次同因必须立即熔断转 blocked！
    assert a3.action == "escalate_blocked"
    assert a3.new_status == GOAL_BLOCKED
    g = store.get_goal("goal_same_err")
    assert g["status"] == GOAL_BLOCKED
    assert "同一原因连续失败 2 次" in g["blocker"]

    # 后续对账 tick 不得重复发送升级轰炸，也不得继续派发任务
    esc_count_before = sum(1 for _, lvl, _ in notifier.messages if lvl == "escalate")
    a4 = reconciler.reconcile_goal("goal_same_err", now=t0 + timedelta(seconds=300))
    assert a4.action == "noop"
    assert sum(1 for _, lvl, _ in notifier.messages if lvl == "escalate") == esc_count_before


# ── 3. 不同失败原因下的指数退避与总次数上限（max_retries=3）──────────────────


def test_exponential_backoff_and_max_retries_cap(tmp_path: Path):
    policy = {"max_retries": 3, "max_same_reason_retries": 3, "base_backoff_sec": 60, "max_backoff_sec": 900}
    assert compute_backoff_seconds(1, policy) == 60
    assert compute_backoff_seconds(2, policy) == 120
    assert compute_backoff_seconds(3, policy) == 240
    assert compute_backoff_seconds(6, policy) == 900  # 封顶 900s

    store = GoalStore(tmp_path / "goals.json")
    prober = FakeProber()
    dispatcher = FakeDispatcher(prober)
    notifier = FakeNotifier()
    reconciler = GoalReconciler(store=store, prober=prober, dispatcher=dispatcher, notifier=notifier)

    cur = datetime(2026, 12, 31, 2, 0, 0, tzinfo=TZ)
    out_file = tmp_path / "dataset_done.json"
    store.create_goal(
        title="拉取唤醒词音频",
        goal_id="goal_cap",
        dod={"mode": "all", "checks": [{"id": "manifest", "type": "file_exists", "path": str(out_file)}]},
        policy=policy,
        now=cur,
    )
    store.bind_task("goal_cap", task_id="bg_init", now=cur)

    reasons = [
        "Network timeout connecting to huggingface",
        "Task reached max_steps (200)",
        "Remote SSH reset by peer",
        "Upstream HTTP 502 Bad Gateway",
    ]
    expected_backoffs = [60, 120, 240]
    current_tid = "bg_init"

    for idx, expected_wait in enumerate(expected_backoffs):
        prober.set_state(current_tid, ATTEMPT_TERMINATED, reason=reasons[idx])
        cur += timedelta(seconds=10)
        sched_act = reconciler.reconcile_goal("goal_cap", now=cur)
        assert sched_act.action == "schedule_retry"
        # 验证退避结束前 1 秒不会提前重提
        early_act = reconciler.reconcile_goal("goal_cap", now=cur + timedelta(seconds=expected_wait - 1))
        assert early_act.action == "noop"
        # 退避到期后重提
        cur += timedelta(seconds=expected_wait)
        sub_act = reconciler.reconcile_goal("goal_cap", now=cur)
        assert sub_act.action == "resubmit"
        current_tid = sub_act.task_id

    # 第 3 次重提的任务再失败 → 达到 max_retries=3 上限，必须停止重提并升级为 blocked
    prober.set_state(current_tid, ATTEMPT_TERMINATED, reason=reasons[3])
    cur += timedelta(seconds=10)
    final_act = reconciler.reconcile_goal("goal_cap", now=cur)
    assert final_act.action == "escalate_blocked"
    assert final_act.new_status == GOAL_BLOCKED
    assert "已达自动重提上限 (3/3)" in store.get_goal("goal_cap")["blocker"]
    assert len(dispatcher.calls) == 3


# ── 4. 任务正常 COMPLETED 但未产出 DoD 产物 → 判定为 completed_without_dod，绝不算 done ──


def test_workflow_completed_without_dod_is_rejected_by_gate(tmp_path: Path):
    store = GoalStore(tmp_path / "goals.json")
    prober = FakeProber()
    dispatcher = FakeDispatcher(prober)
    notifier = FakeNotifier()
    reconciler = GoalReconciler(store=store, prober=prober, dispatcher=dispatcher, notifier=notifier)

    t0 = datetime(2026, 12, 31, 3, 0, 0, tzinfo=TZ)
    expected_artifact = tmp_path / "eval_result.json"
    store.create_goal(
        title="评测 121 条真音",
        goal_id="goal_premature_done",
        dod={"mode": "all", "checks": [{"id": "eval_json", "type": "file_exists", "path": str(expected_artifact)}]},
        now=t0,
    )
    store.bind_task("goal_premature_done", task_id="bg_lazy", now=t0)
    # workflow 没报错直接退出了（COMPLETED），但根本没写 eval_result.json
    prober.set_state("bg_lazy", ATTEMPT_COMPLETED)

    act = reconciler.reconcile_goal("goal_premature_done", now=t0 + timedelta(minutes=5))
    assert act.new_status == GOAL_RETRYING, "workflow COMPLETED 但缺产物时绝不能算 GOAL_DONE！"
    g = store.get_goal("goal_premature_done")
    assert g["attempts"][-1]["status"] == ATTEMPT_COMPLETED_WITHOUT_DOD


# ── 5. 看板可见性修复 & 定时任务重启补触发修复 ────────────────────────────────


def test_board_visibility_keeps_21min_terminated_task_and_renders_goals(tmp_path: Path):
    # 昨晚任务跑了 21 分钟（1260s）被杀，死后 5 秒（closed_age=5）：必须可见！
    assert _should_display_closed_bg("terminated", closed_age=5, goal_id=None, active_goal_ids=set()) is True
    # 死后 10 小时（36000s < 24h）依然可见，方便第二天早上排查！
    assert _should_display_closed_bg("terminated", closed_age=36000, goal_id=None, active_goal_ids=set()) is True
    # 正常完成任务超过 10 分钟且目标已结项后自动淡出，不污染看板
    assert _should_display_closed_bg("completed", closed_age=700, goal_id="g1", active_goal_ids=set()) is False
    # 但若关联目标尚未结项，即使任务已结束 >10 分钟也保留在看板
    assert _should_display_closed_bg("completed", closed_age=700, goal_id="g1", active_goal_ids={"g1"}) is True

    store = GoalStore(tmp_path / "goals.json")
    store.create_goal(
        title="自研唤醒词报告",
        goal_id="g_view",
        dod={"mode": "all", "checks": [{"id": "html", "type": "file_exists", "path": str(tmp_path / "missing.html")}]},
    )
    text = format_goals_report(store=store)
    assert "【目标层（Goals）】" in text
    assert "g_view" in text
    assert "自研唤醒词报告" in text


def test_scheduler_restores_overdue_delayed_task_after_restart(tmp_path: Path):
    sched_file = tmp_path / "scheduled_tasks.json"
    # 模拟 daemon 停机/睡眠期间刚过期 5 分钟的 delayed 任务
    overdue_time = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(timespec="seconds")
    sched_file.write_text(
        json.dumps({
            "version": 1,
            "tasks": {
                "morning_report": {
                    "task_type": "delayed",
                    "prompt": "汇总早报（task_id=morning_report）",
                    "description": "早报汇总",
                    "func_args": {},
                    "trigger_seconds": 3600,
                    "interval_seconds": 0,
                    "max_fires": 0,
                    "fired": 0,
                    "next_run": overdue_time,
                }
            },
        }),
        encoding="utf-8",
    )

    fired_prompts: list[str] = []

    class DummyResult:
        reply = ""

    class DummySession:
        def handle_input(self, prompt: str):
            fired_prompts.append(prompt)
            return DummyResult()

    sched = TaskScheduler(store_path=sched_file)
    sched.set_session(DummySession())
    sched.start()
    try:
        # 旧版在 start() -> _restore_persisted() 时直接删除过期 delayed 任务；新版应补触发！
        assert sched.get_job("morning_report") is not None
        deadline = time.time() + 4.5
        while time.time() < deadline and not fired_prompts:
            time.sleep(0.2)
        assert len(fired_prompts) == 1
        assert "系统补触发" in fired_prompts[0]
    finally:
        sched.shutdown(wait=False)
