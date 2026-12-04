#!/usr/bin/env python3
"""抓取 DTU 的注册包与心跳包，把原始字节摊开看。

用途：现场首次接入一台新 DTU 时，先用它确认三件事 ——
  1. 建连后 DTU 到底发了什么（注册包的确切格式）；
  2. 有没有配心跳包、内容是什么、周期多长；
  3. 注册包是"裸 IMEI"，还是外面包了一层（帧头/长度/校验）。

**为什么不靠猜手册**：注册包格式由 DTU 型号 + 现场配置共同决定，同一个型号不同
批次都可能不一样。实测一次比读十页文档可靠，而且只需 30 秒。

用法：
    python tools/capture_register.py                 # 监听 9000
    python tools/capture_register.py --port 19000    # 换端口（避开在跑的服务）
    python tools/capture_register.py --seconds 180   # 跑 3 分钟后自动退出

把 DTU 的「服务器地址/端口」指向本机 IP + 该端口，工作模式 **TCP Client**，
然后给 DTU 断电重上电（或重启），它就会连过来。Ctrl+C 结束。

本工具**只监听、不回任何字节**。DTU 侧通常不会在意，但如果你要它停在连上状态，
别在收到数据后关掉 —— 让脚本自己跑满 --seconds。
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import harden_stdio  # noqa: E402

HOST = "0.0.0.0"

#: 汇总用：所有连接的第一块数据，用于最后给结论
_first_chunks: list[tuple[str, bytes, float]] = []
_lock = threading.Lock()


def stamp() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def hexdump(data: bytes, width: int = 16) -> str:
    """摊成 `偏移  十六进制  |ASCII|` 三列，便于肉眼看帧头与分隔符。"""
    lines = []
    for off in range(0, len(data), width):
        chunk = data[off:off + width]
        hexpart = " ".join(f"{b:02X}" for b in chunk)
        asciipart = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"    {off:04X}  {hexpart:<{width * 3 - 1}} |{asciipart}|")
    return "\n".join(lines)


def describe(data: bytes) -> str:
    """给一块数据贴几个标签，省得每次自己数。"""
    tags = []
    tags.append(f"{len(data)} 字节")
    if data.endswith(b"\n"):
        tags.append("以 \\n 结尾 → 文本行模式可用")
    elif data.endswith(b"\r\n"):
        tags.append("以 \\r\\n 结尾")
    if all(32 <= b < 127 or b in (9, 10, 13) for b in data):
        tags.append("全部为可见 ASCII")
    else:
        nonprint = sum(1 for b in data if not (32 <= b < 127))
        tags.append(f"含 {nonprint} 个非可见字节")
    return "，".join(tags)


def handle(conn: socket.socket, addr: tuple[str, int]) -> None:
    peer = f"{addr[0]}:{addr[1]}"
    opened = time.time()
    print(f"\n{'=' * 72}")
    print(f"[{stamp()}] → 连接建立  {peer}")
    print(f"{'=' * 72}")

    index = 0
    total = 0
    try:
        while True:
            data = conn.recv(65536)
            if not data:
                print(f"[{stamp()}] ← 对端关闭连接  {peer}")
                break
            index += 1
            total += len(data)
            elapsed = time.time() - opened
            print(f"\n[{stamp()}] 第 {index} 块  (+{elapsed:.3f}s)  {describe(data)}")
            print(hexdump(data))
            if index == 1:
                with _lock:
                    _first_chunks.append((peer, data, elapsed))
    except OSError as exc:
        print(f"[{stamp()}] × 连接异常  {peer}：{exc}")
    finally:
        conn.close()
        print(f"[{stamp()}] —— 本次连接合计 {index} 块 / {total} 字节"
              f"，持续 {time.time() - opened:.1f}s")


def summarise() -> None:
    """打印结论：这才是整个脚本存在的意义。"""
    print(f"\n{'=' * 72}")
    print("结论")
    print(f"{'=' * 72}")
    with _lock:
        chunks = list(_first_chunks)

    if not chunks:
        print("  没有收到任何数据。逐项检查：")
        print("    · DTU 的服务器地址/端口是否指向了本机这台机器的这个端口")
        print("    · 工作模式是 **TCP Client** 吗（UDP 连不过来，本工具只监听 TCP）")
        print("    · DTU 是否真的重新上电了（很多 DTU 只在建连瞬间发注册包）")
        print("    · 中间有没有 NAT/防火墙拦掉入站连接")
        return

    peer, first, elapsed = chunks[0]
    print(f"  首块来自 {peer}，在建连后 {elapsed:.3f}s 到达，{len(first)} 字节\n")

    if first.endswith(b"\n"):
        text = first.rstrip(b"\r\n")
        if text and all(32 <= b < 127 for b in text):
            print("  √ 注册包是「文本行」：可直接用 register_mode=line")
            print(f"     解析出的设备标识将是： {text.decode('ascii')!r}")
            print(f"     对应配置： register_mode = line")
        else:
            print("  ※ 以 \\n 结尾，但行内含非可见字节 —— 不是纯文本行。")
            print("     需要 register_mode=prefix（前缀+长度），或让 DTU 侧改用纯 ASCII 注册包")
    else:
        print("  ※ 注册包**不以 \\n 结尾**，当前设计的 register_mode=line 不适用。")
        print("     需要按「帧头 + 长度/校验」解析，即新增 register_mode=prefix。")
        print("     请把上面这段十六进制发我，我据此定前缀与长度域的位置。")

    if len(chunks) > 1:
        print("\n  另外还抓到了其它连接的首块数据（可能来自其它 DTU 或重连），"
              "格式若不同要一并考虑。")


def main() -> int:
    harden_stdio()
    parser = argparse.ArgumentParser(description="抓取 DTU 注册包 / 心跳包")
    parser.add_argument("--port", type=int, default=9000, help="监听端口（默认 9000）")
    parser.add_argument("--host", default=HOST, help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--seconds", type=int, default=0,
                        help="运行多少秒后自动汇总退出；0 = 一直跑到 Ctrl+C")
    args = parser.parse_args()

    # 刻意不开 SO_REUSEADDR。Windows 上它会让你**抢占另一个进程正在监听的端口**，
    # 于是这个诊断脚本会悄悄把线上 relay 的 9000 抢走，而你看不出任何异常 ——
    # 这正是 docs/DESIGN.md §8.1 记录过的那个坑。这里宁可启动失败也要报清楚。
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind((args.host, args.port))
    except OSError as exc:
        print(f"× 无法监听 {args.host}:{args.port} —— {exc}")
        print("  端口多半被占用了（比如 relay 正在跑）。换 --port 或先停掉服务。")
        print("  **不要**靠 SO_REUSEADDR 硬抢：Windows 上会把别人的监听顶掉且不报错。")
        return 1
    server.listen(8)

    print(f"监听 {args.host}:{args.port}，等待 DTU 连入…")
    print("把 DTU 的服务器地址/端口指向本机，工作模式选 TCP Client，然后重启 DTU。")
    if args.seconds:
        print(f"{args.seconds} 秒后自动汇总退出。")
    print("Ctrl+C 可随时结束。")
    server.settimeout(1.0)

    deadline = time.time() + args.seconds if args.seconds else None
    threads: list[threading.Thread] = []
    try:
        while True:
            if deadline and time.time() >= deadline:
                break
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            thread = threading.Thread(target=handle, args=(conn, addr), daemon=True)
            thread.start()
            threads.append(thread)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，汇总中…")
    finally:
        server.close()
        for thread in threads:
            thread.join(timeout=2.0)

    summarise()
    return 0


if __name__ == "__main__":
    sys.exit(main())
