"""Web 可视化管理后台：REST API + SSE 实时日志 + 静态页。

与数据面的关系（docs/DESIGN.md §3.1）：
    转发数据流 → 事件总线（单向）→ 本模块
    本模块 → 只读快照 → 转发层
    绝对不存在"Web 反向干涉透传"的路径。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Query, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from . import __version__, in_container, now_iso
from .config import CONFIG_SPEC, RELOAD_KEYS, RESTART_KEYS, Config
from .db import Database
from .relay import MONITOR_POLL, RelayHub

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

_LEVEL_ORDER = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}

#: 所有页面与静态资源一律要求浏览器**每次回服务器校验**（D27）。
#:
#: 不用 `max-age` 缓存、也不给文件名加内容哈希，是刻意的取舍：这个项目只有
#: 三个静态文件、一台服务器、用户量以"人"计，省下的那点 RTT 毫无意义；而
#: 一旦浏览器手里是新旧混搭的文件，症状极难排查 —— 实测踩到过：`index.html`
#: 是新的（工具栏上「删除选中」都在），`app.js` 还是上个版本的（`deviceRow`
#: 不渲染勾选框列），于是页面**看着是新的、功能全是坏的**：表头 15 列而数据行
#: 只有 14 格，点按钮没反应。
#:
#: 根因是 StaticFiles 默认不发 `Cache-Control`，浏览器就按启发式规则自己猜
#: 有效期（约 `(现在 - Last-Modified)` 的 10%，实测约 50 分钟）。而"升级"
#: 这件事恰恰会让 `Last-Modified` 变新、把旧文件又缓存一轮。
#:
#: `no-cache` 不是"不缓存"，是"可以存但用之前必须问一次" —— 配合 Starlette
#: 自带的 ETag，内容没变时回 304（几十字节），变了立刻拿到新的。既没有陈旧
#: 风险，也没有每次都重传的代价。
NO_CACHE = "no-cache"


class RevalidatingStaticFiles(StaticFiles):
    """静态资源也走 ETag 重校验（见 NO_CACHE 注释）。

    只覆写 ``file_response`` 而不是加中间件：中间件会漏掉目录重定向等
    StaticFiles 内部直接产生的响应，而这里改的是"真正发文件"的那一个出口。
    ``NotModifiedResponse`` 的白名单里包含 ``cache-control``，所以 304 分支
    也会带上这个头，不会退化成"304 之后又被启发式缓存"。
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:  # type: ignore[override]
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = NO_CACHE
        return response


def page_response(path: Path) -> FileResponse:
    """发一个 HTML 页面，同样要求浏览器每次重校验（见 NO_CACHE）。

    两个页面（`/` 与 `/login`）走的是 FileResponse 而不是 StaticFiles，所以
    拿不到上面那个子类的处理 —— 但 `index.html` 恰恰是**最不能陈旧**的那一个：
    它里面写死了 `/static/app.js`（无内容哈希），自己一旦被缓存住，用户就永远
    等不到指向新 JS 的那一次跳转。`login.html` 是自包含的，缓存它不会造成新旧
    混搭，但它同样没有理由陈旧。
    """
    return FileResponse(path, headers={"Cache-Control": NO_CACHE})


def level_value(name: Any, fallback: int = 20) -> int:
    """把日志级别名解析成数值。

    ``_enum`` 类型的配置项一律以小写存储（config.py 的约定，id_mode 同样如此），
    所以这里必须大小写无关地匹配 —— 否则 Web 上把级别改成 ERROR 之后，
    筛选会静默失效退回 INFO，用户看到的是"改了没生效"。
    """
    return _LEVEL_ORDER.get(str(name).upper(), fallback)


#: SSE 心跳间隔，防止中间代理掐断空闲连接
SSE_HEARTBEAT = 15.0
#: 单个 SSE 客户端的积压上限，满了就丢事件，绝不阻塞转发
SSE_QUEUE_MAXSIZE = 500

#: 台账字段长度上限。台账接口是 Web 可写的，不设上限等于允许把任意长度的字符串
#: 塞进数据库、再原样渲染到每个管理页面上。
MAX_REGISTER_KEY = 128
MAX_ALIAS = 64
MAX_NOTE = 200
#: 分组字段长度上限。同一个理由；组名另有"非空"与"唯一"两条约束（见 save_group API）。
MAX_GROUP_NAME = 32
#: 一次「设置分组」最多作用于多少台设备。批量接口按 D23 的取舍刻意开得很小 ——
#: 它只是把"逐台 POST"合并成一次写队列投递，不是一个新的业务语义，
#: 但也不能让人一次塞进十万个 key 把写队列打满。
MAX_ASSIGN_BATCH = 500


