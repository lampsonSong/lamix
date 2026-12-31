"""Lamix 顶层命令分发器。

lamix              → 显示帮助（macOS/开发环境）/ 直接启动 CLI（Windows exe）
lamix cli [query]  → 交互式 CLI（启动 daemon + REPL）
lamix gateway      → 仅启动 daemon
lamix model        → 模型管理（占位）
lamix update       → 自更新（源码: git pull / Windows exe: 下载新版本）
lamix config       → 显示当前配置
lamix -V/--version → 版本号

Windows 上双击 lamix.exe（无参数）自动进入交互式 CLI 模式。
macOS/Linux 上无参数时显示帮助信息。
"""

from __future__ import annotations

import argparse
import os
import signal
import threading
import sys
import textwrap
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.history import FileHistory
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.styles import Style

from src.core.config import (
    load_config,
    is_config_complete,
    run_setup_wizard,
    LAMIX_DIR,
)
from src.core.session_manager import get_session_manager
from src.core.process_launch import (
    ROLE_CLI,
    ROLE_DAEMON,
    ROLE_WATCHDOG,
    daemon_launch_cmd,
    is_frozen,
    is_running_as,
    pid_role,
    process_exists as _proc_exists,
    read_pid_record,
    source_python,
    watchdog_launch_cmd,
    write_pid_record,
)
from src.memory import session_store

# 导入 CLI 样式和补全模块
from src.cli_ui.styled import (
    C, print_bot, print_command, print_info, print_success,
    print_warning, print_error, print_divider, print_banner,
    create_progress,
)
from src.cli_ui.completion import LamixCompleter, create_key_bindings

PROMPT_STYLE = Style.from_dict({
    "prompt": "ansigreen bold",
    "prompt.busy": "ansiyellow bold",
    "command": "ansigreen",
})

# ── 全局中断标志（用于 Ctrl+C 退出正在执行的命令） ──
_cli_interrupt_flag = threading.Event()
_cli_interrupted = False

def _set_interrupt():
    """由 signal handler 调用，设置中断标志。"""
    global _cli_interrupted
    _cli_interrupted = True
    _cli_interrupt_flag.set()

def _clear_interrupt():
    """清除中断标志（每次 prompt 前调用）。"""
    global _cli_interrupted
    _cli_interrupted = False
    _cli_interrupt_flag.clear()

def _check_interrupt():
    """检查是否收到中断信号。"""
    return _cli_interrupted




def _get_version() -> str:
    """从 pyproject.toml 的 importlib.metadata 读取版本号。"""
    try:
        from importlib.metadata import version
        return version("lamix")
    except Exception:
        return "0.2.0"


def _cli_partial_sender(text: str) -> None:
    """CLI 下 compaction 等进度文案即时打印。"""
    from src.cli_ui.styled import console
    console.print(f"[dim]{text}[/dim]", end="", flush=True)


def _cli_progress_callback(event: dict) -> None:
    """CLI 模式下的工具调用进度回调，实时打印到终端。"""
    if event.get("type") != "tool_progress":
        return
    tool = event.get("tool", "?")
    args_preview = event.get("args_preview", "")
    result_preview = event.get("result_preview", "")
    round_num = event.get("round", "?")
    from src.cli_ui.styled import print_tool, C
    print_tool(f"[{C.TOOL}]  [工具 {round_num}] {tool}({args_preview}) → {result_preview}")


def _maybe_greet_first_run(session) -> None:
    """首次运行时固定问候语。"""
    user_path = LAMIX_DIR / "USER.md"
    if not user_path.exists():
        return
    try:
        user_content = user_path.read_text(encoding="utf-8").strip()
    except OSError:
        return
    # 判断是否仍是默认内容（只包含"称呼：用户"之类的占位）
    if "称呼：用户" in user_content or len(user_content) < 30:
        print()
        print_bot("你好！我是 Lamix，随时帮你探索这个世界的 AI 伙计 🚀")


