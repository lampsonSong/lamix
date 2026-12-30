"""lamix board / widget：活动登记、任务状态、状态汇总、CLI dry-run。"""

from __future__ import annotations

import json
import time

import pytest


@pytest.fixture
def lamix_home(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.config.LAMIX_DIR", tmp_path)
    monkeypatch.setenv("LAMIX_BOARD_HOME", str(tmp_path))

    def _reset():
        from src.board import activity
        activity._EVENTS.clear()
        activity._TURNS.clear()
        activity._BUSY_SINCE = None
        activity._LAST_WRITE = 0.0   # 别的测试触发过 hooks 会留下节流时间戳

    _reset()
    yield tmp_path
    _reset()


def test_activity_records_and_busy(lamix_home):
    from src.board import activity
    activity.record("recv", "收到新消息，排队处理")
    activity.tool("shell", '{"command": "ls -la /tmp/x"}')
    activity.tool("file_write", '{"path": "/tmp/a.py", "content": "x"}')
    activity._write(force=True)   # 工具连发时落盘有 1 秒节流
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["busy"] is True
    texts = [e["text"] for e in snap["events"]]
    assert texts[1] == "执行命令：ls -la /tmp/x"
    assert texts[2].startswith("写文件：/tmp/a.py")
    activity.turn_finish(12.3, 2, True)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["busy"] is False
    assert snap["events"][-1]["text"].startswith("回复完成（12 秒")
    assert activity.read_snapshot() is not None


def test_activity_turn_start_adds_turn_entry(lamix_home):
    from src.board import activity
    activity.turn_start("feishu", "这个插件不能放大和缩小吗？\n里面的字体也要可以跟着放缩", "s1")
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["busy"] is True
    assert snap["turns"][0]["channel"] == "feishu"
    assert "\n" not in snap["turns"][0]["preview"]
    activity.turn_finish(96.0, 3, True)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["turns"][0]["duration"] == 96


def test_task_state_markers_phase_counters(lamix_home):
    from src.board.tasks import counter, task_state
    log = lamix_home / "progress.log"
    log.write_text("[2026-12-30 13:20:01] XP_V3_POS\n[2026-12-30 13:21:02] XP_V3_TRAIN_DONE\n", encoding="utf-8")
    pos = lamix_home / "pos.log"
    pos.write_text("  1000/14520 clips (10s)\n  2500/14520 clips (25s) | train pos 39703 hneg 1\n", encoding="utf-8")
    t = {"id": "x", "title": "t", "progress_log": str(log), "done": "XP_V3_TRAIN_DONE", "fail": "XP_V3_FAILED", "active": "XP_V3_",
         "phase": [["XP_V3_POS", "提正样本特征"], [str(pos), r"(\d+)/(\d+) clips", "提特征中"]], "running": "nothing_running_xyz"}
    st, phase = task_state(t, ["1 Python other"])
    assert st == "done"
    assert phase.endswith("提特征中")
    assert counter(str(pos), "progress", r"(\d+)/(\d+) clips") == "2500/14520"
    assert counter(str(pos), "last_group", r"train pos (\d+)") == "39703"
    assert counter(str(lamix_home / "nope.json"), "lines", None) == ""
    # 失败标记更晚 → failed
    log.write_text(log.read_text() + "[2026-12-30 13:30:00] XP_V3_FAILED: POS\n", encoding="utf-8")
    st, _ = task_state(t, [])
    assert st == "failed"
    # 进程活着 → running；resident → resident（先把失败标记去掉）
    log.write_text("[2026-12-30 13:20:01] XP_V3_POS\n[2026-12-30 13:21:02] XP_V3_TRAIN_DONE\n", encoding="utf-8")
    st, _ = task_state({**t, "done": None, "fail": None}, ["42 bash oww_run_xp_v3"])
    assert st == "waiting"
    st, _ = task_state({**t, "running": "oww_run_xp_v3"}, ["42 bash oww_run_xp_v3"])
    assert st == "running"
    st, _ = task_state({**t, "running": "oww_run_xp_v3", "resident": True}, ["42 bash oww_run_xp_v3"])
    assert st == "resident"


def test_collect_state_shape(lamix_home):
    from src.board.state import collect_state
    from src.board.tasks import config_path
    cfg = {"tasks": [{"id": "demo", "group": "常驻", "title": "demo", "running": "definitely_not_running_xyz", "resident": True, "port": 65000,
                      "counters": [["n", str(lamix_home / "a.log"), "lines", None]], "logs": []}],
           "probes": [{"label": "echo", "cmd": "echo ok", "cache_sec": 60}]}
    config_path().write_text(json.dumps(cfg), encoding="utf-8")
    (lamix_home / "a.log").write_text("a\nb\n", encoding="utf-8")
    s = collect_state()
    for k in ("updated", "tasks", "processes", "scheduled", "machine", "ports", "probes", "activity"):
        assert k in s
    assert s["tasks"][0]["status"] == "failed"   # 常驻服务掉线 = failed（端口没监听、进程不在）
    assert s["tasks"][0]["counters"][0]["value"] == "2"
    assert s["ports"][0]["up"] is False
    assert s["probes"][0]["value"] == "ok"
    assert "busy" in s["activity"]


def test_widget_install_dry_run_and_status(lamix_home, capsys):
    from src.board import widget_install
    widget_install.main(["install", "--dry-run"])
    out = capsys.readouterr().out
    assert "dry-run" in out and widget_install.LABEL_WIDGET in out
    widget_install.main(["status"])
    out = capsys.readouterr().out
    assert "桌面小部件" in out and "状态服务" in out
    assert "board_tasks.json" in widget_install.uninstall(dry_run=True)


def test_cli_registers_widget_and_board():
    from src.cli import _build_parser
    p = _build_parser()
    a = p.parse_args(["widget", "install", "--dry-run"])
    assert a.command == "widget" and a.widget_action == "install" and a.dry_run is True
    a = p.parse_args(["board", "serve", "--port", "8795"])
    assert a.command == "board" and a.board_action == "serve" and a.port == 8795
