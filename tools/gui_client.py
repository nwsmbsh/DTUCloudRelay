#!/usr/bin/env python3
"""本地测试工具窗口（Tkinter）—— IMEI/IP 绑定云端 + 可配置 Modbus RTU 调试。

这是 ``tools/local_client.py`` 的图形版：同样连云端的「本地接入端口」、同样按
标识（IMEI 或源 IP）``BIND`` 一台 DTU，但把「看字节、发 Modbus、调参数」都收进
一个窗口，不用再开控制台 + Modbus Poll 两个东西。

三块功能，对应窗口里三个分组：

  ① 云端接入   填 host / 端口 / 标识（IMEI 或 IP，``*`` 表示唯一在线设备），
               连上即进入透传。可选「通知模式」看上下线提示。
  ② 本机监听   可选。启动后在 127.0.0.1:<端口> 上监听，让 Modbus Poll / 组态
               软件连过来 —— 和 ``local_client.py`` 的行为完全一致。
  ③ 协议主站   内置的最小主站：Modbus RTU（从站地址 / 功能码 / 起始地址 / 数量）
               与 DL/T 645 1997 / 2007（表号 / 控制码 / 数据标识 / 数据域）两套参数
               全可配，支持单次发送与自动轮询，响应解析成寄存器值或电表数值。

**串口参数一个都不配**，这是刻意的：云端与本地工具都不碰串口（见 README
「它是什么 / 不是什么」），波特率 / 数据位 / 校验位 / 停止位全在 DTU 那一侧，
本工具搬的只是字节。

为什么这个窗口里发的是 **RTU 帧**而不是 Modbus TCP 帧
----------------------------------------------------
现场通常是「DTU 纯透传 + RS485 从站」，云端一个字节都不解析。所以本地发出去的
帧必须和现场设备期待的格式一致 —— RTU 帧（无 MBAP 头、带 CRC16），本地软件要选
「Modbus RTU over TCP」模式而不是普通「Modbus TCP」。选错了的表现是**连得上、
发得出去、一个字节都收不回来**（RTU 从站收到带 MBAP 头且没有 CRC 的帧直接当噪声
丢弃）。本工具默认就按 RTU 构造帧，并且把**两个方向**的原始字节都摊成十六进制，
所以配错格式时能一眼看出「我发出去的到底是什么」。

DL/T 645 同理，而且更极端：**645 根本没有 TCP 形态**，标准 DTU 也不做 645↔TCP
转换。所以 645 数据只能以原始字节穿过云端，DTU 的「Modbus 转换」开着的话，
645 帧（帧头 0x68）会被网关整个丢掉。这也是本项目坚持「云端零解析」的硬件级原因。

依赖：只用标准库（tkinter / socket / threading / json）。RTU 编解码复用
``tools/modbus_rtu.py``，645 编解码复用 ``tools/dlt645.py``，通知行的切分复用
``tools/local_client.py`` 的 ``classify``。

用法：
    python tools/gui_client.py
"""

from __future__ import annotations

import json
import os
import queue
import socket
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

# tools/ 与仓库根都进 sys.path：前者为了 import modbus_rtu / local_client，
# 后者为了 local_client 内部那句 ``from app import harden_stdio`` 能找到 app。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.dirname(os.path.abspath(__file__))
for _path in (ROOT, TOOLS):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from app import harden_stdio  # noqa: E402
import dlt645 as d6  # noqa: E402
import modbus_rtu as mb  # noqa: E402
from local_client import classify  # noqa: E402

CONFIG_PATH = Path(__file__).with_name("gui_config.json")

#: 显示上限。Text 控件塞进几十万行会直接卡死界面，而调试时真正要看的就是最近这一段。
MAX_DISPLAY_LINES = 2000
MAX_CHUNK_BYTES = 4096

#: 协议主站的两种协议。键是配置里存的值，值是人话。
PROTOCOLS = [("modbus", "Modbus RTU"), ("dlt645", "DL/T 645")]

DEFAULT_CONFIG: dict = {
    "host": "127.0.0.1",
    "cloud_port": 9001,
    "key": "",
    "notify": False,
    "listen_host": "127.0.0.1",
    "listen_port": 1502,
    "protocol": "modbus",
    "unit": 1,
    "func": 3,
    "address": 0,
    "count": 10,
    "value": "",
    "dlt_version": d6.V2007,
    "dlt_addr": "1",
    "dlt_ctrl": "0x11",
    "dlt_di": "02010100",
    "dlt_data": "",
    "timeout_ms": 1000,
    "interval_ms": 1000,
    "auto_poll": False,
}

#: 功能码下拉项：显示名 → 功能码。顺序按现场常用度排。
FUNC_CHOICES: list[tuple[str, int]] = [
    ("03 读保持寄存器", mb.READ_HOLDING),
    ("04 读输入寄存器", mb.READ_INPUT),
    ("01 读线圈", mb.READ_COILS),
    ("02 读离散量输入", mb.READ_DISCRETE),
    ("06 写单个寄存器", mb.WRITE_REGISTER),
    ("10 写多个寄存器", mb.WRITE_REGISTERS),
    ("05 写单个线圈", mb.WRITE_COIL),
    ("0F 写多个线圈", mb.WRITE_COILS),
]
FUNC_BY_NAME = {name: code for name, code in FUNC_CHOICES}
NAME_BY_FUNC = {code: name for name, code in FUNC_CHOICES}
WRITE_FUNCS = (mb.WRITE_COIL, mb.WRITE_REGISTER, mb.WRITE_COILS, mb.WRITE_REGISTERS)

#: DL/T 645 的控制码下拉项：显示名 → 十六进制串（会原样存进配置）。
#: **不是 readonly 的下拉框** —— 各厂家固件对控制码的实现常有出入，选不到的直接手填。
DLT_CTRL_CHOICES_2007 = ["0x11", "0x12", "0x13", "0x14", "0x15", "0x16",
                         "0x17", "0x18", "0x19", "0x1A", "0x1B", "0x08"]
DLT_CTRL_CHOICES_1997 = ["0x01", "0x02", "0x03", "0x04", "0x05", "0x06",
                         "0x08", "0x09", "0x0A", "0x0B", "0x0C"]

#: 常用数据标识（DL/T 645-2007）下拉项。只列现场最常读的；其余手填。
#: 名称与 ``dlt645.DI_2007`` 保持一致，这里只是给个快捷入口。
DLT_DI_CHOICES_2007 = [
    "02010100  A 相电压",
    "02010200  B 相电压",
    "02010300  C 相电压",
    "02020100  A 相电流",
    "02020200  B 相电流",
    "02020300  C 相电流",
    "02030000  瞬时总有功功率",
    "02040000  瞬时总无功功率",
    "02060000  总功率因数",
    "02080000  频率",
    "00000000  组合有功总电能",
    "00010000  正向有功总电能",
    "00020000  反向有功总电能",
    "04000101  日期及星期",
    "04000102  时间",
]

#: 1997 的 DI 是 2 字节。**故意不预置名称** —— 1997 的 DI 取值与 2007 不同，
#: 而 ``dlt645`` 里没有可信的 1997 名称表，预置了反而会误导。手填十六进制。
DLT_DI_CHOICES_1997 = ["9010", "9110", "9020", "B611", "B621"]

#: 读数据 / 读后续数据 / 写数据 这三类控制码的数据域是「DI + 值」。
_DLT_DI_CTRLS = {0x11, 0x12, 0x14, 0x01, 0x02, 0x04}


