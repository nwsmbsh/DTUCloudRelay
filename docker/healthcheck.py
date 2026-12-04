#!/usr/bin/env python3
"""容器健康检查：探 Web 端口的 ``/api/health``。

为什么不把检查写成 Dockerfile 里的一行式命令：**设了 ``web_username`` 之后，
``/api/health`` 会返回 401**（认证中间件包住了所有路由），一行式检查会把
"服务活着、只是要求认证"误判成不健康，容器永远停在 ``unhealthy``。
所以这里显式把 401 当作存活证据 —— 能返回 401 就说明 HTTP 服务在正常应答，
而这正是健康检查要问的问题。

端口读 ``DTURELAY_WEB_PORT``（默认 9090）。注意配置优先级是
**数据库 > 环境变量 > 默认值**：库里存过 ``web_port`` 时以库为准，
此时要么改这个默认值，要么在 compose 里覆写 healthcheck 的 test 命令。
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

port = os.environ.get("DTURELAY_WEB_PORT", "9090")
url = f"http://127.0.0.1:{port}/api/health"

try:
    with urllib.request.urlopen(url, timeout=2) as response:
        sys.exit(0 if response.status == 200 else 1)
except urllib.error.HTTPError as exc:
    # 401 = 服务活着，只是要认证（web_username 非空时必然如此）
    sys.exit(0 if exc.code == 401 else 1)
except Exception:
    # 连不上 / 超时 / 端口配错 —— 不健康
    sys.exit(1)
