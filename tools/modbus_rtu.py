"""Modbus RTU 的帧格式工具：CRC16、帧的构造与解析。

**本模块不属于云端，也不是协议解析器。** 云端仍然是零解析的字节管道
（docs/DESIGN.md §2 D4），一个 Modbus 字节都不碰。这里的东西只服务于
``tools/`` 下的两个本地工具：一个模拟现场 DTU 背后的 RTU 从站，一个充当
最小 RTU 主站做链路自检。两者都在你本机跑，与转发路径无关。

RTU 与 TCP 的帧格式**不能混用**，这正是本地软件最容易配错的地方：

    RTU : 从站地址(1) + 功能码(1) + 数据(N) + CRC16(2，低字节在前)
    TCP : 事务号(2) + 协议号(2) + 长度(2) + 单元号(1) + 功能码(1) + 数据(N)

TCP 帧没有 CRC、多一个 7 字节的 MBAP 头。现场 RTU 从站收到 TCP 帧会直接
当噪声丢掉 —— 表现为"连得上、发得出去、一个字节都收不回来"。
"""

from __future__ import annotations

# --------------------------------------------------------------------------- #
# CRC16
# --------------------------------------------------------------------------- #
def crc16(data: bytes) -> int:
    """Modbus RTU 的 CRC16：多项式 0xA001（0x8005 反射），初值 0xFFFF。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def with_crc(pdu: bytes) -> bytes:
    """给 PDU 尾部补上 CRC。RTU 是**低字节在前**，所以用 little-endian。"""
    return pdu + crc16(pdu).to_bytes(2, "little")


def crc_ok(frame: bytes) -> bool:
    """校验一整帧（含末尾 2 字节 CRC）。"""
    if len(frame) < 4:
        return False
    return crc16(frame[:-2]) == int.from_bytes(frame[-2:], "little")


# --------------------------------------------------------------------------- #
# 功能码
# --------------------------------------------------------------------------- #
READ_COILS = 0x01
READ_DISCRETE = 0x02
READ_HOLDING = 0x03
READ_INPUT = 0x04
WRITE_COIL = 0x05
WRITE_REGISTER = 0x06
WRITE_COILS = 0x0F
WRITE_REGISTERS = 0x10

READ_FUNCS = (READ_COILS, READ_DISCRETE, READ_HOLDING, READ_INPUT)

FUNC_NAMES = {
    READ_COILS: "读线圈",
    READ_DISCRETE: "读离散量输入",
    READ_HOLDING: "读保持寄存器",
    READ_INPUT: "读输入寄存器",
    WRITE_COIL: "写单个线圈",
    WRITE_REGISTER: "写单个寄存器",
    WRITE_COILS: "写多个线圈",
    WRITE_REGISTERS: "写多个寄存器",
}

#: 定长请求帧的总字节数（含 CRC）。变长的那几个由 request_length() 单独处理。
_FIXED_REQUEST_LEN = {
    READ_COILS: 8,
    READ_DISCRETE: 8,
    READ_HOLDING: 8,
    READ_INPUT: 8,
    WRITE_COIL: 8,
    WRITE_REGISTER: 8,
    0x07: 8,   # 读异常状态
    0x08: 8,   # 诊断
    0x0B: 8,   # 取事件计数
    0x0C: 8,   # 取通信事件记录
    0x11: 8,   # 报告从站 ID
    0x16: 10,  # 屏蔽写寄存器
}

#: 异常码 → 人话
EXCEPTIONS = {
    1: "非法功能码（从站不支持这个功能码）",
    2: "非法数据地址（寄存器地址超出从站范围）",
    3: "非法数据值（数量或数值超出允许范围）",
    4: "从站设备故障",
    5: "确认（从站已接受，正在处理）",
    6: "从站设备忙",
    8: "存储奇偶校验错",
    10: "网关路径不可用",
    11: "网关目标设备无响应（DTU 连不上后面的串口设备）",
}


def describe_exception(code: int) -> str:
    return EXCEPTIONS.get(code, f"未知异常码 {code}")


def func_name(func: int) -> str:
    return FUNC_NAMES.get(func, f"功能码 0x{func:02X}")


# --------------------------------------------------------------------------- #
# 构造请求帧
# --------------------------------------------------------------------------- #
def build_read(unit: int, func: int, address: int, count: int) -> bytes:
    """读类请求（0x01–0x04）。"""
    return with_crc(
        bytes([unit, func])
        + address.to_bytes(2, "big")
        + count.to_bytes(2, "big")
    )


def build_write_register(unit: int, address: int, value: int) -> bytes:
    """写单个保持寄存器（0x06）。"""
    return with_crc(
        bytes([unit, WRITE_REGISTER])
        + address.to_bytes(2, "big")
        + value.to_bytes(2, "big")
    )


def build_write_registers(unit: int, address: int, values: list[int]) -> bytes:
    """写多个保持寄存器（0x10）。"""
    body = b"".join(v.to_bytes(2, "big") for v in values)
    return with_crc(
        bytes([unit, WRITE_REGISTERS])
        + address.to_bytes(2, "big")
        + len(values).to_bytes(2, "big")
        + bytes([len(body)])
        + body
    )


# --------------------------------------------------------------------------- #
# 切帧
# --------------------------------------------------------------------------- #
def request_length(buf: bytes) -> int | None:
    """给一段（可能不完整的）字节流，判断一条完整 RTU 请求有多长。

    TCP 上没有 RTU 那种"3.5 字符静默"来切帧，所以只能靠功能码自带的长度
    信息来切。返回 ``None`` 表示字节还不够、暂时判断不出来。
    """
    if len(buf) < 2:
        return None
    func = buf[1]

    fixed = _FIXED_REQUEST_LEN.get(func)
    if fixed is not None:
        return fixed
    if func in (WRITE_COILS, WRITE_REGISTERS):
        # 地址(2)+数量(2)+字节数(1)+数据(N)+CRC(2)  →  9 + N
        if len(buf) < 7:
            return None
        return 9 + buf[6]
    if func == 0x17:  # 读写多个寄存器：字节数在第 11 个字节
        if len(buf) < 11:
            return None
        return 13 + buf[10]
    # 认不出来的功能码：按最短帧切，让上层去回 ILLEGAL_FUNCTION
    return 8


def expected_read_response(unit: int, func: int, count: int) -> int:
    """读类响应的总字节数：单元(1)+功能码(1)+字节数(1)+数据(N)+CRC(2)。"""
    per = 1 if func in (READ_COILS, READ_DISCRETE) else 2
    return 5 + count * per


# --------------------------------------------------------------------------- #
# 解析响应帧
# --------------------------------------------------------------------------- #
class ModbusError(Exception):
    """从站回了异常帧（功能码最高位置 1）。"""

    def __init__(self, func: int, code: int) -> None:
        self.func = func
        self.code = code
        super().__init__(
            f"从站异常响应：{func_name(func)}，异常码 {code} —— {describe_exception(code)}"
        )


def parse_response(frame: bytes) -> tuple[int, list[int]]:
    """解析一条响应帧，返回 ``(功能码, 值列表)``。

    读类功能码（0x01–0x04）返回寄存器/位的值；写类返回空列表。
    异常帧抛 :class:`ModbusError`，帧本身有问题抛 :class:`ValueError`。
    """
    if len(frame) < 5:
        raise ValueError(f"响应帧太短（{len(frame)} 字节）：{frame.hex(' ').upper()}")
    if not crc_ok(frame):
        raise ValueError(
            f"CRC 校验失败：{frame.hex(' ').upper()} —— "
            "多半是本地软件用了 Modbus TCP 帧（MBAP 头 + 无 CRC），"
            "而现场设备是 RTU 从站"
        )

    func = frame[1]
    if func & 0x80:
        raise ModbusError(func & 0x7F, frame[2])

    if func in (WRITE_COIL, WRITE_REGISTER, WRITE_COILS, WRITE_REGISTERS):
        return func, []   # 写类响应只是把请求原样回显

    if func in READ_FUNCS:
        count = frame[2]
        payload = frame[3:3 + count]
        if len(payload) != count:
            raise ValueError(f"响应帧长度不符：声明 {count} 字节，实际只有 {len(payload)}")
        if func in (READ_COILS, READ_DISCRETE):
            # 位是打包在字节里的，低位在前
            bits: list[int] = []
            for byte in payload:
                bits.extend((byte >> i) & 1 for i in range(8))
            return func, bits
        return func, [
            int.from_bytes(payload[i:i + 2], "big") for i in range(0, count, 2)
        ]

    raise ValueError(f"不认识的功能码 0x{func:02X}")


# --------------------------------------------------------------------------- #
# Modbus TCP 帧（只用来演示"模式选错"长什么样，不参与正常链路）
# --------------------------------------------------------------------------- #
def build_tcp_frame(unit: int, func: int, address: int, count: int) -> bytes:
    """构造一条 Modbus TCP 帧（MBAP 头 + PDU，**没有 CRC**）。

    唯一的用途是让 ``modbus_probe.py --modbus-tcp`` 能现场演示一遍
    "本地选了 Modbus TCP 模式"会怎样 —— 答案是现场 RTU 从站完全不响应。
    """
    pdu = bytes([func]) + address.to_bytes(2, "big") + count.to_bytes(2, "big")
    mbap = b"\x00\x01\x00\x00" + (len(pdu) + 1).to_bytes(2, "big") + bytes([unit])
    return mbap + pdu
