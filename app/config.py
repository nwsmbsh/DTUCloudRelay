"""配置定义、校验与持久化。

优先级：数据库 configs 表 > 环境变量 DTURELAY_* > 代码默认值。

设计要点（见 docs/DESIGN.md §4.1）：
  * 每个配置项声明是否需要"重建监听"或"重启进程"，Web 端据此提示用户；
  * 校验失败必须整体回滚，绝不写入半套配置；
  * 密钥类字段在 Web 回显时打码。
"""

from __future__ import annotations

import os
from typing import Any, Callable, NamedTuple

ENV_PREFIX = "DTURELAY_"


# --------------------------------------------------------------------------- #
# 类型转换器
# --------------------------------------------------------------------------- #
def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _int(value: Any) -> int:
    return int(str(value).strip())


def _str(value: Any) -> str:
    return str(value)


def _enum(*allowed: str) -> Callable[[Any], str]:
    allowed_lower = tuple(a.lower() for a in allowed)

    def conv(value: Any) -> str:
        text = str(value).strip().lower()
        if text not in allowed_lower:
            raise ValueError(f"取值必须是 {' / '.join(allowed)} 之一，当前为 {value!r}")
        return text

    return conv


class Spec(NamedTuple):
    conv: Callable[[Any], Any]
    default: Any
    label: str
    reload: bool = False   # 变更后需重建 TCP 监听器（不重启进程）
    restart: bool = False  # 变更后需重启进程才生效
    secret: bool = False   # Web 回显时打码


# --------------------------------------------------------------------------- #
# 出厂默认的后台口令（D24）。**刻意是公开常量**，不是密钥 ——
# 它的作用只是"把门关上"，逼用户在第一次打开后台时就把密码改掉，
# 而不是像改动前那样默认免认证、公网上每台装完没改的部署都敞着。
# 三处告警（启动日志 WARN、启动横幅、配置页红条）都靠这两个常量判定"还是默认值"。
# 必须定义在 CONFIG_SPEC 之前：Spec 的默认值直接引用它们。
# --------------------------------------------------------------------------- #
DEFAULT_WEB_USERNAME = "admin"
DEFAULT_WEB_PASSWORD = "123456"


# --------------------------------------------------------------------------- #
# 配置项清单
# --------------------------------------------------------------------------- #
CONFIG_SPEC: dict[str, Spec] = {
    # ---- 监听配置 ----
    "dtu_listen_host": Spec(_str, "0.0.0.0", "DTU 监听地址"),
    "dtu_listen_port": Spec(_int, 9000, "DTU 接入端口", reload=True),
    "local_listen_host": Spec(_str, "0.0.0.0", "本地开发机监听地址"),
    "local_listen_port": Spec(_int, 9001, "本地开发机接入端口", reload=True),
    "local_allow_ips": Spec(_str, "", "本地接入白名单（逗号分隔，空 = 不限制）"),
    # DTU 侧准入（D20）。默认全空 = 不限制，与改动前行为完全一致。
    "dtu_allow_ips": Spec(_str, "", "DTU 接入 IP 白名单（逗号分隔，空 = 不限制）"),
    "dtu_allow_ids": Spec(_str, "", "DTU 接入标识白名单（逗号分隔，空 = 不限制）"),
    # ---- 设备识别 ----
    "id_mode": Spec(_enum("imei", "ip", "ip:port"), "imei", "设备识别模式"),
    "register_mode": Spec(
        _enum("auto", "line", "imei", "none"), "auto", "注册包识别模式"
    ),
    "register_timeout_ms": Spec(_int, 3000, "等待注册包超时（毫秒）"),
    "register_max_bytes": Spec(_int, 256, "注册包长度上限（字节）"),
    # ---- 报文监测（D16）----
    "monitor_enabled": Spec(_bool, True, "未绑定期报文监测总开关"),
    "monitor_buffer_kb": Spec(_int, 64, "每设备监测环形缓冲大小（KB）"),
    # ---- 日志设置 ----
    "log_enabled": Spec(_bool, True, "日志落库开关"),
    "log_level": Spec(_enum("DEBUG", "INFO", "WARN", "ERROR"), "info", "日志级别"),
    "log_retention_days": Spec(_int, 30, "日志保留天数（0 = 永久）"),
    # ---- 转发调优 ----
    "buffer_size": Spec(_int, 65536, "转发缓冲区大小（字节）"),
    "tcp_nodelay": Spec(_bool, True, "TCP_NODELAY（禁用 Nagle）"),
    # ---- Web 管理 ----
    "web_host": Spec(_str, "0.0.0.0", "Web 监听地址", restart=True),
    "web_port": Spec(_int, 9090, "Web 管理端口", restart=True),
    # 出厂默认**带凭据**（D24）：空库首次启动就是 admin / 123456，而不是免认证。
    # 理由见 DESIGN.md D24 —— 默认免认证意味着"公网上每台装完没改的部署都敞着"，
    # 而默认带一个众所周知的口令至少把门关上了，剩下的靠三处显著告警去催改。
    "web_username": Spec(_str, DEFAULT_WEB_USERNAME, "Web 登录用户名（空 = 免认证）"),
    "web_password": Spec(_str, DEFAULT_WEB_PASSWORD, "Web 登录密码", secret=True),
}

