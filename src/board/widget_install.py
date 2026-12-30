"""`lamix widget install|uninstall|status|open`：macOS 桌面小部件（SwiftUI）+ 状态服务的安装管理。

install：
  1) 用 swiftc（Xcode 命令行工具自带）把 src/board/widget/LamixTasksWidget.swift 编成 ~/.lamix/widget/LamixTasks.app（自签名）
  2) 装 launchd：ai.lamix.taskboard（`lamix board serve`，KeepAlive）、ai.lamix.taskwidget（小部件，KeepAlive，开机自启）
  3) 立即拉起；小部件自己判断 lamix daemon 心跳，lamix 没跑就隐藏
uninstall：卸 launchd、结束进程、删 app（保留 board_tasks.json 任务清单）
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from src.board.activity import lamix_dir

LABEL_BOARD = "ai.lamix.taskboard"
LABEL_WIDGET = "ai.lamix.taskwidget"
PORT = 8795
_SRC = Path(__file__).parent / "widget"
_REPO = Path(__file__).resolve().parents[2]


def _uid() -> int:
    return os.getuid()


def _domain() -> str:
    return f"gui/{_uid()}"


def _agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _python() -> str:
    """launchd 里跑 board serve 的解释器：当前解释器（daemon 规则同款：仓库 .venv）。"""
    return sys.executable


def _lamix_bin() -> str:
    exe = shutil.which("lamix")
    return exe or str(Path(sys.executable).parent / "lamix")


def _bootout(label: str) -> None:
    subprocess.run(["launchctl", "bootout", f"{_domain()}/{label}"], capture_output=True)


def _bootstrap(plist: Path) -> bool:
    r = subprocess.run(["launchctl", "bootstrap", _domain(), str(plist)], capture_output=True, text=True)
    return r.returncode == 0


def _write_plist_via_plutil(path: Path, label: str, argv: list[str], log: str, cwd: str = "") -> None:
    """兜底：macOS 26 的 launchd 会拒绝某些进程写出的 plist（日志报 109 Invalid property list）；
    用 Apple 自带的 plutil 重新生成一份就能加载。"""
    if path.exists():
        path.unlink()
    subprocess.run(["plutil", "-create", "xml1", str(path)], capture_output=True)
    subprocess.run(["plutil", "-insert", "Label", "-string", label, str(path)], capture_output=True)
    subprocess.run(["plutil", "-insert", "ProgramArguments", "-json", json.dumps(argv), str(path)], capture_output=True)
    for k in ("RunAtLoad", "KeepAlive"):
        subprocess.run(["plutil", "-insert", k, "-bool", "true", str(path)], capture_output=True)
    subprocess.run(["plutil", "-insert", "ProcessType", "-string", "Interactive", str(path)], capture_output=True)
    if cwd:
        subprocess.run(["plutil", "-insert", "WorkingDirectory", "-string", cwd, str(path)], capture_output=True)
    for k in ("StandardOutPath", "StandardErrorPath"):
        subprocess.run(["plutil", "-insert", k, "-string", log, str(path)], capture_output=True)
    subprocess.run(["plutil", "-insert", "EnvironmentVariables", "-json", '{"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"}', str(path)], capture_output=True)


def _install_agent(plist: Path, label: str, argv: list[str], log: str, cwd: str = "") -> bool:
    """写 plist → bootstrap；失败就用 plutil 重写再试一次。"""
    plist.write_text(_plist(label, argv, log, cwd), encoding="utf-8")
    if _bootstrap(plist):
        return True
    _bootout(label)
    _write_plist_via_plutil(plist, label, argv, log, cwd)
    return _bootstrap(plist)


def _running(pattern: str) -> bool:
    return bool(subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.strip())


def _plist_dict(label: str, argv: list[str], log: str, cwd: str = "") -> dict:
    d = {"Label": label, "ProgramArguments": argv, "RunAtLoad": True, "KeepAlive": True, "ProcessType": "Interactive",
         "StandardOutPath": log, "StandardErrorPath": log, "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"}}
    if cwd:
        d["WorkingDirectory"] = cwd
    return d


def _write_plist(path: Path, d: dict) -> None:
    """用 plistlib 生成（合法 XML、自动转义）；回读校验一次。"""
    data = plistlib.dumps(d)
    plistlib.loads(data)
    path.write_bytes(data)


def build_app(dry_run: bool = False) -> Path:
    app = lamix_dir() / "widget" / "LamixTasks.app"
    if dry_run:
        return app
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise SystemExit("没找到 swiftc：请先装 Xcode 命令行工具（xcode-select --install），再执行 lamix widget install")
    app.parent.mkdir(parents=True, exist_ok=True)
    tmp_app = app.with_name(app.name + ".build")
    if tmp_app.exists():
        shutil.rmtree(tmp_app)
    (tmp_app / "Contents" / "MacOS").mkdir(parents=True)
    exe = tmp_app / "Contents" / "MacOS" / "LamixTasks"
    cmd = [swiftc, "-O", "-swift-version", "5", "-parse-as-library", "-framework", "SwiftUI", "-framework", "AppKit",
           str(_SRC / "LamixTasksWidget.swift"), "-o", str(exe)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        shutil.rmtree(tmp_app, ignore_errors=True)
        raise SystemExit(f"编译失败：\n{r.stderr[-2000:]}")
    shutil.copy2(_SRC / "Info.plist", tmp_app / "Contents" / "Info.plist")
    subprocess.run(["codesign", "--force", "--sign", "-", str(tmp_app)], capture_output=True)
    old = app.with_name(app.name + ".old")
    if old.exists():
        shutil.rmtree(old)
    if app.exists():   # 先挪开旧版本，装失败可以恢复
        app.rename(old)
    tmp_app.rename(app)
    shutil.rmtree(old, ignore_errors=True)
    return app


def _health_ok(port: int) -> bool:
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return json.loads(r.read().decode()).get("app") == "lamix-board"
    except Exception:  # noqa: BLE001
        return False


def install(dry_run: bool = False, host: str = "127.0.0.1") -> str:
    """编译 → 装两个 launchd agent。默认只绑 127.0.0.1（状态里有对话预览 / 命令行 / 日志，不该默认暴露到局域网）；
    任一步失败：撤销本次加载、恢复旧 plist，非零退出。"""
    lines: list[str] = []
    app = build_app(dry_run)
    agents = _agents_dir()
    agents.mkdir(parents=True, exist_ok=True)
    board_plist = agents / f"{LABEL_BOARD}.plist"
    widget_plist = agents / f"{LABEL_WIDGET}.plist"
    board_argv = [_python(), "-m", "src.board.server", "serve", "--port", str(PORT), "--host", host]
    widget_argv = [str(app / "Contents" / "MacOS" / "LamixTasks")]
    if dry_run:
        lines.append(f"[dry-run] 编译 {_SRC / 'LamixTasksWidget.swift'} → {app}")
        lines.append(f"[dry-run] launchd {LABEL_BOARD}: {' '.join(board_argv)}")
        lines.append(f"[dry-run] launchd {LABEL_WIDGET}: {' '.join(widget_argv)}")
        return "\n".join(lines)
    # 备份旧 plist（有的话），失败时恢复
    backup = {}
    for pl in (board_plist, widget_plist):
        backup[pl] = pl.read_bytes() if pl.exists() else None
        _bootout(pl.stem)
    stage = "write-plist"
    try:
        _write_plist(board_plist, _plist_dict(LABEL_BOARD, board_argv, "/tmp/lamix_board.log", cwd=str(_REPO)))
        _write_plist(widget_plist, _plist_dict(LABEL_WIDGET, widget_argv, "/tmp/lamix_widget.log"))
        stage = f"bootstrap {LABEL_BOARD}"
        if not _bootstrap(board_plist):
            raise RuntimeError(f"launchd bootstrap {LABEL_BOARD} 失败（看 log show --predicate 'process == \"launchd\"'）")
        stage = "health"
        for _ in range(30):
            if _health_ok(PORT):
                break
            time.sleep(1)
        else:
            raise RuntimeError(f"状态服务 30 秒内没就绪（端口 {PORT} 上不是 lamix-board？）")
        stage = f"bootstrap {LABEL_WIDGET}"
        if not _bootstrap(widget_plist):
            raise RuntimeError(f"launchd bootstrap {LABEL_WIDGET} 失败")
    except (RuntimeError, SystemExit) as exc:
        _bootout(LABEL_BOARD)
        _bootout(LABEL_WIDGET)
        for pl, data in backup.items():
            if data is not None:
                pl.write_bytes(data)
                _bootstrap(pl)
            elif pl.exists():
                pl.unlink()
        raise SystemExit(f"安装失败于「{stage}」：{exc}\n已回滚到安装前的状态。")
    lines.append("已安装：")
    lines.append(f"  状态服务  launchd {LABEL_BOARD} → http://127.0.0.1:{PORT}/" + ("" if host == "127.0.0.1" else f"（已对局域网开放 {host}）"))
    if host == "127.0.0.1":
        lines.append("  只绑本机；要在手机上看：lamix widget install --lan（状态里有对话预览，别在不可信网络开）")
    lines.append(f"  桌面小部件 launchd {LABEL_WIDGET} → {app}")
    lines.append("  小部件只在 lamix daemon 在跑时显示；任务清单：lamix board edit")
    return "\n".join(lines)


def uninstall(dry_run: bool = False) -> str:
    if dry_run:
        return f"[dry-run] 卸 launchd {LABEL_BOARD} / {LABEL_WIDGET}，结束 LamixTasks 进程，删 {lamix_dir() / 'widget'}（保留 board_tasks.json）"
    _bootout(LABEL_BOARD)
    _bootout(LABEL_WIDGET)
    for p in (_agents_dir() / f"{LABEL_BOARD}.plist", _agents_dir() / f"{LABEL_WIDGET}.plist"):
        if p.exists():
            p.unlink()
    subprocess.run(["pkill", "-f", str(lamix_dir() / "widget" / "LamixTasks.app" / "Contents" / "MacOS" / "LamixTasks")], capture_output=True)   # 只杀自己的 app
    app = lamix_dir() / "widget"
    if app.exists():
        shutil.rmtree(app)
    return "已卸载（launchd 已卸、小部件进程已结束、app 已删；任务清单 board_tasks.json 保留）"


def status() -> str:
    installed = (_agents_dir() / f"{LABEL_WIDGET}.plist").exists()
    up = False
    try:
        import urllib.request
        up = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2).status == 200
    except Exception:  # noqa: BLE001
        pass
    return "\n".join([
        f"桌面小部件：{'已安装' if installed else '未安装（lamix widget install）'}",
        f"状态服务：{'在跑' if up else '没在跑'}  http://127.0.0.1:{PORT}/",
        f"小部件进程：{'在跑' if _running('LamixTasks.app/Contents/MacOS/LamixTasks') else '没在跑（lamix 没启动时会隐藏，正常）'}",
    ])


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="lamix widget")
    sub = ap.add_subparsers(dest="widget_action")
    p = sub.add_parser("install", help="编译并安装桌面小部件 + 状态服务（可选装）")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--lan", action="store_true", help="状态服务对局域网开放（默认只绑 127.0.0.1）")
    sub.add_parser("uninstall", help="卸载")
    sub.add_parser("status", help="看装没装")
    sub.add_parser("open", help="打开网页版")
    a = ap.parse_args(argv)
    if a.widget_action == "install":
        print(install(dry_run=a.dry_run, host="0.0.0.0" if getattr(a, "lan", False) else "127.0.0.1"))
    elif a.widget_action == "uninstall":
        print(uninstall())
    elif a.widget_action == "status":
        print(status())
    elif a.widget_action == "open":
        subprocess.Popen(["open", f"http://127.0.0.1:{PORT}/"])
    else:
        ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
