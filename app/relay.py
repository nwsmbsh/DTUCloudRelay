"""TCP 双向透传核心。

本模块是整个项目唯一关心性能的地方，也是唯一不依赖 Web 的模块
（依赖方向严格单向：web → relay → db → config，见 docs/DESIGN.md §3.2）。

两条铁律：
  1. 转发路径上零解析、零修改、零缓冲重组。``read()`` 拿到什么字节就 ``write()`` 什么字节。
  2. 转发路径绝不触碰数据库和文件。字节计数、最后通信时间只写内存，
     由独立的 flusher 每 10 秒批量落库。

配对模型（docs/DESIGN.md §4.3.4）：
  * 每个 DTU 会话自带一个读循环，未配对时读到的数据直接丢弃，不做任何缓冲。
  * 每个本地会话握手完成后也有一个读循环。
  * "配对"只是把 ``dtu.peer`` 与 ``local.target`` 互相指过去，不新建任务。
  * 因此同一个 writer 永远只有一个生产者协程，不需要额外加锁。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections import deque
from typing import Any, Callable

from . import fmt_ts, human_bytes, now_iso
from .config import RELOAD_KEYS, Config
from .db import Database

log = logging.getLogger(__name__)

#: 本地开发机接入后的握手超时（秒）
HANDSHAKE_TIMEOUT = 5.0
#: 控制行最大长度（含换行符之前的正文）
MAX_LINE = 256
#: 设备计数落库间隔（秒）
FLUSH_INTERVAL = 10.0
#: 关闭连接时的等待上限（秒）
CLOSE_TIMEOUT = 3.0

#: 已经认出 IMEI、只差确认"后面有没有紧跟一个分隔符"时的额外等待（秒）。
#: 不为 0 是因为 DTU 可能把 \r\n 拆成单独一次 write —— TCP 会把它们并进同一个
#: 数据块，但分两次 write 落到同一段里也完全合法。这点时间足够让分隔符赶到，
#: 不至于让它变成流里多出来的一个字节。
DELIM_GRACE = 0.05
#: 注册 ID 的最大长度（字符）。超过即判定不是注册包 —— 一个几百字节的"设备
#: 标识"只可能是被误认的报文，放行走透传才是对的。
REGISTER_ID_MAX = 64
#: IMEI 的数字位数区间
IMEI_MIN_DIGITS = 14
IMEI_MAX_DIGITS = 16

#: 监测事件里单块十六进制的展示上限（字节）。超出即截断并标 truncated ——
#: 一个 64 KB 的大包原样推到页面上会把浏览器刷爆。
MONITOR_CHUNK_MAX = 1024
#: 单个监测 SSE 客户端的积压上限，满了丢事件，绝不阻塞转发
MONITOR_QUEUE_MAXSIZE = 500
#: 监测 SSE 的轮询间隔（秒）：chunks 停了就靠它发现"已经配对，该停抓了"
MONITOR_POLL = 1.0

#: 匹配器判定结果
MATCH = "match"        # 命中：可消费 size 字节
NEED_MORE = "more"     # 字节还不够，看不出结果
NEED_DELIM = "delim"   # ID 已经确定，只在等"可能紧跟着的分隔符"
NO_MATCH = "no"        # 确定不是注册包，立刻放行，不再等

#: 匹配器签名：返回 (判定, 消费字节数)。final=True 表示"不再等新字节了，就现在判"。
Matcher = Callable[[bytes, bool], "tuple[str, int]"]

Event = dict[str, Any]
Emit = Callable[[Event], None]

#: 监听器名称 → (地址配置键, 端口配置键, 中文名)
_LISTENER_SPEC: dict[str, tuple[str, str, str]] = {
    "dtu": ("dtu_listen_host", "dtu_listen_port", "DTU"),
    "local": ("local_listen_host", "local_listen_port", "本地开发机"),
}


# --------------------------------------------------------------------------- #
# 注册包匹配器（docs/DESIGN.md §4.3.7）
#
# 这是整个项目**唯一**一处云端会主动消费字节的地方，所以每个判断都偏向
# "认不出来"而不是"多认一点"：认不出来的代价是退回源 IP 识别，认错的代价是
# 把真实报文吞掉 —— 后者是静默的数据损坏，绝不可接受。
# --------------------------------------------------------------------------- #
def match_imei(buf: bytes, final: bool = False) -> tuple[str, int]:
    """裸 IMEI：建连后紧跟着的 14~16 位 ASCII 数字，后面没有任何分隔符。

    刻意**不**吃后面可能跟着的 CR/LF —— 那种形态（``<IMEI>\\n``）用 ``line`` 模式。
    两个模式各管一种形态、互不重叠，就不会出现"要不要多吃一个字节"的猜测：
    而那个猜测一旦猜错，要么漏一个字节、要么吃掉报文的第一个字节。
    """
    end = 0
    while end < len(buf) and end < IMEI_MAX_DIGITS and 0x30 <= buf[end] <= 0x39:
        end += 1

    if end < IMEI_MIN_DIGITS:
        # 开头不是数字（如 Modbus 的 0x01）或数字太少 —— 不可能再变成 IMEI 了
        if end < len(buf) or final:
            return NO_MATCH, 0
        return NEED_MORE, 0

    if end == IMEI_MAX_DIGITS:
        return MATCH, end          # 已到位数上限，没有更长的可能了
    if end == len(buf) and not final:
        # 位数已经够判定成一个 IMEI 了，只是无法确定后面还有没有下一位数字。
        # 这属于 NEED_DELIM 而不是 NEED_MORE：不能干等满整个超时，
        # 否则一台只上送裸 IMEI 的 DTU 每次重连都要白等 3 秒才上线。
        return NEED_DELIM, end
    return MATCH, end


def match_auto(buf: bytes, final: bool = False) -> tuple[str, int]:
    """裸 IMEI，后面若**紧跟**一个 CR/LF 则一并消费（默认模式）。

    比 ``match_imei`` 多这一步，是为了同时兼容 ``<IMEI>`` 与 ``<IMEI>\\n`` 两种
    现场形态。已知代价：若 DTU 不发分隔符、而设备的第一条响应恰好以从站地址
    0x0A / 0x0D 开头，那个字节会被这里吃掉。所以要等抓包确认过形态后，改用
    ``imei`` 或 ``line`` 把这点猜测彻底消掉。
    """
    verdict, size = match_imei(buf, final)
    if verdict is not MATCH:
        return verdict, size
    if size < len(buf):
        if buf[size] in (0x0D, 0x0A):
            return MATCH, size + 1
        return MATCH, size
    # 数字刚好用完了缓冲：分隔符还没到。给一小段确认窗口而不是直接吃掉下一个字节
    return (MATCH, size) if final else (NEED_DELIM, size)


def match_line(buf: bytes, final: bool = False) -> tuple[str, int]:
    """文本行注册包：``<ID>\\n``。

    **必须要求正文全是可打印 ASCII**，这不是洁癖：Modbus RTU / DL/T 645 的载荷里
    任何一个字节都可能是 0x0A，只找 ``\\n`` 的话，第一条含 0x0A 的响应就会被整体
    当成注册包吃掉 —— 那是静默的数据丢失，比认不出来严重得多。加上这个判断后，
    二进制协议几乎不可能误命中（DL/T 645 以 0x68 开头，ASCII 数字开头也不构成行）。
    """
    idx = buf.find(b"\n")
    if idx < 0:
        # final 时才是真的"没有换行可等"，必须是 NO_MATCH；否则一个没有 \n 的
        # 二进制流会一直停在 NEED_MORE，永远等不到判定
        return (NO_MATCH, 0) if final else (NEED_MORE, 0)
    body = buf[:idx].strip()
    if not body or len(body) > REGISTER_ID_MAX:
        return NO_MATCH, 0
    if not all(0x20 <= byte < 0x7F for byte in body):
        return NO_MATCH, 0
    return MATCH, idx + 1


_MATCHERS: dict[str, Matcher] = {
    "auto": match_auto,
    "line": match_line,
    "imei": match_imei,
}


def preview(data: bytes, limit: int = 32) -> str:
    """把一段字节摊成十六进制，用于把"识别失败时到底收到了什么"写进日志。"""
    head = data[:limit].hex(" ").upper()
    return head + (" …" if len(data) > limit else "")


# --------------------------------------------------------------------------- #
# 未绑定期的报文环形缓冲（docs/DESIGN.md §4.3.8 / D16）
# --------------------------------------------------------------------------- #
class MonitorBuffer:
    """定长的报文环形缓冲，只存 ``bytes`` 引用。

    它要回答的问题只有一个：**一台新 DTU 上电后到底有没有在发数据、发的是什么**。
    旧设计里这个信息根本拿不到 —— 未绑定的数据被直接丢弃，你只能先盲绑一次再看。

    三个约束缺一不可（§8.1），任一被破坏都会污染热路径：

    * **只存引用，不做深拷贝** —— 深拷贝会让满速转发多一份内存抄写。
      ``data`` 本来在本次 read 后即刻释放，留个引用不额外抄内存。
    * **绑定后立即停止写入** —— 否则是在透传路径上做无用功。
    * **``monitor_enabled=false`` 时完全不分配** —— 不白占内存。

    它是给**人看**的，不是给链路用的：定长、满了覆盖最旧的、绑定即停写，
    所以不会退化成被明令禁止的"历史回放"。
    """

    __slots__ = ("limit", "chunks", "total")

    def __init__(self, limit_bytes: int) -> None:
        self.limit = limit_bytes
        self.chunks: deque[tuple[float, bytes]] = deque()
        self.total = 0

    def append(self, data: bytes, ts: float) -> None:
        """写入一块报文；超出上限就从最旧的开始丢。

        单块就超过整个上限时保留它自己（``len(chunks) > 1`` 这个条件）——
        否则"缓冲比一块报文还小"会变成"什么都看不到"。
        """
        self.chunks.append((ts, data))
        self.total += len(data)
        while self.total > self.limit and len(self.chunks) > 1:
            _, old = self.chunks.popleft()
            self.total -= len(old)

    def clear(self) -> None:
        """清空。设备重回未绑定态时调用，避免把上一次会话的报文误当成这一次的。"""
        self.chunks.clear()
        self.total = 0

    def snapshot(self) -> list[dict[str, Any]]:
        """给页面看的只读副本。十六进制按字节分组，便于肉眼对帧。"""
        return [
            {
                "ts": fmt_ts(ts),
                "epoch": ts,
                "size": len(data),
                "hex": data[:MONITOR_CHUNK_MAX].hex(" ").upper(),
                "truncated": len(data) > MONITOR_CHUNK_MAX,
            }
            for ts, data in self.chunks
        ]


# --------------------------------------------------------------------------- #
# 会话对象
# --------------------------------------------------------------------------- #
class DtuSession:
    """一条 DTU 长连接。"""

    __slots__ = (
        "key", "ip", "port", "reader", "writer",
        "connected_at", "last_seen", "first_seen", "conn_count",
        "rx_bytes", "tx_bytes", "peer", "closed", "close_reason", "dirty",
        "register_id", "monitor",
    )

    def __init__(
        self,
        key: str,
        ip: str,
        port: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        first_seen: str,
        conn_count: int,
        rx_bytes: int = 0,
        tx_bytes: int = 0,
        register_id: str | None = None,
    ) -> None:
        self.key = key
        self.ip = ip
        self.port = port
        self.register_id = register_id
        self.reader = reader
        self.writer = writer
        self.connected_at = time.time()
        self.last_seen = self.connected_at
        self.first_seen = first_seen
        self.conn_count = conn_count
        self.rx_bytes = rx_bytes
        self.tx_bytes = tx_bytes
        self.peer: LocalSession | None = None
        self.closed = False
        self.close_reason: str | None = None
        self.dirty = False
        #: 未绑定期的报文环形缓冲。绑定后**不置 None** —— 抓取靠 _pump_dtu 里的
        #: `peer is None` 判断自然停止，缓冲内容保留供页面回看"绑定前发了什么"（§4.3.8）。
        self.monitor: MonitorBuffer | None = None


class LocalSession:
    """一条本地开发机调试连接。

    ``notify`` 决定绑定之后服务器是否还允许往这条流里注入控制行，见 §4.4：

    * ``False``（默认，纯净模式）：`OK BOUND` 之后的每一个字节都来自 DTU，
      服务器永不注入任何字节 —— 这是"100% 原汁原味"的强保证。
    * ``True``（通知模式）：额外注入 `NOTICE ...` / `ERR REPLACED` 控制行，
      方便调试端感知设备上下线。
    """

    __slots__ = (
        "ip", "port", "reader", "writer",
        "connected_at", "bound_key", "target", "closed", "notify",
    )

    def __init__(
        self,
        ip: str,
        port: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.ip = ip
        self.port = port
        self.reader = reader
        self.writer = writer
        self.connected_at = time.time()
        self.bound_key: str | None = None
        self.target: DtuSession | None = None
        self.closed = False
        self.notify = False

    @property
    def label(self) -> str:
        return f"{self.ip}:{self.port}"


# --------------------------------------------------------------------------- #
# 转发中枢
# --------------------------------------------------------------------------- #
class RelayHub:
    """持有所有会话、监听器与内存态统计。"""

    def __init__(self, config: Config, db: Database, emit: Emit) -> None:
        self.cfg = config
        self.db = db
        self._emit = emit
        self._dtu: dict[str, DtuSession] = {}
        self._local: set[LocalSession] = set()
        self._local_by_key: dict[str, LocalSession] = {}
        self._servers: dict[str, asyncio.AbstractServer] = {}
        self._flusher: asyncio.Task[None] | None = None
        #: 设备 key → 该设备的监测 SSE 订阅者。挂在 hub 上而不是缓冲上：
        #: 缓冲随会话生灭，订阅要在设备重连后依然有效。
        self._monitor_subs: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self.started_at = time.time()
        self.stats = {"total_connects": 0, "total_binds": 0, "rejected": 0}

    # ------------------------------------------------------------------ #
    # 监听器生命周期
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        try:
            for name, (host, port) in self._targets().items():
                self._servers[name] = await self._create_one(name, host, port)
        except OSError:
            self._stop_accepting()
            raise
        self._flusher = asyncio.create_task(self._flusher_loop(), name="relay-flusher")

    async def _create_one(self, name: str, host: str, port: int) -> asyncio.AbstractServer:
        """新建单个监听器。

        刻意不传 ``reuse_address`` —— 用 asyncio 的平台默认值
        （POSIX 下开 SO_REUSEADDR，Windows 下不开）：

        * POSIX 开，是为了重启 / 热重建端口时能跨过 TIME_WAIT；Linux 的
          SO_REUSEADDR 不会让新进程抢占已有监听者，没有副作用。
        * Windows 下 SO_REUSEADDR 语义完全不同，**会直接抢占另一个进程正在
          监听的端口**（已实测）。那会让"端口已被占用"这类配置错误被静默吞掉，
          所以这里必须保持关闭。
        """
        if name == "dtu":
            return await asyncio.start_server(
                self._handle_dtu, host, port, limit=self.cfg.buffer_size, backlog=512
            )
        return await asyncio.start_server(
            self._handle_local, host, port, limit=4096, backlog=256
        )

    def _targets(self, values: dict[str, Any] | None = None) -> dict[str, tuple[str, int]]:
        """当前（或给定）配置下，两个监听器各自的绑定地址。"""
        source = self.cfg.values if values is None else values
        return {
            name: (str(source[host_key]), int(source[port_key]))
            for name, (host_key, port_key, _) in _LISTENER_SPEC.items()
        }

    def _stop_accepting(self) -> dict[str, asyncio.AbstractServer]:
        """关闭全部监听 socket 并交还出去（不再接受新连接）。

        这里**只**调用 ``close()``，绝不 ``await wait_closed()``：
        Python 3.12 起 ``Server.wait_closed()`` 会连所有活动 handler 一起等，
        而 DTU 是长连接 —— 在热重建监听的路径上 await 它会把请求挂死。
        监听 socket 在 ``close()`` 返回时就已释放，端口立刻可以重新绑定。
        """
        servers, self._servers = self._servers, {}
        for server in servers.values():
            server.close()
        return servers

    async def reload_listeners(self, previous: dict[str, Any]) -> list[str]:
        """热重建监听器（不重启进程、不断开已有会话）。

        ``previous`` 是变更前的配置快照，用于在绑定失败时回滚。
        返回错误信息列表，空列表表示成功。

        只拆真正改了地址的那一个监听器：未变更的保持原样，既不打断其上的
        已有连接，也不引入无谓的端口回收风险。
        """
        targets = self._targets()
        before = self._targets(previous)
        changed = [name for name in targets if targets[name] != before[name]]
        if not changed:
            return []

        for name in changed:
            server = self._servers.pop(name, None)
            if server is not None:
                server.close()

        failure: OSError | None = None
        for name in changed:
            host, port = targets[name]
            try:
                self._servers[name] = await self._create_one(name, host, port)
            except OSError as exc:
                failure = exc
                break

        if failure is None:
            summary = "，".join(
                f"{_LISTENER_SPEC[n][2]} {targets[n][0]}:{targets[n][1]}" for n in changed
            )
            self._log("INFO", "SYSTEM", f"监听已重建：{summary}")
            return []

        # 整体回滚：这一轮新建的一律拆掉，配置退回旧值，再按旧地址重新监听
        for name in changed:
            server = self._servers.pop(name, None)
            if server is not None:
                server.close()
        self.cfg.set_checked({k: previous[k] for k in RELOAD_KEYS if k in previous})

        broken: list[str] = []
        for name in changed:
            host, port = before[name]
            try:
                self._servers[name] = await self._create_one(name, host, port)
            except OSError as exc:
                broken.append(f"{_LISTENER_SPEC[name][2]} 监听 {host}:{port} 无法恢复：{exc}")
                log.exception("回滚监听器失败，%s 当前不可用", name)

        if broken:
            return [f"监听重建失败且回滚不完整：{failure}", *broken]
        return [f"监听重建失败，已回滚到原端口：{failure}"]

    async def stop(self) -> None:
        if self._flusher is not None:
            self._flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._flusher
            self._flusher = None

        servers = self._stop_accepting()

        for sess in list(self._dtu.values()):
            await self._retire_dtu(sess, reason="server_stop")
        for lsess in list(self._local):
            await self._retire_local(lsess, reason="server_stop")

        # 会话已全部收尾，handler 会自行结束，此时 wait_closed 不会挂住
        for server in servers.values():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), CLOSE_TIMEOUT)

        self.flush_counters()

    # ------------------------------------------------------------------ #
    # DTU 侧
    # ------------------------------------------------------------------ #
    async def _handle_dtu(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername") or ("?", 0)
        ip, port = str(peer[0]), int(peer[1])
        self._tune(writer)

        # ---- 注册阶段：必须在确定 key 之前 ----
        # key 就是设备身份，而身份来自 DTU 建连时上送的注册包。识别失败时
        # _read_register 会把已读字节一个不落地交还（fail-open），这里照常往下走。
        register_id, pending = await self._read_register(reader, ip, port)

        # ---- 准入门槛（D20）：白名单非空时，只有名单内的标识能进来 ----
        # 位置刻意放在这里：注册包已经读完（拿得到身份），但**还没有**写任何库、
        # 也还没有进 _dtu —— 拒绝一台陌生连接不该留下任何痕迹，否则公网扫描器
        # 扫一次就给你添一行设备记录。
        #
        # 这与 §4.3.7 的 fail-open 不冲突，因为它作用在**另一个维度**上：
        # fail-open 管的是"识别失败时绝不吞字节"（识别层），这里管的是"识别成功
        # 但不在名单内时拒不接入"（接入层）。放行与否只看 register_id，
        # 一眼可判、没有猜测成分，不需要在字节流里做任何判断。
        if not self._admit_dtu(register_id, ip, port):
            self.stats["rejected"] += 1
            await self._close_writer(writer)
            return

        key = self._derive_key(register_id, ip, port)

        # 同一个 key 已有连接 —— 视为 DTU 重连，替换旧连接（内存中同 key 只保留一份）
        old = self._dtu.get(key)
        if old is not None:
            await self._retire_dtu(old, reason="replaced")

        record = self.db.get_device(key)
        sess = DtuSession(
            key=key,
            ip=ip,
            port=port,
            reader=reader,
            writer=writer,
            first_seen=record["first_seen"] if record else now_iso(),
            conn_count=(int(record["conn_count"]) if record else 0) + 1,
            rx_bytes=int(record["rx_bytes"]) if record else 0,
            tx_bytes=int(record["tx_bytes"]) if record else 0,
            register_id=register_id,
        )
        # 监测缓冲只在总开关打开时才分配（§8.1：关掉开关仍分配就是白占内存）
        if self.cfg.monitor_enabled:
            sess.monitor = MonitorBuffer(self.cfg.monitor_buffer_kb * 1024)
        self._dtu[key] = sess
        self.stats["total_connects"] += 1

        self._put_device(sess, online=True)
        self._log(
            "INFO", "CONNECT",
            f"DTU 上线 {key}（第 {sess.conn_count} 次连接）"
            + (f"｜注册 ID {register_id}" if register_id else "｜注册包未识别，按源 IP 识别"),
            key,
        )

        # 已有本地端在等待这个设备上线 → 立即恢复配对
        waiting = self._local_by_key.get(key)
        if waiting is not None and not waiting.closed:
            self._pair(waiting, sess, notice=True)
            self._log("INFO", "BIND", f"已恢复与本地端 {waiting.label} 的配对", key)

        try:
            if pending:
                # 注册包之后被 TCP 粘在同一块里的数据：交给普通的转发路径，
                # 保证字节顺序、计数口径与未配对时丢弃的行为完全一致（§4.3.7）
                await self._pump_dtu(sess, pending)
            await self._dtu_read_loop(sess)
        except asyncio.CancelledError:
            sess.close_reason = "cancelled"
            await self._retire_dtu(sess, reason="cancelled")
            raise
        except (ConnectionResetError, ConnectionAbortedError):
            sess.close_reason = "reset"
        except OSError as exc:
            sess.close_reason = "error"
            self._log("WARN", "ERROR", f"设备 {key} 读取异常：{exc}", key)
        finally:
            await self._retire_dtu(sess, reason=sess.close_reason or "normal")

    def _admit_dtu(self, register_id: str | None, ip: str, port: int) -> bool:
        """DTU 侧准入门槛（docs/DESIGN.md §4.3.9 / D20）。

        公网上的 9000 端口会被扫描器扫到，而本项目对 DTU **默认没有任何门槛** ——
        任何连上来的 TCP 都会在设备页占一行。实测过一台瑞典的 VPS（45.198.224.121）
        在没有任何配置的情况下自己连上来、并因为拿不到注册包而按源 IP 落了行。

        白名单为空 = 不限制（与 ``local_allow_ips`` 同语义）。非空时按两级判：

        1. **IP 名单**（``dtu_allow_ips``）非空 → 必须命中源 IP，否则拒
        2. **标识名单**（``dtu_allow_ids``）非空 → 必须命中 ``register_id``，否则拒

        为什么以标识为主：4G 是运营商私网 NAT，**大量 DTU 共用出口 IP 且重连后会漂移**，
        按 IP 放行既不安全（同 IP 有别人）也不稳定（自己会被漂移挡在门外）。
        而扫描器永远发不出合法 IMEI —— 这一条把公网噪声一次性挡干净。

        识别失败（``register_id is None``）在标识名单非空时**一律拒绝**：此时身份
        回落到源 IP，而源 IP 正是我们判定不可信的那个维度。这条会牺牲 fail-open
        （注册包格式配错的真 DTU 会被拒），所以**必须先抓包确认格式再开名单**。
        """
        allowed_ips = self.cfg.dtu_allow_ip_list
        if allowed_ips and ip not in allowed_ips:
            self._log("WARN", "ERROR", f"DTU 接入被 IP 白名单拒绝：{ip}:{port}")
            return False

        allowed_ids = self.cfg.dtu_allow_id_list
        if allowed_ids:
            if register_id is None:
                self._log(
                    "WARN", "ERROR",
                    f"DTU 接入被标识白名单拒绝：{ip}:{port} 未识别出注册包，"
                    f"无法核对身份（若这是真 DTU，说明注册包格式与 register_mode 不符，"
                    f"先用 tools/capture_register.py 抓一次原始字节）",
                )
                return False
            if register_id not in allowed_ids:
                self._log(
                    "WARN", "ERROR",
                    f"DTU 接入被标识白名单拒绝：{register_id}（来自 {ip}:{port}）",
                )
                return False

        return True

    def _derive_key(self, register_id: str | None, ip: str, port: int) -> str:
        """设备标识取值（docs/DESIGN.md §4.4）。

        ``imei`` 模式下识别失败**回落源 IP**，而不是 ``ip:port``：源端口每次重连
        都变，回落成 ip:port 会让"重连识别"彻底失效，那比不识别更糟。
        """
        if register_id and self.cfg.id_mode == "imei":
            return register_id
        if self.cfg.id_mode == "ip:port":
            return f"{ip}:{port}"
        return ip

    async def _read_register(
        self, reader: asyncio.StreamReader, ip: str, port: int
    ) -> tuple[str | None, bytes]:
        """建连后尝试消费**一次**注册包。返回 ``(注册 ID, 待发前缀)``。

        这是全项目唯一一处云端会主动吃掉字节的逻辑，所以它的每一种失败路径都
        必须 fail-open：把已读到的字节原样交还给透传路径，一个都不吞
        （docs/DESIGN.md §4.3.7 / §8.1）。识别失败的代价只能是"没认出设备"，
        绝不能是"少了一段报文"。

        刻意**不用** ``reader.readline()``：它在超长行时抛 ValueError，而那一刻
        reader 内部的缓冲已经无法安全取回 —— 也就是"为了读一行，把真实报文丢了"。
        这里自己攒缓冲，任何时刻都能把 ``buf`` 原样交出去。
        """
        mode = self.cfg.register_mode
        if mode == "none":
            return None, b""

        matcher = _MATCHERS[mode]
        limit = self.cfg.register_max_bytes
        timeout = self.cfg.register_timeout_ms / 1000.0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        label = f"{ip}:{port}"
        buf = bytearray()

        while True:
            verdict, size = matcher(bytes(buf), False)
            if verdict is MATCH:
                register_id = bytes(buf[:size]).decode("ascii", "ignore").strip()
                if register_id:
                    self._log(
                        "INFO", "CONNECT",
                        f"注册包已识别（模式 {mode}）：{register_id}", register_id,
                    )
                    return register_id, bytes(buf[size:])
                verdict = NO_MATCH

            if verdict is NO_MATCH:
                # 已经能确定不是注册包，没必要再等满超时 —— 立刻放行
                if buf:
                    self._log(
                        "WARN", "CONNECT",
                        f"注册包识别失败（模式 {mode}，首字节即不符），"
                        f"{len(buf)} 字节按普通数据原样放行：{preview(buf)}",
                    )
                return None, bytes(buf)

            if len(buf) >= limit:
                reason = f"已读满 {limit} 字节仍未识别出注册包（模式 {mode}）"
            else:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    reason = f"等待 {self.cfg.register_timeout_ms} ms 未收到可识别的注册包（模式 {mode}）"
                else:
                    # 只差一个可能紧跟着的分隔符时，只给一小段确认窗口；
                    # 还缺字节时才值得一直等到超时
                    wait = min(remaining, DELIM_GRACE) if verdict is NEED_DELIM else remaining
                    try:
                        data = await asyncio.wait_for(reader.read(limit - len(buf)), wait)
                    except (asyncio.TimeoutError, ConnectionError, OSError):
                        # 读超时被取消时，字节仍留在 StreamReader 的内部缓冲里，
                        # 后面的读循环用同一个 reader，不会丢。链路已断同理。
                        reason = f"注册包识别超时（模式 {mode}）"
                    else:
                        if data:
                            buf.extend(data)
                            continue
                        reason = f"对端在注册阶段就关闭了连接（模式 {mode}）"

            # 走到这里都是 fail-open。最后再按"就现在判"给已经读到的内容一次机会 ——
            # 超时不等于失败：一个刚好在超时前发完的裸 IMEI 仍然应该被认出来。
            verdict, size = matcher(bytes(buf), True)
            if verdict is MATCH:
                register_id = bytes(buf[:size]).decode("ascii", "ignore").strip()
                if register_id:
                    self._log(
                        "INFO", "CONNECT",
                        f"注册包已识别（模式 {mode}）：{register_id}", register_id,
                    )
                    return register_id, bytes(buf[size:])
            if buf:
                self._log(
                    "WARN", "CONNECT",
                    f"{reason}，{len(buf)} 字节按普通数据原样放行：{preview(buf)}",
                )
            return None, bytes(buf)

    async def _dtu_read_loop(self, sess: DtuSession) -> None:
        chunk = self.cfg.buffer_size
        while not sess.closed:
            data = await sess.reader.read(chunk)
            if not data:
                sess.close_reason = "normal"
                return
            await self._pump_dtu(sess, data)

    async def _pump_dtu(self, sess: DtuSession, data: bytes) -> None:
        """DTU → 本地 的一跳。

        单独抽出来是因为注册阶段可能会把"识别失败时已读到的字节"交还给透传路径，
        那批字节必须走**同一条**代码：否则计数口径、未配对时的丢弃行为都会出现
        两套实现，迟早分叉。
        """
        sess.rx_bytes += len(data)
        sess.last_seen = time.time()
        sess.dirty = True

        peer = sess.peer
        if peer is None:
            # 未配对：原样丢弃，绝不缓冲（docs/DESIGN.md §4.3.2）。
            # 唯一的例外是定长的监测环形缓冲 —— 它是给人看的诊断窗口，不是给链路
            # 用的预缓冲，所以有上限、满了覆盖、绑定即停写。
            self._capture_monitor(sess, data)
            return

        try:
            peer.writer.write(data)   # 原始字节，不做任何加工
            await peer.writer.drain()  # 背压：对端不收就等，不丢包
        except (ConnectionError, OSError, RuntimeError):
            self._log("WARN", "ERROR", f"向本地端 {peer.label} 转发失败，已解除配对", sess.key)
            self._unpair_dtu(sess, notify=False)

    async def _retire_dtu(self, sess: DtuSession, reason: str) -> None:
        """收尾一条 DTU 连接：注销、解绑、落库、关闭。幂等。"""
        if sess.closed:
            return
        sess.closed = True

        if self._dtu.get(sess.key) is sess:
            del self._dtu[sess.key]

        # 本地端保持连接，只解除配对（设备掉线不该踢掉调试端）
        self._unpair_dtu(sess, notify=True)

        sess.dirty = False
        self._put_device(sess, online=False, close_reason=reason)
        self._log(
            "INFO", "DISCONNECT",
            f"DTU 下线 {sess.key}（原因 {reason}，累计收 {human_bytes(sess.rx_bytes)}"
            f" / 发 {human_bytes(sess.tx_bytes)}）",
            sess.key,
        )
        await self._close_writer(sess.writer)

    def _unpair_dtu(self, sess: DtuSession, notify: bool) -> None:
        peer = sess.peer
        if peer is None:
            return
        sess.peer = None
        if peer.target is sess:
            peer.target = None
        if notify and peer.notify and not peer.closed:
            self._send_line(peer, "NOTICE DTU_OFFLINE")
        # 重回未绑定态 → 清空缓冲重新开始，避免把上一次会话的报文误当成这一次的
        self._reset_monitor(sess)

    # ------------------------------------------------------------------ #
    # 报文监测（D16）
    # ------------------------------------------------------------------ #
    def _reset_monitor(self, sess: DtuSession) -> None:
        """设备回到未绑定态：清空缓冲重新开始（§4.3.8）。"""
        if sess.monitor is not None:
            sess.monitor.clear()
    def _capture_monitor(self, sess: DtuSession, data: bytes) -> None:
        """未绑定期的报文：入环形缓冲 + 推给该设备的监测 SSE。

        只在 ``peer is None`` 时被调用 —— 绑定后的转发热路径不做任何额外动作，
        D7/D8 的不变量原样成立。缓冲是 ``None``（建连时总开关就关着）时直接返回。

        这里**每次**都看一眼总开关：缓冲是在建连那一刻分配的，若只看分配时的值，
        用户在页面上关掉监测后，已连接的那些设备还会继续抓 —— 而页面又因为开关
        关着什么都不显示，等于白占内存又白做功。
        """
        mon = sess.monitor
        if mon is None or not self.cfg.monitor_enabled:
            return

        now = time.time()
        mon.append(data, now)

        subs = self._monitor_subs.get(sess.key)
        if not subs:
            return
        event = {
            "ts": fmt_ts(now),
            "epoch": now,
            "size": len(data),
            "hex": data[:MONITOR_CHUNK_MAX].hex(" ").upper(),
            "truncated": len(data) > MONITOR_CHUNK_MAX,
        }
        for queue in list(subs):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass   # 慢客户端丢事件，绝不阻塞转发（D8）

    def monitor_subscribe(self, key: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MONITOR_QUEUE_MAXSIZE)
        self._monitor_subs.setdefault(key, set()).add(queue)
        return queue

    def monitor_unsubscribe(self, key: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._monitor_subs.get(key)
        if subs is None:
            return
        subs.discard(queue)
        if not subs:
            del self._monitor_subs[key]

    def monitor_snapshot(self, key: str) -> dict[str, Any] | None:
        """某设备的监测缓冲快照。``None`` = 设备当前不在线。

        缓冲随会话生灭：DTU 断开后就没有"未绑定期"可言了，也不该留着上一次的
        报文假装是这一次的。
        """
        sess = self._dtu.get(key)
        if sess is None or sess.monitor is None:
            return None
        return {
            "online": True,
            "bound": sess.peer is not None,
            "chunks": sess.monitor.snapshot(),
            "buffered_bytes": sess.monitor.total,
            "capacity_bytes": sess.monitor.limit,
        }

    # ------------------------------------------------------------------ #
    # 本地开发机侧
    # ------------------------------------------------------------------ #
    async def _handle_local(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername") or ("?", 0)
        ip, port = str(peer[0]), int(peer[1])

        allow = self.cfg.allow_ip_list
        if allow and ip not in allow:
            self.stats["rejected"] += 1
            self._log("WARN", "ERROR", f"本地接入被白名单拒绝：{ip}:{port}")
            await self._close_writer(writer)
            return

        self._tune(writer)
        sess = LocalSession(ip=ip, port=port, reader=reader, writer=writer)
        self._local.add(sess)
        self._log("INFO", "CONNECT", f"本地开发机接入 {sess.label}")

        try:
            if await self._handshake(sess):
                await self._local_read_loop(sess)
        except asyncio.CancelledError:
            raise
        except (ConnectionResetError, ConnectionAbortedError):
            pass
        except OSError as exc:
            self._log("WARN", "ERROR", f"本地端 {sess.label} 异常：{exc}", sess.bound_key)
        finally:
            await self._retire_local(sess, reason="normal")

    async def _handshake(self, sess: LocalSession) -> bool:
        """处理 BIND 协议（docs/DESIGN.md §4.4）。返回 True 表示已绑定，可进入透传。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HANDSHAKE_TIMEOUT

        while not sess.closed:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(sess.reader.readline(), remaining)
            except asyncio.TimeoutError:
                break
            except (ValueError, asyncio.LimitOverrunError):
                self._send_line(sess, "ERR LINE_TOO_LONG")
                return False

            if not raw:
                return False                       # 对端直接关闭
            if len(raw) > MAX_LINE + 2:
                self._send_line(sess, "ERR LINE_TOO_LONG")
                return False

            line = raw.decode("ascii", "ignore").strip()
            if not line:
                continue

            parts = line.split(None, 1)
            command = parts[0].upper()
            argument = parts[1].strip() if len(parts) > 1 else ""

            if command == "PING":
                self._send_line(sess, "PONG")
            elif command == "LIST":
                self._reply_list(sess)
            elif command == "BIND":
                return self._do_bind(sess, argument)
            else:
                self._send_line(sess, f"ERR UNKNOWN_CMD {command}")
                return False

        self._send_line(sess, "ERR TIMEOUT")
        self._log("WARN", "BIND", f"本地端 {sess.label} 握手超时，已断开")
        return False

    def _reply_list(self, sess: LocalSession) -> None:
        online = list(self._dtu.values())
        self._send_line(sess, f"OK {len(online)}")
        for item in online:
            bound = 1 if item.peer is not None else 0
            self._send_line(
                sess,
                f"DEV {item.key} {item.ip} {int(item.connected_at)} {bound}",
            )

    def _do_bind(self, sess: LocalSession, argument: str) -> bool:
        if not argument:
            self._send_line(sess, "ERR BAD_ARGS")
            return False

        # BIND <key> [NOTICE] —— 不带 NOTICE 时进入纯净模式（默认）
        tokens = argument.split()
        key = tokens[0]
        sess.notify = any(token.upper() == "NOTICE" for token in tokens[1:])

        if key == "*":
            online = list(self._dtu.values())
            if not online:
                self._send_line(sess, "ERR NO_DEVICE")
                return False
            if len(online) > 1:
                self._send_line(sess, f"ERR AMBIGUOUS {len(online)}")
                return False
            key = online[0].key

        if len(key) > MAX_LINE:
            self._send_line(sess, "ERR BAD_ARGS")
            return False

        # 允许预绑定"离线但曾经出现过"的设备，DTU 上线后自动配对。
        # 台账（device_registry）也参与判断：它是部署清单，登记了就该允许预绑定，
        # 否则首次部署时"本地软件先起、DTU 后上线"会被 ERR NOT_FOUND 挡死 ——
        # 而台账的语义是"只标记、不拦截"（D15），它不该比 devices 更严。
        if (
            key not in self._dtu
            and not self.db.device_exists(key)
            and not self.db.registry_exists(key)
        ):
            self._send_line(sess, "ERR NOT_FOUND")
            return False

        # 同一 DTU 被第二个本地端绑定 → 踢掉旧的，支持调试端崩溃后重连
        previous = self._local_by_key.get(key)
        if previous is not None and previous is not sess:
            previous.bound_key = None
            if self._local_by_key.get(key) is previous:
                del self._local_by_key[key]
            # 纯净模式下连这句都不注入：那条流上除了设备数据不该有任何字节
            if previous.notify and not previous.closed:
                self._send_line(previous, "ERR REPLACED")
            asyncio.create_task(self._retire_local(previous, reason="replaced"))

        sess.bound_key = key
        self._local_by_key[key] = sess
        self.stats["total_binds"] += 1

        # 先回 OK 再建立配对：保证本地端绝不会先收到透传数据再看到响应
        self._send_line(sess, f"OK BOUND {key}")

        mode = "通知模式" if sess.notify else "纯净模式"
        target = self._dtu.get(key)
        if target is not None:
            self._pair(sess, target, notice=False)
            self._log("INFO", "BIND", f"本地端 {sess.label} 已绑定设备 {key}（{mode}）", key)
        else:
            # 区分"曾经上线过、现在离线"与"只登记过、从未上线" —— 后者是首次部署的
            # 正常状态，日志里说清楚，免得被当成"设备标识写错了"去查半天
            source = "离线设备" if self.db.device_exists(key) else "台账登记但尚未上线的设备"
            self._log(
                "INFO", "BIND",
                f"本地端 {sess.label} 预绑定{source} {key}，等待上线（{mode}）",
                key,
            )
        return True

    async def _local_read_loop(self, sess: LocalSession) -> None:
        chunk = self.cfg.buffer_size
        while not sess.closed:
            data = await sess.reader.read(chunk)
            if not data:
                return

            target = sess.target
            if target is None or target.closed:
                # 等待 DTU 上线期间的数据直接丢弃，不缓冲
                continue

            try:
                target.writer.write(data)   # 原始字节，不做任何加工
                target.tx_bytes += len(data)
                target.last_seen = time.time()
                target.dirty = True
                await target.writer.drain()
            except (ConnectionError, OSError, RuntimeError):
                self._log("WARN", "ERROR", f"向设备 {target.key} 转发失败，已解除配对", target.key)
                sess.target = None
                if target.peer is sess:
                    target.peer = None
                    self._reset_monitor(target)

    async def _retire_local(self, sess: LocalSession, reason: str) -> None:
        """收尾一条本地连接：注销、解绑、关闭。幂等。"""
        if sess.closed:
            return
        sess.closed = True

        self._local.discard(sess)
        if sess.bound_key and self._local_by_key.get(sess.bound_key) is sess:
            del self._local_by_key[sess.bound_key]

        # DTU 侧保持连接，只解除配对（调试端走了设备不该掉线）
        target = sess.target
        if target is not None:
            sess.target = None
            if target.peer is sess:
                target.peer = None
                # 设备重回未绑定态 → 清空监测缓冲重新开始。这里必须显式调用：
                # 本函数没有走 _unpair_dtu（它还要负责通知模式），漏掉就会让上一次
                # 配对期间的残留报文继续挂在新一轮未绑定期的监测窗口里。
                self._reset_monitor(target)

        bound = f"，原绑定 {sess.bound_key}" if sess.bound_key else ""
        self._log("INFO", "DISCONNECT", f"本地开发机断开 {sess.label}（原因 {reason}{bound}）")
        await self._close_writer(sess.writer)

    # ------------------------------------------------------------------ #
    # 配对
    # ------------------------------------------------------------------ #
    def _pair(self, lsess: LocalSession, dtu: DtuSession, notice: bool) -> None:
        """把一对会话互相指过去。调用后透传即生效。"""
        if notice and lsess.notify and not lsess.closed:
            # 通知必须在设置指针之前写出，保证字节顺序正确
            self._send_line(lsess, f"NOTICE DTU_ONLINE {dtu.key}")
        lsess.target = dtu
        dtu.peer = lsess

    # ------------------------------------------------------------------ #
    # 内存态 → 数据库
    # ------------------------------------------------------------------ #
    async def _flusher_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL)
            self.flush_counters()

    def flush_counters(self) -> None:
        """把内存中的字节计数与最后通信时间批量落库。只 flush 变化的行。"""
        rows: list[tuple[str | None, int, int, str]] = []
        for sess in self._dtu.values():
            if not sess.dirty:
                continue
            rows.append((fmt_ts(sess.last_seen), sess.rx_bytes, sess.tx_bytes, sess.key))
            sess.dirty = False
        if rows:
            self.db.submit("counters", rows)

    def _put_device(
        self, sess: DtuSession, online: bool, close_reason: str | None = None
    ) -> None:
        self.db.submit(
            "device",
            {
                "device_key": sess.key,
                "ip": sess.ip,
                "online": 1 if online else 0,
                "first_seen": sess.first_seen,
                "online_since": fmt_ts(sess.connected_at),
                "offline_at": None if online else now_iso(),
                "last_seen": fmt_ts(sess.last_seen),
                "rx_bytes": sess.rx_bytes,
                "tx_bytes": sess.tx_bytes,
                "conn_count": sess.conn_count,
                "last_close_reason": close_reason,
                "register_id": sess.register_id,
            },
        )

    # ------------------------------------------------------------------ #
    # 只读快照（Web 只读这里，绝不反向干涉数据面）
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict[str, Any]:
        sessions = {}
        for key, sess in self._dtu.items():
            sessions[key] = {
                "device_key": key,
                "register_id": sess.register_id,
                "ip": sess.ip,
                "port": sess.port,
                "online": True,
                "connected_at": sess.connected_at,
                "online_since": fmt_ts(sess.connected_at),
                "last_seen": fmt_ts(sess.last_seen),
                "last_seen_epoch": sess.last_seen,
                "rx_bytes": sess.rx_bytes,
                "tx_bytes": sess.tx_bytes,
                "conn_count": sess.conn_count,
                "bound": sess.peer is not None,
                "bound_by": sess.peer.label if sess.peer is not None else None,
            }
        bound_count = sum(1 for s in self._local if s.target is not None)
        return {
            "uptime_seconds": time.time() - self.started_at,
            "started_at": fmt_ts(self.started_at),
            "started_at_epoch": self.started_at,
            "online_count": len(self._dtu),
            "bound_count": bound_count,
            "local_count": len(self._local),
            "sessions": sessions,
            "listeners": {
                "dtu": self._listen_address("dtu"),
                "local": self._listen_address("local"),
            },
            "stats": dict(self.stats),
            "running": bool(self._servers),
        }

    def _listen_address(self, which: str) -> str | None:
        server = self._servers.get(which)
        if server is None:
            return None
        for sock in server.sockets or ():
            try:
                host, port = sock.getsockname()[:2]
                return f"{host}:{port}"
            except OSError:
                continue
        return None

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def _tune(self, writer: asyncio.StreamWriter) -> None:
        """为长连接打开 TCP_NODELAY 与 Keepalive。

        Keepalive 让 7x24 挂着的 DTU 长连接在链路静默死亡时能被内核发现，
        避免连接表里堆积僵尸会话。
        """
        sock = writer.get_extra_info("socket")
        if sock is None:
            return
        try:
            if self.cfg.tcp_nodelay:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 20)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)
        except OSError:
            pass

    @staticmethod
    def _send_line(sess: LocalSession, text: str) -> None:
        """向本地端写一行控制信令。同步写、不 drain。

        asyncio 的 Transport.write 是 FIFO 的，只要保证"先写响应再设置配对指针"，
        本地端就绝不会先收到透传数据、后收到响应。
        """
        if sess.closed:
            return
        try:
            sess.writer.write((text + "\n").encode("ascii"))
        except (ConnectionError, OSError, RuntimeError):
            pass

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            if not writer.is_closing():
                writer.close()
            await asyncio.wait_for(writer.wait_closed(), CLOSE_TIMEOUT)
        except (Exception, asyncio.TimeoutError):  # noqa: B014 - 关闭路径吞掉一切
            pass

    def log_event(
        self,
        level: str,
        category: str,
        message: str,
        device_key: str | None = None,
    ) -> None:
        """对外暴露的事件记录入口（供 run.py 记录系统级事件）。"""
        self._log(level, category, message, device_key)

    def _log(
        self,
        level: str,
        category: str,
        message: str,
        device_key: str | None = None,
    ) -> None:
        """同时写进程日志与事件总线（事件由上层决定是否落库 / 推 SSE）。"""
        getattr(log, level.lower(), log.info)("[%s] %s", category, message)
        self._emit(
            {
                "type": "log",
                "ts": now_iso(),
                "epoch": time.time(),
                "level": level,
                "category": category,
                "device_key": device_key,
                "message": message,
            }
        )
