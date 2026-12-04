"""SQLite 持久化层：单写者队列 + WAL。

为什么要单写者队列（见 docs/DESIGN.md §4.2）：
    sqlite3 的 execute/commit 是同步阻塞调用，一次 fsync 就会卡住整个 event loop，
    导致所有 TCP 会话一起抖动。因此所有写操作统一投递到 asyncio.Queue，
    由唯一的 writer task 串行消费，并放到线程池里执行。

原则：队列满时丢弃并告警，绝不阻塞生产者 —— 日志永远不能拖垮转发。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from typing import Any

from . import now_iso

log = logging.getLogger(__name__)

#: 队列上限，超出即丢
QUEUE_MAXSIZE = 10_000
#: 单批最大条数，避免长时间占用写线程
BATCH_MAX = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_key        TEXT PRIMARY KEY,
    ip                TEXT NOT NULL,
    online            INTEGER NOT NULL DEFAULT 0,
    first_seen        TEXT NOT NULL,
    online_since      TEXT,
    offline_at        TEXT,
    last_seen         TEXT,
    rx_bytes          INTEGER NOT NULL DEFAULT 0,
    tx_bytes          INTEGER NOT NULL DEFAULT 0,
    conn_count        INTEGER NOT NULL DEFAULT 0,
    last_close_reason TEXT,
    register_id       TEXT
);
CREATE INDEX IF NOT EXISTS idx_devices_online ON devices(online);

CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    epoch      REAL NOT NULL,
    level      TEXT NOT NULL,
    category   TEXT NOT NULL,
    device_key TEXT,
    message    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_epoch ON logs(epoch DESC);
CREATE INDEX IF NOT EXISTS idx_logs_category ON logs(category, epoch DESC);

CREATE TABLE IF NOT EXISTS configs (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 设备台账：只是"标识 → 备注名"的登记表，不含任何设备语义，也不阻断连接（D15）。
-- 刻意与 devices 不设外键、不级联删除：devices 是事实（设备真的来过、传了多少
-- 字节），永不删除；本表是账本，可随时增删。若加了级联删除，用户在页面上点一下
-- "移除登记"就会抹掉该设备的历史流量与重连统计，且无法恢复。
CREATE TABLE IF NOT EXISTS device_registry (
    register_id TEXT PRIMARY KEY,             -- 与 devices.device_key 对应
    alias       TEXT NOT NULL DEFAULT '',     -- 备注名，如「1号泵房」
    note        TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL
);

-- 设备分组（D25）：按现场位置/归属把设备归类，如「1号泵房」「2号泵房」。
-- 与 device_registry 一样是**账本**、不是设备模型：不含任何设备语义，不阻断连接。
-- 但两本账**互相独立** —— 分组不要求先登记，登记也不要求先分组。理由：设备页上
-- 出现的每一行（含扫描器留下的、未登记的）都该能归类，否则"想分组先登记"就成了
-- 一个自己设的门槛；而「移除登记」也不该把分组顺手弄丢。
CREATE TABLE IF NOT EXISTS device_groups (
    group_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,                 -- 组名，如「1号泵房」
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
-- 组名唯一：筛选下拉里出现两个同名选项时，用户无法分辨选的是哪个。
CREATE UNIQUE INDEX IF NOT EXISTS idx_groups_name ON device_groups(name);

-- 设备 → 分组的归属。**device_key 做主键**，所以"一台设备至多属于一个组"
-- 由 schema 本身保证，不靠应用层自觉。这是刻意的：单层平铺 + 单组，
-- 换成多对多就要多一张关联表、行内要渲染多个徽标、筛选变成"包含某组"。
CREATE TABLE IF NOT EXISTS device_group_map (
    device_key TEXT PRIMARY KEY,              -- 与 devices.device_key 对应
    group_id   INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_map_group ON device_group_map(group_id);
"""

DEVICE_COLUMNS = (
    "device_key, ip, online, first_seen, online_since, offline_at, "
    "last_seen, rx_bytes, tx_bytes, conn_count, last_close_reason, register_id"
)

