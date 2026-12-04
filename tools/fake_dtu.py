#!/usr/bin/env python3
"""模拟 DTU 上线：连上云端 DTU 端口，发送注册包（裸 IMEI），然后保持在线。

用于在没有真设备时验证「设备识别模式 = imei」这条链路是否通，以及
设备页 / 台账 / 分组 / 本地绑定这些功能。

用法：
    python tools/fake_dtu.py                       # 默认 3 台，保持在线
    python tools/fake_dtu.py --count 5
    python tools/fake_dtu.py --hold 60             # 保持 60 秒后退出
    python tools/fake_dtu.py --imei 866000000000001
    python tools/fake_dtu.py --mode line           # 发 "<IMEI>\\r\\n" 而不是裸 IMEI
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import harden_stdio  # noqa: E402

import socket  # noqa: E402

#: 一批看起来像真的 IMEI（15 位，前缀 86 = 中国）
DEFAULT_IMEIS = [
    "866000000000001",
    "867935000000001",
    "867935000000002",
    "860123456789012",
    "869999000000777",
]


def connect(host: str, port: int, imei: str, mode: str) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=5)
    if mode == "line":
        sock.sendall(imei.encode() + b"\r\n")
    elif mode == "none":
        pass
    else:
        sock.sendall(imei.encode())
    return sock


def main() -> int:
    harden_stdio()
    parser = argparse.ArgumentParser(description="模拟 DTU 上线（发注册包后保持连接）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000, help="云端 DTU 接入端口")
    parser.add_argument("--count", type=int, default=3, help="模拟几台设备")
    parser.add_argument("--imei", action="append", default=[], help="指定 IMEI（可重复）")
    parser.add_argument("--mode", choices=("imei", "line", "none"), default="imei",
                        help="注册包格式：imei=裸 IMEI / line=带换行 / none=不发")
    parser.add_argument("--hold", type=float, default=0, help="保持秒数（0 = 一直保持，Ctrl+C 退出）")
    args = parser.parse_args()

    imeis = args.imei or DEFAULT_IMEIS[: max(args.count, 0)]
    socks: list[socket.socket] = []

    print("─" * 58)
    print(f"  模拟 DTU 接入 {args.host}:{args.port}   注册包模式 {args.mode}")
    print("─" * 58)
    for imei in imeis:
        try:
            socks.append(connect(args.host, args.port, imei, args.mode))
            shown = imei if args.mode != "none" else "(不发注册包)"
            print(f"  ✓ 已上线 {shown}")
        except OSError as exc:
            print(f"  ✗ {imei} 连接失败：{exc}", file=sys.stderr)

    if not socks:
        print("没有任何设备上线。", file=sys.stderr)
        return 1

    print(f"\n共 {len(socks)} 台保持在线中", end="")
    print("，Ctrl+C 退出。" if not args.hold else f"，{args.hold:.0f} 秒后自动断开。")
    sys.stdout.flush()

    try:
        deadline = time.time() + args.hold if args.hold else None
        while True:
            if deadline is not None and time.time() >= deadline:
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，正在断开 …")

    for sock in socks:
        sock.close()
    print(f"已断开 {len(socks)} 台设备。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