#: 需要"重建监听"的配置键，Web 保存后由 relay 热重建
RELOAD_KEYS = frozenset(k for k, s in CONFIG_SPEC.items() if s.reload)
#: 需要重启进程的配置键
RESTART_KEYS = frozenset(k for k, s in CONFIG_SPEC.items() if s.restart)

#: 白名单为空时视为不限制
MASKED = "********"

#: 列表类配置项的分隔符。**中文全角标点必须一起认**：现场是中文环境，
#: 用户在配置页里手打多个 IMEI 时十有八九敲的是「，」（全角逗号）或「、」（顿号）。
#: 只认半角逗号的后果不是"格式错误"这种一眼可见的报错，而是**静默地把整串当成
#: 一个标识**——白名单非空、却永远匹配不上任何设备，表现为"填了白名单之后
#: 真 DTU 死活连不上"，而且校验层不报任何错。宁可宽容地拆开，也不要静默失败。
_LIST_SEPARATORS = str.maketrans({"，": ",", "、": ",", "；": ",", ";": ",", "　": " "})


def split_list(raw: Any) -> tuple[str, ...]:
    """把逗号分隔的列表配置解析成元组；空元组表示不限制。

    半角/全角逗号、顿号、分号、全角空格一律视为分隔符，条目两端的空白丢掉。
    """
    text = str(raw or "").translate(_LIST_SEPARATORS)
    return tuple(item.strip() for item in text.split(",") if item.strip())


class ConfigError(ValueError):
    """配置校验失败。"""


# --------------------------------------------------------------------------- #
# 交叉字段校验规则：(键, 最小值, 最大值)
# --------------------------------------------------------------------------- #
_RANGE_RULES: tuple[tuple[str, int, int], ...] = (
    ("dtu_listen_port", 1, 65535),
    ("local_listen_port", 1, 65535),
    ("web_port", 1, 65535),
    ("buffer_size", 1024, 1048576),
    ("log_retention_days", 0, 3650),
    ("register_timeout_ms", 100, 30000),
    ("register_max_bytes", 8, 4096),
    ("monitor_buffer_kb", 1, 1024),
)


def default_of(spec: Spec) -> Any:
    """把 Spec.default 过一遍它自己的 conv。

    默认值也必须归一化，否则它会绕过写入路径的规范化直接流到使用者面前：
    `log_level` 的默认值字面量曾经写成大写的 `"INFO"`，而 `_enum` 一律小写存储，
    于是全新数据库第一次打开配置页时，后端返回 `"INFO"` 而 `<select>` 的 option
    是小写的 —— 回填静默失败、停在第一项，保存时把那一项当成用户的选择提交。
    conv 抛错说明默认值本身写错了（开发期 bug），这里让它直接暴露，不吞。
    """
    return spec.conv(spec.default)