# --------------------------------------------------------------------------- #
# 配置持久化
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    """读上次的界面参数。文件不存在或读坏了都退回默认值，不打扰用户。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return cfg
    if isinstance(stored, dict):
        # 只认已知的键：文件被手改坏、或版本升级后字段被删，都不该让窗口起不来
        cfg.update({k: v for k, v in stored.items() if k in DEFAULT_CONFIG})
    return cfg


def save_config(cfg: dict) -> None:
    """写回界面参数。失败静默 —— 存不下配置不该妨碍用工具。"""
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle, ensure_ascii=False, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 报文格式化
# --------------------------------------------------------------------------- #
def now_stamp() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def hexdump(data: bytes, width: int = 16) -> str:
    """字节 → 十六进制 + ASCII 对照。按 16 字节一行，便于对齐着数。"""
    lines = []
    for offset in range(0, len(data), width):
        chunk = data[offset:offset + width]
        hex_part = " ".join(f"{byte:02X}" for byte in chunk)
        text_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"  {offset:04X}  {hex_part:<{width * 3}}  {text_part}")
    return "\n".join(lines)


def parse_int(text: str, default: int = 0) -> int:
    """解析输入框里的整数：支持十进制、``0x`` 十六进制、以及 ON/OFF（线圈用）。"""
    text = (text or "").strip()
    if not text:
        return default
    upper = text.upper()
    if upper in ("ON", "TRUE", "开"):
        return 1
    if upper in ("OFF", "FALSE", "关"):
        return 0
    return int(text, 0)


def parse_int_list(text: str) -> list[int]:
    """解析逗号/空格分隔的整数列表（写多个寄存器 / 多个线圈用）。"""
    items = (text or "").replace("，", ",").replace(";", ",").split(",")
    values: list[int] = []
    for item in items:
        for token in item.split():
            values.append(parse_int(token))
    return values


# --------------------------------------------------------------------------- #
# Modbus RTU 编解码
# --------------------------------------------------------------------------- #
def build_request(func: int, unit: int, address: int, count: int, value: str) -> bytes:
    """按功能码构造一条 RTU 请求帧（含 CRC）。``value`` 是界面上那个「写值」框。"""
    if func in (mb.READ_COILS, mb.READ_DISCRETE, mb.READ_HOLDING, mb.READ_INPUT):
        return mb.build_read(unit, func, address, count)

    if func == mb.WRITE_REGISTER:
        return mb.build_write_register(unit, address, parse_int(value))

    if func == mb.WRITE_REGISTERS:
        values = parse_int_list(value) or [0]
        return mb.build_write_registers(unit, address, values)

    if func == mb.WRITE_COIL:
        # 0xFF00 = 合，0x0000 = 分（协议规定，不是 1/0）
        raw = 0xFF00 if parse_int(value) else 0x0000
        return mb.with_crc(bytes([unit, func]) + address.to_bytes(2, "big") + raw.to_bytes(2, "big"))

    if func == mb.WRITE_COILS:
        bits = parse_int_list(value) or [0]
        if len(bits) > count:
            bits = bits[:count]
        packed = bytearray((len(bits) + 7) // 8)
        for index, bit in enumerate(bits):
            if bit:
                packed[index // 8] |= 1 << (index % 8)   # 低位在前
        return mb.with_crc(
            bytes([unit, func])
            + address.to_bytes(2, "big")
            + len(bits).to_bytes(2, "big")
            + bytes([len(packed)])
            + bytes(packed)
        )

    raise ValueError(f"不支持的功能码 0x{func:02X}")


def parse_dlt_ctrl(text: str) -> int:
    """解析界面上的控制码输入框：``0x11`` / ``11`` / ``17`` 都认。

    这里**不做标准表校验** —— 各厂家固件对控制码的实现常有出入，选不到的直接
    手填才是对的。填的东西原样发出去，能不能被电表认，看电表自己回什么。
    """
    token = (text or "").strip()
    if not token:
        raise ValueError("控制码不能为空")
    value = parse_int(token, -1)
    if not 0 <= value <= 0xFF:
        raise ValueError(f"控制码要在 0x00~0xFF 之间，收到 {text!r}")
    return value


def build_dlt645_request(cfg: dict) -> bytes:
    """按界面上当前的 645 参数构造一条请求帧。

    分支只按**控制码**走，不按版本 —— 版本只影响两处：控制码下拉框的预置项、
    以及 DI 的长度（2 字节还是 4 字节）。控制码填了非预置的值也照发。
    """
    version = str(cfg.get("dlt_version", d6.V2007))
    addr = str(cfg.get("dlt_addr", "1"))
    ctrl = parse_dlt_ctrl(str(cfg.get("dlt_ctrl", "0x11")))
    base = ctrl & ~(d6.CTRL_FROM_SLAVE | d6.CTRL_ERROR | d6.CTRL_FOLLOW)
    di = d6.parse_di(str(cfg.get("dlt_di", "")), version) if base in _DLT_DI_CTRLS else b""

    if base in (0x13, 0x03):                      # 读通信地址：数据域为空
        return d6.build_frame(addr, ctrl, b"")
    if base in (0x11, 0x01):                      # 读数据：数据域就是 DI
        return d6.build_frame(addr, ctrl, di)
    if base in (0x12, 0x02):                      # 读后续数据：DI + 帧序号（十进制）
        seq = parse_int(str(cfg.get("dlt_data", "")).strip() or "0", 0) & 0xFF
        return d6.build_frame(addr, ctrl, di + bytes([seq]))
    if base in (0x14, 0x04):                      # 写数据：DI + 数据（密码/操作者代码可选）
        return d6.build_frame(addr, ctrl, di + d6.parse_hex_data(str(cfg.get("dlt_data", ""))))
    # 其它控制码：数据域原样透传（十六进制）
    return d6.build_frame(addr, ctrl, d6.parse_hex_data(str(cfg.get("dlt_data", ""))))


def describe_request(frame: bytes) -> str:
    """把一条请求帧说成人话。"""
    if len(frame) < 4:
        return f"帧太短（{len(frame)} 字节）"
    if not mb.crc_ok(frame):
        return f"CRC 校验失败：{frame.hex(' ').upper()}"

    unit, func = frame[0], frame[1]
    name = mb.func_name(func)

    if func in (mb.READ_COILS, mb.READ_DISCRETE, mb.READ_HOLDING, mb.READ_INPUT):
        address = int.from_bytes(frame[2:4], "big")
        count = int.from_bytes(frame[4:6], "big")
        return f"从站 {unit} 请求 {name}：起始地址 {address}，数量 {count}"

    if func in (mb.WRITE_REGISTER, mb.WRITE_COIL):
        address = int.from_bytes(frame[2:4], "big")
        raw = int.from_bytes(frame[4:6], "big")
        if func == mb.WRITE_COIL:
            shown = "合(ON)" if raw == 0xFF00 else "分(OFF)"
        else:
            shown = str(raw)
        return f"从站 {unit} 请求 {name}：地址 {address}，值 {shown}"

    if func in (mb.WRITE_REGISTERS, mb.WRITE_COILS):
        address = int.from_bytes(frame[2:4], "big")
        count = int.from_bytes(frame[4:6], "big")
        return f"从站 {unit} 请求 {name}：起始地址 {address}，数量 {count}"

    return f"从站 {unit} 请求 {name}（0x{func:02X}）"


def describe_response(frame: bytes) -> str:
    """把一条响应帧说成人话，值摊成寄存器列表。异常帧说清异常码。"""
    if len(frame) < 5:
        return f"响应帧太短（{len(frame)} 字节）：{frame.hex(' ').upper()}"

    unit = frame[0]

    if not mb.crc_ok(frame):
        return (
            f"CRC 校验失败：{frame.hex(' ').upper()} —— 多半是本地软件发了 Modbus TCP 帧"
            "（MBAP 头 + 无 CRC），而现场设备是 RTU 从站"
        )

    try:
        parsed_func, values = mb.parse_response(frame)
    except mb.ModbusError as exc:
        return f"⚠ {exc}（原始帧 {frame.hex(' ').upper()}）"
    except ValueError as exc:
        return f"⚠ 响应无法解析：{exc}"

    name = mb.func_name(parsed_func)

    if parsed_func in WRITE_FUNCS:
        return f"从站 {unit} 响应 {name}：写入已确认"

    if parsed_func in (mb.READ_COILS, mb.READ_DISCRETE):
        shown = " ".join(str(bit) for bit in values)
        return f"从站 {unit} 响应 {name}：{len(values)} 个位\n    {shown}"

    pairs = "  ".join(f"[{index}]={value}" for index, value in enumerate(values))
    text = f"从站 {unit} 响应 {name}：{len(values)} 个寄存器\n    {pairs}"
    if parsed_func in (mb.READ_HOLDING, mb.READ_INPUT):
        text += "\n    " + float_hint(values)
    return text


def float_hint(values: list[int]) -> str:
    """寄存器列表里如果**恰好**是两个、且能拼成一个像样的浮点数，就补一行提示。

    为什么值得做：现场很多传感器（温湿度、压力、流量）把 IEEE754 单精度拆成两个
    16 位寄存器传，主站软件默认按整数显示，看到的就是 ``[0]=18058 [1]=46020``
    这种天书。这里把两种常见字节序都试一遍，**只在结果落在合理范围时才提示** ——
    猜错了不如不猜，所以宁可漏报。

    :param values: 寄存器值列表（每个 16 位）
    """
    import struct

    if len(values) != 2 or any(not 0 <= v <= 0xFFFF for v in values):
        return ""
    high, low = values
    word_swapped = (low << 16) | high        # CDAB：字交换
    plain = (high << 16) | low               # ABCD：大端
    for label, raw in (("大端字序 ABCD", plain), ("字交换 CDAB", word_swapped)):
        try:
            value = struct.unpack(">f", raw.to_bytes(4, "big"))[0]
        except struct.error:
            continue
        # 过滤掉 NaN / inf / 非规格化的小数 / 离谱的大数：能落到这里的才是真读数
        if value != value or value in (float("inf"), float("-inf")):
            continue
        if 1e-6 <= abs(value) <= 1e9:
            return f"（若这 2 个寄存器是一个浮点数：{label} = {value:.4g}）"
    return ""


class FrameCodec:
    """按协议切帧的公共部分：两个方向的缓冲、CRC/CS 不通过时的重新对齐。

    子类只需要实现 :meth:`_frame_size`（判一条帧多长）和 :meth:`_frame_ok`
    （判这真的是不是一帧）。两个方向各留一个缓冲，因为一条流上**同时**有发出去
    和收回来的帧。

    这里**不认识**「当前请求是什么」，所以第三方调试软件（Modbus Poll / 组态软件）
    经本机监听端口进出的帧同样能被切出来 —— 这正是「它发出去的到底长什么样」的答案。
    """

    #: 显示名，报错时用
    name = "协议"

    def __init__(self) -> None:
        self._buffers: dict[str, bytearray] = {"tx": bytearray(), "rx": bytearray()}

    def clear(self) -> None:
        for buf in self._buffers.values():
            buf.clear()

    def feed(self, direction: str, data: bytes) -> list[tuple[str, bytes]]:
        """喂一段字节，返回这次凑齐的完整帧 ``[(direction, frame), ...]``。

        切不出完整帧的尾巴留在缓冲里等下一段；校验不对的帧按「丢一个字节重新对齐」
        处理，避免一次错位之后整条流再也切不出帧。
        """
        buf = self._buffers[direction]
        buf.extend(data)
        frames: list[tuple[str, bytes]] = []

        while buf:
            size = self._frame_size(direction, buf)
            if size is None or size <= 0 or size > len(buf):
                break

            # 收方向的校验是判「这真的是一帧吗」的唯一依据。**必须在消费之前判**：
            # 不通过时只丢一个字节重新对齐，不能整帧丢掉 —— 一个坏字节毁掉整条流
            # 的帧同步，比丢那一个字节糟得多。
            if direction == "rx" and not self._frame_ok(bytes(buf[:size])):
                del buf[:1]
                continue

            frames.append((direction, bytes(buf[:size])))
            del buf[:size]

        if len(buf) > MAX_CHUNK_BYTES:
            del buf[:-MAX_CHUNK_BYTES]     # 长时间对不齐时别把内存吃光
        return frames

    def _frame_size(self, direction: str, buf: bytearray) -> int | None:
        raise NotImplementedError

    def _frame_ok(self, frame: bytes) -> bool:
        raise NotImplementedError

    def describe(self, direction: str, frame: bytes) -> str:
        raise NotImplementedError


class RtuCodec(FrameCodec):
    """Modbus RTU 切帧：靠功能码自带的长度信息切。

    请求用 ``modbus_rtu.request_length()``，响应靠功能码 + 字节数字段。
    """

    name = "Modbus RTU"

    def _frame_size(self, direction: str, buf: bytearray) -> int | None:
        if len(buf) < 2:
            return None
        func = buf[1]

        if direction == "tx":
            return mb.request_length(bytes(buf))    # 认不出的功能码会返回 8

        if func & 0x80:
            return 5                                 # 异常响应：单元+功能码+异常码+CRC
        if func in mb.READ_FUNCS:
            if len(buf) < 3:
                return None
            return 3 + buf[2] + 2                    # 单元+功能码+字节数+数据+CRC
        return 8                                     # 写类响应是请求原样回显

    def _frame_ok(self, frame: bytes) -> bool:
        return mb.crc_ok(frame)

    def describe(self, direction: str, frame: bytes) -> str:
        return describe_request(frame) if direction == "tx" else describe_response(frame)


class Dlt645Codec(FrameCodec):
    """DL/T 645 切帧：帧长**自带在帧里**（数据长度字节在第 10 位），比 RTU 简单。

    前导 FE 允许出现（1997 的表常发 4 个），``dlt645.frame_length()`` 会一并吃掉。
    """

    name = "DL/T 645"

    def __init__(self, version: str = d6.V2007) -> None:
        super().__init__()
        self.version = version

    def _frame_size(self, direction: str, buf: bytearray) -> int | None:
        return d6.frame_length(bytes(buf))

    def _frame_ok(self, frame: bytes) -> bool:
        return d6.checksum_ok(frame)

    def describe(self, direction: str, frame: bytes) -> str:
        if direction == "tx":
            return d6.describe_request(frame, self.version)
        return d6.describe_response(frame, self.version)


#: 协议名 → 切帧器的工厂。``RtuCodec`` 没有额外参数，645 要带版本。
CODECS = {
    "modbus": lambda cfg: RtuCodec(),
    "dlt645": lambda cfg: Dlt645Codec(str(cfg.get("dlt_version", d6.V2007))),
}


# --------------------------------------------------------------------------- #
# 云端接入
# --------------------------------------------------------------------------- #
class RelayLink:
    """到云端「本地接入端口」的一条连接：握手 → 透传。

    与 ``local_client.py`` 同一套协议（ASCII 单行命令，见 DESIGN §4.4），只是把
    asyncio 换成 socket + 一个读线程 —— GUI 里到处是回调，用线程比在 Tk 主循环里
    塞一个 event loop 清爽得多。

    线程模型：
      * 握手在调用方线程里**同步**完成（5 秒超时，逐字节读，绝不会读多）；
      * 之后一个读线程 ``recv``，把字节分发给所有 sink（界面显示 + 本机监听的转发）。
    """

    HANDSHAKE_TIMEOUT = 5.0

    def __init__(self, on_event) -> None:
        self._on_event = on_event          # on_event(level, text)
        self._sock: socket.socket | None = None
        self._sock_lock = threading.Lock()
        self._sinks: list = []
        self._reader: threading.Thread | None = None
        self._running = threading.Event()
        self._notify = False
        self._pending = bytearray()        # 通知模式下未切完的控制行
        self.key = ""

    # ---------------------------------------------------------------- 状态
    @property
    def connected(self) -> bool:
        return self._sock is not None

    def add_sink(self, sink) -> None:
        with self._sock_lock:
            if sink not in self._sinks:
                self._sinks.append(sink)

    def remove_sink(self, sink) -> None:
        with self._sock_lock:
            if sink in self._sinks:
                self._sinks.remove(sink)

    # ---------------------------------------------------------------- 握手
    @staticmethod
    def _read_line(sock: socket.socket, limit: int = 512) -> str:
        """逐字节读一行。**故意不用 makefile/readline**：握手期多读的字节会落到
        缓冲区里，而之后我们要的是裸 ``recv``，那些字节就再也拿不回来了。"""
        buf = bytearray()
        while len(buf) < limit:
            chunk = sock.recv(1)
            if not chunk:
                break
            if chunk == b"\n":
                break
            buf.extend(chunk)
        return buf.decode("ascii", "replace").strip()

    def connect(self, host: str, port: int, key: str, notify: bool) -> None:
        """BIND 并进入透传。失败抛 RuntimeError / OSError，由界面显示原因。"""
        sock = socket.create_connection((host, port), timeout=self.HANDSHAKE_TIMEOUT)
        sock.settimeout(self.HANDSHAKE_TIMEOUT)
        try:
            command = f"BIND {key}" + (" NOTICE" if notify else "")
            sock.sendall((command + "\n").encode("ascii"))
            reply = self._read_line(sock)
        except OSError:
            sock.close()
            raise

        if not reply.startswith("OK BOUND "):
            sock.close()
            # 云端错误码翻成人话：这几个是现场最常撞上的，原文对着看很费劲
            hints = {
                "ERR NOT_FOUND": "云端没有这个标识：核对 IMEI / IP，或用「查询在线设备」看看现在谁在线",
                "ERR NO_DEVICE": "当前没有任何 DTU 在线",
                "ERR AMBIGUOUS": "在线设备不止一台，标识不能填 *，请指定 IMEI 或 IP",
                "ERR TIMEOUT": "云端握手超时（5 秒）",
                "ERR BAD_ARGS": "标识为空或格式不对",
            }
            hint = next((v for k, v in hints.items() if reply.startswith(k)), "")
            raise RuntimeError(f"绑定失败：{reply}" + (f"\n{hint}" if hint else ""))

        sock.settimeout(None)
        self._sock = sock
        self.key = reply.split()[2] if len(reply.split()) >= 3 else key
        self._notify = notify
        self._pending.clear()
        self._running.set()
        self._reader = threading.Thread(target=self._read_loop, name="relay-reader", daemon=True)
        self._reader.start()

    @staticmethod
    def list_devices(host: str, port: int, timeout: float = 5.0) -> list[tuple[str, str, int, bool]]:
        """``LIST`` 查在线设备，返回 ``[(标识, IP, 上线epoch, 已配对), ...]``。"""
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.settimeout(timeout)
            sock.sendall(b"LIST\n")
            head = RelayLink._read_line(sock)
            if not head.startswith("OK "):
                raise RuntimeError(f"查询失败：{head}")
            devices = []
            for _ in range(int(head.split()[1])):
                parts = RelayLink._read_line(sock).split()
                if len(parts) >= 5 and parts[0] == "DEV":
                    devices.append((parts[1], parts[2], int(parts[3]), parts[4] == "1"))
            return devices
        finally:
            sock.close()

    # ---------------------------------------------------------------- 收发
    def send(self, data: bytes) -> None:
        """往云端写一段字节。**整段持锁**：同一条 TCP 上有三个可能同时写的人
        （界面按钮、自动轮询线程、本机监听转发），sendall 之间交错会把两条报文
        拼成一条谁都不认识的帧 —— 这类损坏只在并发时才出现，现场极难复现。"""
        with self._sock_lock:
            sock = self._sock
            if sock is None:
                raise RuntimeError("云端未连接")
            sock.sendall(data)

    def _read_loop(self) -> None:
        sock = self._sock
        assert sock is not None
        try:
            while self._running.is_set():
                try:
                    chunk = sock.recv(65536)
                except OSError as exc:
                    # 自己关的（close() 先清了 _running）不算错误，那是收尾而不是故障
                    if self._running.is_set():
                        self._on_event("err", f"读取云端失败：{exc}")
                    break
                if not chunk:
                    self._on_event("warn", "云端连接已关闭")
                    break

                if self._notify:
                    self._dispatch_notify(chunk)
                else:
                    self._fan_out(chunk)
        finally:
            self.close(silent=True)

    def _dispatch_notify(self, chunk: bytes) -> None:
        """通知模式：把 ``NOTICE`` / ``ERR`` 控制行摘出来，其余字节原样转发。

        判断逻辑直接复用 ``local_client.classify`` —— 那套「字节还不够，无法判断」
        的三态返回是这条路上唯一容易写错的地方，两处各写一遍必然分叉。
        """
        self._pending.extend(chunk)
        while self._pending:
            verdict = classify(bytes(self._pending))
            if verdict is None:
                return                      # 等更多字节
            if verdict is False:
                data = bytes(self._pending)
                self._pending.clear()
                self._fan_out(data)
                return
            newline = self._pending.find(b"\n")
            if newline == -1:
                return                      # 控制行还没收全
            line = bytes(self._pending[:newline]).decode("ascii", "replace")
            del self._pending[:newline + 1]
            level = "warn" if line.startswith("ERR") else "info"
            self._on_event(level, f"[云端通知] {line}")

    def _fan_out(self, data: bytes) -> None:
        with self._sock_lock:
            sinks = list(self._sinks)
        for sink in sinks:
            try:
                sink(data)
            except Exception as exc:  # noqa: BLE001 —— 一个 sink 崩了不能拖垮读线程
                self._on_event("err", f"转发字节失败：{exc}")

    def close(self, silent: bool = False) -> None:
        """关闭连接。``silent`` 只控制要不要打印「已断开云端连接」这一行。

        不论谁关的（用户点按钮、还是读线程发现对端断了），都发一个
        ``__link_closed__`` 事件，让界面**只有一条**回到未连接态的路径 ——
        两条路径各写一遍必然会漏掉其中一条上的收尾动作。
        """
        self._running.clear()
        with self._sock_lock:
            sock, self._sock = self._sock, None
            self._sinks.clear()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
            if not silent:
                self._on_event("warn", "已断开云端连接")
            self._on_event("__link_closed__", "")
        self._pending.clear()


# --------------------------------------------------------------------------- #
# 本机监听（给 Modbus Poll / 组态软件用）
# --------------------------------------------------------------------------- #
class BridgeServer:
    """把本机一个 TCP 端口上的字节，桥到云端那条连接上。

    与 ``local_client.py`` 的 ``serve_one`` 等价，只是省掉了它的退避重试 ——
    GUI 里连接是用户手动建的，绑定失败会直接显示原因，没必要偷偷重试。

    **同时只接受一条本地连接**：RTU 是「一问一答」的总线协议，两个本地软件同时
    往同一条流里写请求，响应会互相串台，得到的现象比不连还难查。第二条连接直接
    拒掉并说清原因。
    """

    def __init__(self, link: RelayLink, on_event) -> None:
        self._link = link
        self._on_event = on_event
        self._server: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._running = threading.Event()
        self._conn: socket.socket | None = None
        self._conn_lock = threading.Lock()
        self.peer = ""

    @property
    def listening(self) -> bool:
        return self._server is not None

    def start(self, host: str, port: int) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((host, port))
            server.listen(4)
        except OSError:
            server.close()
            raise
        self._server = server
        self._running.set()
        # 把 server 作为参数传进去，而不是让线程回头读 self._server —— stop() 会把它
        # 置空，线程晚一步启动时就会读到 None
        self._accept_thread = threading.Thread(
            target=self._accept_loop, args=(server,), name="bridge-accept", daemon=True
        )
        self._accept_thread.start()

    def _accept_loop(self, server: socket.socket) -> None:
        while self._running.is_set():
            try:
                conn, peer = server.accept()
            except OSError:
                break
            with self._conn_lock:
                busy = self._conn is not None
            if busy:
                self._on_event(
                    "warn",
                    f"拒绝 {peer[0]}:{peer[1]} —— 已经有一个本地程序在用了。"
                    "RTU 是一问一答的，两个主站同时问会串台。"
                    "（本窗口自己也占着一条，要腾出来先断开云端。）",
                )
                # 先 shutdown 再 close：对端还有没被读走的数据时直接 close 会发 RST，
                # 对方看到的是"连接被重置"，而这里其实只是一次有礼貌的拒绝。
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
                continue

            conn.settimeout(None)
            with self._conn_lock:
                self._conn = conn
            self.peer = f"{peer[0]}:{peer[1]}"
            self._on_event("ok", f"本地程序接入 {self.peer}")

            def to_local(data: bytes, sock=conn) -> None:
                try:
                    sock.sendall(data)
                except OSError:
                    pass

            self._link.add_sink(to_local)
            threading.Thread(
                target=self._local_to_cloud, args=(conn, to_local),
                name="bridge-up", daemon=True,
            ).start()

    def _local_to_cloud(self, conn: socket.socket, sink) -> None:
        try:
            while self._running.is_set():
                try:
                    data = conn.recv(65536)
                except OSError:
                    # 套接字被 stop() 关掉，或对端异常断开 —— 都是正常收尾，不是错误
                    break
                if not data:
                    break
                try:
                    self._link.send(data)
                except (OSError, RuntimeError) as exc:
                    self._on_event("err", f"向云端转发失败：{exc}")
                    break
        finally:
            self._link.remove_sink(sink)
            with self._conn_lock:
                if self._conn is conn:
                    self._conn = None
            conn.close()
            # 用户主动停止监听时不报"已断开"，否则点一下按钮看到两条相反的消息
            if self._running.is_set():
                self._on_event("warn", f"本地程序 {self.peer} 已断开")

    def stop(self) -> None:
        self._running.clear()
        server, self._server = self._server, None
        if server is not None:
            server.close()
        with self._conn_lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("DTUCloudRelay 本地测试工具 —— IMEI/IP 绑定 + Modbus RTU / DL/T 645 调试")
        self.geometry("1020x820")
        self.minsize(880, 640)

        self.cfg = load_config()
        self._events: queue.Queue = queue.Queue()
        self._link = RelayLink(self._emit)
        self._bridge = BridgeServer(self._link, self._emit)
        # 切帧器按协议换 —— 初始值只是个占位，_apply_config() 里会按配置重建
        self._codec: FrameCodec = RtuCodec()

        self._pending = threading.Event()      # 本次请求是否已收到响应
        self._pending_timer: threading.Timer | None = None
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._awaiting = 0                     # 期待响应的功能码，0 = 空闲

        self._build_ui()
        self._apply_config()
        self.after(80, self._drain_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ 界面搭建
    def _build_ui(self) -> None:
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")

        outer = ttk.Frame(self, padding=8)
        outer.pack(fill=tk.BOTH, expand=True)

        self._build_cloud_frame(outer)
        self._build_listen_frame(outer)
        self._build_rtu_frame(outer)

        notebook = ttk.Notebook(outer)
        notebook.pack(fill=tk.BOTH, expand=True, pady=(8, 4))
        self.raw_view = self._make_text_tab(notebook, "① 原始报文（十六进制）")
        self.rtu_view = self._make_text_tab(notebook, "② RTU 解析")
        self.log_view = self._make_text_tab(notebook, "③ 运行日志")

        self.log_view.tag_config("info", foreground="#1a1a1a")
        self.log_view.tag_config("ok", foreground="#0a7d28")
        self.log_view.tag_config("warn", foreground="#b06a00")
        self.log_view.tag_config("err", foreground="#c00000")
        self.raw_view.tag_config("tx", foreground="#0b4f9e")
        self.raw_view.tag_config("rx", foreground="#0a7d28")
        self.rtu_view.tag_config("tx", foreground="#0b4f9e")
        self.rtu_view.tag_config("rx", foreground="#0a7d28")
        self.rtu_view.tag_config("err", foreground="#c00000")

        bar = ttk.Frame(outer)
        bar.pack(fill=tk.X)
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bar, textvariable=self.status_var, anchor=tk.W).pack(side=tk.LEFT)
        self.counter_var = tk.StringVar(value="收 0 B / 发 0 B")
        ttk.Label(bar, textvariable=self.counter_var, anchor=tk.E).pack(side=tk.RIGHT)

        self._log("info", "本工具搬运的是原始字节，串口参数在 DTU 侧配置，这里一个都不填。")
        self._log("info", "现场是「DTU 透传 + RS485 从站」时，本机第三方软件要选 Modbus RTU over TCP，"
                          "不是 Modbus TCP。")
        self._log("info", "DL/T 645 没有 TCP 形态，只能以原始字节穿过云端 —— 电表后面接的是 645 时，"
                          "DTU 的「Modbus 转换」必须关掉。")

    def _build_cloud_frame(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(parent, text="① 云端接入（host + 端口 + 标识：IMEI 或源 IP）", padding=8)
        frame.pack(fill=tk.X)
        frame.columnconfigure(5, weight=1)

        ttk.Label(frame, text="云端地址").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.host_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.host_var, width=18).grid(row=0, column=1, sticky=tk.W)

        ttk.Label(frame, text="端口").grid(row=0, column=2, sticky=tk.W, padx=(12, 4))
        self.cloud_port_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.cloud_port_var, width=8).grid(row=0, column=3, sticky=tk.W)

        ttk.Label(frame, text="（默认 9001，云端的「本地开发机接入端口」）").grid(
            row=0, column=4, columnspan=2, sticky=tk.W, padx=(8, 0))

        ttk.Label(frame, text="设备标识").grid(row=1, column=0, sticky=tk.W, padx=(0, 4), pady=(6, 0))
        self.key_var = tk.StringVar()
        self.key_box = ttk.Combobox(frame, textvariable=self.key_var, width=24)
        self.key_box.grid(row=1, column=1, columnspan=2, sticky=tk.W, pady=(6, 0))
        ttk.Label(
            frame,
            text="IMEI 或源 IP；留空 / 填 * 表示绑定当前唯一在线设备",
        ).grid(row=1, column=3, columnspan=3, sticky=tk.W, padx=(8, 0), pady=(6, 0))

        self.notify_var = tk.BooleanVar()
        ttk.Checkbutton(
            frame, text="通知模式（云端会往数据流里插 NOTICE 控制行）", variable=self.notify_var
        ).grid(row=2, column=0, columnspan=3, sticky=tk.W, pady=(8, 0))

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=6, sticky=tk.W, pady=(8, 0))
        self.btn_connect = ttk.Button(buttons, text="连接并绑定", command=self.on_connect)
        self.btn_connect.pack(side=tk.LEFT)
        self.btn_disconnect = ttk.Button(buttons, text="断开", command=self.on_disconnect, state=tk.DISABLED)
        self.btn_disconnect.pack(side=tk.LEFT, padx=6)
        ttk.Button(buttons, text="查询在线设备", command=self.on_list_devices).pack(side=tk.LEFT, padx=6)

        self.cloud_state_var = tk.StringVar(value="状态：未连接")
        ttk.Label(frame, textvariable=self.cloud_state_var, foreground="#666666").grid(
            row=4, column=0, columnspan=6, sticky=tk.W, pady=(6, 0))

    def _build_listen_frame(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(
            parent, text="② 本机监听（可选：让 Modbus Poll / 组态软件连过来）", padding=8
        )
        frame.pack(fill=tk.X, pady=(8, 0))

        ttk.Label(frame, text="监听地址").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.listen_host_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.listen_host_var, width=14).grid(row=0, column=1, sticky=tk.W)

        ttk.Label(frame, text="端口").grid(row=0, column=2, sticky=tk.W, padx=(12, 4))
        self.listen_port_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.listen_port_var, width=8).grid(row=0, column=3, sticky=tk.W)

        self.btn_listen = ttk.Button(frame, text="启动监听", command=self.on_start_listen)
        self.btn_listen.grid(row=0, column=4, padx=(16, 0))
        self.btn_unlisten = ttk.Button(
            frame, text="停止监听", command=self.on_stop_listen, state=tk.DISABLED
        )
        self.btn_unlisten.grid(row=0, column=5, padx=(6, 0))

        self.listen_state_var = tk.StringVar(value="状态：未监听")
        ttk.Label(frame, textvariable=self.listen_state_var, foreground="#666666").grid(
            row=0, column=6, sticky=tk.W, padx=(16, 0))

    def _build_rtu_frame(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(
            parent,
            text="③ 协议主站（串口参数不用配 —— 波特率/校验位都在 DTU 侧）",
            padding=8,
        )
        frame.pack(fill=tk.X, pady=(8, 0))

        # 协议选择。两个协议共用「发送 / 轮询 / 超时」这一套，只换中间的参数区 ——
        # 因为对云端来说两者完全一样：都是往透传管道里塞字节、看设备回什么。
        picker = ttk.Frame(frame)
        picker.grid(row=0, column=0, sticky=tk.W)
        ttk.Label(picker, text="协议").pack(side=tk.LEFT, padx=(0, 4))
        self.protocol_var = tk.StringVar()
        self.protocol_box = ttk.Combobox(
            picker, textvariable=self.protocol_var, width=16, state="readonly",
            values=[label for _, label in PROTOCOLS],
        )
        self.protocol_box.pack(side=tk.LEFT)
        self.protocol_box.bind("<<ComboboxSelected>>", lambda _event: self._on_protocol_changed())
        ttk.Label(
            picker,
            text="（切协议会清掉「② 解析」里的残留帧同步，避免把 RTU 的半个帧尾巴喂给 645）",
            foreground="#666666",
        ).pack(side=tk.LEFT, padx=(8, 0))

        # 参数区：两个协议各一块，切换时整块换掉（grid_remove / grid）
        self.mb_pane = ttk.Frame(frame)
        self.mb_pane.grid(row=1, column=0, sticky=tk.EW, pady=(8, 0))
        self.d6_pane = ttk.Frame(frame)
        self.d6_pane.grid(row=1, column=0, sticky=tk.EW, pady=(8, 0))

        self._build_modbus_params(self.mb_pane)
        self._build_dlt645_params(self.d6_pane)

        row1 = ttk.Frame(frame)
        row1.grid(row=2, column=0, sticky=tk.W, pady=(8, 0))
        self.btn_send = ttk.Button(row1, text="发送一次", command=self.on_send_once, state=tk.DISABLED)
        self.btn_send.pack(side=tk.LEFT)
        self.poll_var = tk.BooleanVar()
        ttk.Checkbutton(
            row1, text="自动轮询", variable=self.poll_var, command=self._on_poll_toggle
        ).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(row1, text="间隔").pack(side=tk.LEFT, padx=(12, 4))
        self.interval_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.interval_var, width=8).pack(side=tk.LEFT)
        ttk.Label(row1, text="ms").pack(side=tk.LEFT, padx=(2, 0))
        ttk.Label(row1, text="超时").pack(side=tk.LEFT, padx=(12, 4))
        self.timeout_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.timeout_var, width=8).pack(side=tk.LEFT)
        ttk.Label(row1, text="ms").pack(side=tk.LEFT, padx=(2, 0))

        self.rtu_hint_var = tk.StringVar()
        ttk.Label(frame, textvariable=self.rtu_hint_var, foreground="#666666", wraplength=980,
                  justify=tk.LEFT).grid(row=3, column=0, sticky=tk.W, pady=(6, 0))

    def _build_modbus_params(self, frame: ttk.Frame) -> None:
        ttk.Label(frame, text="从站地址").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.unit_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.unit_var, width=6).grid(row=0, column=1, sticky=tk.W)

        ttk.Label(frame, text="功能码").grid(row=0, column=2, sticky=tk.W, padx=(12, 4))
        self.func_var = tk.StringVar()
        self.func_box = ttk.Combobox(
            frame, textvariable=self.func_var, width=20, state="readonly",
            values=[name for name, _ in FUNC_CHOICES],
        )
        self.func_box.grid(row=0, column=3, sticky=tk.W)
        self.func_box.bind("<<ComboboxSelected>>", lambda _event: self._on_func_changed())

        ttk.Label(frame, text="起始地址").grid(row=0, column=4, sticky=tk.W, padx=(12, 4))
        self.address_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.address_var, width=8).grid(row=0, column=5, sticky=tk.W)

        ttk.Label(frame, text="数量").grid(row=0, column=6, sticky=tk.W, padx=(12, 4))
        self.count_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.count_var, width=6).grid(row=0, column=7, sticky=tk.W)

        ttk.Label(frame, text="写值").grid(row=0, column=8, sticky=tk.W, padx=(12, 4))
        self.value_var = tk.StringVar()
        self.value_entry = ttk.Entry(frame, textvariable=self.value_var, width=22)
        self.value_entry.grid(row=0, column=9, sticky=tk.W)

    def _build_dlt645_params(self, frame: ttk.Frame) -> None:
        ttk.Label(frame, text="版本").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.dlt_version_var = tk.StringVar()
        self.dlt_version_box = ttk.Combobox(
            frame, textvariable=self.dlt_version_var, width=8, state="readonly",
            values=[f"DL/T 645-{v}" for v in d6.VERSIONS],
        )
        self.dlt_version_box.grid(row=0, column=1, sticky=tk.W)
        self.dlt_version_box.bind(
            "<<ComboboxSelected>>", lambda _event: self._on_dlt_version_changed())

        ttk.Label(frame, text="表号").grid(row=0, column=2, sticky=tk.W, padx=(12, 4))
        self.dlt_addr_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.dlt_addr_var, width=14).grid(row=0, column=3, sticky=tk.W)
        ttk.Label(frame, text="（12 位；填 1 = 000000000001）", foreground="#666666").grid(
            row=0, column=4, sticky=tk.W, padx=(4, 0))

        ttk.Label(frame, text="控制码").grid(row=1, column=0, sticky=tk.W, padx=(0, 4), pady=(6, 0))
        self.dlt_ctrl_var = tk.StringVar()
        # **故意不是 readonly**：各厂家固件对控制码的实现常有出入，预置项里没有的
        # 直接手填十六进制。这里不校验标准表，填什么发什么。
        self.dlt_ctrl_box = ttk.Combobox(frame, textvariable=self.dlt_ctrl_var, width=8,
                                         values=DLT_CTRL_CHOICES_2007)
        self.dlt_ctrl_box.grid(row=1, column=1, sticky=tk.W, pady=(6, 0))
        self.dlt_ctrl_box.bind("<<ComboboxSelected>>", lambda _event: self._on_dlt_ctrl_changed())

        ttk.Label(frame, text="数据标识").grid(row=1, column=2, sticky=tk.W, padx=(12, 4), pady=(6, 0))
        self.dlt_di_var = tk.StringVar()
        self.dlt_di_box = ttk.Combobox(frame, textvariable=self.dlt_di_var, width=28,
                                       values=DLT_DI_CHOICES_2007)
        self.dlt_di_box.grid(row=1, column=3, columnspan=2, sticky=tk.W, pady=(6, 0))

        ttk.Label(frame, text="数据域").grid(row=1, column=5, sticky=tk.W, padx=(12, 4), pady=(6, 0))
        self.dlt_data_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.dlt_data_var, width=26).grid(
            row=1, column=6, sticky=tk.W, pady=(6, 0))
        ttk.Label(frame, text="（十六进制，写数据 / 读后续数据用）", foreground="#666666").grid(
            row=1, column=7, sticky=tk.W, padx=(4, 0), pady=(6, 0))

    def _make_text_tab(self, notebook: ttk.Notebook, title: str) -> tk.Text:
        frame = ttk.Frame(notebook)
        notebook.add(frame, text=title)
        holder = ttk.Frame(frame)
        holder.pack(fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(holder)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        text = tk.Text(holder, wrap=tk.NONE, height=10, font=("Consolas", 9),
                       background="#fbfbfb", yscrollcommand=scroll.set)
        text.pack(fill=tk.BOTH, expand=True)
        scroll.config(command=text.yview)
        text.configure(state=tk.DISABLED)
        ttk.Button(frame, text="清空", command=lambda: self._clear(text)).pack(anchor=tk.E, pady=2)
        return text

    # ------------------------------------------------------------ 配置读写
    def _apply_config(self) -> None:
        cfg = self.cfg
        self.host_var.set(str(cfg["host"]))
        self.cloud_port_var.set(str(cfg["cloud_port"]))
        self.key_var.set(str(cfg["key"]))
        self.notify_var.set(bool(cfg["notify"]))
        self.listen_host_var.set(str(cfg["listen_host"]))
        self.listen_port_var.set(str(cfg["listen_port"]))
        self.unit_var.set(str(cfg["unit"]))
        self.func_var.set(NAME_BY_FUNC.get(int(cfg["func"]), FUNC_CHOICES[0][0]))
        self.address_var.set(str(cfg["address"]))
        self.count_var.set(str(cfg["count"]))
        self.value_var.set(str(cfg["value"]))
        self.dlt_version_var.set(f"DL/T 645-{cfg.get('dlt_version', d6.V2007)}")
        self.dlt_addr_var.set(str(cfg["dlt_addr"]))
        self.dlt_ctrl_var.set(str(cfg["dlt_ctrl"]))
        self.dlt_di_var.set(str(cfg["dlt_di"]))
        self.dlt_data_var.set(str(cfg["dlt_data"]))
        self.timeout_var.set(str(cfg["timeout_ms"]))
        self.interval_var.set(str(cfg["interval_ms"]))
        self.poll_var.set(bool(cfg["auto_poll"]))

        label = next((text for key, text in PROTOCOLS if key == cfg.get("protocol")),
                     PROTOCOLS[0][1])
        self.protocol_var.set(label)
        self._on_func_changed()
        self._on_protocol_changed(rebuild_codec=True)

    def _collect_config(self) -> dict:
        return {
            "host": self.host_var.get().strip(),
            "cloud_port": int(self.cloud_port_var.get().strip() or 9001),
            "key": self.key_var.get().strip(),
            "notify": bool(self.notify_var.get()),
            "listen_host": self.listen_host_var.get().strip() or "127.0.0.1",
            "listen_port": int(self.listen_port_var.get().strip() or 1502),
            "protocol": self._protocol_key(),
            "unit": parse_int(self.unit_var.get(), 1),
            "func": FUNC_BY_NAME.get(self.func_var.get(), mb.READ_HOLDING),
            "address": parse_int(self.address_var.get(), 0),
            "count": parse_int(self.count_var.get(), 1),
            "value": self.value_var.get().strip(),
            "dlt_version": self.dlt_version_var.get().replace("DL/T 645-", "").strip() or d6.V2007,
            "dlt_addr": self.dlt_addr_var.get().strip() or "1",
            "dlt_ctrl": self.dlt_ctrl_var.get().strip() or "0x11",
            "dlt_di": self.dlt_di_var.get().strip(),
            "dlt_data": self.dlt_data_var.get().strip(),
            "timeout_ms": parse_int(self.timeout_var.get(), 1000),
            "interval_ms": parse_int(self.interval_var.get(), 1000),
            "auto_poll": bool(self.poll_var.get()),
        }

    def _protocol_key(self) -> str:
        """下拉框的显示名 → 配置里的键。"""
        label = self.protocol_var.get()
        return next((key for key, text in PROTOCOLS if text == label), PROTOCOLS[0][0])

    def _on_protocol_changed(self, rebuild_codec: bool = False) -> None:
        """切协议：换参数区、换切帧器、清解析残留。

        **必须清残留**：``FrameCodec`` 里留着上一个协议的半个帧尾巴（RTU 的 3 字节
        尾巴喂给 645 切帧器就是垃圾），不清的话切过去头几帧会莫名其妙解析失败。
        """
        protocol = self._protocol_key()
        if protocol == "dlt645":
            self.mb_pane.grid_remove()
            self.d6_pane.grid()
            self._on_dlt_version_changed()
            self.rtu_hint_var.set(
                "DL/T 645：表号是电表铭牌上的 12 位通信地址（低位在前上线）；数据标识按版本填 "
                "4 字节（2007）/ 2 字节（1997）。控制码可以直接手填 —— 厂家自定义的照样发。"
            )
        else:
            self.d6_pane.grid_remove()
            self.mb_pane.grid()
            self._on_func_changed()
        if rebuild_codec:
            self._codec = CODECS[protocol](self._collect_config())
            self._codec.clear()

    def _on_dlt_version_changed(self) -> None:
        """切 2007 / 1997：换控制码与数据标识的预置项。手填的值一律不动。"""
        version = self.dlt_version_var.get().replace("DL/T 645-", "").strip()
        if version == d6.V1997:
            self.dlt_ctrl_box.configure(values=DLT_CTRL_CHOICES_1997)
            self.dlt_di_box.configure(values=DLT_DI_CHOICES_1997)
            hint = ("1997：数据标识是 2 字节，控制码读数据是 0x01。"
                    "本工具没有 1997 的数据项名称表 —— 命中的 DI 会把原始 BCD 摊出来，"
                    "但不会贴中文名（1997 的 DI 取值与 2007 不同，猜错不如不猜）。")
        else:
            self.dlt_ctrl_box.configure(values=DLT_CTRL_CHOICES_2007)
            self.dlt_di_box.configure(values=DLT_DI_CHOICES_2007)
            hint = ("2007：数据标识是 4 字节，控制码读数据是 0x11。"
                    "下拉框里是常用数据项；其余直接填十六进制。")
        if self._protocol_key() == "dlt645":
            self.rtu_hint_var.set(f"DL/T 645-{version}：{hint}")

    def _on_dlt_ctrl_changed(self) -> None:
        """切控制码：把「数据域该填什么」说清楚，不相关的框灰掉。"""
        if self._protocol_key() != "dlt645":
            return
        try:
            ctrl = parse_dlt_ctrl(self.dlt_ctrl_var.get())
        except ValueError:
            self.rtu_hint_var.set("控制码填十六进制，如 0x11；厂家自定义的也照发。")
            return
        base = ctrl & ~(d6.CTRL_FROM_SLAVE | d6.CTRL_ERROR | d6.CTRL_FOLLOW)
        uses_di = base in _DLT_DI_CTRLS
        self.dlt_di_box.configure(state=tk.NORMAL if uses_di else tk.DISABLED)
        if base in (0x13, 0x03):
            self.rtu_hint_var.set("读通信地址：数据域为空，表号填 AAAAAAAAAAAA 让电表用自己的地址应答。")
        elif base in (0x11, 0x01):
            self.rtu_hint_var.set("读数据：数据域就是数据标识（DI），数据域输入框不用填。")
        elif base in (0x12, 0x02):
            self.rtu_hint_var.set("读后续数据：数据域 = 数据标识 + 1 字节帧序号（从 0 开始）。"
                                  "帧序号填在「数据域」里。")
        elif base in (0x14, 0x04):
            self.rtu_hint_var.set("写数据：数据域 = 数据标识 + 数据。密码(4B) / 操作者代码(4B) "
                                  "按电表要求补在「数据域」里，本工具不替你加。")
        elif base == 0x08:
            self.rtu_hint_var.set("广播校时：数据域 = 秒 分 时 日 月 年，各 1 字节 BCD；"
                                  "表号用 999999999999，电表不应答。")
        else:
            self.rtu_hint_var.set("该控制码的数据域原样透传 —— 填什么发什么（十六进制）。")

    def _on_func_changed(self) -> None:
        """切功能码时给出「写值该填什么」的提示，并把不相关的输入框灰掉。"""
        func = FUNC_BY_NAME.get(self.func_var.get(), mb.READ_HOLDING)
        is_write = func in WRITE_FUNCS
        self.value_entry.configure(state=tk.NORMAL if is_write else tk.DISABLED)

        if func in (mb.READ_COILS, mb.READ_DISCRETE, mb.READ_HOLDING, mb.READ_INPUT):
            hint = "读类：数量 = 要读的寄存器/位个数（保持寄存器最多 125 个）"
        elif func == mb.WRITE_REGISTER:
            hint = "写单个寄存器：写值填 0~65535，支持 0x 前缀"
        elif func == mb.WRITE_REGISTERS:
            hint = "写多个寄存器：写值填逗号分隔，如 10,20,30；数量以写值个数为准"
        elif func == mb.WRITE_COIL:
            hint = "写单个线圈：写值填 ON / OFF（或 1 / 0）"
        else:
            hint = "写多个线圈：写值填逗号分隔的 0/1，如 1,0,1,1"
        self.rtu_hint_var.set(hint)

    # ------------------------------------------------------------ 日志/显示
    def _emit(self, level: str, text: str) -> None:
        """线程安全的事件入口：只入队，真正的界面动作在主线程做。"""
        self._events.put((level, text))

    def _post(self, callback, *args) -> None:
        """让后台线程把一个界面动作排回主线程。

        **不能直接用 ``widget.after()``** —— 那是 tkinter 里少数几个必须从主线程
        调用的方法：它会去注册一个 Tcl 命令，而非主线程调用时 Tcl 解释器直接抛
        ``RuntimeError: main thread is not in main loop``。这里的做法是走已有的
        事件队列（它本来就在主线程里被 ``_drain_events`` 消费），彻底绕开 Tcl。
        """
        self._events.put(("__call__", (callback, args)))

    def _drain_events(self) -> None:
        """主线程里把后台线程的事件落地。带 ``__`` 前后缀的是内部信号，不当日志。"""
        try:
            while True:
                level, payload = self._events.get_nowait()
                if level == "__connected__":
                    self._on_connected()
                elif level == "__connect_failed__":
                    self.btn_connect.configure(state=tk.NORMAL)
                elif level == "__link_closed__":
                    self._handle_link_closed()
                elif level == "__devices__":
                    self._show_devices(payload)
                elif level == "__call__":
                    callback, args = payload
                    callback(*args)
                else:
                    self._log(level, payload)
        except queue.Empty:
            pass
        self.after(80, self._drain_events)

    def _log(self, level: str, text: str) -> None:
        self._append(self.log_view, f"{now_stamp()}  {text}\n", level)

    @staticmethod
    def _clear(text: tk.Text) -> None:
        text.configure(state=tk.NORMAL)
        text.delete("1.0", tk.END)
        text.configure(state=tk.DISABLED)

    def _append(self, widget: tk.Text, text: str, tag: str = "") -> None:
        widget.configure(state=tk.NORMAL)
        widget.insert(tk.END, text, tag)
        # 只留最近 MAX_DISPLAY_LINES 行：Text 里堆几十万行会让界面直接卡住
        if int(widget.index("end-1c").split(".")[0]) > MAX_DISPLAY_LINES:
            widget.delete("1.0", f"{int(widget.index('end-1c').split('.')[0]) - MAX_DISPLAY_LINES}.0")
        widget.see(tk.END)
        widget.configure(state=tk.DISABLED)

    def _show_bytes(self, direction: str, data: bytes) -> None:
        """把一段字节摊成十六进制，双向都显示（这才看得出「我发的到底是什么」）。"""
        if not data:
            return
        arrow = "→ 发" if direction == "tx" else "← 收"
        shown, note = data[:MAX_CHUNK_BYTES], ""
        if len(data) > MAX_CHUNK_BYTES:
            note = f"  …（共 {len(data)} 字节，只显示前 {MAX_CHUNK_BYTES}）"
        self._append(
            self.raw_view,
            f"{now_stamp()}  {arrow}  {len(data)} 字节{note}\n{hexdump(shown)}\n",
            direction,
        )

    # ------------------------------------------------------------ 云端接入
    def on_connect(self) -> None:
        try:
            cfg = self._collect_config()
        except ValueError as exc:
            messagebox.showerror("参数不对", f"端口/地址等要填数字：{exc}")
            return

        key = cfg["key"] or "*"      # 留空 = 唯一在线设备，省得先去查标识
        self._log("info", f"正在连接云端 {cfg['host']}:{cfg['cloud_port']}，绑定标识 {key} …")
        self.btn_connect.configure(state=tk.DISABLED)

        def worker() -> None:
            try:
                self._link.connect(cfg["host"], cfg["cloud_port"], key, cfg["notify"])
            except (OSError, RuntimeError) as exc:
                self._emit("err", f"连接失败：{exc}")
                self._emit("__connect_failed__", "")
                return
            self._emit("ok", f"已绑定 {self._link.key}，开始透传"
                             f"（{'通知模式' if cfg['notify'] else '纯净模式'}）。")
            self._emit("__connected__", "")

        threading.Thread(target=worker, name="relay-connect", daemon=True).start()

    def _on_connected(self) -> None:
        self._link.add_sink(self._on_cloud_data)
        self.cloud_state_var.set(f"状态：已绑定 {self._link.key}")
        self.btn_disconnect.configure(state=tk.NORMAL)
        self.btn_send.configure(state=tk.NORMAL)

    def on_disconnect(self) -> None:
        self._stop_poll()
        self._bridge.stop()
        self._link.close()
        self._after_disconnect()

    def _handle_link_closed(self) -> None:
        """云端连接断了（对方关闭 / 网络故障）—— 把界面收回未连接态。

        没有这一步的话，链路已经死了但按钮还是「已连接」，用户点发送只会得到
        一句又一句的失败，还以为是设备的问题。
        """
        self._stop_poll()
        self._bridge.stop()
        self._after_disconnect()

    def _after_disconnect(self) -> None:
        self.cloud_state_var.set("状态：未连接")
        self.listen_state_var.set("状态：未监听")
        self.btn_connect.configure(state=tk.NORMAL)
        self.btn_disconnect.configure(state=tk.DISABLED)
        self.btn_unlisten.configure(state=tk.DISABLED)
        self.btn_listen.configure(state=tk.NORMAL)
        self.btn_send.configure(state=tk.DISABLED)

    def on_list_devices(self) -> None:
        try:
            host = self.host_var.get().strip()
            port = int(self.cloud_port_var.get().strip() or 9001)
        except ValueError:
            messagebox.showerror("参数不对", "端口要填数字")
            return

        def worker() -> None:
            try:
                devices = RelayLink.list_devices(host, port)
            except (OSError, RuntimeError, ValueError) as exc:
                self._emit("err", f"查询在线设备失败：{exc}")
                return
            self._events.put(("__devices__", devices))

        self._log("info", f"正在查询 {host}:{port} 的在线设备 …")
        threading.Thread(target=worker, name="relay-list", daemon=True).start()

    def _show_devices(self, devices: list) -> None:
        if not devices:
            self._log("warn", "云端当前没有 DTU 在线。检查 DTU 是否已连上云端的 DTU 接入端口。")
            return

        keys = [item[0] for item in devices]
        self.key_box.configure(values=keys)
        self._log("ok", f"在线 {len(devices)} 台设备，双击下面任意一行即可填入标识：")

        top = tk.Toplevel(self)
        top.title("在线设备")
        top.geometry("620x300")
        top.transient(self)
        columns = ("key", "ip", "since", "bound")
        tree = ttk.Treeview(top, columns=columns, show="headings", height=10)
        for column, title, width in (
            ("key", "设备标识（IMEI / IP）", 240),
            ("ip", "接入 IP", 140),
            ("since", "上线时间", 150),
            ("bound", "已配对", 70),
        ):
            tree.heading(column, text=title)
            tree.column(column, width=width, anchor=tk.W)
        for key, ip, since, bound in devices:
            tree.insert("", tk.END, values=(key, ip, datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M:%S"),
                                            "是" if bound else "否"))
        tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        def pick(_event: tk.Event) -> None:
            selection = tree.selection()
            if selection:
                self.key_var.set(tree.item(selection[0], "values")[0])
                top.destroy()

        tree.bind("<Double-1>", pick)
        ttk.Label(top, text="双击填入「设备标识」；填好后点「连接并绑定」", foreground="#666666").pack(
            pady=(0, 8))

    # ------------------------------------------------------------ 本机监听
    def on_start_listen(self) -> None:
        if not self._link.connected:
            messagebox.showwarning("先连云端", "本机监听是把字节桥到云端那条连接上，先点「连接并绑定」。")
            return
        try:
            host = self.listen_host_var.get().strip() or "127.0.0.1"
            port = int(self.listen_port_var.get().strip() or 1502)
        except ValueError:
            messagebox.showerror("参数不对", "监听端口要填数字")
            return
        try:
            self._bridge.start(host, port)
        except OSError as exc:
            messagebox.showerror("监听失败", f"{host}:{port} 起不来：{exc}\n换个端口试试（1502 常被占用）。")
            return
        self._log("ok", f"已在本机 {host}:{port} 监听，把调试软件连到这里即可。")
        self.listen_state_var.set(f"状态：监听 {host}:{port}")
        self.btn_listen.configure(state=tk.DISABLED)
        self.btn_unlisten.configure(state=tk.NORMAL)

    def on_stop_listen(self) -> None:
        self._bridge.stop()
        self._log("warn", "已停止本机监听。")
        self.listen_state_var.set("状态：未监听")
        self.btn_listen.configure(state=tk.NORMAL)
        self.btn_unlisten.configure(state=tk.DISABLED)

    # ------------------------------------------------------------ 收发
    def _on_cloud_data(self, data: bytes) -> None:
        """云端读线程回调 —— 这里是**非主线程**，界面动作一律排回主线程。"""
        self._post(self._on_cloud_data_main, data)

    def _on_cloud_data_main(self, data: bytes) -> None:
        self._show_bytes("rx", data)
        for direction, frame in self._codec.feed("rx", data):
            self._on_frame(direction, frame)
        self._bump_counters(rx=len(data))

    def on_send_once(self) -> None:
        if not self._link.connected:
            messagebox.showwarning("未连接", "先点「连接并绑定」。")
            return
        try:
            frame = self._current_request()
        except (ValueError, TypeError) as exc:
            messagebox.showerror("参数不对", f"构造请求帧失败：{exc}")
            return
        self._send_frame(frame)

    def _current_request(self) -> bytes:
        """按界面上当前协议与参数构造一条请求帧。"""
        cfg = self._collect_config()
        if cfg["protocol"] == "dlt645":
            return build_dlt645_request(cfg)
        return build_request(cfg["func"], cfg["unit"], cfg["address"], cfg["count"], cfg["value"])

    def _send_frame(self, frame: bytes) -> bool:
        try:
            self._link.send(frame)
        except (OSError, RuntimeError) as exc:
            self._log("err", f"发送失败：{exc}")
            return False
        self._show_bytes("tx", frame)
        for direction, done in self._codec.feed("tx", frame):
            self._on_frame(direction, done)
        self._bump_counters(tx=len(frame))
        self._arm_timeout()
        return True

    def _arm_timeout(self) -> None:
        """在**主线程**重新武装「没收到响应」的提示计时器。

        两个线程都会调它（界面按钮在主线程，自动轮询经 after 排回主线程），
        所以 cancel + 重建这段不需要额外加锁。
        """
        self._pending.clear()
        if self._pending_timer is not None:
            self._pending_timer.cancel()
        timeout = max(parse_int(self.timeout_var.get(), 1000), 50) / 1000.0
        self._pending_timer = threading.Timer(timeout, self._on_timeout)
        self._pending_timer.daemon = True
        self._pending_timer.start()

    def _on_timeout(self) -> None:
        """计时器线程：没收到响应就说清最可能的原因，而不是只说「超时」。"""
        if self._pending.is_set():
            return
        if self._poll_thread is not None and not self._poll_stop.is_set():
            return          # 轮询在跑，偶发一次超时不刷屏
        self._emit(
            "warn",
            "没收到响应。逐项核对：① DTU 侧的心跳包必须关掉（它每隔几秒往链路里插一个字节，"
            "会打断帧同步）；② 后面接 645 电表时，DTU 的「Modbus 转换」必须关掉（645 帧头 0x68 "
            "不是合法 MBAP 头，会被整个丢弃）；③ 本机第三方软件要选 Modbus RTU over TCP 而不是 "
            "Modbus TCP；④ 从站地址 / 寄存器地址 / 表号 / 数据标识是否正确。",
        )

    def _on_frame(self, direction: str, frame: bytes) -> None:
        arrow = "→ 发" if direction == "tx" else "← 收"
        text = self._codec.describe(direction, frame)
        tag = direction if "⚠" not in text else "err"
        self._append(self.rtu_view, f"{now_stamp()}  {arrow}  {text}\n", tag)
        if direction == "rx":
            self._pending.set()
            if self._pending_timer is not None:
                self._pending_timer.cancel()

    def _bump_counters(self, rx: int = 0, tx: int = 0) -> None:
        self._rx_total = getattr(self, "_rx_total", 0) + rx
        self._tx_total = getattr(self, "_tx_total", 0) + tx
        self.counter_var.set(f"收 {self._rx_total} B / 发 {self._tx_total} B")

    # ------------------------------------------------------------ 自动轮询
    def _on_poll_toggle(self) -> None:
        if self.poll_var.get():
            self._start_poll()
        else:
            self._stop_poll()

    def _start_poll(self) -> None:
        if not self._link.connected:
            messagebox.showwarning("未连接", "先点「连接并绑定」。")
            self.poll_var.set(False)
            return
        # 请求帧在主线程构造好再交给轮询线程 —— Tk 变量不属于线程安全对象，
        # 轮询线程每轮去读界面值是不该做的事。
        try:
            frame = self._current_request()
        except (ValueError, TypeError) as exc:
            messagebox.showerror("参数不对", f"构造请求帧失败：{exc}")
            self.poll_var.set(False)
            return

        interval = max(parse_int(self.interval_var.get(), 1000), 50) / 1000.0
        timeout = max(parse_int(self.timeout_var.get(), 1000), 50) / 1000.0
        self._poll_stop.clear()
        worker = threading.Thread(
            target=self._poll_loop, args=(frame, interval, timeout), name="rtu-poll", daemon=True
        )
        self._poll_thread = worker
        worker.start()
        self._log("ok", f"开始自动轮询，间隔 {int(interval * 1000)} ms。")

    def _stop_poll(self) -> None:
        worker = self._poll_thread
        if worker is None:
            return
        self._poll_stop.set()
        # 轮询线程此刻多半正卡在「等响应」上，最多等一个超时周期就会退出
        worker.join(timeout=5.0)
        if not worker.is_alive():
            self._poll_thread = None
        self.poll_var.set(False)
        self._log("warn", "已停止自动轮询。")

    def _poll_loop(self, frame: bytes, interval: float, timeout: float) -> None:
        """自动轮询线程。``timeout`` 在启动时定死，不在循环里读界面 —— 轮询跑起来
        之后用户改超时值只影响下一次启动，避免每轮都去碰 Tk 变量。"""
        while not self._poll_stop.is_set():
            if not self._link.connected:
                self._emit("warn", "云端已断开，自动轮询停止。")
                break
            try:
                self._link.send(frame)
            except (OSError, RuntimeError) as exc:
                self._emit("err", f"轮询发送失败：{exc}")
                break
            self._post(self._send_frame_display, frame)

            # 等到响应或超时。用 Event 而不是死等一个间隔：有响应就立刻进下一轮，
            # 界面上的数值刷新也更跟手。
            self._pending.wait(timeout)
            self._poll_stop.wait(interval)
        self._post(self._after_poll_stop)

    def _send_frame_display(self, frame: bytes) -> None:
        """轮询线程发完一帧后，把「显示 + 切帧 + 计时器」补在主线程做。"""
        self._show_bytes("tx", frame)
        for direction, done in self._codec.feed("tx", frame):
            self._on_frame(direction, done)
        self._bump_counters(tx=len(frame))
        self._arm_timeout()

    def _after_poll_stop(self) -> None:
        self._poll_thread = None
        self.poll_var.set(False)

    # ------------------------------------------------------------ 退出
    def _on_close(self) -> None:
        try:
            save_config(self._collect_config())
        except (ValueError, TypeError):
            save_config(dict(DEFAULT_CONFIG))
        self._stop_poll()
        self._bridge.stop()
        self._link.close(silent=True)
        self.destroy()


# --------------------------------------------------------------------------- #
def main() -> int:
    harden_stdio()
    try:
        app = App()
    except tk.TclError as exc:
        print(f"打不开图形界面：{exc}", file=sys.stderr)
        print("（无桌面/无 DISPLAY 的环境请改用 tools/local_client.py）", file=sys.stderr)
        return 1
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