def _run_repl(config: dict) -> None:
    """交互式 REPL 循环。"""
    # 打印 banner
    print_banner()
    print_divider()
    
    mgr = get_session_manager(config)
    session = mgr.get_or_create("cli", "default")
    # CLI 模式下设置 progress_callback，工具调用时实时打印进度
    session.agent.progress_callback = _cli_progress_callback
    session.partial_sender = _cli_partial_sender
    
    skill_count = len(session.skills)
    feishu_status = "已连接" if session.feishu_ready else "未配置"
    
    # 启动信息
    print_info(f"技能: {skill_count} 个  |  飞书: {feishu_status}")
    print_info("输入 /help 查看命令，Ctrl+C 或 /exit 退出。")
    print_divider()
    print()

    # 首次运行检测：USER.md 仍是默认内容时，自动发问候让对话自然开始
    _maybe_greet_first_run(session)

    # 加载历史记录用于补全
    history_file = LAMIX_DIR / ".repl_history"
    history_content = []
    if history_file.exists():
        try:
            history_content = history_file.read_text(encoding="utf-8").strip().splitlines()
        except Exception:
            pass
    
    # 创建补全器
    completer = LamixCompleter(history=history_content)
    # Ctrl+C 中断回调：打断正在执行的 agent 任务（输入框保留）
    from src.cli_ui.async_runner import AsyncInputRunner
    runner = AsyncInputRunner()

    # 提示符随任务状态切换：处理中显示黄色 ⏳ 标志（message 支持 callable，每次渲染求值）
    def _prompt_message():
        if runner.busy():
            return [("class:prompt.busy", "you ⏳ 处理中> ")]
        return [("class:prompt", "you> ")]

    def _on_ctrl_c():
        _set_interrupt()
        runner.request_interrupt(session)
    
    key_bindings = create_key_bindings(interrupt_callback=_on_ctrl_c)
    
    # 设置 signal handler（用于 shell 命令执行期间）
    if sys.platform != "win32":
        signal.signal(signal.SIGINT, lambda s, f: _set_interrupt())

    prompt_session: PromptSession = PromptSession(
        history=FileHistory(str(history_file)),
        auto_suggest=AutoSuggestFromHistory(),
        style=PROMPT_STYLE,
        completer=completer,
        key_bindings=key_bindings,
        complete_while_typing=True,
        reserve_space_for_menu=8,
    )

    # 任务状态变更时重绘输入框（app.invalidate() 线程安全），提示符实时切换
    def _on_busy_state_change():
        try:
            app = prompt_session.app
            if app is not None and app.is_running:
                app.invalidate()
        except Exception:
            pass

    runner.on_state_change = _on_busy_state_change

    # worker 线程内的结果渲染（patch_stdout 保护下打印安全）
    def _render_result(result) -> None:
        if result is None:
            return
        if getattr(result, "is_exit", False) or getattr(result, "is_new", False):
            return  # 标志由主线程处理
        reply = getattr(result, "reply", "") or ""
        if reply:
            if getattr(result, "is_command", False):
                print_command(reply)
            else:
                print_bot(reply)
        if getattr(result, "compaction_msg", ""):
            print_info(result.compaction_msg)

    # 计划确认执行后的压缩收尾（worker 线程内）
    def _post_confirm_compact() -> None:
        cr = session.agent.maybe_compact(
            session_store=session_store,
            session_id=session.session_id or "",
            progress_callback=_cli_partial_sender,
        )
        if cr is not None:
            if cr.success:
                print_success(
                    f"上下文压缩完成：归档 {cr.archived_count} 条内容，"
                    f"{cr.tokens_before} → {cr.tokens_after} token"
                )
            else:
                print_error(f"上下文压缩失败: {cr.error}")

    from prompt_toolkit.patch_stdout import patch_stdout

    try:
        with patch_stdout(raw=True):
            while True:
                _clear_interrupt()

                # worker 设置的主线程标志
                if runner.exit_requested:
                    break
                if runner.needs_reset:
                    runner.needs_reset = False
                    # 通过 SessionManager 统一重置
                    session = mgr.reset_session("cli", "default")
                    session.agent.progress_callback = _cli_progress_callback
                    session.partial_sender = _cli_partial_sender
                    print_divider()
                    print_info("新 session 已开始")
                    print_divider()
                    print()
                    continue

                try:
                    user_input = prompt_session.prompt(
                        _prompt_message,
                    ).strip()
                except (KeyboardInterrupt, EOFError):
                    break

                if _check_interrupt():
                    # Ctrl+C 已在回调里打断任务；此处仅决定是否退出 REPL
                    if runner.busy():
                        continue
                    break
                if not user_input:
                    continue

                # 打印用户输入（带样式）
                from src.cli_ui.styled import console
                console.print(f"[{C.USER_INPUT}]{user_input}[/{C.USER_INPUT}]")

                # 有任务在跑：打断当前任务再处理新输入
                if runner.busy():
                    print_info("⚡ 收到新输入，正在中断当前任务…")
                    runner.request_interrupt(session)
                    if runner.wait_done(timeout=30):
                        print_info("当前任务已中断")
                    else:
                        print_error("当前任务未能及时中断，本条输入已忽略")
                        continue

                # 计划待确认：y 执行 / n 取消 / 其他输入视为放弃确认的新消息
                if runner.pending_confirm:
                    low = user_input.lower()
                    if low in ("y", "yes", "是"):
                        runner.pending_confirm = False
                        runner.submit_confirm(
                            session, _render_result, after=_post_confirm_compact
                        )
                        continue
                    runner.pending_confirm = False
                    cancel_result = session.agent.cancel_plan()
                    print_info(f"已取消待确认计划: {cancel_result}")

                # 普通输入 → worker 线程执行，主线程立即回到输入框
                if not runner.submit(session, user_input, _render_result):
                    print_error("任务提交失败（已有任务在跑）")

    finally:
        # 退出前等待 worker 线程结束，避免 cleanup 与执行中任务竞争
        if runner.busy():
            runner.request_interrupt(session)
            runner.wait_done(timeout=10)
        print_divider()
        print_info("正在清理会话...")
        session.cleanup()
        print_success("再见！")


def _process_name(pid: int) -> str | None:
    """返回 PID 对应的进程名，不存在返回 None（Windows 用 tasklist）."""
    if sys.platform == "win32":
        import subprocess
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5,
            )
            # CSV: "lamix.exe","1234","Console",...
            line = result.stdout.strip()
            if not line or str(pid) not in line:
                return None
            return line.split('","')[0].strip('"').lower()
        except (subprocess.SubprocessError, OSError):
            return None
    else:
        try:
            import subprocess
            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "comm="],
                capture_output=True, text=True, timeout=5,
            )
            name = result.stdout.strip()
            return name.lower() if name else None
        except (subprocess.SubprocessError, OSError):
            return None


def _process_exists(pid: int) -> bool:
    """跨平台检查 PID 是否存活。

    Windows 上用 tasklist（os.kill(pid, 0) 在该平台不可靠，
    进程已死仍可能返回 True），其他平台用 os.kill(pid, 0)。
    """
    if sys.platform == "win32":
        return _process_name(pid) is not None
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def _pid_is_lamix(pid: int) -> bool:
    """检查 PID 是否是 Lamix 自己的进程（防 PID 复用误判）。

    陈旧 daemon.pid 里的 PID 可能被系统无关进程复用（如 fontdrvhost），
    只看 PID 存活会误判“已在运行”。
    """
    name = _process_name(pid)
    if name is None:
        return False
    return "lamix" in name or "python" in name or "py" in name