class Config:
    """运行时配置容器，支持属性式读取（``cfg.dtu_listen_port``）。"""

    def __init__(self) -> None:
        object.__setattr__(self, "_values", {k: default_of(s) for k, s in CONFIG_SPEC.items()})

    # -- 属性式访问 ---------------------------------------------------------- #
    def __getattr__(self, name: str) -> Any:
        # 下划线开头一律走正常 AttributeError，避免 __init__ 期间递归
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("配置为只读，请使用 apply()")

    # -- 读取 ---------------------------------------------------------------- #
    @property
    def values(self) -> dict[str, Any]:
        return dict(self._values)

    @property
    def allow_ip_list(self) -> tuple[str, ...]:
        """解析后的白名单元组；空元组表示不限制。"""
        return split_list(self._values.get("local_allow_ips", ""))

    @property
    def dtu_allow_ip_list(self) -> tuple[str, ...]:
        """DTU 接入的 IP 白名单；空元组表示不限制（D20）。"""
        return split_list(self._values.get("dtu_allow_ips", ""))

    @property
    def dtu_allow_id_list(self) -> tuple[str, ...]:
        """DTU 接入的标识白名单（IMEI）；空元组表示不限制（D20）。

        这是 DTU 侧真正管用的那道门：4G 出口 IP 会漂移且被大量设备共用，
        而标识（IMEI）稳定且唯一，公网扫描器也永远发不出来。
        """
        return split_list(self._values.get("dtu_allow_ids", ""))

    @property
    def using_default_password(self) -> bool:
        """后台口令仍是出厂默认值（D24）。

        只看**密码**，不看用户名：用户名不是秘密，admin 被人知道没有代价；
        真正决定"能不能被人猜进来"的是口令。所以"改了用户名、口令还留着 123456"
        同样要报警 —— 那是这个判据最该抓住的一种。
        认证关闭（用户名为空）时恒为 False：那不是"默认口令"，是另一回事，
        由 web_username 为空的那条告警去管。

        三处告警共用这一个判据（启动日志、启动横幅、配置页红条），改一处必须同步另外两处。
        """
        return bool(self._values.get("web_username")) and (
            self._values.get("web_password") == DEFAULT_WEB_PASSWORD
        )

    def as_dict(self, mask_secrets: bool = False) -> dict[str, Any]:
        return {
            key: (MASKED if mask_secrets and spec.secret and self._values[key] else self._values[key])
            for key, spec in CONFIG_SPEC.items()
        }

    def spec_of(self, key: str) -> Spec:
        return CONFIG_SPEC[key]

    # -- 装配 ---------------------------------------------------------------- #
    def apply_env(self) -> list[str]:
        """用 DTURELAY_* 环境变量覆盖默认值，返回实际生效的键。"""
        applied: list[str] = []
        for key, spec in CONFIG_SPEC.items():
            raw = os.environ.get(ENV_PREFIX + key.upper())
            if raw is None:
                continue
            try:
                self._values[key] = spec.conv(raw)
                applied.append(key)
            except (ValueError, TypeError):
                continue
        return applied

    def apply_stored(self, stored: dict[str, str]) -> list[str]:
        """用数据库中已存的字符串值覆盖内存值，非法值跳过。"""
        applied: list[str] = []
        for key, raw in stored.items():
            spec = CONFIG_SPEC.get(key)
            if spec is None:
                continue
            try:
                self._values[key] = spec.conv(raw)
                applied.append(key)
            except (ValueError, TypeError):
                continue
        return applied

    # -- 校验 ---------------------------------------------------------------- #
    def validate(self, updates: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """校验一批增量配置。

        返回 ``(已转换的合法项, 错误信息列表)``；错误非空时调用方必须整体放弃，
        不得部分写入（见 docs/DESIGN.md §4.1）。
        """
        converted: dict[str, Any] = {}
        errors: list[str] = []

        for key, raw in updates.items():
            spec = CONFIG_SPEC.get(key)
            if spec is None:
                errors.append(f"未知配置项：{key}")
                continue
            # 前端回显打码值时不视为修改意图
            if spec.secret and raw == MASKED:
                continue
            try:
                converted[key] = spec.conv(raw)
            except (ValueError, TypeError) as exc:
                errors.append(f"{spec.label}：{exc}")

        merged = dict(self._values)
        merged.update(converted)

        for key, low, high in _RANGE_RULES:
            if key in converted and not (low <= converted[key] <= high):
                errors.append(f"{CONFIG_SPEC[key].label}：必须在 {low} ~ {high} 之间")

        if converted.get("dtu_listen_port") == merged.get("local_listen_port"):
            errors.append("DTU 接入端口与本地接入端口不能相同")

        # 设备识别模式选了 imei，却不识别注册包 —— 永远不可能识别出 IMEI，
        # 每台设备都会静默退回源 IP。与其让用户在设备页上困惑，不如直接拒绝。
        if merged.get("id_mode") == "imei" and merged.get("register_mode") == "none":
            errors.append(
                "设备识别模式为 imei，但注册包识别已关闭 —— 无法取得 IMEI。"
                "请把注册包识别设为 auto/line/imei，或把设备识别模式改为 ip"
            )

        # Web 登录的两项必须**成对**出现。认证的开关是 web_username 非空
        # （web.py 的 _auth_gate 与 /api/overview 的 auth_enabled 都只看它），
        # 于是单填密码是一个静默陷阱：接口回 ok、页面上密码框也留着点，
        # 但后台依然完全敞开 —— 用户以为"已经设了密码"，实际什么都没保护。
        # 反过来的单填用户名更糟：密码为空串，等于"任何人都能用空密码登录"，
        # 界面却显示已启用认证。两种半套配置都直接拒绝。
        #
        # **只在本次真的动了这两项时才判**：判据取自 merged（用户改完之后的最终状态），
        # 但闸门挂在 converted 上。原因是启动路径也要过 validate（run.py 用命令行
        # 覆盖项调它），而命令行没有这两个开关 —— 若无条件判 merged，一个库里已经
        # 躺着半套配置的**存量部署**会在升级后直接拒绝启动。把闸门挂在这里，
        # 启动照常，而用户在页面上碰这两项（前端会一并提交 web_username）时立刻被拦住。
        if {"web_username", "web_password"} & converted.keys():
            if merged.get("web_password") and not merged.get("web_username"):
                errors.append(
                    "设置了登录密码，但「登录用户名」为空 —— 认证不会生效，后台依然免登录可访问"
                    "（启用认证的判定条件只有用户名非空）。请把用户名也填上；"
                    "若本来就不需要认证，请把密码一起清空。"
                )
            if merged.get("web_username") and not merged.get("web_password"):
                errors.append(
                    "设置了登录用户名，但「登录密码」为空 —— 任何人用空密码都能登录，"
                    "比免认证更危险。请把密码也填上；若本来就不需要认证，请把用户名一起清空。"
                )

        # 白名单格式：只做明显错误提示，不做 IP 段解析（可能是域名/网段）。
        # 用 split_list 而不是 split(",") 遍历 —— 否则用全角逗号分隔的 5 个 IMEI
        # 会被当成"一个 79 字符的超长条目"而**误报拒绝**，正好把我们要修的场景
        # 换个方式再挡一次。
        #
        # 校验通过后把条目归一化写回：用户敲了全角逗号/顿号时，存进去的应当是干净的
        # 半角形式 —— 否则页面上回显的还是那串全角标点，看着像"填对了"，
        # 而下次想再改一个条目时会继续踩同一个坑。
        for key in ("local_allow_ips", "dtu_allow_ips", "dtu_allow_ids"):
            if key not in converted:
                continue
            items = split_list(converted[key])
            for item in items:
                if len(item) > 64:
                    errors.append(f"{CONFIG_SPEC[key].label}条目过长：{item}")
            if not errors:
                converted[key] = ",".join(items)

        return converted, errors

    def set_checked(self, converted: dict[str, Any]) -> None:
        """在校验通过后写入内存。"""
        self._values.update(converted)
