#!/usr/bin/env python3
"""本地调试客户端（参考实现）。

这是"本地开发机"那一侧的最小可用客户端：连上云端的本地接入端口，
声明要调试哪台 DTU，然后把云端的字节流转发到本机的一个 TCP 端口，
这样 Modbus Poll / 组态软件 / 自己写的采集程序指向 127.0.0.1 即可。

用法：
    # 看看现在有哪些设备在线
    python tools/local_client.py --host <云端IP> --list

    # 把唯一的在线设备桥接到本机 1502 端口
    python tools/local_client.py --host <云端IP> --bind '*'

    # 指定设备（IMEI），并开启上下线通知
    python tools/local_client.py --host <云端IP> --bind 861234567890123 --notify

之后把本地调试软件连到 127.0.0.1:1502 就能和 DTU 后面的设备通信了。

※ 这里搬运的是**原始字节**，云端不做任何协议转换。所以本地软件的工作模式
必须与现场设备的实际帧格式一致：
    * 现场是 Modbus RTU 从站（RS485 表 / PLC，DTU 纯透传）
      → 本地软件选「Modbus RTU over TCP」模式，不是普通「Modbus TCP」
    * 现场本身就是 Modbus TCP 从站
      → 本地软件用普通「Modbus TCP」模式
搞混了会表现为"连得上、发得出去、一个字节都收不回来"（RTU 从站收到带 MBAP 头
且没有 CRC 的帧，直接当噪声丢弃）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from typing import Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import harden_stdio  # noqa: E402

#: 云端可能注入的控制行前缀。仅 --notify 模式下才会出现。
CONTROL_PREFIXES = (b"NOTICE ", b"ERR ")


class BindAborted(RuntimeError):
    """重试期间本地端已经断开，没必要再试了。"""


# --------------------------------------------------------------------------- #
# 云端控制协议
# --------------------------------------------------------------------------- #
async def open_cloud(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(host, port)


async def list_devices(host: str, port: int) -> int:
    reader, writer = await open_cloud(host, port)
    try:
        writer.write(b"LIST\n")
        await writer.drain()

        head = (await reader.readline()).decode("ascii", "replace").strip()
        if not head.startswith("OK "):
            print(f"查询失败：{head}", file=sys.stderr)
            return 1
        count = int(head.split()[1])

        if count == 0:
            print("当前没有 DTU 在线。")
            return 0

        print(f"当前在线 {count} 台设备：\n")
        print(f"  {'设备标识':<24} {'接入IP':<18} {'已配对'}")
        print(f"  {'-' * 24} {'-' * 18} {'-' * 6}")
        for _ in range(count):
            line = (await reader.readline()).decode("ascii", "replace").strip()
            parts = line.split()
            # DEV <key> <ip> <online_since> <bound>
            if len(parts) >= 5:
                print(f"  {parts[1]:<24} {parts[2]:<18} {'是' if parts[4] == '1' else '否'}")
        return 0
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def bind(host: str, port: int, key: str, notify: bool) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """尝试绑定一次。失败抛 RuntimeError（由调用方决定要不要重试）。"""
    reader, writer = await open_cloud(host, port)
    command = f"BIND {key}" + (" NOTICE" if notify else "")
    writer.write((command + "\n").encode("ascii"))
    await writer.drain()

    reply = (await reader.readline()).decode("ascii", "replace").strip()
    if not reply.startswith("OK BOUND "):
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        raise RuntimeError(f"绑定失败：{reply}")

    return reader, writer


async def bind_with_retry(
    host: str,
    port: int,
    key: str,
    notify: bool,
    retry_min: float,
    retry_max: float,
    abort: Callable[[], bool] | None = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """无限重试直到绑定成功。

    为什么必须重试：BIND 会失败在两种**正常**情形上，而不是配置错误 ——

    * DTU 还没上线（``ERR NOT_FOUND``）。无人值守场景下这太常见了：现场 4G 重连、
      断电恢复、DTU 比本地软件起得晚，都会让设备暂时不在线。
    * 云端握手窗口只有 5 秒（``relay.HANDSHAKE_TIMEOUT``）。网络抖动下这条也可能超时。

    这两种都不是"标识写错了"，靠人工去点重连等于把无人值守变成有人值守。
    退避从 ``retry_min`` 起步翻倍涨到 ``retry_max`` 封顶，既不会在设备长期离线时
    把云端刷爆，也不会在设备刚上线时让人干等。

    ``abort`` 是个可选回调，返回 True 表示"别再试了"（用于本地端已经断开的场景）。
    """
    delay = retry_min
    attempt = 0
    while True:
        if abort is not None and abort():
            raise BindAborted("本地端已断开，放弃绑定")
        attempt += 1
        try:
            reader, writer = await bind(host, port, key, notify)
        except (OSError, RuntimeError) as exc:
            print(f"  绑定未成功（第 {attempt} 次）：{exc}；{delay:.0f} 秒后重试 …", file=sys.stderr)
            await asyncio.sleep(delay)
            delay = min(delay * 2, retry_max)
            continue
        if attempt > 1:
            print(f"  第 {attempt} 次尝试绑定成功。")
        return reader, writer


# --------------------------------------------------------------------------- #
# 字节桥接
# --------------------------------------------------------------------------- #
def classify(buffer: bytes) -> bool | None:
    """判断缓冲区开头是不是一条控制行。

    True = 确定是控制行；False = 确定是设备数据；None = 字节还不够，无法判断。
    只在 --notify 模式下需要这套判断 —— 纯净模式下所有字节都是设备数据。
    """
    for prefix in CONTROL_PREFIXES:
        if buffer.startswith(prefix):
            return True
        if prefix.startswith(buffer) and len(buffer) < len(prefix):
            return None
    return False


async def pipe_cloud_to_local(
    cloud: asyncio.StreamReader, local: asyncio.StreamWriter, notify: bool
) -> None:
    if not notify:
        # 纯净模式：一个字节都不解释，原样转发
        while True:
            chunk = await cloud.read(65536)
            if not chunk:
                return
            local.write(chunk)
            await local.drain()

    pending = bytearray()
    while True:
        chunk = await cloud.read(65536)
        if not chunk:
            if pending:
                local.write(bytes(pending))
                await local.drain()
            return

        pending.extend(chunk)
        while pending:
            verdict = classify(bytes(pending))
            if verdict is None:
                break  # 等更多字节再判断
            if verdict is False:
                local.write(bytes(pending))
                await local.drain()
                pending.clear()
                break

            newline = pending.find(b"\n")
            if newline == -1:
                break  # 控制行还没收全
            line = bytes(pending[:newline]).decode("ascii", "replace")
            del pending[: newline + 1]
            if line.startswith("NOTICE"):
                print(f"  [云端通知] {line}")
            else:
                print(f"  [云端通知] {line}", file=sys.stderr)


async def pipe_local_to_cloud(local: asyncio.StreamReader, cloud: asyncio.StreamWriter) -> None:
    while True:
        chunk = await local.read(65536)
        if not chunk:
            return
        cloud.write(chunk)
        await cloud.drain()


async def serve_one(
    local_reader: asyncio.StreamReader,
    local_writer: asyncio.StreamWriter,
    host: str,
    port: int,
    key: str,
    notify: bool,
    retry_min: float,
    retry_max: float,
) -> None:
    peer = local_writer.get_extra_info("peername") or ("?", 0)
    print(f"本地程序接入 {peer[0]}:{peer[1]}，正在绑定设备 {key} …")

    try:
        cloud_reader, cloud_writer = await bind_with_retry(
            host, port, key, notify, retry_min, retry_max,
            # 本地调试软件已经走了就没必要再占着云端重试（它会重新连上来）
            abort=lambda: local_writer.is_closing(),
        )
    except BindAborted as exc:
        print(f"  {exc}", file=sys.stderr)
        local_writer.close()
        return
    except OSError as exc:
        print(f"无法连接云端 {host}:{port}：{exc}", file=sys.stderr)
        local_writer.close()
        return

    print(f"已绑定 {key}，开始透传（{'通知模式' if notify else '纯净模式'}）。")

    tasks = [
        asyncio.create_task(pipe_cloud_to_local(cloud_reader, local_writer, notify)),
        asyncio.create_task(pipe_local_to_cloud(local_reader, cloud_writer)),
    ]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done | pending:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    finally:
        print(f"设备 {key} 的会话结束。")
        for writer in (cloud_writer, local_writer):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def run_bridge(
    host: str,
    port: int,
    key: str,
    listen_host: str,
    listen_port: int,
    notify: bool,
    retry_min: float,
    retry_max: float,
) -> int:
    # 启动时探一次，**只作提示、不阻断**：设备暂时不在线是正常状态（4G 重连、
    # 断电恢复、DTU 比本地软件起得晚），真正连不通时 serve_one 会自己退避重试。
    # 这一探的价值只是把"标识可能写错了"尽早说出来，而不是等本地软件连上来才发现。
    try:
        reader, writer = await bind(host, port, key, notify)
    except (OSError, RuntimeError) as exc:
        print(f"提示：启动时探测绑定未成功（{exc}）。", file=sys.stderr)
        print("      若设备只是尚未上线，本地软件接入后会自动重试绑定；"
              "若一直不通，用 --list 核对设备标识。", file=sys.stderr)
    else:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        print(f"启动探测：设备 {key} 当前可绑定。")

    def handler(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        asyncio.create_task(
            serve_one(r, w, host, port, key, notify, retry_min, retry_max)
        )

    server = await asyncio.start_server(handler, listen_host, listen_port)
    mode = "通知模式" if notify else "纯净模式"
    print("─" * 58)
    print(f"  DTU 云端 {host}:{port}   绑定设备 {key}   {mode}")
    print(f"  本地监听 {listen_host}:{listen_port}")
    print(f"  请把本地调试软件连到 {listen_host}:{listen_port}")
    print("  Ctrl+C 退出")
    print("─" * 58)
    sys.stdout.flush()

    try:
        async with server:
            await server.serve_forever()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    return 0


# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(
        description="DTU 云端透传的本地调试客户端",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    harden_stdio()
    parser.add_argument("--host", required=True, help="云端服务器地址")
    parser.add_argument("--port", type=int, default=9001, help="云端「本地接入端口」")
    parser.add_argument("--list", action="store_true", help="列出在线设备后退出")
    parser.add_argument("--bind", help="要绑定的设备标识（默认识别模式是 IMEI），* 表示唯一的在线设备")
    parser.add_argument("--listen", type=int, default=1502, help="本机对调试软件暴露的端口")
    parser.add_argument("--listen-host", default="127.0.0.1", help="本机监听地址")
    parser.add_argument("--notify", action="store_true", help="开启上下线通知（会向数据流注入控制行）")
    parser.add_argument("--retry-min", type=float, default=2.0,
                        help="绑定失败后的首次重试间隔（秒）")
    parser.add_argument("--retry-max", type=float, default=30.0,
                        help="重试间隔的上限（秒），退避翻倍到此为止")
    args = parser.parse_args()

    try:
        if args.list:
            return asyncio.run(list_devices(args.host, args.port))
        if not args.bind:
            parser.error("需要 --bind <设备标识> 或 --list")
        return asyncio.run(
            run_bridge(
                args.host, args.port, args.bind, args.listen_host, args.listen,
                args.notify, args.retry_min, args.retry_max,
            )
        )
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"无法连接云端 {args.host}:{args.port}：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
