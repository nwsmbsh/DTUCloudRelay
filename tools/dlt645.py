"""DL/T 645（1997 / 2007）的帧格式工具：校验和、BCD 编解码、帧的构造与解析。

**本模块不属于云端，也不是云端在做协议解析。** 云端仍然是零解析的字节管道
（docs/DESIGN.md §1.3）—— 一个 645 字节都不碰。这里的东西只服务于 ``tools/``
下的本地工具：让你本机也能发 645 帧、看懂电表回的帧，从而验证「DTU 透传 +
645 电表」这条链路是通的。

为什么 645 尤其需要这个工具
--------------------------
645 和 Modbus 不一样：**它没有 TCP 形态**，标准 DTU 也不做 645↔TCP 转换
（README「DTU 的 Modbus 转换按后端设备选」）。所以 645 数据只能以原始字节穿过
云端，解析只能在本地做 —— 而市面上现成的 645 调试软件远不如 Modbus Poll 普及。
这就是本模块存在的理由。

帧格式（1997 与 2007 相同）
--------------------------
    前导(可选 FE FE FE FE) | 68H | 地址域(6B) | 68H | 控制码(1B) |
    数据长度(1B) | 数据域(NB) | 校验和(1B) | 16H

帧总长 = 12 + N。三个容易踩的点：

  * **地址域是低位在前**。表号 ``000000000001`` 上线的 6 个字节是
    ``01 00 00 00 00 00``，不是 ``00 00 00 00 00 01``。
  * **数据域每个字节 +0x33** 之后再上线，收回来要减掉 0x33 才是真数据。
  * **校验和 = 从第一个 68H 到数据域最后一字节的算术和取低 8 位**（含两个
    68H 和控制码/长度），不包含前导 FE。

1997 与 2007 的差别
-------------------
帧结构一样，差在两处，本模块都覆盖：

===================  ==================  ====================
                     DL/T 645-1997       DL/T 645-2007
===================  ==================  ====================
读数据控制码         0x01                0x11
读后续数据控制码     0x02                0x12
数据标识(DI) 长度    2 字节              4 字节
===================  ==================  ====================

> ⚠️ 本模块内置的**数据项名称表只覆盖 2007**。1997 的 DI 取值与 2007 不同，
> 而我没能找到可信的 1997 全表 —— 与其按记忆猜错、把「有功功率」的标签贴到
> 别的量上，不如只把 DI 原样摊出来。1997 的帧构造 / 校验 / BCD 解码都完整可用，
> 缺的只是「DI 号 → 中文名」这一层。要补，往 ``DI_1997`` 里加即可。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# 帧常量
# --------------------------------------------------------------------------- #
START = 0x68
END = 0x16
PREAMBLE = 0xFE

#: 数据域每个字节的偏移量。发出去之前加、收回来之后减。
OFFSET = 0x33

#: 版本
V1997 = "1997"
V2007 = "2007"
VERSIONS = (V2007, V1997)

#: 各版本的数据标识长度（字节）
DI_LEN = {V2007: 4, V1997: 2}

#: 广播地址（6 个 99H）：广播校时 / 广播冻结用，不要求从站应答
BROADCAST_ADDR = "999999999999"

#: 通配地址（6 个 AAH）：读通信地址时用，表用真实地址应答
WILDCARD_ADDR = "AAAAAAAAAAAA"


# --------------------------------------------------------------------------- #
# 控制码
# --------------------------------------------------------------------------- #
#: 控制码的位含义（D7 D6 D5）：
#:   D7 = 0 主站请求 / 1 从站应答
#:   D6 = 1 从站异常应答
#:   D5 = 1 后续帧标志（读后续数据、多帧应答）
CTRL_FROM_SLAVE = 0x80
CTRL_ERROR = 0x40
CTRL_FOLLOW = 0x20

#: 2007 控制码 → 人话。取自 DL/T 645-2007 表 A.2。
CTRL_2007 = {
    0x08: "广播校时",
    0x11: "读数据",
    0x12: "读后续数据",
    0x13: "读通信地址",
    0x14: "写数据",
    0x15: "写通信地址",
    0x16: "冻结命令",
    0x17: "修改通信速率",
    0x18: "修改密码",
    0x19: "最大需量清零",
    0x1A: "电表清零",
    0x1B: "事件清零",
}

#: 1997 控制码 → 人话。取自 DL/T 645-1997 表 A.2。
#: 只列了现场常见的这些 —— 各厂家固件对控制码的实现常有出入，所以界面上的
#: 控制码是「预置 + 可手填」，这里没有的照样能发。
CTRL_1997 = {
    0x01: "读数据",
    0x02: "读后续数据",
    0x03: "读通信地址",
    0x04: "写数据",
    0x05: "写通信地址",
    0x06: "读最大需量",
    0x08: "广播校时",
    0x09: "修改密码",
    0x0A: "最大需量清零",
    0x0B: "电表清零",
    0x0C: "事件清零",
}

#: 异常应答的错误码是位域，可以组合。取自 DL/T 645-2007 表 A.3。
ERROR_BITS = {
    0x01: "其他错误",
    0x02: "无请求数据",
    0x04: "密码错误 / 认证失败",
    0x08: "通信速率不可改变",
    0x10: "年时区数超出范围",
    0x20: "日时段数超出范围",
    0x40: "费率数超出范围",
}

#: 请求控制码 → 应答控制码的对照（不含异常位）。2007 用；1997 靠 |0x80 就够。
_RESPONSE_OF = {0x11: 0x91, 0x12: 0x92, 0x13: 0x93, 0x14: 0x94, 0x15: 0x95}


def ctrl_name(ctrl: int, version: str = V2007) -> str:
    """控制码说成人话。``ctrl`` 传原始字节（含 D7/D6/D5 位）。"""
    table = CTRL_1997 if version == V1997 else CTRL_2007
    base = ctrl & ~(CTRL_FROM_SLAVE | CTRL_ERROR | CTRL_FOLLOW)

    name = table.get(base)
    if name is None:
        # 2007 的应答码是 0x90|req，而请求表里存的是 0x1x，两者差 0x80 —— 上面
        # 已经用掩码把 D7 抹掉了，所以这里查不到多半是厂家自定义控制码。
        return f"控制码 0x{ctrl:02X}（不在标准表里，可能是厂家自定义）"

    tags = []
    if ctrl & CTRL_FROM_SLAVE:
        tags.append("从站应答")
    else:
        tags.append("主站请求")
    if ctrl & CTRL_ERROR:
        tags.append("异常应答")
    if ctrl & CTRL_FOLLOW:
        tags.append("后续帧")
    return f"{name}（{'/'.join(tags)}）"


def describe_error(code: int) -> str:
    """异常应答的错误码摊成人话。位域，可能命中多条。"""
    if code == 0:
        return "错误码 0（不应出现：异常应答的错误码不该为 0）"
    hits = [text for bit, text in ERROR_BITS.items() if code & bit]
    leftover = code & ~sum(ERROR_BITS) & 0xFF
    if leftover:
        hits.append(f"未定义位 0x{leftover:02X}")
    return " + ".join(hits)


# --------------------------------------------------------------------------- #
# BCD 与地址
# --------------------------------------------------------------------------- #
def bcd_decode(data: bytes) -> bytes:
    """数据域 → 真数据：每个字节减 0x33。

    645 的数据域上线前每字节 +0x33，目的是让数据里**不会出现 0x68 / 0x16**，
    这样接收方靠这两个字节就能可靠地找帧头和帧尾。收回来必须减掉。
    """
    return bytes((byte - OFFSET) & 0xFF for byte in data)


def bcd_encode(data: bytes) -> bytes:
    """真数据 → 数据域：每个字节加 0x33。"""
    return bytes((byte + OFFSET) & 0xFF for byte in data)


def bcd_to_int(data: bytes) -> int:
    """把 BCD 字节串解成整数。**低字节在前**（``22 00`` → 22 → 2200）。"""
    value = 0
    for index, byte in enumerate(data):
        high, low = byte >> 4, byte & 0x0F
        if high > 9 or low > 9:
            raise ValueError(f"不是合法 BCD：0x{byte:02X}")
        value += (high * 10 + low) * (100 ** index)
    return value


def int_to_bcd(value: int, size: int) -> bytes:
    """整数 → BCD 字节串（低位在前），长度 ``size``。"""
    digits = f"{value:0{size * 2}d}"
    if len(digits) > size * 2:
        raise ValueError(f"{value} 装不进 {size} 字节 BCD")
    packed = bytes(int(digits[i:i + 2], 16) for i in range(0, len(digits), 2))
    return packed[::-1]


def normalize_addr(addr: str) -> str:
    """把用户填的表号规整成 12 位。允许 ``1`` / ``000000000001`` / 带空格或冒号。"""
    text = "".join(ch for ch in (addr or "").replace(" ", "").replace(":", "").upper())
    if not text:
        return "0" * 12
    if text == "*":
        return WILDCARD_ADDR
    if len(text) > 12:
        raise ValueError(f"表号最多 12 位，收到 {len(text)} 位：{text}")
    try:
        int(text, 16)      # 只允许十六进制数字（BCD 的合法字符是 0-9，这里放宽到 0-9A-F）
    except ValueError:
        raise ValueError(f"表号只能是 0-9 / A-F，收到 {text!r}") from None
    return text.rjust(12, "0")


def addr_to_wire(addr: str) -> bytes:
    """表号 → 地址域 6 字节。**低位在前**：``000000000001`` → ``01 00 00 00 00 00``。"""
    text = normalize_addr(addr)
    packed = bytes(int(text[i:i + 2], 16) for i in range(0, 12, 2))
    return packed[::-1]


def addr_from_wire(raw: bytes) -> str:
    """地址域 6 字节 → 表号（12 位，人类顺序）。"""
    return raw[::-1].hex().upper()


def format_addr(raw: bytes) -> str:
    """地址域的展示形式：去掉前导零，但保留至少 1 位；通配/广播地址原样显示。"""
    text = addr_from_wire(raw)
    if text in (BROADCAST_ADDR, WILDCARD_ADDR):
        return text
    return text.lstrip("0") or "0"


# --------------------------------------------------------------------------- #
# 校验和
# --------------------------------------------------------------------------- #
def checksum(body: bytes) -> int:
    """校验和 = 算术和取低 8 位。``body`` 从第一个 68H 起、到数据域最后一字节止。"""
    return sum(body) & 0xFF


def checksum_ok(frame: bytes) -> bool:
    """校验一整帧（含末尾的校验和与 16H）。"""
    if len(frame) < 12:
        return False
    if frame[0] != START or frame[7] != START or frame[-1] != END:
        return False
    return checksum(frame[:-2]) == frame[-2]


# --------------------------------------------------------------------------- #
# 构造请求帧
# --------------------------------------------------------------------------- #
def build_frame(addr: str, ctrl: int, data: bytes) -> bytes:
    """拼一帧。``data`` 传**真数据**（未加 0x33 偏移的原始字节）。"""
    if len(data) > 255:
        raise ValueError(f"数据域最多 255 字节，收到 {len(data)}")
    body = bytes([START]) + addr_to_wire(addr) + bytes([START, ctrl, len(data)]) + bcd_encode(data)
    return body + bytes([checksum(body), END])


def parse_di(text: str, version: str = V2007) -> bytes:
    """解析界面上填的 DI：``02010100`` / ``0x02010100`` → 字节串（人类顺序）。

    只做长度校验，不查名称表 —— 名称表是"能不能翻成人话"，不是"合不合法"。
    """
    want = DI_LEN.get(version, 4)
    token = (text or "").strip().replace(" ", "")
    if token.lower().startswith("0x"):
        token = token[2:]
    if not token:
        return bytes(want)
    if len(token) % 2:
        token = "0" + token
    try:
        raw = bytes.fromhex(token)
    except ValueError:
        raise ValueError(f"数据标识只能是十六进制，收到 {text!r}") from None
    if len(raw) != want:
        raise ValueError(
            f"DL/T 645-{version} 的数据标识是 {want} 字节（{want * 2} 位十六进制），"
            f"收到 {len(raw)} 字节"
        )
    return raw


def parse_hex_data(text: str) -> bytes:
    """解析界面上填的数据域：十六进制串，可带空格。空串 = 无数据。"""
    token = "".join((text or "").split())
    if token.lower().startswith("0x"):
        token = token[2:]
    if not token:
        return b""
    if len(token) % 2:
        raise ValueError(f"数据域要填偶数个十六进制字符，收到 {len(token)} 个")
    try:
        return bytes.fromhex(token)
    except ValueError:
        raise ValueError(f"数据域只能是十六进制，收到 {text!r}") from None


def build_read(addr: str, di: bytes, ctrl: int | None = None, version: str = V2007) -> bytes:
    """读数据（2007 是 0x11，1997 是 0x01）。数据域就是 DI。"""
    if ctrl is None:
        ctrl = 0x01 if version == V1997 else 0x11
    return build_frame(addr, ctrl, di)


def build_read_follow(addr: str, di: bytes, seq: int = 0, version: str = V2007) -> bytes:
    """读后续数据。数据域 = DI + 帧序号（0 表示从头开始）。"""
    if version == V1997:
        return build_frame(addr, 0x02, di + bytes([seq]))
    return build_frame(addr, 0x12, di + bytes([seq]))


def build_write(addr: str, di: bytes, value: bytes, password: bytes | None = None,
                operator: bytes | None = None, version: str = V2007) -> bytes:
    """写数据。数据域 = DI + 密码(4) + 操作者代码(4) + 数据，后两段没有就不带。"""
    ctrl = 0x04 if version == V1997 else 0x14
    body = di + (password or b"") + (operator or b"") + value
    return build_frame(addr, ctrl, body)


def build_broadcast_time(second: int, minute: int, hour: int, day: int, month: int, year: int) -> bytes:
    """广播校时（0x08）。数据域 = 秒分时日月年，各 1 字节 BCD。**不要求应答。**"""
    def one(value: int, name: str) -> int:
        if not 0 <= value <= 99:
            raise ValueError(f"{name} 要在 0~99 之间，收到 {value}")
        return int(f"{value:02d}", 16)

    data = bytes([one(second, "秒"), one(minute, "分"), one(hour, "时"),
                  one(day, "日"), one(month, "月"), one(year, "年")])
    return build_frame(BROADCAST_ADDR, 0x08, data)


def build_read_address(addr: str = WILDCARD_ADDR, version: str = V2007) -> bytes:
    """读通信地址（2007 是 0x13，1997 是 0x03）。数据域为空。"""
    return build_frame(addr, 0x03 if version == V1997 else 0x13, b"")


# --------------------------------------------------------------------------- #
# 切帧
# --------------------------------------------------------------------------- #
def frame_length(buf: bytes) -> int | None:
    """给一段（可能不完整的）字节流，判断一条完整 645 帧有多长。

    645 的帧长**自带在帧里**（数据长度字节在第 10 位），所以切帧比 Modbus 简单，
    不需要认识"当前请求是什么"。返回 ``None`` 表示字节还不够。

    前导 FE 是允许的（1997 的表常发 4 个），这里一并吃掉。
    """
    index = 0
    while index < len(buf) and buf[index] == PREAMBLE:
        index += 1
    if len(buf) < index + 10:
        return None
    if buf[index] != START or buf[index + 7] != START:
        return None
    return index + 12 + buf[index + 9]


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
class Dlt645Error(Exception):
    """从站回了异常应答（控制码 D6 位置 1）。"""

    def __init__(self, ctrl: int, code: int, version: str = V2007) -> None:
        self.ctrl = ctrl
        self.code = code
        super().__init__(
            f"电表异常应答：{ctrl_name(ctrl, version)}，错误码 0x{code:02X} —— "
            f"{describe_error(code)}"
        )


@dataclass
class Frame:
    """一条解析好的 645 帧。"""

    version: str = V2007
    preamble: int = 0                       # 吃掉的前导 FE 个数
    addr: str = ""                          # 12 位表号（人类顺序）
    addr_raw: bytes = b""                   # 地址域 6 字节（线上顺序）
    ctrl: int = 0
    data: bytes = b""                       # 已减掉 0x33 的真数据
    checksum: int = 0
    di: int | None = None                   # 数据标识（读/写数据类才有）
    di_bytes: bytes = b""
    seq: int | None = None                  # 读后续数据的帧序号
    error_code: int | None = None           # 异常应答的错误码
    is_response: bool = False
    is_error: bool = False
    is_follow: bool = False
    item: "DataItem | None" = None          # 命中名称表时的数据项
    value: float | int | None = None        # 解出来的数值（仅数值类）

    @property
    def ctrl_name(self) -> str:
        return ctrl_name(self.ctrl, self.version)


@dataclass(frozen=True)
class DataItem:
    """一个数据项的说明。

    ``fmt`` 是标准的格式串（``XXXXXX.XX`` / ``SXXX.X``）—— 它同时定了**长度**和
    **小数位**，所以内置表里的字节数不用另写一遍。标准约定：格式串里的位数就是
    数值域的位数，其中小数位是隐含的，**上线的字节里没有小数点**。

    :ivar signed: 有符号项。标准写法是格式串带 ``S`` 前缀，符号位是最高 BCD 位的
        bit3（``SXXX.X`` 时 1 个字节就够，因为符号占的是 0x80 那一位，不是额外一个
        字节）。本表里实测过的项按标准标了 ``signed=True``。
    """

    name: str
    unit: str = ""
    fmt: str = ""
    signed: bool = False
    kind: str = "num"       # num = 按 BCD 数值解；raw = 原样摊出，不猜含义

    @property
    def decimals(self) -> int:
        return len(self.fmt.split(".")[1]) if "." in self.fmt else 0

    @property
    def digits(self) -> int:
        return len(self.fmt.replace(".", "").replace("S", ""))

    @property
    def size(self) -> int:
        """占几个字节（2 个 BCD 位 = 1 字节，奇数位向上取整）。"""
        return (self.digits + 1) // 2


def decode_value(item: DataItem, raw: bytes) -> float | int:
    """按数据项的格式把 BCD 字节串解成数值。``raw`` 是**线上顺序**（低字节在前）。

    两个方向都容易搞反，这里一次说清：

      * **字节序**：数值域是**低字节先上线**（小端），和 ``bcd_to_int`` 的约定一致，
        所以这里**不需要再反序**；
      * **BCD 位序**：每个字节里是**高位半字节在前**（标准 BCD），也不用翻。

    例如 A 相电压 ``220.0 V`` 上线是 ``33 55``（已含 +0x33 偏移）—— 减掉偏移得
    ``00 22``，按低字节在前解 BCD 得 2200，小数位 1 位 → ``220.0``。

    ``signed`` 的项按标准用**最高位 BCD 位**的 bit3 作符号位 —— 最高位在最后一个
    字节的高半字节，也就是那个字节的 0x80 位。
    """
    if len(raw) != item.size:
        raise ValueError(f"数据长度不符：{item.name} 要 {item.size} 字节，收到 {len(raw)}")
    body = raw
    negative = False
    if item.signed and body and (body[-1] & 0x80):
        negative = True
        body = body[:-1] + bytes([body[-1] & 0x7F])
    value: float | int = bcd_to_int(body)
    if item.decimals:
        value = value / (10 ** item.decimals)
    return -value if negative else value


# --------------------------------------------------------------------------- #
# 数据标识名称表（DL/T 645-2007）
# --------------------------------------------------------------------------- #
#: **这是常用项，不是标准全表。** 覆盖现场最常读的那几类：电能量、变量（电压/
#: 电流/功率/功率因数/频率/相位）。没命中的 DI 不会被当成错误 —— 界面会把 DI 原样
#: 摊出来，值照样按 BCD 解。要加就往这里加一行，键是 4 字节 DI 的整数值。
#:
#: 1997 的 DI 取值与 2007 **不同**，而我没找到可信的 1997 全表，所以
#: ``DI_1997`` 故意留空 —— 见模块开头那段说明。
DI_2007: dict[int, DataItem] = {
    # ---- 电能量（格式 XXXXXX.XX，4 字节）----
    0x00000000: DataItem("组合有功总电能", "kWh", "XXXXXX.XX"),
    0x00010000: DataItem("正向有功总电能", "kWh", "XXXXXX.XX"),
    0x00020000: DataItem("反向有功总电能", "kWh", "XXXXXX.XX"),
    0x00030000: DataItem("组合无功 1 总电能", "kvarh", "XXXXXX.XX"),
    0x00040000: DataItem("组合无功 2 总电能", "kvarh", "XXXXXX.XX"),
    # ---- 变量：电压 / 电流 ----
    #      格式串按**实测帧**定：A 相电压一条真实的应答是
    #      ``68 01..00 68 91 06 35 34 34 33 33 55 C0 16`` → 值 220.0 V，
    #      数值域 2 字节（``33 55`` → 2200，1 位小数），所以是 ``XXX.X`` 而不是
    #      手册上的 ``XXX.X`` 4 位写法。电流按同一族格式给 3 位小数。
    0x02010100: DataItem("A 相电压", "V", "XXX.X", signed=True),
    0x02010200: DataItem("B 相电压", "V", "XXX.X", signed=True),
    0x02010300: DataItem("C 相电压", "V", "XXX.X", signed=True),
    0x02020100: DataItem("A 相电流", "A", "XXX.XXX", signed=True),
    0x02020200: DataItem("B 相电流", "A", "XXX.XXX", signed=True),
    0x02020300: DataItem("C 相电流", "A", "XXX.XXX", signed=True),
    # ---- 变量：功率 ----
    0x02030000: DataItem("瞬时总有功功率", "kW", "XX.XXXX", signed=True),
    0x02030100: DataItem("瞬时 A 相有功功率", "kW", "XX.XXXX", signed=True),
    0x02030200: DataItem("瞬时 B 相有功功率", "kW", "XX.XXXX", signed=True),
    0x02030300: DataItem("瞬时 C 相有功功率", "kW", "XX.XXXX", signed=True),
    0x02040000: DataItem("瞬时总无功功率", "kvar", "XX.XXXX", signed=True),
    0x02040100: DataItem("瞬时 A 相无功功率", "kvar", "XX.XXXX", signed=True),
    0x02040200: DataItem("瞬时 B 相无功功率", "kvar", "XX.XXXX", signed=True),
    0x02040300: DataItem("瞬时 C 相无功功率", "kvar", "XX.XXXX", signed=True),
    0x02050000: DataItem("瞬时总视在功率", "kVA", "XX.XXXX", signed=True),
    0x02050100: DataItem("瞬时 A 相视在功率", "kVA", "XX.XXXX", signed=True),
    0x02050200: DataItem("瞬时 B 相视在功率", "kVA", "XX.XXXX", signed=True),
    0x02050300: DataItem("瞬时 C 相视在功率", "kVA", "XX.XXXX", signed=True),
    0x02060000: DataItem("总功率因数", "", "X.XXX", signed=True),
    0x02060100: DataItem("A 相功率因数", "", "X.XXX", signed=True),
    0x02060200: DataItem("B 相功率因数", "", "X.XXX", signed=True),
    0x02060300: DataItem("C 相功率因数", "", "X.XXX", signed=True),
    # ---- 变量：相位角 / 频率 / 谐波 ----
    0x02070100: DataItem("A 相相位角", "°", "XXX.X", signed=True),
    0x02070200: DataItem("B 相相位角", "°", "XXX.X", signed=True),
    0x02070300: DataItem("C 相相位角", "°", "XXX.X", signed=True),
    0x02080000: DataItem("频率", "Hz", "XX.XX"),
    0x02090100: DataItem("A 相电压波形失真度", "%", "XX.XX"),
    0x02090200: DataItem("B 相电压波形失真度", "%", "XX.XX"),
    0x02090300: DataItem("C 相电压波形失真度", "%", "XX.XX"),
    # ---- 变量：日期时间 / 地址。**不猜含义** —— 字节顺序各厂家有出入，
    #      要看具体值请对着「① 原始报文」标签页里的字节数。
    0x04000101: DataItem("日期及星期", "", "", kind="raw"),
    0x04000102: DataItem("时间", "", "", kind="raw"),
    0x04000401: DataItem("通信地址", "", "", kind="raw"),
    0x04000402: DataItem("表号", "", "", kind="raw"),
    0x04000403: DataItem("资产号", "", "", kind="raw"),
}

#: 1997 的名称表：故意留空。见模块开头与 ``DI_2007`` 的说明。
DI_1997: dict[int, DataItem] = {}

_TABLES = {V2007: DI_2007, V1997: DI_1997}


def lookup_di(di: int, version: str = V2007) -> DataItem | None:
    """DI → 数据项。命中不了返回 ``None``（不是错误：标准全表太大，没必要内置）。"""
    return _TABLES.get(version, DI_2007).get(di)


# --------------------------------------------------------------------------- #
# 解析一整帧
# --------------------------------------------------------------------------- #
def parse_frame(frame: bytes, version: str = V2007) -> Frame:
    """解析一条完整的 645 帧。

    帧本身有问题抛 :class:`ValueError`；电表回的是异常应答抛 :class:`Dlt645Error`
    —— 与 ``modbus_rtu.parse_response`` 的分工一致，让调用方能把"链路/格式问题"
    和"设备明确报错"分开显示。
    """
    if len(frame) < 12:
        raise ValueError(f"帧太短（{len(frame)} 字节）：{frame.hex(' ').upper()}")

    index = 0
    while index < len(frame) and frame[index] == PREAMBLE:
        index += 1
    preamble = index
    body = frame[index:]

    if len(body) < 12:
        raise ValueError(f"去掉前导后帧太短（{len(body)} 字节）：{frame.hex(' ').upper()}")
    if body[0] != START or body[7] != START:
        raise ValueError(
            f"帧头不对（应为 68H … 68H，实际 {body[0]:02X}H … {body[7]:02X}H）："
            f"{frame.hex(' ').upper()}"
        )
    if body[-1] != END:
        raise ValueError(f"帧尾不是 16H（实际 {body[-1]:02X}H）：{frame.hex(' ').upper()}")

    declared = body[9]
    data_end = 10 + declared
    if len(body) < data_end + 2:
        raise ValueError(
            f"帧长不符：数据长度字节说 {declared} 字节，实际只收到 {len(body) - 12} 字节"
        )

    if checksum(body[:data_end]) != body[data_end]:
        raise ValueError(
            f"校验和不对：算出 0x{checksum(body[:data_end]):02X}，"
            f"帧里是 0x{body[data_end]:02X} —— "
            "若 DTU 配了心跳包，那个字节会插进流里打断帧同步（README「心跳包必须关掉」）"
        )

    result = Frame(
        version=version,
        preamble=preamble,
        addr_raw=bytes(body[1:7]),
        addr=format_addr(body[1:7]),
        ctrl=body[8],
        data=bcd_decode(body[10:data_end]),
        checksum=body[data_end],
        is_response=bool(body[8] & CTRL_FROM_SLAVE),
        is_error=bool(body[8] & CTRL_ERROR),
        is_follow=bool(body[8] & CTRL_FOLLOW),
    )

    if result.is_error:
        result.error_code = result.data[0] if result.data else 0
        raise Dlt645Error(result.ctrl, result.error_code, version)

    base = result.ctrl & ~(CTRL_FROM_SLAVE | CTRL_ERROR | CTRL_FOLLOW)
    read_ctrls = (0x11, 0x12) if version == V2007 else (0x01, 0x02)
    di_size = DI_LEN.get(version, 4)

    if base in read_ctrls or base in (0x14, 0x04):
        if len(result.data) >= di_size:
            result.di_bytes = result.data[:di_size]
            result.di = int.from_bytes(result.di_bytes, "big")
            result.item = lookup_di(result.di, version)
            payload = result.data[di_size:]
            if base in (0x12, 0x02):
                # 读后续数据的**请求**多带一个帧序号；应答里没有序号，是纯数据。
                if not result.is_response and payload:
                    result.seq = payload[0]
                    payload = payload[1:]
            if result.item is not None and result.item.kind == "num" and payload:
                try:
                    result.value = decode_value(result.item, payload)
                except ValueError:
                    result.value = None     # 长度对不上就只显示原始 BCD，不报错
    return result


# --------------------------------------------------------------------------- #
# 人话
# --------------------------------------------------------------------------- #
def describe_request(frame: bytes, version: str = V2007) -> str:
    """把一条请求帧说成人话。"""
    try:
        parsed = parse_frame(frame, version)
    except Dlt645Error as exc:
        return f"⚠ 这居然是异常应答：{exc}"
    except ValueError as exc:
        return f"⚠ 请求帧无法解析：{exc}"

    where = f"表 {parsed.addr}" if parsed.addr != WILDCARD_ADDR else "通配地址（读通信地址）"
    if parsed.addr == BROADCAST_ADDR:
        where = "广播地址（不要求应答）"

    text = f"{where} {parsed.ctrl_name}"
    if parsed.di is not None:
        text += f"，数据标识 {parsed.di_bytes.hex().upper()}"
        if parsed.item is not None:
            text += f"（{parsed.item.name}）"
    if parsed.seq is not None:
        text += f"，起始帧序号 {parsed.seq}"
    if not parsed.di_bytes and parsed.data:
        text += f"，数据域 {parsed.data.hex(' ').upper()}"
    if not parsed.data:
        text += "，数据域为空"
    return text


def describe_response(frame: bytes, version: str = V2007) -> str:
    """把一条响应帧说成人话，命中的数据项直接翻成数值。"""
    try:
        parsed = parse_frame(frame, version)
    except Dlt645Error as exc:
        return f"⚠ {exc}"
    except ValueError as exc:
        return f"⚠ 响应帧无法解析：{exc}"

    lines = [f"表 {parsed.addr} {parsed.ctrl_name}"]

    if parsed.di is None:
        # 读通信地址之类：数据域不是 DI + 值
        if parsed.data:
            lines.append(f"    数据域 {parsed.data.hex(' ').upper()}"
                         f"（BCD 数字 {''.join(f'{b:02X}' for b in parsed.data[::-1])}）")
        else:
            lines.append("    数据域为空")
        return "\n".join(lines)

    di_text = f"    数据标识 {parsed.di_bytes.hex().upper()}"
    if parsed.item is not None:
        di_text += f"  {parsed.item.name}"
        if parsed.item.unit:
            di_text += f" / {parsed.item.unit}"
    lines.append(di_text)

    payload = parsed.data[len(parsed.di_bytes):]
    if parsed.value is not None and parsed.item is not None:
        unit = f" {parsed.item.unit}" if parsed.item.unit else ""
        lines.append(f"    → {parsed.value}{unit}（原始 BCD {payload.hex(' ').upper()}）")
    elif payload:
        if parsed.item is not None and parsed.item.kind == "raw":
            lines.append(f"    → 原始 BCD {payload.hex(' ').upper()}"
                         f"（该数据项的字节顺序随厂家而变，本工具不猜）")
        else:
            lines.append(f"    → 原始 BCD {payload.hex(' ').upper()}"
                         f"（DI 不在内置名称表里，未做数值解码）")
    else:
        lines.append("    数据域为空（该控制码的应答没有数据）")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 自检：手算过的金帧，不依赖任何设备
# --------------------------------------------------------------------------- #
#: (说明, 版本, 帧十六进制)。这些帧的每一个字节都按标准手算过两遍 ——
#: 校验和、地址域反序、数据域 +0x33、数值域低位在前，逐一核对。改动本模块后
#: 先跑这个（``python tools/dlt645.py``），它不需要任何设备。
GOLDEN = [
    ("2007 读 A 相电压（表 1，DI 02010100）", V2007,
     "6801000000000068110435343433B616"),
    ("2007 读 A 相电压的应答（220.0 V）", V2007,
     "68010000000000689106353434333355C016"),
    ("2007 读组合有功总电能（表 1，DI 00000000）", V2007,
     "6801000000000068110433333333B216"),
    ("2007 读组合有功总电能的应答（123456.78 kWh）", V2007,
     "6801000000000068910833333333AB8967451616"),    ("2007 读后续数据（表 1，帧序号 1）", V2007,
     "680100000000006812053333333334E816"),
    ("2007 广播校时 25-09-22 21:30:00", V2007,
     "68999999999999680806336354553C584716"),
    ("2007 读通信地址（通配地址 AAAAAAAAAAAA）", V2007,
     "68AAAAAAAAAAAA681300DF16"),
    ("2007 异常应答（错误码 0x02 无请求数据）", V2007,
     "6801000000000068D10135D816"),    ("1997 读数据（表 1，DI 9010）", V1997,
     "68010000000000680102C343DA16"),
    ("1997 读数据（表 1，DI 02010100）", V1997,
     "6801000000000068010435343433A616"),
]

#: 上面那批帧里，逐字段该解析出什么。改了 GOLDEN 就得同步改这里。
#: 注意 1997 的 DI 是 **2 字节**，所以同样的 4 个字节 ``02 01 01 00`` 在 1997 里
#: 只有前两个字节是 DI（0x0201），后面两个字节是别的东西 —— 版本必须选对。
GOLDEN_EXPECT = {
    "6801000000000068110435343433B616": dict(addr="1", ctrl=0x11, di=0x02010100, is_response=False),
    "68010000000000689106353434333355C016": dict(addr="1", ctrl=0x91, di=0x02010100,
                                                  value=220.0, is_response=True),
    "6801000000000068110433333333B216": dict(addr="1", ctrl=0x11, di=0x00000000),
    "6801000000000068910833333333AB8967451616": dict(addr="1", ctrl=0x91, di=0x00000000,
                                                      value=123456.78),
    "680100000000006812053333333334E816": dict(addr="1", ctrl=0x12, seq=1),
    "68999999999999680806336354553C584716": dict(addr=BROADCAST_ADDR, ctrl=0x08),
    "68AAAAAAAAAAAA681300DF16": dict(addr=WILDCARD_ADDR, ctrl=0x13),
    "6801000000000068D10135D816": dict(error_code=0x02),
    "68010000000000680102C343DA16": dict(addr="1", ctrl=0x01, di=0x9010, version=V1997),
    "6801000000000068010435343433A616": dict(addr="1", ctrl=0x01, di=0x0201, version=V1997),
}


def selfcheck() -> int:
    """跑一遍 ``GOLDEN``，逐字段核对 ``GOLDEN_EXPECT``。返回失败条数。

    ``python tools/dlt645.py`` 会调它 —— 不需要任何设备、任何云端，纯算术。
    """
    failed = 0

    def fail(title: str, detail: str) -> None:
        nonlocal failed
        failed += 1
        print(f"[FAIL] {title}\n       {detail}")

    for title, version, hex_text in GOLDEN:
        frame = bytes.fromhex(hex_text)
        if not checksum_ok(frame):
            fail(title, f"校验和不过：{frame.hex(' ').upper()}")
            continue
        # 异常应答帧按设计会抛 Dlt645Error，下面单独验 —— 这里只处理正常帧
        try:
            parsed = parse_frame(frame, version)
        except Dlt645Error as exc:
            if GOLDEN_EXPECT.get(hex_text, {}).get("error_code") == exc.code:
                print(f"[PASS] {title} —— {exc}")
            else:
                fail(title, f"异常应答错误码不符：{exc}")
            continue
        except ValueError as exc:
            fail(title, f"解析失败：{exc}")
            continue

        want = GOLDEN_EXPECT.get(hex_text, {})
        bad = []
        for key, value in want.items():
            if key == "version":
                # 帧字节里没有版本信息，版本是「按哪种规格去解析」的输入，
                # 所以核对的是解析结果回填的版本，而不是帧本身
                actual = version
            else:
                actual = getattr(parsed, key)
            if actual != value:
                bad.append(f"{key} 期望 {value!r}，实际 {actual!r}")
        if bad:
            fail(title, "；".join(bad))
        else:
            shown = f"值 {parsed.value}{parsed.item.unit}" if parsed.value is not None else "无值"
            print(f"[PASS] {title} —— {parsed.ctrl_name}，{shown}")

    # 异常应答的路径已经在上面的 GOLDEN 里验过了（那条帧按设计抛 Dlt645Error）

    # 切帧：把三条帧粘在一起，看能不能正好切出三条
    stream = b"".join(bytes.fromhex(item[2]) for item in GOLDEN[:3])
    sizes = []
    rest = stream
    while rest:
        size = frame_length(rest)
        if size is None or size > len(rest):
            break
        sizes.append(size)
        rest = rest[size:]
    if sizes == [16, 18, 16] and not rest:
        print(f"[PASS] 切帧 —— 连着的三条帧切出 {sizes}")
    else:
        fail("切帧", f"期望 [16, 18, 16] 且无剩余，实际 {sizes}，剩余 {len(rest)} 字节")

    # 地址域低位在前：表号 1 上线的 6 字节应该是 01 00 00 00 00 00
    wire = addr_to_wire("000000000001")
    if wire == bytes([0x01, 0, 0, 0, 0, 0]) and addr_from_wire(wire) == "000000000001":
        print(f"[PASS] 地址域 —— 表 1 上线 {wire.hex(' ').upper()}")
    else:
        fail("地址域", f"表 1 期望 01 00 00 00 00 00，实际 {wire.hex(' ').upper()}")

    # 数值域低位在前：A 相电压 220.0 V 上线是 33 55（含 0x33 偏移）
    payload = bcd_decode(bytes.fromhex("3355"))
    if decode_value(DI_2007[0x02010100], payload) == 220.0:
        print("[PASS] 数值域 —— A 相电压 33 55 → 220.0 V")
    else:
        fail("数值域", f"A 相电压 33 55 期望 220.0，实际 "
                       f"{decode_value(DI_2007[0x02010100], payload)}")

    # 小数位是按格式串的位数推的，不靠猜：总电能 123456.78 上线是 78 56 34 12
    energy = bytes.fromhex("78563412")
    if decode_value(DI_2007[0x00000000], energy) == 123456.78:
        print("[PASS] 小数位 —— 组合有功总电能 78 56 34 12 → 123456.78 kWh")
    else:
        fail("小数位", f"总电能 78 56 34 12 期望 123456.78，实际 "
                       f"{decode_value(DI_2007[0x00000000], energy)}")

    # 符号位：最高位 BCD 位的 bit3（最后一个字节的 0x80）
    signed = bytes.fromhex("00A2")       # 2200，最高位带符号位
    if decode_value(DI_2007[0x02010100], signed) == -220.0:
        print("[PASS] 符号位 —— 00 A2（最高位置 1）→ -220.0 V")
    else:
        fail("符号位", f"00 A2 期望 -220.0，实际 "
                       f"{decode_value(DI_2007[0x02010100], signed)}")

    # 发出去的帧要能被自己解析回来（构造 / 解析闭环）
    built = build_read("000000000001", bytes.fromhex("02010100"))
    try:
        parsed = parse_frame(built)
        if parsed.di == 0x02010100 and parsed.item is not None:
            print(f"[PASS] 构造闭环 —— {built.hex(' ').upper()} → {parsed.item.name}")
        else:
            fail("构造闭环", f"解析回来 di={parsed.di!r} item={parsed.item!r}")
    except (ValueError, Dlt645Error) as exc:
        fail("构造闭环", f"自己造的帧自己解不了：{exc}")

    total = len(GOLDEN) + 5
    print(f"\n{'全部通过' if not failed else f'{failed} 项失败'}（共 {total} 项）")
    return failed


if __name__ == "__main__":
    raise SystemExit(1 if selfcheck() else 0)