# --------------------------------------------------------------------------- #
# 会话认证（D21）
#
# 为什么不用 HTTP Basic 就够了：Basic 是浏览器**原生弹窗**，没有登出、没有换账号、
# 移动端体验极差；而且认证中间件包住了 /static/*，于是页面样式还没加载就先弹窗。
# 这里改成"登录页 + 会话 Cookie"，同时**保留 Basic** 作为回退 —— 现有的 curl、
# 脚本、以及所有把 401 当存活证据的地方（docker/healthcheck.py）都不受影响。
# --------------------------------------------------------------------------- #
SESSION_COOKIE = "dtu_session"
#: 会话有效期（秒）。每次校验命中时滑动续期，所以"一直在用"就不会掉线。
SESSION_TTL = 12 * 3600.0
#: 会话数上限。单账号后台不会有几十个真人在用，超过就淘汰最旧的 —— 内存必须有界。
MAX_SESSIONS = 64

#: 登录失败限速：窗口内失败达到上限即锁定。单账号后台直接暴露在公网，
#: 没有限速就是一个可以无限尝试的密码框。
LOGIN_WINDOW = 300.0
LOGIN_MAX_FAILURES = 5
MAX_LOGIN_TRACKED = 256

#: 免认证路径。刻意只有三个，且每一个都是"不给凭据也不泄露任何信息"：
#: 登录页本身（不给就没法登录）、登录与登出接口、favicon（204 空响应）。
#:
#: **``/api/health`` 刻意不在这里** —— 设了认证后它返回 401，而
#: ``docker/healthcheck.py`` 已显式把 401 当作存活证据（见 DESIGN §9.5）。
#: 把它放行等于悄悄改变容器健康检查的语义，那种改动不该顺手做。
AUTH_EXEMPT_PATHS = frozenset({"/login", "/api/login", "/api/logout", "/favicon.ico"})


class SessionStore:
    """内存会话表：token → 过期时刻。

    刻意**不落库**：单进程、单账号，会话丢了重新登录即可，没有持久化的价值；
    而落库会让"退出登录"变成一次磁盘写，给热路径之外多添一处 IO。
    进程重启即全部失效 —— 这正是期望行为（重启后旧的 Cookie 不该还能用）。
    """

    def __init__(self) -> None:
        self._expires: dict[str, float] = {}

    def issue(self) -> str:
        token = secrets.token_urlsafe(32)
        self._expires[token] = time.monotonic() + SESSION_TTL
        if len(self._expires) > MAX_SESSIONS:
            # 淘汰最早到期的那条。单账号场景下这只会发生在"开了很多标签页"时。
            oldest = min(self._expires, key=lambda k: self._expires[k])
            self._expires.pop(oldest, None)
        return token

    def validate(self, token: str) -> bool:
        """校验并**滑动续期**：一直在用就不会在操作到一半时掉线。"""
        deadline = self._expires.get(token)
        if deadline is None:
            return False
        if deadline <= time.monotonic():
            self._expires.pop(token, None)
            return False
        self._expires[token] = time.monotonic() + SESSION_TTL
        return True

    def revoke(self, token: str) -> None:
        self._expires.pop(token, None)

    def clear(self) -> int:
        count = len(self._expires)
        self._expires.clear()
        return count


class LoginThrottle:
    """按来源 IP 限制登录失败次数（防暴力破解）。

    5 分钟内失败 ``LOGIN_MAX_FAILURES`` 次即锁定同样时长 —— 对真人够用
    （输错几次会去翻密码），对爆破够狠。锁定窗口是滑动的：一旦某次成功登录，
    该 IP 的失败记录立即清空。
    """

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}

    def locked_for(self, ip: str) -> float:
        """剩余锁定秒数；0 表示未锁定。顺带清掉过期的失败记录。"""
        now = time.monotonic()
        stamps = [t for t in self._failures.get(ip, []) if now - t < LOGIN_WINDOW]
        if stamps:
            self._failures[ip] = stamps
        else:
            self._failures.pop(ip, None)
        if len(stamps) >= LOGIN_MAX_FAILURES:
            return LOGIN_WINDOW - (now - stamps[0])
        return 0.0

    def record_failure(self, ip: str) -> None:
        self._failures.setdefault(ip, []).append(time.monotonic())
        self._prune()

    def reset(self, ip: str) -> None:
        self._failures.pop(ip, None)

    def _prune(self) -> None:
        """字典必须有界：被大量不同来源 IP 打的时候不能无限长。"""
        if len(self._failures) <= MAX_LOGIN_TRACKED:
            return
        now = time.monotonic()
        stale = [k for k, v in self._failures.items() if not v or now - v[-1] > LOGIN_WINDOW]
        for key in stale:
            self._failures.pop(key, None)
        while len(self._failures) > MAX_LOGIN_TRACKED:
            self._failures.pop(next(iter(self._failures)), None)