def _is_daemon_running() -> bool:
    """检查 daemon 是否在运行。

    仅 PID 存活不够：daemon.pid 里可能是被复用的 PID（如 cli），
    必须校验对应进程身份确实是 daemon。老格式 pid 文件（纯 PID，无 role）
    也走同样的 role 校验，避免误判。
    """
    pid_path = Path.home() / ".lamix" / "logs" / "daemon.pid"
    pid, _role = read_pid_record(pid_path)
    if pid is None:
        return False
    return is_running_as(pid, ROLE_DAEMON)


def _is_watchdog_running() -> bool:
    """检查 watchdog 是否在运行（身份校验：ps 命令行含 watchdog 标识）。"""
    pid_path = Path.home() / ".lamix" / "logs" / "watchdog.pid"
    pid, _role = read_pid_record(pid_path)
    if pid is not None and is_running_as(pid, ROLE_WATCHDOG):
        return True

    # 兜底：扫描进程名，防止 pid 文件缺失但 watchdog 还在跑
    import subprocess

    if sys.platform == "win32":
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq python.exe"], capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            if "watchdog" in line.lower():
                return True
    else:
        result = subprocess.run(
            ["ps", "aux"], capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            if "grep" in line:
                continue
            if "src.watchdog" in line or "watchdog-run" in line:
                return True
    return False


_INSTANCE_LOCK_PATH = LAMIX_DIR / "instance.lock"


def _release_instance_lock() -> None:
    """释放单实例锁（仅当锁文件属于当前进程时）。"""
    try:
        if not _INSTANCE_LOCK_PATH.exists():
            return
        pid, _role = read_pid_record(_INSTANCE_LOCK_PATH)
        if pid == os.getpid():
            _INSTANCE_LOCK_PATH.unlink()
    except OSError:
        pass


def _acquire_instance_lock(role: str = ROLE_CLI) -> bool:
    """单实例锁：防止相同角色的多个实例并发。

    - 锁文件为 JSON：{"pid": ..., "role": "cli|daemon|..."}
    - 若已有锁 role == 本次 role 且持有者仍存活 → 拒绝
    - 若已有锁 role != 本次 role（如 cli 锁不阻塞 daemon）→ 覆写
    - 老格式（纯整数）视为未知角色：只有当持有者确实是本次同 role 的进程时才拒绝
    - 陈旧锁（PID 已死或身份不匹配）→ 覆写
    """
    import atexit

    try:
        LAMIX_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return True  # 无法创建目录时不阻断启动

    def _take() -> bool:
        try:
            write_pid_record(_INSTANCE_LOCK_PATH, os.getpid(), role)
            atexit.register(_release_instance_lock)
            return True
        except OSError:
            return False

    if not _INSTANCE_LOCK_PATH.exists():
        return _take()

    existing_pid, existing_role = read_pid_record(_INSTANCE_LOCK_PATH)

    # 同进程重复调用：视为成功
    if existing_pid == os.getpid():
        return True

    if existing_pid is None or not _proc_exists(existing_pid):
        # 陈旧锁：覆写
        return _take()

    if existing_role and existing_role != role:
        # 不同角色（如 cli 持锁 vs. 本次 daemon）→ 覆写。
        # daemon/cli 的单实例语义相互独立。
        return _take()

    # 老格式或同 role：进一步校验持有者身份是否真的是本次 role
    actual = pid_role(existing_pid)
    if actual is None:
        # 无法辨识（可能被裁剪的 comm）：为安全起见，遵循原逻辑保守拒绝
        return False
    if actual != role:
        # 老格式 pid 文件里 role 未知，但实际身份不同 → 覆写
        return _take()

    return False


def _daemon_start_cmd() -> list[str]:
    """构造 daemon 启动命令。frozen 走 gateway daemon-run 内部子命令，
    源码走 python -m src.daemon。Windows 源码环境优先用 pythonw 避免弹窗。
    """
    if is_frozen():
        return daemon_launch_cmd()

    if sys.platform == "win32":
        python_exe = sys.executable
        pythonw = python_exe.replace("python.exe", "pythonw.exe")
        if Path(pythonw).exists():
            python_exe = pythonw
        return [python_exe, "-m", "src.daemon"]

    return daemon_launch_cmd()


def _start_watchdog() -> None:
    """启动 watchdog（后台常驻）。"""
    import subprocess

    log_dir = Path.home() / ".lamix" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    watchdog_log = log_dir / "watchdog.log"
    watchdog_err = log_dir / "watchdog.err.log"

    # frozen: [lamix, gateway, watchdog-run] — 源码: [python, -m, src.watchdog]
    cmd = watchdog_launch_cmd()
    subprocess.Popen(
        cmd,
        cwd=str(Path(__file__).resolve().parent.parent),
        stdout=open(watchdog_log, "a", encoding="utf-8"),
        stderr=open(watchdog_err, "a", encoding="utf-8"),
        start_new_session=True,
    )
    import time
    time.sleep(3)


def _wait_daemon_ready(timeout: int = 15) -> bool:
    """等待 daemon 心跳文件出现并校验身份是 daemon。

    frozen (Mac App)：daemon 的 ps 命令行只有 "lamix"（子进程），
    无法通过 pid_role() 识别。换用心跳文件判断。
    """
    import time
    from src.core.process_launch import is_frozen

    log_dir = Path.home() / ".lamix" / "logs"
    daemon_pid_path = log_dir / "daemon.pid"
    for _ in range(timeout):
        time.sleep(1)
        pid, _role = read_pid_record(daemon_pid_path)
        if pid is None:
            continue
        # frozen Mac App：命令行身份识别无效，改用心跳文件
        if is_frozen():
            from src.core.heartbeat import HEARTBEAT_DIR
            hb = HEARTBEAT_DIR / f"{pid}.json"
            if hb.exists():
                return True
        elif is_running_as(pid, ROLE_DAEMON):
            return True
    return False


def gateway_start() -> None:
    """lamix gateway start: 启动 watchdog + daemon，不进 CLI。"""
    import subprocess

    # 检查是否已在跑
    if _is_daemon_running() or _is_watchdog_running():
        print_info("Lamix 已在运行，无需重复启动。")
        return

    # 配置检查：LLM 未配置则走 setup wizard（含 LLM + fallback + 飞书全套引导）
    config = load_config()
    if not is_config_complete(config):
        print_info("Lamix 未配置，开始引导配置...\n")
        try:
            config = run_setup_wizard()
        except (KeyboardInterrupt, EOFError):
            print_info("配置已取消，退出。")
            sys.exit(0)
        if not is_config_complete(config):
            print_error("API Key 未填写，退出。")
            sys.exit(1)

    # 启动 watchdog（由 watchdog 管理 daemon）
    print_info("正在启动 watchdog...")
    _start_watchdog()

    # 4. 等待 daemon 就绪
    print_info("正在等待 daemon 启动...")
    if _wait_daemon_ready():
        print_success("Lamix 已就绪 (PID 见 ~/.lamix/logs/daemon.pid)")
        print_info("可通过 'lamix cli' 或飞书私聊开始对话。")
    else:
        print_warning(
            "daemon 启动超时，请检查日志: ~/.lamix/logs/daemon_error.log"
        )


def _unload_launchd_if_needed() -> None:
    """macOS: 如果 launchd 托管着 lamix，先 unload 掉，阻止它复活进程。"""
    if sys.platform != "darwin":
        return
    plist = Path.home() / "Library" / "LaunchAgents" / "com.lamix.gateway.plist"
    if not plist.exists():
        return
    try:
        subprocess.run(
            ["launchctl", "unload", str(plist)],
            capture_output=True, timeout=10,
        )
    except Exception:
        pass


def _running_background_tasks() -> list[str]:
    """Temporal 里 RUNNING 的后台任务 id；查不到一律按「没有」。"""
    import importlib.util
    if importlib.util.find_spec("temporalio") is not None:
        try:
            from src.durable.running import running_task_ids
            return list(running_task_ids())
        except ImportError:
            pass
    # 当前解释器没有 temporalio（/opt/homebrew/bin/lamix 的 shebang 是系统 python；running_task_ids
    # 遇到缺依赖会按「没有」返回空，不能用它判断）→ 借仓库 .venv 起子进程再查一次
    py = source_python()
    if not py or py == sys.executable:
        return []
    try:
        import json
        import subprocess
        r = subprocess.run(
            [py, "-c", "import json; from src.durable.running import running_task_ids; "
                       "print(json.dumps(running_task_ids()))"],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=20,
        )
        return json.loads(r.stdout.strip() or "[]") if r.returncode == 0 else []
    except Exception as e:
        print_warning(f"查询后台任务失败（视为没有）：{e}")
        return []


def _guard_running_background_tasks(action: str, force: bool) -> None:
    """有后台任务在跑时拒绝 stop / restart（--force 豁免）。

    历史事故（2026-12-30）：为启用看板 hooks 做 `lamix gateway restart`，正撞上后台调研
    任务在跑一条 shell 工具；worker 只等 5s 就取消活动，新 daemon 接手后
    ToolSideEffectUncertain（副作用不明不重跑）→ 任务直接失败，10 分钟调研白跑。
    """
    if force:
        return
    running = _running_background_tasks()
    if not running:
        return
    print_error(f"有 {len(running)} 个后台任务正在跑，{action} 会把它们打断：")
    for task_id in running:
        print_error(f"  - {task_id}")
    print_error("Temporal 不会重跑副作用不明的工具，这些任务会直接失败。"
                "等它们跑完再操作；确实要打断加 --force。")
    sys.exit(2)


_BOOT_TASKS_PATH = LAMIX_DIR / "boot_tasks.json"


def _pending_boot_tasks(path: Path | None = None) -> list[dict]:
    """返回 boot_tasks.json 里待执行的 boot task（读不到 / 无效 / 空都当没有）。"""
    import json

    p = path or _BOOT_TASKS_PATH
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    if not raw:
        return []
    try:
        tasks = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(tasks, list):
        return []
    out: list[dict] = []
    for t in tasks:
        if isinstance(t, dict) and str(t.get("task", "")).strip():
            out.append(t)
        elif isinstance(t, str) and t.strip():
            out.append({"task": t})
    return out


def _guard_boot_tasks(force: bool, path: Path | None = None) -> None:
    """重启前必须有待办 boot task（--force 豁免）。

    历史事故（2026-12-31）：合入目标驱动机制后重启 daemon，只排了重启、没写 boot task，
    「重启后验证四件事」没有任何承接者 → 承诺的验证全部丢失；同一次重启还丢掉了 delayed
    定时任务、杀掉了未 detach 的下载进程。重启会杀掉当前回合，承接者只能靠 boot task。
    """
    if force:
        return
    tasks = _pending_boot_tasks(path)
    if tasks:
        return
    p = path or _BOOT_TASKS_PATH
    print_error(f"{p} 里没有待执行的 boot task，重启后没有任何承接者。")
    print_error('先写 boot task：[{"task": "验证改动：1) … 2) … 3) 汇报结果"}]（必须是实际验证，不是发通知）；')
    print_error("确认不需要承接（纯重启）就加 --force。")
    sys.exit(2)


def gateway_stop(force: bool = False, guard: bool = True) -> None:
    """lamix gateway stop: 停止 daemon + watchdog（有后台任务在跑时拒绝，除非 --force）。"""
    import subprocess, signal, time

    if guard:
        _guard_running_background_tasks("stop", force)

    log_dir = Path.home() / ".lamix" / "logs"

    # macOS: 先 unload launchd，防止它复活进程
    _unload_launchd_if_needed()

    # 停止 daemon
    daemon_pid, _ = read_pid_record(log_dir / "daemon.pid")
    if daemon_pid:
        try:
            os.kill(daemon_pid, signal.SIGTERM)
            print_info(f"daemon (PID={daemon_pid}) 正在停止...")
        except (ProcessLookupError, OSError):
            pass

    # 停止 watchdog
    watchdog_pid, _ = read_pid_record(log_dir / "watchdog.pid")
    if watchdog_pid:
        try:
            os.kill(watchdog_pid, signal.SIGTERM)
            print_info(f"watchdog (PID={watchdog_pid}) 正在停止...")
        except (ProcessLookupError, OSError):
            pass

    # 等一下让进程自己退出，再强杀
    time.sleep(3)

    # 强杀残留进程
    if sys.platform == "win32":
        for name in ["src.daemon", "src.watchdog"]:
            try:
                result = subprocess.run(
                    ["wmic", "process", "where", f"(CommandLine like '%{name}%')", "get", "ProcessId"],
                    capture_output=True, text=True, timeout=10
                )
                for line in result.stdout.strip().split("\n"):
                    line = line.strip()
                    if line.isdigit():
                        subprocess.run(["taskkill", "/F", "/PID", line], capture_output=True)
            except Exception:
                pass
    else:
        # Mac App 包里进程名是 "lamix"，源码是 "src.daemon" / "src.watchdog"
        for name in ["src.daemon", "src.watchdog", "lamix", "gateway-start"]:
            result = subprocess.run(
                ["pgrep", "-f", name], capture_output=True, text=True
            )
            for pid_str in result.stdout.strip().split("\n"):
                if pid_str:
                    try:
                        subprocess.run(["kill", "-9", pid_str])
                    except Exception:
                        pass

    # 清理 PID 文件，避免 stale pid 导致 _is_daemon_running() 误判
    for pid_file in ["daemon.pid", "watchdog.pid"]:
        p = log_dir / pid_file
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass

    print_success("Lamix 已停止。")


def gateway_restart(force: bool = False) -> None:
    """lamix gateway restart: 停止后再启动 daemon + watchdog。

    两道守卫（都可用 --force 豁免）：有后台任务在跑时拒绝；boot_tasks.json 里没有待办时拒绝
    （重启会杀掉当前回合，没有 boot task 就没有承接者）。
    """
    import time

    _guard_running_background_tasks("restart", force)
    _guard_boot_tasks(force)

    # 先停止（守卫已做过，不重复查）
    print_info("正在停止 Lamix...")
    gateway_stop(guard=False)

    # 等待进程完全退出
    print_info("等待进程退出...")
    time.sleep(2)

    # 再启动
    print_info("正在启动 Lamix...")
    gateway_start()

def _ensure_watchdog_on_windows() -> None:
    """Windows 上确保 watchdog 在运行。"""
    import subprocess
    from pathlib import Path

    watchdog_pid_path = Path.home() / ".lamix" / "logs" / "watchdog.pid"
    if watchdog_pid_path.exists():
        try:
            pid = int(watchdog_pid_path.read_text().strip())
            if _process_exists(pid):
                return
        except ValueError:
            pass

    # 启动 watchdog
    log_dir = Path.home() / ".lamix" / "logs"
    watchdog_log = log_dir / "watchdog.log"

    try:
        subprocess.Popen(
            watchdog_launch_cmd(),
            stdout=open(watchdog_log, "a"),
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
        import time
        time.sleep(0.5)
    except Exception as e:
        print_error(f"启动 watchdog 失败: {e}")


def _handle_gateway_predicate(predicate: str, config: dict) -> None:
    """处理 gateway 的谓词参数（如 --no-repl, --no-sandbox）。"""
    actions = predicate.split(",")
    feishu_enabled = "no-feishu" not in actions
    repl_enabled = "no-repl" not in actions
    sandbox_enabled = "no-sandbox" not in actions

    if feishu_enabled and config.get("feishu", {}).get("enabled", False):
        mgr = get_session_manager(config)
        session = mgr.get_or_create("gateway", "default")
        session.agent.progress_callback = _cli_progress_callback
        session.partial_sender = _cli_partial_sender

    if repl_enabled:
        print_info("启动交互式 CLI...")
        _run_repl(config)


def run_cli(args: argparse.Namespace) -> None:
    """'lamix cli' 子命令：继承原 main() 的所有逻辑。"""
    # 抑制第三方库的启动日志（jieba / lark_oapi），避免污染 CLI 输出
    import logging
    for _lib_logger in ("jieba", "Lark"):
        _log = logging.getLogger(_lib_logger)
        _log.setLevel(logging.WARNING)
        for _h in _log.handlers[:]:
            _log.removeHandler(_h)
        _sh = logging.StreamHandler()
        _sh.setLevel(logging.WARNING)
        _log.addHandler(_sh)

    # 确定非交互输入
    non_interactive_input: str | None = None
    is_slash_command = False

    if args.help_cmd:
        non_interactive_input, is_slash_command = "/help", True
    elif args.memory:
        non_interactive_input, is_slash_command = "/memory " + " ".join(args.memory), True
    elif args.skills:
        non_interactive_input, is_slash_command = "/skills " + " ".join(args.skills), True
    elif args.feishu:
        non_interactive_input, is_slash_command = "/feishu " + " ".join(args.feishu), True
    elif args.update:
        non_interactive_input, is_slash_command = "/update " + " ".join(args.update), True
    else:
        query = args.query_c or args.query
        if query:
            non_interactive_input = query
        elif not sys.stdin.isatty():
            piped = sys.stdin.read().strip()
            if piped:
                non_interactive_input = piped

    config = load_config()
    if not is_config_complete(config):
        if non_interactive_input is not None:
            print_error("Lamix 未配置，请先运行 lamix cli 进入交互模式完成配置。")
            sys.exit(1)
        try:
            config = run_setup_wizard()
        except (KeyboardInterrupt, EOFError):
            print_info("配置已取消，退出。")
            sys.exit(0)
        if not is_config_complete(config):
            print_error("API Key 未填写，无法启动。")
            sys.exit(1)

    # 检查 daemon 是否在跑，没跑则提示先启动
    if not _is_daemon_running():
        print_error("daemon 未运行，请先执行: lamix gateway start")
        sys.exit(1)

    _init_platform(config)

    # 单条查询模式
    if non_interactive_input:
        mgr = get_session_manager(config)
        session = mgr.get_or_create("cli", "default")
        session.agent.progress_callback = _cli_progress_callback
        session.partial_sender = _cli_partial_sender

        if is_slash_command:
            result = session.handle_input(non_interactive_input)
        else:
            result = session.handle_input(non_interactive_input)
        if result.reply:
            print(result.reply)
        return

    # 交互模式
    _run_repl(config)


def _init_platform(config: dict) -> None:
    """初始化平台相关组件：创建 PlatformManager 单例，注册并启动飞书 adapter。"""
    from src.platforms.manager import PlatformManager
    from src.platforms.adapters.feishu import FeishuAdapter

    # 如果已有实例，跳过（同进程内重复调用）
    if PlatformManager._instance is not None:
        return

    # 单实例保护：已有其它活实例在运行则拒绝启动，避免飞书重复回复/数据竞争
    if not _acquire_instance_lock():
        print_error(
            "检测到另一个 Lamix 实例正在运行（单实例模式），本次启动已取消。\n"
            "如需重启，请先停止已有实例（lamix gateway stop）。"
        )
        sys.exit(0)

    # 创建并设置 PlatformManager 单例
    pm = PlatformManager(config)
    PlatformManager._instance = pm

    # 初始化飞书
    feishu_config = config.get("feishu", {})
    if feishu_config.get("app_id") and feishu_config.get("app_secret"):
        try:
            adapter = FeishuAdapter({
                "app_id": feishu_config["app_id"],
                "app_secret": feishu_config["app_secret"],
            })
            # 注册 adapter（注入 session_manager）
            pm.register(adapter)
            # 启动 adapter（后台线程）
            import threading
            threading.Thread(target=adapter.start, daemon=True).start()
        except Exception as e:
            print_error(f"飞书初始化失败: {e}")


def run_gateway(args: argparse.Namespace) -> None:
    """'lamix gateway' 子命令：仅启动 daemon（后台常驻），启动 CLI。"""
    config = load_config()
    if not is_config_complete(config):
        print_info("Lamix 未配置，将进行首次配置。\n")
    try:
        config = run_setup_wizard()
    except (KeyboardInterrupt, EOFError):
        print_info("配置已取消，退出。")
        sys.exit(0)
    if not is_config_complete(config):
        print_error("API Key 未填写，退出。")
        sys.exit(1)

    _init_platform(config)
    print_info("daemon 已就绪，启动交互式 CLI...")
    _run_repl(config)


def run_model(args: argparse.Namespace) -> None:
    """'lamix model' 子命令：重新配置 LLM 模型。"""
    from src.core.config import load_config, is_config_complete, run_setup_wizard

    config = load_config()
    if not is_config_complete(config):
        print_info("Lamix 未配置，将进行首次配置。\n")
    try:
        run_setup_wizard(title="模型配置 - 重新选择 LLM 供应商和模型")
    except (KeyboardInterrupt, EOFError):
        print_info("配置已取消。")
        return
    except SystemExit:
        return
    print_success("模型配置完成。若 daemon 正在运行，配置将在 30 秒内自动热重载生效。")


def run_update(args: argparse.Namespace) -> None:
    """从 GitHub 拉取最新代码/下载最新 exe 并重启。"""
    # Windows exe 模式：走 exe 自更新
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        from src.selfupdate.exe_updater import run_exe_update
        result = run_exe_update()
        print(result)
        return

    import os
    import signal
    import subprocess
    from pathlib import Path

    project_root = Path(__file__).resolve().parent.parent
    print_info("正在从 GitHub 拉取最新代码...")
    try:
        result = subprocess.run(
            ["git", "pull"], cwd=str(project_root),
            capture_output=True, text=True, check=True,
        )
        print_success(result.stdout.strip() or "代码已更新")
    except subprocess.CalledProcessError as e:
        print_error(f"git pull 失败: {e.stderr}")
        sys.exit(1)
    except FileNotFoundError:
        print_error("未找到 git 命令，请确保已安装 Git。")
        sys.exit(1)

    # 重启 daemon
    print_info("正在重启 daemon...")
    pid_path = Path.home() / ".lamix" / "logs" / "daemon.pid"
    pid, _ = read_pid_record(pid_path)
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    print_success("更新完成，请重新运行 lamix。")


def run_config(args: argparse.Namespace) -> None:
    """'lamix config' 子命令：显示当前配置。"""
    from src.cli_ui.styled import print_table, C
    from src.core.config import load_config

    config = load_config()
    if not config:
        print_warning("未找到配置文件，请先运行 lamix cli 完成配置。")
        return

    # 基本配置
    basic_info = [
        ["项目", "值"],
        ["API 供应商", config.get("provider", "unknown")],
        ["模型", config.get("model", "unknown")],
        ["API Base URL", config.get("api_base", "-")],
    ]
    print_table("📋 基本配置", basic_info[0], basic_info[1:])

    # 飞书配置
    feishu = config.get("feishu", {})
    if feishu.get("enabled"):
        feishu_info = [
            ["项目", "值"],
            ["启用", "✓"],
            ["App ID", feishu.get("app_id", "-")[:20] + "..." if len(feishu.get("app_id", "")) > 20 else feishu.get("app_id", "-")],
        ]
        print_table("📱 飞书配置", feishu_info[0], feishu_info[1:])
    else:
        print_warning("飞书未配置（使用 --feishu 参数启用）")

    # 目录信息
    print_info(f"数据目录: {LAMIX_DIR}")


def run_vault(args: argparse.Namespace) -> None:
    """'lamix vault' 子命令：本地密码保险库（加密存储 + run 注入执行）。

    明文密码不进 LLM context 的两条铁律：
    - get 仅 TTY 输出（agent shell 无 TTY，取不到明文）
    - run 注入 LAMIX_SECRET 环境变量后执行命令，密码不出现在命令行与输出
    """
    from src import vault
    from src.vault import VaultError

    try:
        if args.vault_action == "set":
            if getattr(args, "stdin", False):
                value = sys.stdin.readline().rstrip("\n")
            elif sys.stdin.isatty():
                import getpass
                value = getpass.getpass(f"输入 {args.key} 的值（输入不回显）: ")
            else:
                value = sys.stdin.readline().rstrip("\n")
            vault.set_secret(args.key, value)
            print(f"[vault] 已写入: {args.key}")
        elif args.vault_action == "get":
            sys.exit(vault.get_secret_interactive(args.key))
        elif args.vault_action == "list":
            keys = vault.list_keys()
            if keys:
                print(f"[vault] {len(keys)} 个键:")
                for k in keys:
                    print(f"  {k}")
            else:
                print("[vault] 空（无任何键）")
        elif args.vault_action == "del":
            ok = vault.delete_secret(args.key)
            print(f"[vault] 已删除: {args.key}" if ok
                  else f"[vault] 键不存在: {args.key}")
        elif args.vault_action == "run":
            sys.exit(vault.run_with_secret(args.key, args.cmd))
        else:
            print("用法: lamix vault <set|get|list|del|run> ...")
            print("  set <key>          写入（stdin/TTY 输入，避免进 shell 历史）")
            print("  get <key>          输出明文（仅 TTY；agent 侧被拒绝）")
            print("  list               列键名")
            print("  del <key>          删除")
            print("  run <key> -- <cmd> 注入 $LAMIX_SECRET 执行命令（推荐取用姿势）")
    except VaultError as exc:
        print(f"[vault] 错误: {exc}", file=sys.stderr)
        sys.exit(2)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lamix",
        description="一起认识这个世界的 AI 伙计",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            示例:
              lamix cli                    # 启动交互式 CLI
              lamix cli 你好                # 单次对话
              lamix gateway                # 仅启动 daemon
              lamix config                 # 显示配置
              lamix -V                     # 显示版本号

            首次运行会自动引导配置。
        """),
    )
    parser.add_argument("-V", "--version", action="version", version=f"lamix {_get_version()}")

    subparsers = parser.add_subparsers(dest="command", title="子命令", description="可用子命令")

    # lamix cli
    cli_parser = subparsers.add_parser("cli", help="启动交互式 CLI（默认模式）")
    cli_parser.add_argument("query", nargs="*", help="直接执行的查询")
    cli_parser.add_argument("-c", dest="query_c", help="单条查询（内部使用）")
    cli_parser.add_argument("--help-cmd", action="store_true", help="显示帮助")
    cli_parser.add_argument("--memory", nargs="*", help="查看/操作记忆")
    cli_parser.add_argument("--skills", nargs="*", help="查看/操作技能")
    cli_parser.add_argument("--feishu", nargs="*", help="飞书命令")
    cli_parser.add_argument("--update", nargs="*", help="自更新命令")

    # lamix gateway
    gateway_parser = subparsers.add_parser("gateway", help="管理 daemon")
    gateway_sub = gateway_parser.add_subparsers(dest="gateway_action", title="gateway 子命令")
    start_parser = gateway_sub.add_parser("start", help="启动 watchdog + daemon")
    stop_parser = gateway_sub.add_parser("stop", help="停止 daemon + watchdog")
    stop_parser.add_argument("--force", action="store_true",
                             help="有后台任务在跑也停止（会把它们打断）")
    restart_parser = gateway_sub.add_parser(
        "restart", help="重启 daemon + watchdog（需有 boot task 或 --force）")
    restart_parser.add_argument("--force", action="store_true",
                                help="有后台任务在跑 / 没有 boot task 也重启")
    # 内部子命令：frozen 环境下 watchdog/self 拉起 daemon 时使用
    # （源码环境走 python -m src.daemon / src.watchdog，无需这里）
    daemon_run_parser = gateway_sub.add_parser(
        "daemon-run",
        help="[内部] 前台运行 daemon（供 frozen 环境 subprocess 使用）",
    )
    watchdog_run_parser = gateway_sub.add_parser(
        "watchdog-run",
        help="[内部] 前台运行 watchdog（供 frozen 环境 subprocess 使用）",
    )
    safe_mode_run_parser = gateway_sub.add_parser(
        "safe-mode-run",
        help="[内部] 前台运行 safe_mode（供 frozen 环境 subprocess 使用）",
    )

    # lamix model
    model_parser = subparsers.add_parser("model", help="重新配置 LLM 模型")

    # lamix update
    update_parser = subparsers.add_parser("update", help="检查并执行自更新")

    # lamix config
    config_parser = subparsers.add_parser("config", help="显示当前配置")

    # lamix vault
    vault_parser = subparsers.add_parser(
        "vault", help="本地密码保险库（加密存储，明文不上传 LLM）")
    vault_sub = vault_parser.add_subparsers(
        dest="vault_action", title="vault 子命令")
    vault_set = vault_sub.add_parser("set", help="写入键（值从 stdin/TTY 输入）")
    vault_set.add_argument("key")
    vault_set.add_argument("--stdin", action="store_true",
                           help="从 stdin 读一行作为值（管道/脚本迁移用）")
    vault_get = vault_sub.add_parser("get", help="输出明文（仅 TTY 交互）")
    vault_get.add_argument("key")
    vault_list = vault_sub.add_parser("list", help="列出全部键名")
    vault_del = vault_sub.add_parser("del", help="删除键")
    vault_del.add_argument("key")
    vault_run = vault_sub.add_parser(
        "run", help="注入 $LAMIX_SECRET 环境变量执行命令")
    vault_run.add_argument("key")
    vault_run.add_argument("cmd", nargs=argparse.REMAINDER, metavar="cmd",
                           help="命令（建议用 -- 分隔）")

    widget_parser = subparsers.add_parser("widget", help="macOS 桌面小部件（看 lamix 在跑的任务；可选安装）")
    widget_sub = widget_parser.add_subparsers(dest="widget_action")
    widget_install_p = widget_sub.add_parser("install", help="编译并安装桌面小部件 + 状态服务")
    widget_install_p.add_argument("--dry-run", action="store_true", help="只打印将要做的事")
    widget_install_p.add_argument("--lan", action="store_true", help="状态服务对局域网开放（默认只绑 127.0.0.1）")
    widget_sub.add_parser("uninstall", help="卸载")
    widget_sub.add_parser("status", help="看装没装")
    widget_sub.add_parser("open", help="打开网页版看板")
    board_parser = subparsers.add_parser("board", help="本机状态服务（lamix board serve / edit / status）")
    board_sub = board_parser.add_subparsers(dest="board_action")
    board_serve = board_sub.add_parser("serve", help="前台运行状态服务（launchd 用）")
    board_serve.add_argument("--port", type=int, default=8795)
    board_serve.add_argument("--host", default="127.0.0.1")
    board_sub.add_parser("edit", help="打开任务清单 board_tasks.json")
    board_sub.add_parser("status", help="看服务是否在跑")

    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    # 无子命令：Windows exe 或开发环境行为
    if args.command is None:
        _is_frozen = getattr(sys, "frozen", False)

        # Windows exe 双击：无参数直接进 CLI
        if _is_frozen and sys.platform == "win32":
            config = load_config()
            if not is_config_complete(config):
                try:
                    config = run_setup_wizard()
                except (KeyboardInterrupt, EOFError):
                    sys.exit(0)
                if not is_config_complete(config):
                    sys.exit(1)
            # 打包版：REPL 进程本身就是 daemon（自持飞书连接），
            # 自注册 daemon.pid，避免依赖外部 daemon 导致误判退出
            log_dir = Path.home() / ".lamix" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            write_pid_record(log_dir / "daemon.pid", os.getpid(), ROLE_DAEMON)

            _init_platform(config)
            if not _is_daemon_running() and not _is_watchdog_running():
                print_error("daemon 未运行，请先执行: lamix gateway start")
                sys.exit(1)
            _run_repl(config)
        elif _is_frozen and sys.platform == "darwin":
            # macOS Lamix.app 双击：弹 Terminal 直接进入对话模式
            # 命令串：gateway start（确保 daemon，已跑则秒过；未配置则先走向导）
            #         -> cli（对话 REPL）-> exit
            # 关闭 Terminal 只结束 REPL，daemon/watchdog 独立存活（飞书不受影响）
            import subprocess as _sp
            self_path = sys.executable
            _cmd = self_path + ' gateway start; ' + self_path + ' cli; exit'
            _sp.run([
                "osascript", "-e",
                'tell application "Terminal" to do script "' + _cmd + '"',
            ], check=False)
        else:
            # macOS/Linux 开发环境：显示帮助
            parser.print_help()
        return

    # 分发子命令
    if args.command == "cli":
        run_cli(args)
    elif args.command == "gateway":
        action = getattr(args, "gateway_action", None)
        if action == "start":
            gateway_start()
        elif action == "stop":
            gateway_stop(force=getattr(args, "force", False))
        elif action == "restart":
            gateway_restart(force=getattr(args, "force", False))
        elif action == "daemon-run":
            # frozen 环境下 watchdog/CLI 通过此内部子命令拉起 daemon 前台运行
            from src.daemon import main as _daemon_main
            _daemon_main()
        elif action == "watchdog-run":
            # frozen 环境下 CLI 通过此内部子命令拉起 watchdog 前台运行
            from src.watchdog import main as _watchdog_main
            _watchdog_main()
        elif action == "safe-mode-run":
            # frozen 环境下 daemon 通过此内部子命令拉起 safe_mode 前台运行
            from src.safe_mode import main as _safe_mode_main
            _safe_mode_main()
        else:
            # 无子命令：显示 gateway 子命令帮助
            print("用法: lamix gateway <子命令>")
            print("  start  启动 watchdog + daemon")
            print("  stop   停止 daemon + watchdog")
            print("  restart 重启 daemon + watchdog")
    elif args.command == "model":
        run_model(args)
    elif args.command == "update":
        run_update(args)
    elif args.command == "config":
        run_config(args)
    elif args.command == "widget":
        if sys.platform != "darwin":
            print_error("桌面小部件只支持 macOS")
            sys.exit(1)
        from src.board.widget_install import main as _widget_main
        _argv = [getattr(args, "widget_action", "") or "status"]
        if getattr(args, "dry_run", False):
            _argv.append("--dry-run")
        if getattr(args, "lan", False):
            _argv.append("--lan")
        _widget_main(_argv)
    elif args.command == "board":
        from src.board.server import main as _board_main
        _argv = [getattr(args, "board_action", "") or "status"]
        if _argv[0] == "serve":
            _argv += ["--port", str(a_port) if (a_port := getattr(args, "port", None)) else "8795", "--host", getattr(args, "host", None) or "127.0.0.1"]
        _board_main(_argv)
    elif args.command == "vault":
        run_vault(args)


if __name__ == "__main__":
    main()
