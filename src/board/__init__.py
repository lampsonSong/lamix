"""lamix board：本机状态服务 + macOS 桌面小部件（`lamix widget install`）。

- activity.py  进程内「此刻在干什么」登记（daemon 里的 hooks 调用），落 ~/.lamix/activity.json
- tasks.py     后台任务声明（~/.lamix/board_tasks.json）+ 状态计算（标记 / 阶段 / 计数器）
- state.py     汇总 /api/state：任务 / 进程 / 定时任务 / 内存 / 探针 / 活动
- server.py    标准库 HTTP 服务（launchd 跑 `lamix board serve`）
- static/      网页版（无构建）；widget/  SwiftUI 小部件源码（`lamix widget install` 用 swiftc 编译）
"""

from __future__ import annotations
