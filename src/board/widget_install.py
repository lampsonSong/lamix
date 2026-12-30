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


def _plist(label: str, argv: list[str], log: str, cwd: str = "") -> str:
    args = "\n".join(f"    <string>{a}</string>" for a in argv)
    workdir = f"  <key>WorkingDirectory</key><string>{cwd}</string>\n" if cwd else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>
{args}
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
{workdir}  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin</string></dict>
</dict>
</plist>
</plist>
"""


def build_app(dry_run: bool = False) -> Path:
    app = lamix_dir() / "widget" / "LamixTasks.app"
    if dry_run:
        return app
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise SystemExit("没找到 swiftc：请先装 Xcode 命令行工具（xcode-select --install），再执行 lamix widget install")
    exe = app / "Contents" / "MacOS" / "LamixTasks"
    if app.exists():
        shutil.rmtree(app)
    (app / "Contents" / "MacOS").mkdir(parents=True)
    cmd = [swiftc, "-O", "-swift-version", "5", "-parse-as-library", "-framework", "SwiftUI", "-framework", "AppKit",
           str(_SRC / "LamixTasksWidget.swift"), "-o", str(exe)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"编译失败：\n{r.stderr[-2000:]}")
    shutil.copy2(_SRC / "Info.plist", app / "Contents" / "Info.plist")
    subprocess.run(["codesign", "--force", "--sign", "-", str(app)], capture_output=True)
    return app


def install(dry_run: bool = False, open_window: bool = False) -> str:
    lines: list[str] = []
    app = build_app(dry_run)
    agents = _agents_dir()
    agents.mkdir(parents=True, exist_ok=True)
    board_plist = agents / f"{LABEL_BOARD}.plist"
    widget_plist = agents / f"{LABEL_WIDGET}.plist"
    board_argv = [_python(), "-m", "src.board.server", "serve", "--port", str(PORT), "--host", "0.0.0.0"]
    widget_argv = [str(app / "Contents" / "MacOS" / "LamixTasks")]
    if dry_run:
        lines.append(f"[dry-run] 编译 {_SRC / 'LamixTasksWidget.swift'} → {app}")
        lines.append(f"[dry-run] launchd {LABEL_BOARD}: {' '.join(board_argv)}")
        lines.append(f"[dry-run] launchd {LABEL_WIDGET}: {' '.join(widget_argv)}")
        return "\n".join(lines)
    _bootout(LABEL_BOARD)
    _bootout(LABEL_WIDGET)
    ok_board = _install_agent(board_plist, LABEL_BOARD, board_argv, "/tmp/lamix_board.log", cwd=str(_REPO))
    ok_widget = _install_agent(widget_plist, LABEL_WIDGET, widget_argv, "/tmp/lamix_widget.log")
    for _ in range(30):
        try:
            import urllib.request
            if urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2).status == 200:
                break
        except Exception:  # noqa: BLE001
            time.sleep(1)
    if not (ok_board and ok_widget):
        lines.append(f"launchd 加载结果：状态服务 {'ok' if ok_board else '失败'}，小部件 {'ok' if ok_widget else '失败'}（看 log show --predicate 'process == \"launchd\"'）")
    lines.append("已安装：")
    lines.append(f"  状态服务  launchd {LABEL_BOARD} → http://127.0.0.1:{PORT}/（手机同 Wi-Fi：http://<本机IP>:{PORT}/）")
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
    subprocess.run(["pkill", "-f", "LamixTasks.app/Contents/MacOS/LamixTasks"], capture_output=True)
    subprocess.run(["pkill", "-f", "src.board.server serve"], capture_output=True)
    app = lamix_dir() / "widget"
    if app.exists():
        shutil.rmtree(app)
    return "已卸载（任务清单 board_tasks.json 保留）"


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
    sub.add_parser("uninstall", help="卸载")
    sub.add_parser("status", help="看装没装")
    sub.add_parser("open", help="打开网页版")
    a = ap.parse_args(argv)
    if a.widget_action == "install":
        print(install(dry_run=a.dry_run))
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
