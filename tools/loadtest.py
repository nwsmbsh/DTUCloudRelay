#!/usr/bin/env python3
"""转发性能压测：对应 docs/DESIGN.md §12 验收标准 10。

验证「Web 界面只做展示，不干涉数据」这条硬性要求：
在满速双向灌数据的同时，用后台线程持续轰炸 Web API，
然后校验字节完整性、吞吐量与 API 延迟。

用法：
    python tools/loadtest.py                 # 默认 32 MB 双向
    python tools/loadtest.py --size 128      # 128 MB 双向
    python tools/loadtest.py --no-web-load   # 对照组：不施加 Web 负载
"""

from __future__ import annotations

import argparse
import hashlib
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import harden_stdio  # noqa: E402
from harness import Server, api, connect, recv_line, wait_for  # noqa: E402

MB = 1024 * 1024


def drain_into(sock: socket.socket, total: int, digest, deadline: float) -> int:
    """把 socket 上收到的数据喂给 hasher，直到收满 total 字节。"""
    received = 0
    sock.settimeout(max(1.0, deadline - time.time()))
    while received < total:
        chunk = sock.recv(min(262144, total - received))
        if not chunk:
            raise ConnectionError(f"对端提前关闭，只收到 {received}/{total} 字节")
        digest.update(chunk)
        received += len(chunk)
    return received


def web_hammer(stop: threading.Event, stats: dict) -> None:
    """后台线程：持续请求 Web API 并记录延迟。"""
    paths = ["/api/overview", "/api/devices", "/api/logs?limit=50"]
    index = 0
    while not stop.is_set():
        path = paths[index % len(paths)]
        index += 1
        start = time.perf_counter()
        try:
            status, _ = api(path)
            if status != 200:
                stats["errors"] += 1
        except Exception:  # noqa: BLE001
            stats["errors"] += 1
            stats["slow"] += 1
            continue
        elapsed = time.perf_counter() - start
        stats["count"] += 1
        stats["total"] += elapsed
        stats["max"] = max(stats["max"], elapsed)
        if elapsed > 1.0:
            stats["slow"] += 1


def run_direction(label: str, sender: socket.socket, receiver: socket.socket, size: int) -> tuple[bool, float]:
    payload = os.urandom(size)
    expected = hashlib.sha256(payload).hexdigest()
    digest = hashlib.sha256()

    start = time.perf_counter()
    deadline = start + 300.0

    def send_all() -> None:
        sender.sendall(payload)

    sender_thread = threading.Thread(target=send_all, daemon=True)
    sender_thread.start()

    received = drain_into(receiver, size, digest, deadline)
    sender_thread.join(timeout=60)
    elapsed = time.perf_counter() - start

    actual = digest.hexdigest()
    ok = received == size and actual == expected
    rate = size / elapsed / MB if elapsed > 0 else 0.0

    print(
        f"  {label:14} {size / MB:7.1f} MB  {elapsed:6.2f}s  "
        f"{rate:7.1f} MB/s  SHA256 {'一致 √' if actual == expected else '不一致 ×'}"
    )
    return ok, rate


def main() -> int:
    harden_stdio()
    parser = argparse.ArgumentParser(description="DTU 透传性能压测")
    parser.add_argument("--size", type=int, default=32, help="每个方向的传输量（MB）")
    parser.add_argument("--no-web-load", action="store_true", help="不施加 Web 并发负载（对照组）")
    args = parser.parse_args()

    size = args.size * MB
    srv = Server()
    srv.start("--log-level", "WARN")

    print(f"服务 PID={srv.proc.pid}  DTU={srv.dtu_port}  LOCAL={srv.local_port}  WEB={srv.web_port}")
    print(f"每方向 {args.size} MB，双向共 {args.size * 2} MB\n")

    try:
        if not srv.wait_ready():
            print("服务未能启动：")
            print(srv.server_output())
            return 1

        dtu = connect(srv.dtu_port, timeout=30)
        local = connect(srv.local_port, timeout=30)

        # DTU 连上后，云端要等 register_timeout_ms（默认 3 秒）才确定它的设备标识：
        # 这期间 _dtu 里还没有这台设备，此刻发 BIND * 会得到 ERR NO_DEVICE。
        # 先等设备出现在设备列表里再绑，否则这个脚本会随机地"绑定失败"——
        # 而它要测的是转发性能，不是绑定时序。
        if not wait_for(lambda: api("/api/devices")[1].get("items"), timeout=10):
            print("DTU 未在预期时间内出现在设备列表中")
            return 1

        local.sendall(b"BIND *\n")
        reply = recv_line(local)
        if not reply.startswith("OK BOUND "):
            print(f"绑定失败：{reply!r}")
            return 1

        # 等设备页确认已配对，确保测量的是真实透传路径
        time.sleep(0.3)

        stop = threading.Event()
        stats = {"count": 0, "errors": 0, "slow": 0, "total": 0.0, "max": 0.0}
        hammer = threading.Thread(target=web_hammer, args=(stop, stats), daemon=True)

        if not args.no_web_load:
            hammer.start()
            print("已启动 Web 并发负载线程（持续请求 总览 / 设备 / 日志）\n")
        else:
            print("对照组：不施加 Web 负载\n")

        ok_up, _ = run_direction("DTU → 本地", dtu, local, size)
        ok_down, _ = run_direction("本地 → DTU", local, dtu, size)

        stop.set()
        if hammer.is_alive():
            hammer.join(timeout=15)

        print()
        if stats["count"]:
            avg_ms = stats["total"] / stats["count"] * 1000
            print(
                f"  Web API 并发：{stats['count']} 次请求，"
                f"平均 {avg_ms:.1f} ms，最大 {stats['max'] * 1000:.1f} ms，"
                f"失败 {stats['errors']} 次，超 1s {stats['slow']} 次"
            )
            if stats["errors"] or stats["slow"]:
                print("  ※ 转发期间 Web 响应出现劣化，检查是否有阻塞调用混进了事件循环")

        # 透传结束后 Web 应当仍然正常
        status, overview = api("/api/overview")
        device_ok = overview.get("total_rx_bytes", 0) >= size
        print(
            f"  结束后总览：HTTP {status}，累计接收 {overview.get('total_rx_bytes', 0) / MB:.1f} MB，"
            f"在线设备 {overview.get('online_count')}"
        )

        all_ok = ok_up and ok_down and status == 200 and device_ok and not stats["errors"]
        print("\n" + "=" * 62)
        print("结论：字节完整、Web 无损" if all_ok else "结论：存在异常，见上方明细")
        print("=" * 62)
        return 0 if all_ok else 1

    finally:
        srv.kill()


if __name__ == "__main__":
    raise SystemExit(main())