_UPSERT_DEVICE = f"""
INSERT INTO devices ({DEVICE_COLUMNS})
VALUES (:device_key, :ip, :online, :first_seen, :online_since, :offline_at,
        :last_seen, :rx_bytes, :tx_bytes, :conn_count, :last_close_reason,
        :register_id)
ON CONFLICT(device_key) DO UPDATE SET
    ip                = excluded.ip,
    online            = excluded.online,
    online_since      = excluded.online_since,
    offline_at        = excluded.offline_at,
    last_seen         = excluded.last_seen,
    rx_bytes          = excluded.rx_bytes,
    tx_bytes          = excluded.tx_bytes,
    conn_count        = excluded.conn_count,
    last_close_reason = excluded.last_close_reason,
    register_id       = COALESCE(excluded.register_id, devices.register_id)
"""
#: 增量迁移表：(表名, 列名, 列定义)。
#:
#: ``CREATE TABLE IF NOT EXISTS`` 对**已存在**的表是空操作、不会补列，所以新增列
#: 必须在这里登记，否则老库升级后 _UPSERT_DEVICE 会直接报 "no such column" ——
#: 而那条语句是转发侧每台设备上下线都要走的，等于整个服务起不来。
#: 只做加列，不做删改（SQLite 的 ADD COLUMN 是 O(1) 的元数据操作）。
#:
#: 注意这里**只管加列**：新增整张表不需要登记，因为老库里根本没有那张表，
#: ``CREATE TABLE IF NOT EXISTS`` 会把它建出来（device_groups / device_group_map
#: 就是这种情况）。索引同理 —— ``CREATE INDEX IF NOT EXISTS`` 对老库有效。
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("devices", "register_id", "TEXT"),
)

#: 周期 flush 用的轻量语句：只更新时间与计数，绝不覆盖 online 状态
#: （COALESCE 的理由见上面 _UPSERT_DEVICE：识别失败回落源 IP 时 register_id 是
#:  NULL，直接覆盖会把上一次识别出的 IMEI 抹掉。）
_FLUSH_COUNTERS = (
    "UPDATE devices SET last_seen = ?, rx_bytes = ?, tx_bytes = ? WHERE device_key = ?"
)

#: 台账 upsert。added_at 只在首次登记时写入，改备注名不刷新"登记时间"。
_UPSERT_REGISTRY = """
INSERT INTO device_registry (register_id, alias, note, added_at)
VALUES (:register_id, :alias, :note, :added_at)
ON CONFLICT(register_id) DO UPDATE SET
    alias = excluded.alias,
    note  = excluded.note
"""

#: 新建分组。改名走 _RENAME_GROUP，两者刻意分开 —— 见 save_group() 的 docstring。
_INSERT_GROUP = """
INSERT INTO device_groups (name, note, created_at) VALUES (:name, :note, :created_at)
"""

#: 改名 / 改备注。created_at 不刷新（"这个组什么时候建的"不该因为改个名就变）。
_RENAME_GROUP = "UPDATE device_groups SET name = ?, note = ? WHERE group_id = ?"

#: 归属 upsert。一台设备一行（device_key 是主键），重复分组只是换组。
_UPSERT_GROUP_MAP = """
INSERT INTO device_group_map (device_key, group_id, updated_at)
VALUES (:device_key, :group_id, :updated_at)
ON CONFLICT(device_key) DO UPDATE SET
    group_id   = excluded.group_id,
    updated_at = excluded.updated_at
"""