def _sse(event: str, data: Any) -> str:
    """拼一条 SSE 事件。监测流用命名事件（chunk / stopped），与日志流区分开。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# --------------------------------------------------------------------------- #
# 事件总线
# --------------------------------------------------------------------------- #
class EventBroker:
    """把 relay 产生的事件分发给 ① 数据库 ② 所有 SSE 客户端。

    ``publish`` 被 relay 在事件发生时同步调用，因此必须非阻塞。
    """

    def __init__(self, cfg: Config, db: Database) -> None:
        self.cfg = cfg
        self.db = db
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.dropped_events = 0

    def publish(self, event: dict[str, Any]) -> None:
        if event.get("type") == "log":
            self._persist(event)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self.dropped_events += 1

    def _persist(self, event: dict[str, Any]) -> None:
        if not self.cfg.log_enabled:
            return
        if level_value(event.get("level", "INFO")) < level_value(self.cfg.log_level):
            return
        self.db.submit(
            "log",
            {
                "ts": event["ts"],
                "epoch": event["epoch"],
                "level": event["level"],
                "category": event["category"],
                "device_key": event.get("device_key"),
                "message": event["message"],
            },
        )

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=SSE_QUEUE_MAXSIZE)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)


# --------------------------------------------------------------------------- #
# 设备视图合并：数据库查历史，内存查实时
# --------------------------------------------------------------------------- #
def merged_devices(
    relay: RelayHub, db: Database, snap: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """合并**台账 ∪ 实际出现过的设备 ∪ 当前内存会话**（docs/DESIGN.md §5）。

    三者的关系：
      * ``devices`` 是**事实**——这台设备真的来过、传了多少字节，永不删除；
      * ``device_registry`` 是**账本**——你登记了哪些设备、叫什么名字，可随时增删；
      * 内存会话是最新的实时值（D7：转发路径不写库，字节计数每 10 秒才批量落库），
        所以在线设备一律用内存值覆盖，避免页面上出现 10 秒的滞后窗口。

    并集的结果就是"每一个设备占一行"：你在台账里提前录入、但还没上线的设备也会
    占一行，显示为未上线。**只被分过组、既没登记也没上线过的标识同理** —— 否则
    "先规划好归属、设备后到"这个用法会看不到自己刚分好的组。

    ``registered`` / ``alias`` / ``group_id`` 都是查询时**现算**的，不冗余存到
    devices 里 —— 否则用户在页面上改了台账或分组，设备行还会显示旧状态。
    """
    if snap is None:
        snap = relay.snapshot()
    sessions: dict[str, dict[str, Any]] = snap["sessions"]
    registry = db.list_registry()
    group_map = db.list_group_map()
    group_names = {g["group_id"]: g["name"] for g in db.list_groups()}

    devices: dict[str, dict[str, Any]] = {}
    for row in db.list_devices():
        row["bound"] = False
        devices[row["device_key"]] = row

    # 台账里提前录入、但从未上线过的设备也要占一行（§5 的并集语义）。
    # 只被分过组、还没上线的标识走同一个占位逻辑（见下面的 group_map 循环）。
    for reg_id in registry:
        devices.setdefault(
            reg_id,
            {
                "device_key": reg_id,
                "register_id": reg_id,
                "ip": None,
                "online": 0,
                "first_seen": None,
                "online_since": None,
                "offline_at": None,
                "last_seen": None,
                "rx_bytes": 0,
                "tx_bytes": 0,
                "conn_count": 0,
                "last_close_reason": None,
                "bound": False,
            },
        )

    # 分组归属里提前规划、但从未上线过、也没登记过的标识同样占一行。
    # 这是"先分好组、设备后到"能成立的前提（与 D17 台账预绑定同一个思路）。
    for key in group_map:
        devices.setdefault(
            key,
            {
                "device_key": key,
                "register_id": None,
                "ip": None,
                "online": 0,
                "first_seen": None,
                "online_since": None,
                "offline_at": None,
                "last_seen": None,
                "rx_bytes": 0,
                "tx_bytes": 0,
                "conn_count": 0,
                "last_close_reason": None,
                "bound": False,
            },
        )

    # 内存态覆盖数据库态：内存永远是最新的
    for key, live in sessions.items():
        row = devices.setdefault(
            key,
            {
                "device_key": key,
                "register_id": live.get("register_id"),
                "ip": live["ip"],
                "first_seen": live["online_since"],
                "offline_at": None,
            },
        )
        row.update(
            online=1,
            ip=live["ip"],
            online_since=live["online_since"],
            last_seen=live["last_seen"],
            rx_bytes=live["rx_bytes"],
            tx_bytes=live["tx_bytes"],
            conn_count=live["conn_count"],
            bound=live["bound"],
            bound_by=live["bound_by"],
            last_close_reason=None,
        )
        # 只在识别到的时候覆盖：某一次重连没认出注册包（fail-open 回落源 IP），
        # 不该把它上一次识别出的 IMEI 从页面上抹掉
        if live.get("register_id"):
            row["register_id"] = live["register_id"]

    # 内存里没有的一律视为离线（进程重启、异常退出后不留僵尸在线状态）
    for key, row in devices.items():
        if key not in sessions:
            row["online"] = 0
            row["bound"] = False

        # 登记状态现算：账本里有这个标识就是"已登记"，否则灰色
        entry = registry.get(key)
        row["registered"] = entry is not None
        row["alias"] = entry["alias"] if entry else ""
        row["note"] = entry["note"] if entry else ""
        row["added_at"] = entry["added_at"] if entry else None

        # 分组同样现算（D25）：归属表里有这个标识就是那个组，否则未分组。
        # group_name 一并带出来，前端渲染徽标就不必再查一次分组列表。
        gid = group_map.get(key)
        row["group_id"] = gid
        row["group_name"] = group_names.get(gid) if gid is not None else None

    rows = list(devices.values())
    # 稳定排序两趟：先按最后通信时间倒序，再把在线的提到最前
    # （ISO8601 定长字符串的字典序即时间序，无需解析）
    rows.sort(key=lambda r: (r.get("last_seen") or "", r.get("device_key") or ""), reverse=True)
    rows.sort(key=lambda r: 0 if r.get("online") else 1)
    return rows


# --------------------------------------------------------------------------- #
# 应用工厂
# --------------------------------------------------------------------------- #
def create_app(cfg: Config, db: Database, relay: RelayHub, broker: EventBroker) -> FastAPI:
    app = FastAPI(
        title="DTUCloudRelay",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # ---------------------------------------------------------------- #
    # 认证（D21）：会话 Cookie 优先，HTTP Basic 作为回退
    # ---------------------------------------------------------------- #
    sessions = SessionStore()
    throttle = LoginThrottle()

    def publish_system(message: str, level: str = "INFO") -> None:
        """把一条系统级日志推进事件总线（落库 + SSE 广播）。"""
        broker.publish(
            {
                "type": "log",
                "ts": now_iso(),
                "epoch": time.time(),
                "level": level,
                "category": "SYSTEM",
                "device_key": None,
                "message": message,
            }
        )

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    def basic_ok(request: Request) -> bool:
        """HTTP Basic 校验。**回退路径，不是主路径** —— 留着它 curl 和脚本才照常能用。"""
        header = request.headers.get("authorization", "")
        if header[:6].lower() != "basic ":
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 认证头畸形一律当作未认证
            return False
        user, _, password = decoded.partition(":")
        return secrets.compare_digest(user, cfg.web_username) and secrets.compare_digest(
            password, cfg.web_password
        )

    def session_ok(request: Request) -> bool:
        token = request.cookies.get(SESSION_COOKIE, "")
        return bool(token) and sessions.validate(token)

    def wants_html(request: Request) -> bool:
        """这个请求该被"重定向到登录页"还是"回一个 401 JSON"？

        判据是路径，不是 Accept 头：API 客户端（curl、脚本、前端 fetch）拿 302
        会得到一段 HTML 而不是可解析的错误；浏览器拿 401 则会弹出那个我们正要
        消灭的原生框。``/api/`` 前缀是这里唯一可靠的信号。
        """
        return not request.url.path.startswith("/api/")

    def redirect_to_login(request: Request) -> RedirectResponse:
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=302)

    @app.middleware("http")
    async def _auth_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        # 免认证路径 + 未启用认证（web_username 为空）时一律直通。
        # 注意 web_username 是**每请求**读的，所以页面上开关认证即时生效。
        if not cfg.web_username or request.url.path in AUTH_EXEMPT_PATHS:
            return await call_next(request)

        if session_ok(request) or basic_ok(request):
            return await call_next(request)

        # 关键：**绝不带 WWW-Authenticate**。那个头正是浏览器弹出原生对话框的
        # 触发条件 —— 带上它，登录页永远没机会出现（浏览器在 401 的那一刻就
        # 抢先把弹窗盖在页面上，而 /static/* 也在认证后面，页面根本没渲染过）。
        if wants_html(request):
            return redirect_to_login(request)
        return JSONResponse(
            {"ok": False, "error": "需要登录", "login_url": "/login"},
            status_code=401,
        )

    def set_session_cookie(response: Response, token: str, request: Request) -> None:
        """下发会话 Cookie。

        ``Secure`` **只在请求确实是 HTTPS 时**才加：本服务默认跑在明文 HTTP 上
        （现场往往没有证书），无条件加会让浏览器直接丢弃这个 Cookie，
        表现为"密码对了但一直跳回登录页"。明文下的风险要写进文档 ——
        但它并不比现状更差：HTTP Basic 每个请求都在发密码。
        """
        forwarded = request.headers.get("x-forwarded-proto", "")
        secure = request.url.scheme == "https" or forwarded.split(",")[0].strip() == "https"
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=int(SESSION_TTL),
            httponly=True,
            samesite="lax",
            secure=secure,
            path="/",
        )

    # ---------------------------------------------------------------- #
    # 登录 / 登出
    # ---------------------------------------------------------------- #
    @app.get("/login")
    async def login_page() -> FileResponse:
        return page_response(STATIC_DIR / "login.html")

    @app.post("/api/login")
    async def login(request: Request, payload: dict[str, Any]) -> JSONResponse:
        ip = client_ip(request)
        remaining = throttle.locked_for(ip)
        if remaining > 0:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"登录失败次数过多，请 {int(remaining) + 1} 秒后再试",
                },
                status_code=429,
            )

        # 未启用认证时不该走到这里（中间件已放行），但真发生了也不能让空密码登录成功
        if not cfg.web_username:
            return JSONResponse(
                {"ok": False, "error": "本服务未启用认证"}, status_code=400
            )

        user = str((payload or {}).get("username", ""))
        password = str((payload or {}).get("password", ""))
        if secrets.compare_digest(user, cfg.web_username) and secrets.compare_digest(
            password, cfg.web_password
        ):
            throttle.reset(ip)
            token = sessions.issue()
            response = JSONResponse({"ok": True})
            set_session_cookie(response, token, request)
            publish_system(f"登录成功：{user}（来自 {ip}）")
            return response

        throttle.record_failure(ip)
        publish_system(f"登录失败：来自 {ip}", level="WARN")
        return JSONResponse({"ok": False, "error": "用户名或密码错误"}, status_code=401)

    @app.post("/api/logout")
    async def logout(request: Request) -> JSONResponse:
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            sessions.revoke(token)
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # ---------------------------------------------------------------- #
    # 总览
    # ---------------------------------------------------------------- #
    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        snap = relay.snapshot()
        devices = merged_devices(relay, db, snap)
        total_rx = sum(int(d.get("rx_bytes") or 0) for d in devices)
        total_tx = sum(int(d.get("tx_bytes") or 0) for d in devices)
        return {
            "status": "ok" if snap["running"] else "degraded",
            "version": __version__,
            "uptime_seconds": snap["uptime_seconds"],
            "started_at": snap["started_at"],
            "online_count": snap["online_count"],
            "total_devices": len(devices),
            "bound_count": snap["bound_count"],
            "local_count": snap["local_count"],
            "listeners": snap["listeners"],
            "total_rx_bytes": total_rx,
            "total_tx_bytes": total_tx,
            "stats": snap["stats"],
            "log_enabled": cfg.log_enabled,
            "log_dropped": db.dropped,
            "sse_clients": broker.subscriber_count,
            # 认证是否启用 —— 导航栏据此决定要不要显示「退出登录」
            "auth_enabled": bool(cfg.web_username),
            # 口令是否仍是出厂默认值（D24）—— 配置页据此挂一条红色提醒。
            # 只看密码不看用户名：用户名不是秘密，"改了用户名、口令还留着"更要报。
            "default_password": cfg.using_default_password,
            # 是否在容器里 —— 配置页据此提示"改端口只生效一半"（D22）
            "in_container": in_container(),
        }

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "uptime": relay.snapshot()["uptime_seconds"]}

    # ---------------------------------------------------------------- #
    # 设备
    # ---------------------------------------------------------------- #
    @app.get("/api/devices")
    async def devices() -> dict[str, Any]:
        rows = merged_devices(relay, db)
        return {"total": len(rows), "online": sum(1 for r in rows if r.get("online")), "items": rows}

    @app.delete("/api/devices/{device_key}")
    async def device_purge(device_key: str) -> JSONResponse:
        """彻底删除一台设备的记录（devices 行 + 它的日志 + 台账登记）。

        与 ``DELETE /api/registry/{id}`` 的区别必须说清楚，否则用户会误用：
        那个只摘掉"登记"，历史流量原封不动；这个是把这台设备**当没来过**。

        **在线设备拒绝删除** —— 它现在有一条活的 TCP 长连接和内存会话，删了 DB 行
        只会得到"页面上消失、几秒后被 counters flush 又写回来"的假象（或者更糟：
        重连时又被当成新设备建一行）。要删就先让设备下线。
        """
        key = device_key.strip()
        if not key:
            return JSONResponse({"ok": False, "error": "设备标识不能为空"}, status_code=400)

        if key in relay.snapshot()["sessions"]:
            return JSONResponse(
                {"ok": False, "error": f"设备 {key} 当前在线，请先断开该设备再删除"},
                status_code=409,
            )

        db.purge_device(key)
        # 等落库再返回：用户点完删除页面就刷新，不能让他看到"删了还在"
        await db.sync(reason="设备删除后")
        publish_system(f"设备记录已删除：{key}（含其历史流量与日志）")
        return JSONResponse({"ok": True, "device_key": key})

    # ---------------------------------------------------------------- #
    # 设备台账（D15：只标记，不拦截）
    #
    # 台账不是设备模型：没有模板、没有寄存器映射、没有设备语义，只有"标识 → 备注名"
    # 两列。且**不阻断任何连接** —— 未登记的设备照常上线、照常透传，只是标灰。
    # ---------------------------------------------------------------- #
    @app.get("/api/registry")
    async def registry_list() -> dict[str, Any]:
        live = relay.snapshot()["sessions"]
        items = [
            {**entry, "online": reg_id in live}
            for reg_id, entry in db.list_registry().items()
        ]
        return {"total": len(items), "items": items}

    @app.post("/api/registry")
    async def registry_save(payload: dict[str, Any]) -> JSONResponse:
        body = payload or {}
        register_id = str(body.get("register_id") or "").strip()
        alias = str(body.get("alias") or "").strip()
        note = str(body.get("note") or "").strip()

        if not register_id:
            return JSONResponse(
                {"ok": False, "error": "设备标识不能为空"}, status_code=400
            )
        if len(register_id) > MAX_REGISTER_KEY or len(alias) > MAX_ALIAS or len(note) > MAX_NOTE:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"设备标识 ≤{MAX_REGISTER_KEY}、备注名 ≤{MAX_ALIAS}、备注 ≤{MAX_NOTE} 字符",
                },
                status_code=400,
            )

        db.save_registry(register_id, alias, note)
        # 等落库再返回：用户点完保存页面就刷新，不能让他看到自己刚改的还没生效
        await db.sync(reason="台账保存后")
        publish_system(f"设备台账已登记：{register_id}（备注名 {alias or '—'}）")
        return JSONResponse({"ok": True, "register_id": register_id, "alias": alias})

    @app.delete("/api/registry/{register_id}")
    async def registry_delete(register_id: str) -> JSONResponse:
        key = register_id.strip()
        if not key:
            return JSONResponse({"ok": False, "error": "设备标识不能为空"}, status_code=400)

        db.delete_registry(key)
        await db.sync(reason="台账删除后")
        # 措辞要明确：删的是登记，设备的历史流量与重连统计原封不动（§8.1 约束）
        publish_system(f"设备台账已移除登记：{key}（设备历史记录保留）")
        return JSONResponse({"ok": True, "register_id": key})

    # ---------------------------------------------------------------- #
    # 设备分组（D25）
    #
    # 第二本账，与台账**互相独立**：不必先登记就能分组，分组也不因"移除登记"而丢。
    # 归属落在 device_group_map（device_key 做主键 → 一台设备至多一个组）。
    # ---------------------------------------------------------------- #
    @app.get("/api/groups")
    async def groups_list() -> dict[str, Any]:
        items = db.list_groups()
        return {"total": len(items), "items": items}

    @app.post("/api/groups")
    async def group_save(payload: dict[str, Any]) -> JSONResponse:
        """新建（无 ``group_id``）或修改一个分组。

        ``group_id`` 由前端回传而不是从路径里取，是因为"新建"与"改名"共用同一个
        弹窗、同一套校验，分成两个接口只会让两边各写一遍长度与重名校验。
        """
        body = payload or {}
        name = str(body.get("name") or "").strip()
        note = str(body.get("note") or "").strip()
        raw_id = body.get("group_id")
        group_id: int | None = None
        if raw_id not in (None, ""):
            try:
                group_id = int(raw_id)
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "分组 ID 必须是整数"}, status_code=400)

        if not name:
            return JSONResponse({"ok": False, "error": "分组名称不能为空"}, status_code=400)
        if len(name) > MAX_GROUP_NAME or len(note) > MAX_NOTE:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"分组名称 ≤{MAX_GROUP_NAME}、备注 ≤{MAX_NOTE} 字符",
                },
                status_code=400,
            )
        if group_id is not None and not db.group_exists(group_id):
            return JSONResponse({"ok": False, "error": "分组不存在"}, status_code=400)
        # 重名必须挡住：筛选下拉里出现两个同名选项时，用户分不清自己选的是哪个。
        # exclude_id 传自己的 id —— 否则"只改备注、名字没动"会被自己撞上。
        if db.group_name_taken(name, group_id):
            return JSONResponse(
                {"ok": False, "error": f"分组「{name}」已存在"}, status_code=400
            )

        db.save_group(name, note, group_id)
        # 等落库再返回：用户点完保存页面就刷新，不能让他看到自己刚建的还没生效
        await db.sync(reason="分组保存后")
        if group_id is None:
            # 新建时 id 由 SQLite 自增给出，投递那一刻还不知道 —— 落库后再查回来。
            # 不查这一次的话，前端拿不到 id，紧接着"把设备划进这个组"就没法做。
            group_id = next(
                (g["group_id"] for g in db.list_groups() if g["name"] == name), None
            )
        publish_system(f"设备分组已{'修改' if group_id else '新建'}：{name}")
        return JSONResponse({"ok": True, "group_id": group_id, "name": name})

    @app.delete("/api/groups/{group_id}")
    async def group_delete(group_id: int) -> JSONResponse:
        """删除分组，成员**回到「未分组」**。

        刻意不删设备、不删台账、不删日志，也不拒绝删除非空组 —— 分组是**归类**、
        不是所有权。删掉「1号泵房」的语义是"这个分类不要了"，不是"泵房里的设备
        我不要了"；把里面的设备一起删掉是不可撤销的破坏，把删除操作挡住则逼着用户
        先去逐台移出。置为未分组是唯一"不丢东西"的选项。
        """
        if not db.group_exists(group_id):
            # 幂等：删一个不存在的分组当成功处理，与 DELETE /api/devices/{key} 一致
            return JSONResponse({"ok": True, "group_id": group_id, "unassigned": 0})

        unassigned = sum(1 for gid in db.list_group_map().values() if gid == group_id)
        db.delete_group(group_id)
        await db.sync(reason="分组删除后")
        publish_system(
            f"设备分组已删除：id={group_id}（{unassigned} 台设备回到未分组，设备与台账均保留）"
        )
        return JSONResponse({"ok": True, "group_id": group_id, "unassigned": unassigned})

    @app.post("/api/groups/assign")
    async def group_assign(payload: dict[str, Any]) -> JSONResponse:
        """把一批设备划入某个分组，或（``group_id`` 为 null）移出分组。

        行内徽标（单台）与工具栏「设置分组」（多台）共用这一个接口 —— 两者的语义
        完全一样，只是 keys 的长度不同。这里**不做逐台失败收集**，因为分组赋值没有
        任何可能失败的前提（不像删除要撞在线 409）：它是一次纯 upsert。
        """
        body = payload or {}
        raw_keys = body.get("device_keys")
        if not isinstance(raw_keys, list):
            return JSONResponse({"ok": False, "error": "device_keys 必须是数组"}, status_code=400)
        keys = [str(k).strip() for k in raw_keys if str(k).strip()]
        if not keys:
            return JSONResponse({"ok": False, "error": "没有选中任何设备"}, status_code=400)
        if len(keys) > MAX_ASSIGN_BATCH:
            return JSONResponse(
                {"ok": False, "error": f"一次最多设置 {MAX_ASSIGN_BATCH} 台设备的分组"},
                status_code=400,
            )

        raw_id = body.get("group_id")
        if raw_id in (None, ""):
            db.unassign_group(keys)
            await db.sync(reason="移出分组后")
            publish_system(f"{len(keys)} 台设备已移出分组")
            return JSONResponse({"ok": True, "group_id": None, "count": len(keys)})

        try:
            group_id = int(raw_id)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "分组 ID 必须是整数"}, status_code=400)
        if not db.group_exists(group_id):
            return JSONResponse({"ok": False, "error": "分组不存在"}, status_code=400)

        db.assign_group(keys, group_id)
        await db.sync(reason="设置分组后")
        names = {g["group_id"]: g["name"] for g in db.list_groups()}
        publish_system(f"{len(keys)} 台设备已划入分组「{names.get(group_id, group_id)}」")
        return JSONResponse({"ok": True, "group_id": group_id, "count": len(keys)})

    # ---------------------------------------------------------------- #
    # 报文监测（D16）
    #
    # 这是**独立的第二条 SSE 通道**，与 /api/logs/stream 毫无关系（§6）：它推的是
    # 报文内容，只在监测弹窗打开时建立、关掉即断开。分开实现保证弹窗的开关与
    # 字节量都不影响日志页。
    # ---------------------------------------------------------------- #
    @app.get("/api/monitor/{device_key}")
    async def monitor_snapshot(device_key: str) -> dict[str, Any]:
        enabled = bool(cfg.monitor_enabled)
        state = relay.monitor_snapshot(device_key) if enabled else None
        if state is None:
            # 设备不在线（或监测被关掉）：没有"未绑定期"可言，也就没有报文可看
            return {
                "enabled": enabled,
                "online": False,
                "bound": False,
                "chunks": [],
                "buffered_bytes": 0,
                "capacity_bytes": 0,
            }
        return {"enabled": enabled, **state}

    @app.get("/api/monitor/{device_key}/stream")
    async def monitor_stream(device_key: str, request: Request) -> StreamingResponse:
        queue = relay.monitor_subscribe(device_key)

        async def generator():  # type: ignore[no-untyped-def]
            try:
                if not cfg.monitor_enabled:
                    yield _sse("stopped", {"reason": "disabled"})
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        chunk = await asyncio.wait_for(queue.get(), timeout=MONITOR_POLL)
                    except asyncio.TimeoutError:
                        # chunks 停了就说明要么配对了、要么设备掉线了、要么监测被
                        # 关掉了 —— 三种情况都该停抓并结束这条流（D16）
                        if not cfg.monitor_enabled:
                            yield _sse("stopped", {"reason": "disabled"})
                            return
                        state = relay.monitor_snapshot(device_key)
                        if state is None or state["bound"]:
                            yield _sse(
                                "stopped", {"reason": "bound" if state else "offline"}
                            )
                            return
                        yield ": ping\n\n"
                        continue
                    yield _sse("chunk", chunk)
            except asyncio.CancelledError:
                raise
            finally:
                relay.monitor_unsubscribe(device_key, queue)

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---------------------------------------------------------------- #
    # 日志
    # ---------------------------------------------------------------- #
    @app.get("/api/logs")
    async def logs(
        limit: int = Query(200, ge=1, le=1000),
        level: str | None = None,
        category: str | None = None,
        device_key: str | None = None,
        since_epoch: float | None = None,
    ) -> dict[str, Any]:
        items = db.query_logs(
            limit=limit,
            level=level,
            category=category,
            device_key=device_key,
            since_epoch=since_epoch,
        )
        return {"total": db.count_logs(), "items": items}

    @app.get("/api/logs/stream")
    async def logs_stream(request: Request) -> StreamingResponse:
        queue = broker.subscribe()

        async def generator():  # type: ignore[no-untyped-def]
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=SSE_HEARTBEAT)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                broker.unsubscribe(queue)

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---------------------------------------------------------------- #
    # 配置
    # ---------------------------------------------------------------- #
    @app.get("/api/config")
    async def read_config() -> dict[str, Any]:
        return {
            "values": cfg.as_dict(mask_secrets=True),
            "spec": {
                key: {
                    "label": spec.label,
                    "reload": spec.reload,
                    "restart": spec.restart,
                    "secret": spec.secret,
                }
                for key, spec in CONFIG_SPEC.items()
            },
            "reload_keys": sorted(RELOAD_KEYS),
            "restart_keys": sorted(RESTART_KEYS),
            "masked": "********",
        }

    @app.post("/api/config")
    async def write_config(payload: dict[str, Any]) -> JSONResponse:
        previous = cfg.values
        converted, errors = cfg.validate(payload or {})

        if errors:
            return JSONResponse(
                {"ok": False, "applied": [], "need_restart": [], "errors": errors},
                status_code=400,
            )
        if not converted:
            return JSONResponse({"ok": True, "applied": [], "need_restart": [], "errors": []})

        cfg.set_checked(converted)
        applied = list(converted)
        need_restart = sorted(RESTART_KEYS & converted.keys())

        # 端口类配置需热重建监听；失败则回滚，绝不留下"配置改了但服务不可用"的状态
        if RELOAD_KEYS & converted.keys():
            reload_errors = await relay.reload_listeners(previous)
            if reload_errors:
                errors.extend(reload_errors)
                applied = [k for k in applied if k not in RELOAD_KEYS]
                converted = {k: v for k, v in converted.items() if k not in RELOAD_KEYS}

        if converted:
            db.save_configs(converted)

        # 改了登录凭据就把所有会话踢掉。不做这一步的后果很实在：在页面上改了密码，
        # 已经拿到 Cookie 的人（比如你自己在另一台机器上忘了登出的那个标签页）
        # 依然畅通无阻 —— 用户以为"改密码就安全了"，实际没有任何作用。
        # 改用户名同理（旧会话是按"当时通过认证"发的，与用户名无关）。
        if {"web_username", "web_password"} & converted.keys():
            kicked = sessions.clear()
            publish_system(f"登录凭据已变更，{kicked} 个会话已失效，请重新登录")

        # 日志级别同时作用于数据库落库与 stdout 输出，改一处必须同步另一处，
        # 否则"Web 上调了级别、进程输出却没变"会变成排查时的陷阱。
        # 注意用 level_value 而不是 getattr(logging, ...) —— 后者拿到的是
        # logging.error 这个*函数*，setLevel 会抛 TypeError 让配置保存 500。
        if "log_level" in converted:
            logging.getLogger().setLevel(level_value(cfg.log_level))

        publish_system(
            f"配置已更新：{', '.join(applied)}" if applied and not errors
            else f"配置更新失败：{'; '.join(errors)}",
            level="INFO" if not errors else "WARN",
        )

        return JSONResponse(
            {
                "ok": not errors,
                "applied": applied,
                "need_restart": need_restart,
                "errors": errors,
            }
        )

    # ---------------------------------------------------------------- #
    # 静态页
    # ---------------------------------------------------------------- #
    @app.get("/")
    async def index() -> FileResponse:
        return page_response(STATIC_DIR / "index.html")

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        # 刻意走 AUTH_EXEMPT_PATHS 免认证：它是 204 空响应，不含任何信息，
        # 但未登录的浏览器会把登录页当图标去请求它 —— 拦下来只会在日志里刷 401。
        return Response(status_code=204)

    app.mount("/static", RevalidatingStaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
