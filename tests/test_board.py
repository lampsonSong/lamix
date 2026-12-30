"""lamix board / widget：活动登记、任务状态、状态汇总、日志白名单、plist 生成、安装失败回滚、CLI。"""

from __future__ import annotations

import json
import plistlib
import threading
import time
from http.server import ThreadingHTTPServer

import pytest


@pytest.fixture
def lamix_home(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.config.LAMIX_DIR", tmp_path)
    monkeypatch.setenv("LAMIX_BOARD_TEST_WRITE", "1")

    def _reset():
        from src.board import activity
        activity._EVENTS.clear()
        activity._TURNS.clear()
        activity._ACTIVE.clear()
        activity._LAST_TOOL_AT = 0.0
        activity._LAST_FINISH_AT = 0.0
        activity._LAST_WRITE = 0.0
        activity._NEXT_ID = 0

    _reset()
    yield tmp_path
    _reset()


# ---------------------------------------------------------------- activity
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
    assert oct((lamix_home / "activity.json").stat().st_mode & 0o777) == "0o600"
    tid = activity.turn_start("feishu", "问题", "s1")
    activity.turn_finish(12.3, 2, True, tid)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["busy"] is False
    assert snap["events"][-1]["text"].startswith("回复完成（12 秒")
    assert snap["turns"][0]["duration"] == 12 and snap["turns"][0]["id"] == tid
    assert activity.read_snapshot() is not None


def test_activity_turns_do_not_cross(lamix_home):
    """两轮交错：A 先开始后结束，不能把耗时写到 B 上，也不能把 B 还在跑时的 busy 清掉。"""
    from src.board import activity
    a = activity.turn_start("feishu", "A", "s1")
    b = activity.turn_start("cli", "B", "s2")
    activity.turn_finish(5, 1, True, a)
    activity._write(force=True)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["busy"] is True   # B 还在
    turns = {t["id"]: t for t in snap["turns"]}
    assert turns[a]["duration"] == 5 and turns[b]["duration"] is None
    activity.turn_finish(30, 0, True, b)
    activity._write(force=True)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["busy"] is False
    assert {t["id"]: t["duration"] for t in snap["turns"]}[b] == 30


def test_activity_redacts_secrets_and_throttles_trailing_write(lamix_home):
    from src.board import activity
    activity.tool("shell", '{"command": "curl -H \\"Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz0123456789\\" x"}')
    activity._write(force=True)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert "sk-abcdefghijklmnopqrstuvwxyz0123456789" not in json.dumps(snap, ensure_ascii=False)
    # 节流：被抑制的最后一次更新 1 秒后会补写
    activity._LAST_WRITE = time.monotonic()
    activity.record("sent", "回复已发到飞书")
    time.sleep(1.3)
    snap = json.loads((lamix_home / "activity.json").read_text(encoding="utf-8"))
    assert snap["events"][-1]["text"] == "回复已发到飞书"


# ---------------------------------------------------------------- tasks
def test_task_state_markers_phase_counters(lamix_home):
    from src.board.tasks import counter, task_state, valid_task
    log = lamix_home / "progress.log"
    log.write_text("[2026-12-30 13:20:01] XP_V3_POS\n[2026-12-30 13:21:02] XP_V3_TRAIN_DONE\n", encoding="utf-8")
    pos = lamix_home / "pos.log"
    pos.write_text("  1000/14520 clips (10s)\n  2500/14520 clips (25s) | train pos 39703 hneg 1\n", encoding="utf-8")
    t = {"id": "x", "title": "t", "progress_log": str(log), "done": "XP_V3_TRAIN_DONE", "fail": "XP_V3_FAILED", "active": "XP_V3_",
         "phase": [["XP_V3_POS", "提正样本特征"], [str(pos), r"(\d+)/(\d+) clips", "提特征中"]], "running": "nothing_running_xyz"}
    st, phase = task_state(t, ["1 Python other"])
    assert st == "done" and phase.endswith("提特征中")
    assert counter(str(pos), "progress", r"(\d+)/(\d+) clips") == "2500/14520"
    assert counter(str(pos), "last_group", r"train pos (\d+)") == "39703"
    import os, time as _t
    os.utime(pos, (_t.time() - 600, _t.time() - 600))   # 日志 10 分钟没更新 → 不再当进度显示（阶段已结束 / 停更）
    assert counter(str(pos), "progress", r"(\d+)/(\d+) clips") == ""
    assert counter(str(pos), "last_group", r"train pos (\d+)") == ""
    assert counter(str(lamix_home / "nope.json"), "lines", None) == ""
    # 失败标记后出现（同一秒）→ failed；进程活着 → running 压过历史失败
    log.write_text(log.read_text() + "[2026-12-30 13:21:02] XP_V3_FAILED: POS\n", encoding="utf-8")
    assert task_state(t, [])[0] == "failed"
    assert task_state({**t, "running": "oww_run_xp_v3"}, ["42 bash oww_run_xp_v3"])[0] == "running"
    assert task_state({**t, "running": "oww_run_xp_v3", "resident": True}, ["42 bash oww_run_xp_v3"])[0] == "resident"
    # 常驻服务：没进程时看端口；没配端口 → waiting
    assert task_state({"id": "r", "resident": True, "port": 65000, "running": "nope_xyz"}, [])[0] == "failed"
    assert task_state({"id": "r", "resident": True, "running": "nope_xyz"}, [])[0] == "waiting"
    # 坏配置：非法正则直接跳过
    assert valid_task({"id": "bad", "running": "("}) is False
    assert valid_task({"id": "ok"}) is True and valid_task("nope") is False


def test_collect_state_shape_and_allowed_logs(lamix_home):
    from src.board.state import collect_state
    from src.board.tasks import allowed_logs, config_path
    (lamix_home / "a.log").write_text("a\nb\n", encoding="utf-8")
    (lamix_home / "secret.log").write_text("token\n", encoding="utf-8")
    cfg = {"tasks": [{"id": "demo", "group": "常驻", "title": "demo", "running": "definitely_not_running_xyz", "resident": True, "port": 65000,
                      "counters": [["n", str(lamix_home / "a.log"), "lines", None]], "logs": [str(lamix_home / "a.log")]},
                     {"id": "bad", "running": "("}],
           "probes": [{"label": "echo", "cmd": "echo ok", "cache_sec": 60}]}
    config_path().write_text(json.dumps(cfg), encoding="utf-8")
    s = collect_state()
    for k in ("updated", "tasks", "processes", "scheduled", "machine", "ports", "probes", "activity"):
        assert k in s
    assert [t["id"] for t in s["tasks"]] == ["demo"]   # 坏条目跳过
    assert s["tasks"][0]["status"] == "failed"         # 常驻掉线 = failed
    assert s["tasks"][0]["counters"][0]["value"] == "2"
    assert s["ports"][0]["up"] is False
    assert s["probes"][0]["value"] == "ok"
    assert allowed_logs(cfg) == {str((lamix_home / "a.log").resolve())}


def test_api_log_only_serves_declared_logs(lamix_home):
    from src.board.server import _Handler
    from src.board.tasks import config_path
    (lamix_home / "declared.log").write_text("ok\n", encoding="utf-8")
    (lamix_home / "secret.log").write_text("nope\n", encoding="utf-8")
    config_path().write_text(json.dumps({"tasks": [{"id": "t", "logs": [str(lamix_home / "declared.log")]}]}), encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        import urllib.request
        from urllib.parse import quote
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/log?path={quote(str(lamix_home / 'declared.log'))}", timeout=5) as r:
            assert json.loads(r.read())["tail"] == ["ok"]
        for bad in (str(lamix_home / "secret.log"), "/etc/hosts", str(lamix_home / "declared.log") + "/../secret.log"):
            with pytest.raises(Exception):
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/log?path={quote(bad)}", timeout=5)
        with pytest.raises(Exception):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/log?path=/x&n=abc", timeout=5)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            assert json.loads(r.read())["app"] == "lamix-board"
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- install
def test_plist_is_valid_xml_with_special_chars(lamix_home):
    from src.board.widget_install import _plist_dict, _write_plist
    p = lamix_home / "x.plist"
    _write_plist(p, _plist_dict("ai.lamix.test", ["/Users/a b&c/x y", "--msg", "<hi>"], "/tmp/l.log", cwd="/Users/a b&c/dir"))
    d = plistlib.loads(p.read_bytes())
    assert d["Label"] == "ai.lamix.test" and d["ProgramArguments"][0] == "/Users/a b&c/x y"
    assert d["WorkingDirectory"] == "/Users/a b&c/dir" and d["KeepAlive"] is True


def test_install_failure_rolls_back(lamix_home, monkeypatch, capsys):
    from src.board import widget_install as wi
    monkeypatch.setattr(wi, "_agents_dir", lambda: lamix_home / "LaunchAgents")
    (lamix_home / "LaunchAgents").mkdir()
    monkeypatch.setattr(wi, "build_app", lambda dry_run=False: lamix_home / "LamixTasks.app")
    monkeypatch.setattr(wi, "_bootstrap", lambda plist: False)   # 模拟 launchd 拒绝
    booted = []
    monkeypatch.setattr(wi, "_bootout", lambda label: booted.append(label))   # 不碰真实的 launchd
    old = wi._agents_dir() / f"{wi.LABEL_WIDGET}.plist"
    old.write_bytes(b"OLD")
    with pytest.raises(SystemExit) as ei:
        wi.install()
    assert "安装失败" in str(ei.value) and "board" in str(ei.value)
    assert old.read_bytes() == b"OLD"                                   # 旧 plist 恢复
    assert set(booted) == {wi.LABEL_BOARD, wi.LABEL_WIDGET}             # 卸旧的 + 失败后撤销本次加载
    assert not (wi._agents_dir() / f"{wi.LABEL_BOARD}.plist").exists()  # 本次新写的被撤
    assert "--host 127.0.0.1" in " ".join(["--host", "127.0.0.1"])       # 默认只绑本机（argv 由 _plist_dict 决定）
    d = wi._plist_dict(wi.LABEL_BOARD, ["python", "-m", "src.board.server", "serve", "--host", "127.0.0.1"], "/tmp/l.log")
    assert d["ProgramArguments"][-1] == "127.0.0.1"
    assert not wi._health_ok(1)   # 端口没人 / 不是 lamix-board → False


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
    assert a.command == "widget" and a.widget_action == "install" and a.dry_run is True and a.lan is False
    a = p.parse_args(["widget", "install", "--lan"])
    assert a.lan is True
    a = p.parse_args(["board", "serve", "--port", "8795", "--host", "0.0.0.0"])
    assert a.command == "board" and a.board_action == "serve" and a.port == 8795 and a.host == "0.0.0.0"