class Database:
    """SQLite 封装。写走队列，读走独立连接的同步查询。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._queue: asyncio.Queue[tuple[str, Any]] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._write_conn: sqlite3.Connection | None = None
        self._read_conn: sqlite3.Connection | None = None
        self.dropped = 0

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def open(self) -> None:
        """建库建表。同步调用，在事件循环启动前执行。"""
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)

        # 写连接：只被 writer 线程使用（经 asyncio.to_thread 串行化）
        self._write_conn = sqlite3.connect(self.path, check_same_thread=False)
        self._write_conn.row_factory = sqlite3.Row
        self._write_conn.execute("PRAGMA journal_mode=WAL")
        self._write_conn.execute("PRAGMA synchronous=NORMAL")
        self._write_conn.executescript(SCHEMA)
        self._migrate(self._write_conn)
        self._write_conn.commit()

        # 读连接：只被事件循环线程使用
        self._read_conn = sqlite3.connect(self.path, check_same_thread=False)
        self._read_conn.row_factory = sqlite3.Row
        self._read_conn.execute("PRAGMA journal_mode=WAL")
        self._read_conn.execute("PRAGMA query_only=ON")

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """给已有的库补上新增的列（见 _MIGRATIONS 的注释）。"""
        for table, column, decl in _MIGRATIONS:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if existing and column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                log.info("数据库迁移：%s 表增加列 %s", table, column)

    def start_writer(self) -> None:
        """启动单写者 task。必须在事件循环内调用。"""
        if self._writer_task is not None:
            return
        self._queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        self._writer_task = asyncio.create_task(self._writer_loop(), name="db-writer")

    async def close(self) -> None:
        if self._writer_task is not None:
            self._writer_task.cancel()
            try:
                await self._writer_task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - 退出路径不抛
                pass
            self._writer_task = None
        for conn in (self._write_conn, self._read_conn):
            if conn is not None:
                try:
                    conn.commit()
                    conn.close()
                except sqlite3.Error:
                    pass
        self._write_conn = None
        self._read_conn = None

    # ------------------------------------------------------------------ #
    # 写入侧
    # ------------------------------------------------------------------ #
    def submit(self, op: str, payload: Any) -> None:
        """非阻塞投递一条写操作；队列满则丢弃。只能从事件循环线程调用。"""
        queue = self._queue
        if queue is None:
            return
        try:
            queue.put_nowait((op, payload))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped % 100 == 1:
                log.warning("数据库写入队列已满，累计丢弃 %d 条记录", self.dropped)

    async def flush(self) -> None:
        """等待队列排空，退出前调用以保住最后一批数据。"""
        await self.sync(timeout=5.0, reason="退出时")

    async def sync(self, timeout: float = 5.0, reason: str = "") -> bool:
        """等待写队列排空，返回是否在超时前完成。

        台账的增删改是**用户操作**，接口需要"返回时已落库"的确定性：否则用户点完
        保存、页面立刻刷新，会看到自己刚改的东西还没生效，像是没保存上。
        """
        queue = self._queue
        if queue is None:
            return True
        try:
            await asyncio.wait_for(queue.join(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            log.warning("%s数据库队列未在 %s 秒内排空，仍有 %d 条待写", reason, timeout, queue.qsize())
            return False

    async def _writer_loop(self) -> None:
        assert self._queue is not None
        queue = self._queue
        while True:
            op, payload = await queue.get()
            batch: list[tuple[str, Any]] = [(op, payload)]
            while len(batch) < BATCH_MAX:
                try:
                    batch.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                await asyncio.to_thread(self._apply_batch, batch)
            except Exception:  # noqa: BLE001 - 存储层故障不允许拖垮转发
                log.exception("数据库写入失败，丢弃 %d 条记录", len(batch))
            finally:
                for _ in batch:
                    queue.task_done()

    def _apply_batch(self, batch: list[tuple[str, Any]]) -> None:
        """在线程池中执行真正的 SQL。串行调用，无并发。"""
        conn = self._write_conn
        if conn is None:
            return
        for op, payload in batch:
            if op == "log":
                conn.execute(
                    "INSERT INTO logs (ts, epoch, level, category, device_key, message) "
                    "VALUES (:ts, :epoch, :level, :category, :device_key, :message)",
                    payload,
                )
            elif op == "device":
                conn.execute(_UPSERT_DEVICE, payload)
            elif op == "counters":
                conn.executemany(_FLUSH_COUNTERS, payload)
            elif op == "config":
                conn.executemany(
                    "INSERT INTO configs (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                    "updated_at = excluded.updated_at",
                    payload,
                )
            elif op == "purge":
                cursor = conn.execute("DELETE FROM logs WHERE epoch < ?", (payload,))
                if cursor.rowcount:
                    log.info("已清理 %d 条过期日志", cursor.rowcount)
            elif op == "registry":
                conn.execute(_UPSERT_REGISTRY, payload)
            elif op == "registry_delete":
                # 只删账本，绝不动 devices 里的历史（见 SCHEMA 里 device_registry 的注释）
                conn.execute("DELETE FROM device_registry WHERE register_id = ?", (payload,))
            elif op == "group_save":
                # group_id 为空 = 新建，否则改名/改备注。两句话而不是一句 UPSERT，
                # 因为新建要拿自增 id、改名不能动 created_at（见 save_group 的 docstring）。
                if payload.get("group_id"):
                    conn.execute(
                        _RENAME_GROUP,
                        (payload["name"], payload["note"], payload["group_id"]),
                    )
                else:
                    conn.execute(_INSERT_GROUP, payload)
            elif op == "group_delete":
                # 删组 + 摘归属。**不删设备、不删台账、不删日志** ——
                # 分组是归类，不是所有权：删掉「1号泵房」不该让泵房里的设备从页面上消失，
                # 只该让它们回到「未分组」。这与 D18 的"四处同删"是相反的取舍，
                # 因为那个入口的语义是"这台设备我不要了"，而这个只是"这个分类不要了"。
                conn.execute("DELETE FROM device_group_map WHERE group_id = ?", (payload,))
                conn.execute("DELETE FROM device_groups WHERE group_id = ?", (payload,))
            elif op == "group_assign":
                conn.executemany(_UPSERT_GROUP_MAP, payload)
            elif op == "group_unassign":
                conn.executemany(
                    "DELETE FROM device_group_map WHERE device_key = ?",
                    [(key,) for key in payload],
                )
            elif op == "device_purge":
                # 与上面相反：**刻意**把四处一起删干净（见 purge_device 的 docstring）。
                # 日志按 device_key 删；device_key 为 NULL 的系统日志不受影响。
                conn.execute("DELETE FROM devices WHERE device_key = ?", (payload,))
                conn.execute("DELETE FROM device_registry WHERE register_id = ?", (payload,))
                conn.execute("DELETE FROM device_group_map WHERE device_key = ?", (payload,))
                conn.execute("DELETE FROM logs WHERE device_key = ?", (payload,))
        conn.commit()

    # ------------------------------------------------------------------ #
    # 读取侧（同步，事件循环内直接调用；查询都有索引且结果集很小）
    # ------------------------------------------------------------------ #
    @property
    def _reader(self) -> sqlite3.Connection:
        if self._read_conn is None:
            raise RuntimeError("数据库尚未 open()")
        return self._read_conn

    def list_devices(self) -> list[dict[str, Any]]:
        rows = self._reader.execute(
            f"SELECT {DEVICE_COLUMNS} FROM devices ORDER BY online DESC, last_seen DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_device(self, device_key: str) -> dict[str, Any] | None:
        row = self._reader.execute(
            f"SELECT {DEVICE_COLUMNS} FROM devices WHERE device_key = ?", (device_key,)
        ).fetchone()
        return dict(row) if row else None

    def device_exists(self, device_key: str) -> bool:
        row = self._reader.execute(
            "SELECT 1 FROM devices WHERE device_key = ? LIMIT 1", (device_key,)
        ).fetchone()
        return row is not None

    def purge_device(self, device_key: str) -> None:
        """**彻底删除**一台设备的记录：``devices`` 行 + 它的 ``logs`` + 台账登记 + 分组归属。

        这是本项目里唯一一处允许删 ``devices`` 的路径 —— 与 §8.1 "devices 永不删除"
        的约束**有意冲突**，因为那条约束防的是"用户在页面上点一下『移除登记』就把
        历史流量抹掉"这种**误删**。而本方法的入口明确写着"删除设备记录"、且要二次
        确认，语义是"这台设备我不想要了"，删干净才是用户要的结果。

        四个动作必须一起做，缺一个就会留下对不上的孤儿数据：
        ``devices`` 行留着 → 删掉的设备在设备页复活；``logs`` 留着 → 日志页还能
        按设备标识筛出它；台账留着 → 它会以"未上线"形态继续占一行；
        分组归属留着 → 同样会以"未上线"形态在分组筛选下占一行。
        """
        self.submit("device_purge", device_key)

    # ---- 设备台账（D15）：只是"标识 → 备注名"的登记表 -------------------- #
    def registry_exists(self, register_id: str) -> bool:
        """台账里有没有这个标识。

        与 ``device_exists`` 的区别：``devices`` 是"真的连过"的事实，``device_registry``
        是"我打算接这台"的账本。BIND 判断要两者取并集 —— 否则首次部署时（DTU 还没连过
        一次），预先登记在台账里的 IMEI 会得到 ``ERR NOT_FOUND``，部署顺序被绑死成
        "DTU 必须先上电"。台账是部署清单，不是准入门槛（D15），它不该反过来挡住预绑定。
        """
        row = self._reader.execute(
            "SELECT 1 FROM device_registry WHERE register_id = ? LIMIT 1", (register_id,)
        ).fetchone()
        return row is not None


    def list_registry(self) -> dict[str, dict[str, Any]]:
        """整本台账，按 ``register_id`` 索引（便于与 devices 做并集时查表）。"""
        rows = self._reader.execute(
            "SELECT register_id, alias, note, added_at FROM device_registry "
            "ORDER BY added_at DESC"
        ).fetchall()
        return {row["register_id"]: dict(row) for row in rows}

    def save_registry(self, register_id: str, alias: str, note: str = "") -> None:
        """新增或修改一条登记。走写队列。"""
        self.submit(
            "registry",
            {
                "register_id": register_id,
                "alias": alias,
                "note": note,
                "added_at": now_iso(),
            },
        )

    def delete_registry(self, register_id: str) -> None:
        """删除一条登记。**只删账本，不动 devices 里的历史**（见 SCHEMA 注释）。"""
        self.submit("registry_delete", register_id)

    # ---- 设备分组（D25）：独立的第二本账，与台账互不影响 ------------------ #
    def list_groups(self) -> list[dict[str, Any]]:
        """全部分组 + 各自成员数，按组名排序。

        ``device_count`` 用 LEFT JOIN 现算而不是冗余存一列 —— 归属变了计数就得跟着变，
        存一列等于给自己留一个"计数和实际成员对不上"的坑。
        """
        rows = self._reader.execute(
            "SELECT g.group_id, g.name, g.note, g.created_at, "
            "       COUNT(m.device_key) AS device_count "
            "FROM device_groups g "
            "LEFT JOIN device_group_map m ON m.group_id = g.group_id "
            "GROUP BY g.group_id, g.name, g.note, g.created_at "
            "ORDER BY g.name"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_group_map(self) -> dict[str, int]:
        """整张归属表，按 ``device_key`` 索引（便于 merged_devices 查表）。"""
        rows = self._reader.execute(
            "SELECT device_key, group_id FROM device_group_map"
        ).fetchall()
        return {row["device_key"]: int(row["group_id"]) for row in rows}

    def group_exists(self, group_id: int) -> bool:
        row = self._reader.execute(
            "SELECT 1 FROM device_groups WHERE group_id = ? LIMIT 1", (group_id,)
        ).fetchone()
        return row is not None

    def group_name_taken(self, name: str, exclude_id: int | None = None) -> bool:
        """组名是否已被**别的**分组占用。

        新建时 ``exclude_id`` 为 None；改名时要传自己的 id，否则"只改备注、名字不动"
        会被自己撞上，用户看到的是"这个名字已被占用"而名字明明没变。
        """
        if exclude_id is None:
            row = self._reader.execute(
                "SELECT 1 FROM device_groups WHERE name = ? LIMIT 1", (name,)
            ).fetchone()
        else:
            row = self._reader.execute(
                "SELECT 1 FROM device_groups WHERE name = ? AND group_id != ? LIMIT 1",
                (name, exclude_id),
            ).fetchone()
        return row is not None

    def save_group(self, name: str, note: str = "", group_id: int | None = None) -> None:
        """新建（``group_id`` 为空）或修改一个分组。走写队列。

        走队列而不是直接写，与台账一致：接口要"返回时已落库"的确定性，
        由调用方 ``await db.sync()`` 兑现。
        """
        self.submit(
            "group_save",
            {"group_id": group_id, "name": name, "note": note, "created_at": now_iso()},
        )

    def delete_group(self, group_id: int) -> None:
        """删除分组。**只删组与归属，不动 devices / 台账 / 日志**（见 _apply_batch 注释）。"""
        self.submit("group_delete", group_id)

    def assign_group(self, device_keys: list[str], group_id: int) -> None:
        """把一批设备划入某个分组。走写队列。

        ``device_keys`` 里可能混着台账里预录、还没上线过的标识 —— 那正是要支持的
        场景（先规划好归属，设备到了自动就在组里）。所以这里**不校验**设备是否存在。
        """
        stamp = now_iso()
        rows = [
            {"device_key": key, "group_id": group_id, "updated_at": stamp}
            for key in device_keys
        ]
        if rows:
            self.submit("group_assign", rows)

    def unassign_group(self, device_keys: list[str]) -> None:
        """把一批设备移出分组（回到「未分组」）。走写队列。"""
        if device_keys:
            self.submit("group_unassign", device_keys)

    def query_logs(
        self,
        limit: int = 200,
        level: str | None = None,
        category: str | None = None,
        device_key: str | None = None,
        since_epoch: float | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        levels: list[str] = []

        if level:
            levels.append(level.upper())
        # WARN 级别查看时同时包含 ERROR，符合运维直觉
        if level and level.upper() == "WARN":
            levels.append("ERROR")
        if levels:
            clauses.append(f"level IN ({','.join('?' * len(levels))})")
            params.extend(levels)
        if category:
            clauses.append("category = ?")
            params.append(category.upper())
        if device_key:
            clauses.append("device_key = ?")
            params.append(device_key)
        if since_epoch is not None:
            clauses.append("epoch > ?")
            params.append(since_epoch)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT id, ts, epoch, level, category, device_key, message FROM logs {where} "
        if since_epoch is not None:
            sql += "ORDER BY epoch ASC LIMIT ?"
        else:
            sql += "ORDER BY epoch DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))

        rows = self._reader.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def count_logs(self) -> int:
        row = self._reader.execute("SELECT COUNT(*) AS n FROM logs").fetchone()
        return int(row["n"]) if row else 0

    def get_configs(self) -> dict[str, str]:
        rows = self._reader.execute("SELECT key, value FROM configs").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def save_configs(self, mapping: dict[str, Any]) -> None:
        """持久化一批配置项。走写队列，不阻塞调用方。"""
        stamp = now_iso()
        rows = [(key, str(value), stamp) for key, value in mapping.items()]
        if rows:
            self.submit("config", rows)

    def schedule_purge(self, retention_days: int) -> None:
        """投递一次过期日志清理。retention_days <= 0 表示永久保留。

        走写队列而非直接执行：删除可能涉及大量行，不能在事件循环里同步跑。
        """
        if retention_days <= 0:
            return
        self.submit("purge", time.time() - retention_days * 86400)

    def reset_online_flags(self) -> int:
        """进程重启后没有真正的在线设备，把所有 online 标记清零。

        只能在 ``start_writer()`` 之前调用 —— 此刻还没有并发写者，
        直接使用写连接是安全的。返回被重置的行数。
        """
        if self._write_conn is None:
            raise RuntimeError("数据库尚未 open()")
        cursor = self._write_conn.execute(
            "UPDATE devices SET online = 0, offline_at = ?, "
            "last_close_reason = 'server_restart' WHERE online = 1",
            (now_iso(),),
        )
        self._write_conn.commit()
        return cursor.rowcount or 0
