#!/usr/bin/env python3
"""DTUCloudRelay 入口。

装配顺序（见 docs/DESIGN.md §3.2）：
    Database → Config → RelayHub（数据面）→ FastAPI（控制面）→ uvicorn

数据面与控制面共用同一个 event loop：asyncio 保证 Web 请求不会阻塞转发，
而所有 SQLite 写操作都已隔离到单写者队列，因此转发路径上没有任何阻塞调用。

用法：
    python run.py
    python run.py --port 9090 --dtu-port 9000 --local-port 9001
    nohup python run.py > relay.log 2>&1 &
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
import time
from pathlib import Path
from typing import Any

import uvicorn

from app import __version__, harden_stdio, now_iso
from app.config import Config
from app.db import Database
from app.relay import RelayHub
from app.web import EventBroker, create_app

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = BASE_DIR / "data" / "dtu_relay.db"

#: 日志清理间隔（秒）
RETENTION_INTERVAL = 86400.0

log = logging.getLogger("dturelay")


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="DTU 云端双向 TCP 透传工具（纯透传，不解析任何协议）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default=None, help="Web 监听地址（覆盖数据库配置）")
    parser.add_argument("--port", type=int, default=None, help="Web 管理端口（覆盖数据库配置）")
    parser.add_argument("--dtu-port", type=int, default=None, help="DTU 接入端口（覆盖数据库配置）")
    parser.add_argument("--local-port", type=int, default=None, help="本地开发机接入端口（覆盖数据库配置）")
    parser.add_argument("--id-mode", default=None,
                        help="设备识别模式 imei/ip/ip:port（覆盖数据库配置）")
    parser.add_argument("--register-mode", default=None,
                        help="注册包识别模式 auto/line/imei/none（覆盖数据库配置）")
    parser.add_argument("--register-timeout-ms", type=int, default=None,
                        help="等待注册包超时毫秒（覆盖数据库配置）")
    parser.add_argument("--register-max-bytes", type=int, default=None,
                        help="注册包长度上限字节（覆盖数据库配置）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 数据库文件路径")
    parser.add_argument("--log-level", default=None, help="进程日志级别 DEBUG/INFO/WARN/ERROR")
    parser.add_argument("--version", action="version", version=f"DTUCloudRelay {__version__}")
    return parser.parse_args(argv)


def _cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    pairs = {
        "web_host": args.host,
        "web_port": args.port,
        "dtu_listen_port": args.dtu_port,
        "local_listen_port": args.local_port,
        "log_level": args.log_level,
        "id_mode": args.id_mode,
        "register_mode": args.register_mode,
        "register_timeout_ms": args.register_timeout_ms,
        "register_max_bytes": args.register_max_bytes,
    }
    return {key: value for key, value in pairs.items() if value is not None}


def setup_logging(level: str) -> None:
    # 必须在加任何 handler 之前：Windows/GBK 控制台下，日志里一个 GBK 编不出的字符
    # 就足以让进程在启动阶段直接崩掉（横幅里的 ⚠ 曾实测触发过；现已换成 GBK 内的 ※）。
    harden_stdio()
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    if root.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    root.addHandler(handler)
    # uvicorn 的访问日志会淹没转发日志，统一压到 WARNING
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# 后台维护任务
# --------------------------------------------------------------------------- #
async def retention_loop(db: Database, cfg: Config) -> None:
    """每天投递一次过期日志清理。真正的删除由单写者队列执行。"""
    while True:
        await asyncio.sleep(RETENTION_INTERVAL)
        try:
            db.schedule_purge(cfg.log_retention_days)
        except Exception:  # noqa: BLE001 - 维护任务失败不影响服务
            log.exception("日志清理投递失败")


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
async def amain(args: argparse.Namespace) -> int:
    # ---- 1. 存储层：必须最先就绪，配置从这里读 ----
    db = Database(args.db)
    db.open()
    # 必须在 start_writer() 之前：此刻还没有并发写者，可以安全直连写连接
    stale = db.reset_online_flags()
    db.start_writer()

    # ---- 2. 配置：环境变量 → 数据库 → 命令行 ----
    cfg = Config()
    cfg.apply_env()
    cfg.apply_stored(db.get_configs())
    overrides, errors = cfg.validate(_cli_overrides(args))
    if errors:
        print("命令行参数非法：" + "；".join(errors), file=sys.stderr)
        await db.close()
        return 2
    cfg.set_checked(overrides)

    setup_logging(cfg.log_level)

    # ---- 3. 数据面与控制面 ----
    broker = EventBroker(cfg, db)
    relay = RelayHub(cfg, db, broker.publish)
    retention_task: asyncio.Task[None] | None = None

    try:
        await relay.start()
    except OSError as exc:
        log.error(
            "监听端口绑定失败：%s\n"
            "请检查 DTU 端口 %s:%s 与本地端口 %s:%s 是否被占用。",
            exc,
            cfg.dtu_listen_host, cfg.dtu_listen_port,
            cfg.local_listen_host, cfg.local_listen_port,
        )
        await db.close()
        return 1

    retention_task = asyncio.create_task(retention_loop(db, cfg), name="log-retention")

    relay.log_event(
        "INFO", "SYSTEM",
        f"服务启动 v{__version__}｜DTU 监听 {cfg.dtu_listen_host}:{cfg.dtu_listen_port}"
        f"｜本地接入 {cfg.local_listen_host}:{cfg.local_listen_port}"
        f"｜设备识别模式 {cfg.id_mode}"
        f"｜注册包识别 {cfg.register_mode}（超时 {cfg.register_timeout_ms} ms"
        f" / 上限 {cfg.register_max_bytes} 字节）",
    )
    if stale:
        relay.log_event("WARN", "SYSTEM", f"检测到上次进程遗留的 {stale} 条在线记录，已重置为离线")
    if not cfg.web_username:
        # 单填密码是最常见的半套配置：库里存了 web_password、界面也回显着，
        # 但认证开关（只看 web_username）仍是关的 —— 用户以为"密码设过了"。
        # 光说"未启用认证"不够，得点出他填的那半截在哪、为什么没起作用。
        relay.log_event(
            "WARN", "SYSTEM",
            "Web 管理后台未启用认证，公网部署请务必设置用户名与密码"
            + (
                "（检测到已设置登录密码，但用户名为空 —— 认证不会生效，"
                "请在配置页把「登录用户名」也填上）"
                if cfg.web_password else ""
            ),
        )
    elif cfg.using_default_password:
        # 出厂默认口令（D24）。**这条告警的存在理由就是让默认值尽快消失** ——
        # 默认带凭据只是"把门关上"，一个公开的 admin/123456 挡得住扫描器，
        # 挡不住任何一个知道这个项目的人。所以启动时每次都喊一遍。
        relay.log_event(
            "WARN", "SYSTEM",
            f"Web 管理后台仍在使用出厂默认账号（{cfg.web_username} / 默认口令）—— "
            "公网部署请立即在配置页改成自己的密码",
        )

    _print_banner(cfg)

    # ---- 4. 控制面 ----
    app = create_app(cfg, db, relay, broker)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=cfg.web_host,
            port=cfg.web_port,
            log_level="warning",
            access_log=False,
            loop="asyncio",
            server_header=False,
        )
    )

    try:
        await server.serve()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        log.info("正在关闭……")
        if retention_task is not None:
            retention_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await retention_task
        await relay.stop()
        await db.flush()
        await db.close()
        log.info("已安全退出")
    return 0


def _print_banner(cfg: Config) -> None:
    # 横幅用 print 而不是日志，所以也要自己保证编码安全（setup_logging 里那次
    # harden_stdio 只覆盖了 logging 的 handler；直接 print 走的是同一个 stdout，
    # 幂等调用一次最省心）
    harden_stdio()
    line = "─" * 58
    print(line)
    print(f"  DTUCloudRelay v{__version__}  已启动  {now_iso()}")
    print(line)
    print(f"  DTU 接入端口   : {cfg.dtu_listen_host}:{cfg.dtu_listen_port}")
    print(f"  本地开发机接入 : {cfg.local_listen_host}:{cfg.local_listen_port}")
    print(f"  Web 管理后台   : http://{cfg.web_host}:{cfg.web_port}")
    if cfg.web_username:
        # 口令本身**不打出来**（哪怕它是公开的出厂常量）：日志会被转发、截图、贴群，
        # 让"密码"这两个字出现在那里只会教人习惯性地忽略它。
        print(
            f"  Web 认证       : 已启用（用户 {cfg.web_username}）"
            + (" ※ 仍在使用出厂默认口令，公网部署请立即修改" if cfg.using_default_password else "")
        )
    elif cfg.web_password:
        print("  Web 认证       : 未启用 ※ 已填了密码但用户名为空，认证不会生效")
    else:
        print("  Web 认证       : 未启用 ※ 公网部署请设置 web_username / web_password")
    print(line)
    print("  本地调试客户端连接后发送以下任意一行即可开始透传：")
    print("      BIND *              ← 自动绑定唯一在线设备")
    print("      BIND <设备标识>     ← 绑定指定设备（默认识别模式是 IMEI，即注册包里的号码）")
    print("      LIST                ← 列出当前在线设备")
    print(line)
    sys.stdout.flush()


def _pick_runner():
    """Linux/macOS 优先用 uvloop，Windows 或未安装时退回标准 asyncio。"""
    if sys.platform != "win32":
        try:
            import uvloop  # type: ignore[import-not-found]
            # 快速冒烟：有些内核/容器组合下 uvloop 会 SIGABRT
            uvloop.run(asyncio.sleep(0))
        except Exception:
            pass
        else:
            return uvloop.run
    return asyncio.run


def main() -> int:
    args = parse_args()
    return _pick_runner()(amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
