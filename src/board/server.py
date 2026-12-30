"""lamix board serve：本机状态服务（Python 标准库，无依赖）。

  /api/state      全部状态 JSON（后台任务 / 进程 / 定时任务 / 内存 / 探针 / 此刻活动）
  /api/log?path=  看某条日志的尾部（只允许 /tmp/ 前缀）
  /               网页版看板（无构建）
launchd 由 `lamix widget install` 装（ai.lamix.taskboard → `lamix board serve`）；手动跑：lamix board serve [--port 8795] [--host 127.0.0.1]
"""

from __future__ import annotations

import argparse
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from src.board.state import collect_state
from src.board.tasks import LOG_WHITELIST, tail

_STATIC = Path(__file__).parent / "static"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:  # 安静
        pass

    def _send(self, body: bytes, ctype: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        if u.path == "/api/state":
            return self._json(collect_state())
        if u.path == "/api/log":
            q = parse_qs(u.query)
            path = (q.get("path") or [""])[0]
            n = min(int((q.get("n") or ["60"])[0]), 400)
            if not path.startswith(LOG_WHITELIST) or ".." in path:
                return self._json({"error": "path not allowed"}, 403)
            return self._json({"path": path, "tail": tail(path, n, 400)})
        if u.path in ("/", "/index.html"):
            f = _STATIC / "index.html"
            if not f.exists():
                return self._send("board static missing".encode(), "text/plain; charset=utf-8", 404)
            return self._send(f.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/health":
            return self._json({"ok": True, "ts": time.time()})
        self._json({"error": "not found"}, 404)


def serve(port: int, host: str) -> None:
    srv = ThreadingHTTPServer((host, port), _Handler)
    print(f"lamix board serving on http://{host}:{port}/", flush=True)
    srv.serve_forever()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lamix board")
    sub = ap.add_subparsers(dest="board_action")
    sp = sub.add_parser("serve", help="前台运行状态服务（launchd 用这个）")
    sp.add_argument("--port", type=int, default=8795)
    sp.add_argument("--host", default="127.0.0.1")
    sub.add_parser("edit", help="打开任务清单 board_tasks.json")
    sub.add_parser("status", help="看服务是否在跑")
    a = ap.parse_args(argv)
    if a.board_action == "serve":
        os.environ.setdefault("TZ", "Asia/Shanghai")
        try:
            time.tzset()
        except Exception:  # noqa: BLE001
            pass
        serve(a.port, a.host)
        return 0
    if a.board_action == "edit":
        from src.board.tasks import config_path, load_config
        load_config()
        import subprocess
        editor = os.environ.get("EDITOR") or "open"
        subprocess.Popen([editor, str(config_path())] if editor != "open" else ["open", str(config_path())])
        print(f"任务清单：{config_path()}")
        return 0
    if a.board_action == "status":
        from src.board.widget_install import status
        print(status())
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
