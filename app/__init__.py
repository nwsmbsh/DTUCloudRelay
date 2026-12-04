"""DTUCloudRelay —— 轻量级云端 DTU 双向 TCP 透传工具。"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime

__version__ = "1.3.1"

_TS_FMT = "%Y-%m-%d %H:%M:%S"

#: in_container() 的缓存。检测结果在进程生命周期内不会变，没必要每次请求都查文件。
_IN_CONTAINER: bool | None = None


def harden_stdio() -> None:
    """让 stdout/stderr 永不因"字符编不出来"而抛异常。

    Windows 中文环境下 stdout 默认是 GBK。启动横幅里有一个 ``⚠``（U+26A0）不在
    GBK 字符集内，于是 ``print`` 直接抛 ``UnicodeEncodeError`` —— 服务在打印横幅的
    那一刻就死了，连监听都没起来。这类崩溃的恶劣之处在于它**只跟运行环境的编码有关**：
    在 UTF-8 终端、IDE、或 `PYTHONIOENCODING=utf-8` 下完全复现不出来，
    而现场部署恰恰是 cmd.exe / GBK。

    这里**只放宽 ``errors``，不改 ``encoding``**：换成 UTF-8 会让 GBK 控制台里的
    中文全部变成乱码，那是用一个更烦人的问题换掉当前这个问题。改成 ``replace``
    之后，编不出来的字符显示成 ``?``，其余照常 —— 日志的可读性不受影响，
    而任何一处 ``print`` 都不可能再杀死进程。

    幂等，且对非 TextIOWrapper（已被重定向/替换）的流静默跳过。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            # 流已关闭或不支持重配置 —— 不该因为"日志更安全"这件事本身而崩掉
            pass


def in_container() -> bool:
    """是否运行在容器里（Docker / containerd / k8s），结果缓存。

    用途只有一个：Web 配置页要据此提示"改端口只生效一半"。Docker 的端口映射在
    **容器创建时**就固定了，之后改容器内监听不会重写宿主机的 iptables 规则 ——
    于是用户在页面上把 ``dtu_listen_port`` 改成 10067，容器内真的换了端口，
    现场 DTU 却拿到 ``Connection refused``。这是 Docker 的机制，代码改不了，
    唯一能做的是**在用户改之前就告诉他**。

    判定刻意保守：**只在确定时才返回 True**。误报会让裸机用户看到一条莫名其妙的
    警告，比漏报更烦人 —— 漏报只是回到改动前的行为，误报是凭空制造困惑。
    两个证据都是容器运行时留下的稳定痕迹：

    * ``/.dockerenv`` —— Docker 在容器根目录创建的空文件
    * ``/proc/1/cgroup`` 含 ``docker``/``containerd``/``kubepods`` —— PID 1 的 cgroup 路径

    读不到（Windows、精简镜像、权限受限）一律当作不在容器里。
    """
    global _IN_CONTAINER
    if _IN_CONTAINER is not None:
        return _IN_CONTAINER

    detected = False
    try:
        if os.path.exists("/.dockerenv"):
            detected = True
        else:
            with open("/proc/1/cgroup", "r", encoding="utf-8", errors="replace") as handle:
                cgroup = handle.read()
            detected = any(
                marker in cgroup for marker in ("docker", "containerd", "kubepods")
            )
    except (OSError, ValueError):
        # 文件不存在、没权限、或根本不是 Linux —— 都不是容器
        detected = False

    _IN_CONTAINER = detected
    return detected


def now_iso() -> str:
    """当前本地时间的 ISO8601 字符串（秒精度）。"""
    return datetime.fromtimestamp(time.time()).strftime(_TS_FMT)


def fmt_ts(ts: float | None) -> str | None:
    """把 epoch 秒格式化为可读字符串；None 原样返回。"""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts).strftime(_TS_FMT)


def human_bytes(n: int | float) -> str:
    """字节数转人类可读，用于日志输出。"""
    step = 1024.0
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < step or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= step
    return f"{value:.1f} TB"
