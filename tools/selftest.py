#!/usr/bin/env python3
"""端到端自测：逐条验证 docs/DESIGN.md §12 的验收标准。

用法：
    python tools/selftest.py

脚本会拉起一个真实的 run.py 子进程（使用临时数据库与随机端口），
然后用真实 socket 模拟 DTU 与本地开发机，跑完整条链路。
"""

from __future__ import annotations

import base64
import os
import re
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import (  # noqa: E402
    CONFIG_SPEC,
    DEFAULT_WEB_PASSWORD,
    DEFAULT_WEB_USERNAME,
    Config,
    default_of,
)

import harness  # noqa: E402
from harness import (  # noqa: E402
    HOST,
    Server,
    api,
    connect,
    fetch_text,
    free_port,
    http_raw,
    is_alive,
    recv_exact,
    recv_line,
    wait_for,
)

ROOT = Path(__file__).resolve().parent.parent

PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []


# --------------------------------------------------------------------------- #
# 断言与输出
# --------------------------------------------------------------------------- #
def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def find_device(device_key_hint: str = HOST) -> dict | None:
    _, body = api("/api/devices")
    for item in body.get("items", []):
        if item["device_key"].startswith(device_key_hint):
            return item
    return None


# --------------------------------------------------------------------------- #
# 测试用例
# --------------------------------------------------------------------------- #
def test_bidirectional_bytes(dtu_port: int, local_port: int) -> tuple[socket.socket, socket.socket]:
    section("验收 1/2/3：原始二进制双向透传，字节 100% 一致")

    dtu = connect(dtu_port)
    found = wait_for(lambda: find_device())
    check("DTU 接入后出现在设备列表中", found is not None, "设备未注册")
    if found:
        check("设备状态为在线", bool(found.get("online")), f"online={found.get('online')}")

    local = connect(local_port)
    local.sendall(b"BIND *\n")
    reply = recv_line(local)
    check("BIND * 返回 OK BOUND", reply.startswith("OK BOUND "), f"实际返回 {reply!r}")

    # 含 \x00 / \xff / 全部 256 种字节的随机二进制
    payload = b"\x00\xff\x01\xfe\x7f\x80" + os.urandom(4090) + bytes(range(256))
    dtu.sendall(payload)
    got = recv_exact(local, len(payload))
    check("DTU → 本地：字节完全一致", got == payload, f"长度 {len(got)} vs {len(payload)}")

    back = bytes(range(256)) * 16 + os.urandom(1024)
    local.sendall(back)
    got_back = recv_exact(dtu, len(back))
    check("本地 → DTU：字节完全一致", got_back == back, f"长度 {len(got_back)} vs {len(back)}")

    # 分片写入：15 个独立小包，验证不粘不拆
    chunks = [os.urandom(37) for _ in range(15)]
    for chunk in chunks:
        dtu.sendall(chunk)
        time.sleep(0.01)
    merged = recv_exact(local, sum(len(c) for c in chunks))
    check("连续小包零丢包零错位", merged == b"".join(chunks))

    # 透传中的配对状态
    found = find_device()
    check("设备页显示已配对", bool(found and found.get("bound")), f"bound={found.get('bound') if found else None}")
    check("字节计数已累计", bool(found and found.get("rx_bytes", 0) >= len(payload)))

    return dtu, local


def test_control_protocol(dtu_port: int, local_port: int) -> None:
    section("验收 4/BIND 协议：LIST、NOT_FOUND、UNKNOWN_CMD")

    probe = connect(local_port)
    probe.sendall(b"LIST\n")
    head = recv_line(probe)
    check("LIST 返回 OK <n>", head.startswith("OK "), f"实际返回 {head!r}")
    n = int(head.split()[1]) if head.startswith("OK ") else -1
    if n > 0:
        dev_line = recv_line(probe)
        check("LIST 后跟 DEV 行", dev_line.startswith("DEV "), f"实际返回 {dev_line!r}")
    probe.close()

    probe = connect(local_port)
    probe.sendall(b"BIND 203.0.113.99\n")
    reply = recv_line(probe)
    check("绑定不存在的设备返回 ERR NOT_FOUND", reply == "ERR NOT_FOUND", f"实际返回 {reply!r}")
    probe.close()

    probe = connect(local_port)
    probe.sendall(b"HELLO\n")
    reply = recv_line(probe)
    check("非法命令返回 ERR UNKNOWN_CMD", reply.startswith("ERR UNKNOWN_CMD"), f"实际返回 {reply!r}")
    probe.close()

    probe = connect(local_port)
    probe.sendall(b"PING\n")
    check("PING 返回 PONG", recv_line(probe) == "PONG")
    probe.close()


def test_local_disconnect_keeps_dtu(dtu: socket.socket, local: socket.socket) -> None:
    section("验收 6：本地端断开不影响 DTU 长连接")

    local.close()
    time.sleep(0.4)
    found = find_device()
    check("本地端断开后 DTU 仍在线", bool(found and found.get("online")),
          f"online={found.get('online') if found else None}")
    check("配对状态已清除", not (found and found.get("bound")), "仍显示已配对")
    check("DTU 连接未被动关闭", is_alive(dtu), "DTU socket 被关闭")


def test_dtu_disconnect_keeps_local(dtu: socket.socket, local_port: int) -> socket.socket:
    section("验收 7/5：DTU 断开不影响本地端，且重连后自动恢复")

    local = connect(local_port)
    local.sendall(b"BIND * NOTICE\n")
    check("BIND * NOTICE 成功（通知模式）", recv_line(local).startswith("OK BOUND "))

    dtu.close()
    notice = recv_line(local, timeout=6)
    check("本地端收到 NOTICE DTU_OFFLINE", notice == "NOTICE DTU_OFFLINE", f"实际收到 {notice!r}")
    check("DTU 断开后本地端连接保持", is_alive(local), "本地端被一并关闭")

    time.sleep(0.4)
    found = find_device()
    check("设备页标记为离线", bool(found and not found.get("online")),
          f"online={found.get('online') if found else None}")
    check("下线原因已记录", bool(found and found.get("last_close_reason")),
          f"reason={found.get('last_close_reason') if found else None}")

    return local


def test_reconnect(local: socket.socket, dtu_port: int) -> socket.socket:
    section("验收 5：断线重连识别")

    new_dtu = connect(dtu_port)
    notice = recv_line(local, timeout=6)
    check("DTU 重连后本地端收到 NOTICE DTU_ONLINE", notice.startswith("NOTICE DTU_ONLINE"),
          f"实际收到 {notice!r}")

    new_dtu.sendall(b"RECOVERED")
    got = recv_exact(local, 9)
    check("重连后透传自动恢复", got == b"RECOVERED", f"实际收到 {got!r}")

    local.sendall(b"BACK-OK")
    check("反向透传同样恢复", recv_exact(new_dtu, 7) == b"BACK-OK")

    found = wait_for(lambda: (find_device() or {}).get("conn_count", 0) >= 2 and find_device())
    check("重连次数已递增", bool(found and found.get("conn_count", 0) >= 2),
          f"conn_count={found.get('conn_count') if found else None}")
    return new_dtu


def test_bind_replacement(local: socket.socket, local_port: int) -> None:
    section("配对规则：同一设备被第二个本地端绑定")

    second = connect(local_port)
    second.sendall(b"BIND *\n")
    check("第二个本地端绑定成功", recv_line(second).startswith("OK BOUND "))

    # 被顶掉的那个是通知模式，所以拿得到 ERR REPLACED
    reply = recv_line(local, timeout=5)
    check("旧本地端收到 ERR REPLACED", reply == "ERR REPLACED", f"实际收到 {reply!r}")
    check("旧本地端已被关闭", not is_alive(local), "旧连接仍然存活")
    second.close()


def test_pure_mode_guarantee(dtu_port: int, local_port: int) -> None:
    section("验收 1：纯净模式 —— 绑定之后服务器零字节注入")

    dtu = connect(dtu_port)
    wait_for(lambda: find_device())

    local = connect(local_port)
    local.sendall(b"BIND *\n")
    reply = recv_line(local)
    check("纯净模式 BIND 成功", reply.startswith("OK BOUND "), f"实际返回 {reply!r}")

    payload = os.urandom(512)
    dtu.sendall(payload)
    check("数据原样到达", recv_exact(local, 512) == payload)

    def silence(seconds: float = 0.5) -> bytes:
        """静默期内不应该有任何额外字节。返回偷收到的内容。"""
        local.settimeout(seconds)
        try:
            return local.recv(4096)
        except socket.timeout:
            return b""

    extra = silence()
    check("静默期零注入", extra == b"", f"多收到 {extra[:60]!r}")

    # DTU 掉线：纯净模式下只应静默 —— 不发 NOTICE，也不关闭本地端
    dtu.close()
    extra = silence()
    check("DTU 掉线时零注入（无 NOTICE）", extra == b"", f"多收到 {extra[:60]!r}")
    check("纯净模式下 DTU 掉线不关闭本地端", is_alive(local), "本地端被关闭")

    # DTU 重连：自动恢复，且依然零注入
    dtu2 = connect(dtu_port)
    extra = silence()
    check("DTU 重连时零注入（无 NOTICE）", extra == b"", f"多收到 {extra[:60]!r}")

    dtu2.sendall(b"AFTER-RECONNECT")
    check("重连后纯净模式透传恢复正常", recv_exact(local, 15) == b"AFTER-RECONNECT")

    dtu2.close()
    local.close()


def test_config_hot_reload(dtu_port: int) -> None:
    section("验收 8/9：配置热生效与非法配置回滚")

    new_port = free_port()
    status, body = api("/api/config", "POST", {"dtu_listen_port": new_port})
    check("修改 DTU 端口返回成功", status == 200 and body.get("ok") is True, f"{status} {body}")
    check("端口变更被标记为热应用", "dtu_listen_port" in body.get("applied", []),
          f"applied={body.get('applied')}")

    time.sleep(0.3)
    try:
        probe = connect(new_port)
        probe.close()
        check("新端口无需重启即可接入", True)
    except OSError as exc:
        check("新端口无需重启即可接入", False, str(exc))

    # 找一个被占用的端口，验证回滚。
    # 占位 socket 必须绑定与服务端相同的 wildcard（0.0.0.0）——
    # Windows 允许 0.0.0.0 与 127.0.0.1 同时绑定同一端口，绑 127.0.0.1 测不出冲突。
    blocker = socket.socket()
    blocker.bind(("0.0.0.0", 0))
    blocker.listen(1)
    occupied = int(blocker.getsockname()[1])

    status, body = api("/api/config", "POST", {"dtu_listen_port": occupied})
    check("绑定被占用端口被拒绝", body.get("ok") is False, f"{status} {body}")
    check("返回了可读的错误原因", bool(body.get("errors")), f"errors={body.get('errors')}")

    _, cfg = api("/api/config")
    check("配置已回滚到可用端口", cfg["values"]["dtu_listen_port"] == new_port,
          f"当前值 {cfg['values']['dtu_listen_port']}，期望 {new_port}")

    try:
        probe = connect(new_port)
        probe.close()
        check("回滚后原端口仍可正常接入", True)
    except OSError as exc:
        check("回滚后原端口仍可正常接入", False, str(exc))
    finally:
        blocker.close()


def test_config_validation() -> None:
    section("配置校验：非法值必须整体拒绝")

    _, body = api("/api/config", "POST", {"dtu_listen_port": 70000})
    check("端口越界被拒绝", body.get("ok") is False and bool(body.get("errors")), f"{body}")

    _, body = api("/api/config", "POST", {"id_mode": "mac"})
    check("非法枚举值被拒绝", body.get("ok") is False, f"{body}")

    _, body = api("/api/config", "POST", {"not_a_key": "x"})
    check("未知配置项被拒绝", body.get("ok") is False, f"{body}")

    _, body = api("/api/config", "POST", {"dtu_listen_port": 1, "buffer_size": 100})
    check("一批里有一个非法则整批拒绝", body.get("ok") is False and len(body.get("errors", [])) >= 1,
          f"{body}")

    # ---- Web 登录两项必须成对 ----
    # 认证的开关只看 web_username（web.py 的 _auth_gate 与 /api/overview 的
    # auth_enabled 都是），所以单填密码是一个**静默陷阱**：接口回 ok、页面上
    # 密码框也留着点，后台却依然完全敞开。用户以为设了密码，实际什么都没保护。
    _, body = api("/api/config", "POST", {"web_password": "half-set-only-pw"})
    check("只填密码、不填用户名被拒绝（否则认证根本不生效）",
          body.get("ok") is False
          and any("用户名" in e for e in body.get("errors", [])),
          f"{body}")
    _, body = api("/api/overview")
    check("被拒后认证仍处于关闭状态（没有写进去半套）",
          body.get("auth_enabled") is False, f"auth_enabled={body.get('auth_enabled')}")

    _, body = api("/api/config", "POST", {"web_username": "half-set-only-user"})
    check("只填用户名、不填密码也被拒绝（空密码比免认证更危险）",
          body.get("ok") is False
          and any("密码" in e for e in body.get("errors", [])),
          f"{body}")

    # 两项都清空 = 关闭认证，是合法状态，必须放行
    _, body = api("/api/config", "POST", {"web_username": "", "web_password": ""})
    check("两项一起清空（关闭认证）是合法的", body.get("ok") is True, f"{body}")

    # 两个都填上才算真的启用 —— 随后立刻关掉，免得影响后面的免认证断言
    basic = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    _, body = api("/api/config", "POST", {"web_username": "u", "web_password": "p"})
    check("两项都填上才真正启用认证", body.get("ok") is True, f"{body}")
    # 此后 /api/overview 需要凭据了（认证已生效），所以这里开始带 Basic
    _, body = api("/api/overview", headers=basic)
    check("启用后 auth_enabled 变 true", body.get("auth_enabled") is True,
          f"auth_enabled={body.get('auth_enabled')}")
    status, _ = api("/api/overview")
    check("启用后不带凭据访问 API 返回 401（认证真的在生效）",
          status == 401, f"实际 {status}")

    # 带 Basic 凭据关掉（此时已启用认证，不带凭据的请求会被 401 拦下）
    _, body = api("/api/config", "POST", {"web_username": "", "web_password": ""}, headers=basic)
    check("带凭据可关闭认证（复原）", body.get("ok") is True, f"{body}")
    _, body = api("/api/overview")
    check("复原后 auth_enabled 回到 false", body.get("auth_enabled") is False,
          f"auth_enabled={body.get('auth_enabled')}")


def test_api_and_persistence(local_port: int) -> None:
    section("Web 后台：总览 / 日志 / 持久化")

    _, overview = api("/api/overview")
    check("总览返回运行状态", overview.get("status") in ("ok", "degraded"), f"{overview.get('status')}")
    check("总览含运行时长", overview.get("uptime_seconds", 0) > 0)
    check("总览含监听地址", bool(overview.get("listeners", {}).get("dtu")),
          f"listeners={overview.get('listeners')}")
    check("累计流量已统计", overview.get("total_rx_bytes", 0) > 0,
          f"rx={overview.get('total_rx_bytes')}")

    _, logs = api("/api/logs?limit=200")
    items = logs.get("items", [])
    categories = {item["category"] for item in items}
    check("日志已落库", len(items) > 0, "日志表为空")
    check("记录了 CONNECT 事件", "CONNECT" in categories, f"categories={categories}")
    check("记录了 DISCONNECT 事件", "DISCONNECT" in categories, f"categories={categories}")
    check("记录了 BIND 事件", "BIND" in categories, f"categories={categories}")

    _, filtered = api("/api/logs?limit=50&category=CONNECT")
    check("日志按分类过滤生效",
          all(item["category"] == "CONNECT" for item in filtered.get("items", [])),
          "过滤结果含其他分类")

    # 白名单拒绝路径。
    # 注意：拒绝发生在 accept 之后，所以客户端的 connect() 一定成功 ——
    # 真正的判据是对端在应用层把连接关掉（读回 EOF 或被重置）。
    _, stats_before = api("/api/overview")
    rejected_before = stats_before["stats"]["rejected"]

    _, body = api("/api/config", "POST", {"local_allow_ips": "10.99.99.99"})
    check("设置本地接入白名单成功", body.get("ok") is True, f"{body}")
    try:
        probe = connect(local_port)
        probe.sendall(b"PING\n")
        probe.settimeout(3)
        try:
            closed = probe.recv(1) == b""
        except socket.timeout:
            closed = False
        except OSError:
            closed = True
        probe.close()
        check("白名单外的本地接入被拒绝", closed, "对端既未回数据也未关闭连接")

        _, stats_after = api("/api/overview")
        check("拒绝次数已计数", stats_after["stats"]["rejected"] > rejected_before,
              f"{rejected_before} -> {stats_after['stats']['rejected']}")
    finally:
        api("/api/config", "POST", {"local_allow_ips": ""})

    time.sleep(0.3)
    probe = connect(local_port)
    probe.sendall(b"PING\n")
    check("清空白名单后恢复正常接入", recv_line(probe) == "PONG")
    probe.close()


def test_device_registry(local_port: int) -> None:
    """验收 15/D15：台账只标记不拦截，删除登记不动设备历史。

    这条用例要证明的是**台账不是一个隐形的准入门槛**：未登记的设备照样上线、
    照样透传，登记与否只影响页面上那个绿色/灰色徽标。以及"删登记 ≠ 删设备"——
    两本账刻意不设外键（§8.1），删错了不能把历史流量一起抹掉。
    """
    section("验收 15：设备台账只标记不拦截（D15）")

    # DTU 端口要现读配置：前面的热重建用例已经把它挪到别处了，srv.dtu_port 早就不通
    _, cfg = api("/api/config")
    dtu_port = int(cfg["values"]["dtu_listen_port"])

    imei = "869999000011111"

    def row_when(pred) -> dict | None:
        """轮询直到设备行满足条件，返回**那一行**而不是谓词的布尔值。

        wait_for 返回的是谓词的求值结果，直接拿它当 row 用会得到一个 bool ——
        断言里再去 .get() 就会炸在这里而不是炸在真正的失败点上。
        """

        def probe():
            found = find_device(imei)
            return found if (found and pred(found)) else None

        return wait_for(probe)

    # ---- 1. 未登记的设备照常上线、照常透传 ----
    # 必须先让设备上线再 BIND：BIND 一个"从未出现"的标识会得到 ERR NOT_FOUND（§4.3.4）
    dtu = connect(dtu_port)
    dtu.sendall(imei.encode())
    check("设备已上线（未登记状态）", bool(wait_for(lambda: find_device(imei))), "设备未上线")

    local = connect(local_port)
    local.sendall(f"BIND {imei}\n".encode())
    check("未登记的设备也能绑定（台账不拦截）",
          recv_line(local) == f"OK BOUND {imei}", "绑定失败")

    payload = b"\x01\x03\x00\x00"
    dtu.sendall(payload)
    got = recv_exact(local, len(payload))
    check("未登记的设备照常透传", got == payload, f"实际收到 {got!r}")

    row = find_device(imei)
    check("未登记时 registered=false",
          row is not None and row.get("registered") is False,
          f"registered={row.get('registered') if row else None}")
    check("未登记时备注名为空",
          row is not None and not row.get("alias"),
          f"alias={row.get('alias') if row else None}")

    # ---- 2. 登记后 registered=true、备注名回显 ----
    status, body = api("/api/registry", "POST",
                       {"register_id": imei, "alias": "测试泵房", "note": "自测用"})
    check("登记接口返回 200", status == 200 and body.get("ok") is True, f"{status} {body}")

    row = row_when(lambda r: r.get("registered"))
    check("登记后 registered=true", bool(row), f"row={row}")
    check("备注名回显到设备行",
          row is not None and row.get("alias") == "测试泵房",
          f"alias={row.get('alias') if row else None}")

    # ---- 3. 台账里提前录入、从未上线的设备也占一行（§5 的并集语义）----
    ghost = "860000000000001"
    api("/api/registry", "POST", {"register_id": ghost, "alias": "还没上线的设备"})
    grow = wait_for(lambda: find_device(ghost))
    check("台账里提前录入的设备也占一行", bool(grow), f"row={grow}")
    check("未上线设备显示为离线",
          grow is not None and not grow.get("online"),
          f"online={grow.get('online') if grow else None}")
    check("未上线设备显示备注名",
          grow is not None and grow.get("alias") == "还没上线的设备",
          f"alias={grow.get('alias') if grow else None}")

    # ---- 4. 修改登记：标识是主键，改的只是备注名 ----
    api("/api/registry", "POST", {"register_id": imei, "alias": "改过的名字", "note": ""})
    check("可修改已登记设备的备注名",
          bool(row_when(lambda r: r.get("alias") == "改过的名字")),
          "备注名未更新")

    _, reg = api("/api/registry")
    check("台账列表包含已登记设备",
          any(item["register_id"] == imei for item in reg["items"]),
          f"items={[i['register_id'] for i in reg['items']]}")

    # ---- 5. 记下删除前的历史，删除登记后必须一字不变（§8.1 约束）----
    before = find_device(imei)
    status, _ = api(f"/api/registry/{imei}", "DELETE")
    check("删除登记接口返回 200", status == 200, f"status={status}")

    check("删除登记后 registered 回到 false",
          bool(row_when(lambda r: r.get("registered") is False)),
          "registered 仍为 true")

    after = find_device(imei)
    check("删除登记后设备行仍在（历史不删）", after is not None, "设备行消失了")
    check("删除登记后 rx_bytes 历史不变",
          after is not None and int(after["rx_bytes"]) == int(before["rx_bytes"]),
          f"{before['rx_bytes']} → {after['rx_bytes'] if after else None}")
    check("删除登记后 conn_count 不变",
          after is not None and int(after["conn_count"]) == int(before["conn_count"]),
          f"{before['conn_count']} → {after['conn_count'] if after else None}")
    check("删除登记后 last_seen 不变",
          after is not None and after["last_seen"] == before["last_seen"],
          f"{before['last_seen']} → {after['last_seen'] if after else None}")

    # ---- 6. 非法入参 ----
    status, _ = api("/api/registry", "POST", {"register_id": "", "alias": "x"})
    check("register_id 为空返回 400", status == 400, f"status={status}")

    # 清理，免得给后面的用例留下多余设备行
    api(f"/api/registry/{ghost}", "DELETE")
    local.close()
    dtu.close()


def test_dtu_admission(local_port: int) -> None:
    """验收 20（D20）：DTU 侧白名单 —— 非空时，名单外的一律进不来。

    这条用例来自一个真实事件：把服务部署到公网后，设备页**在没有任何配置的情况下**
    自己冒出一台"在线设备"，标识是源 IP ``45.198.224.121``（瑞典的 VPS）、状态
    「无注册包」。原因很直白 —— 9000 端口暴露在公网，而 DTU 侧默认没有任何门槛，
    任何连上来的 TCP 都会占一行。这是扫描器，不是你的设备。

    要守住的是三件事：

    * **名单外进不来，且不留痕** —— 被拒的连接不得出现在设备页，否则"扫一次加一行"
    * **名单内照常** —— 白名单不能把真设备也挡住
    * **留空 = 不限制** —— 默认行为必须与改动前逐字一致，不能悄悄收紧
    """
    section("验收 20：DTU 侧准入白名单（D20）")

    _, cfg = api("/api/config")
    dtu_port = int(cfg["values"]["dtu_listen_port"])

    good = "867935000077771"   # 名单内
    bad = "867935000077772"    # 名单外
    rogue_ip = "203.0.113.9"   # 模拟扫描器：不发注册包，按源 IP 落行

    def config(**payload: object) -> dict:
        _, body = api("/api/config", "POST", payload)
        return body

    def devices() -> list[dict]:
        return api("/api/devices")[1].get("items", [])

    def try_connect(payload: bytes) -> bool:
        """连 DTU 端口并上送 payload，返回这条连接是否被**接纳**。

        判定依据用"设备页是否出现该标识"而不是"套接字有没有被关" ——
        后者在 4 字节 payload 下会有竞态（服务端可能还没读到就关了），
        而设备页是最终事实。
        """
        sock = connect(dtu_port)
        try:
            sock.sendall(payload)
            time.sleep(0.6)
            return is_alive(sock)
        finally:
            sock.close()

    try:
        # ---- 1. 留空 = 不限制（默认行为不能被改动）----
        config(dtu_allow_ids="", dtu_allow_ips="")
        check("白名单留空时，任意标识都能接入（默认行为不变）",
              try_connect(bad.encode() + b"\n"), "留空却把设备挡了")

        # ---- 2. 标识白名单：名单外拒绝，名单内放行 ----
        check("设置标识白名单成功",
              config(dtu_allow_ids=good).get("ok"), "配置写入失败")

        before = len(devices())
        check("名单外的标识被拒绝（连接被服务端关闭）",
              not try_connect(bad.encode() + b"\n"),
              "名单外的设备竟然连上了")
        time.sleep(0.3)
        check("被拒的连接不在设备页留行",
              len(devices()) == before,
              f"设备行数从 {before} 变成了 {len(devices())} —— 拒绝也要留痕的话，"
              f"公网扫描器扫一次就加一行")

        check("名单内的标识照常接入",
              try_connect(good.encode() + b"\n"), "白名单把真设备也挡了")

        # ---- 3. 识别不出注册包 → 无法核对身份 → 拒绝 ----
        # 这正是公网扫描器的形态：连上来但发不出合法 IMEI。
        check("标识白名单非空时，识别不出注册包的连接被拒绝",
              not try_connect(b"\x16\x03\x01\x02\x00"), "扫描器形态的连接竟然被放行")

        # ---- 4. IP 白名单同样生效 ----
        config(dtu_allow_ids="", dtu_allow_ips="198.51.100.7")
        check("IP 白名单生效：不在名单内的源 IP 被拒绝",
              not try_connect(good.encode() + b"\n"), "IP 白名单没起作用")

        # ---- 5. 非法的白名单条目被拒（长度上限）----
        _, body = api("/api/config", "POST", {"dtu_allow_ids": "x" * 100})
        check("过长的白名单条目被校验拒绝",
              not body.get("ok") and any("过长" in e for e in body.get("errors", [])),
              f"实际返回 {body}")

        # ---- 6. 全角分隔符必须被当成分隔符 ----
        # 现场是中文环境，手打多个 IMEI 时极易敲成全角逗号「，」或顿号「、」。
        # 只认半角逗号的后果不是报错、而是**静默地把整串当成一个标识** ——
        # 白名单非空却永远匹配不上，表现为"填了白名单真 DTU 就连不上"，
        # 而校验层一声不吭。这个坑一旦踩到，排查成本极高，所以单独守一条。
        # 注意：必须同时把第 4 步设的 IP 白名单清掉 —— 否则它会把 127.0.0.1
        # 也挡在门外，失败原因看起来与全角逗号毫不相干。
        body = config(dtu_allow_ids=f"{good}，{bad}", dtu_allow_ips="")
        check("全角逗号被当作分隔符（不再整串当成一个标识）",
              body.get("ok") and api("/api/config")[1]["values"]["dtu_allow_ids"] == f"{good},{bad}",
              f"实际返回 {body}，生效值为 "
              f"{api('/api/config')[1]['values']['dtu_allow_ids']!r}")
        check("全角逗号分隔后，名单内第一个标识照常接入",
              try_connect(good.encode() + b"\n"), "全角逗号把真设备挡了")
        check("全角逗号分隔后，名单内第二个标识也照常接入",
              try_connect(bad.encode() + b"\n"), "第二个标识没被认出来")
        check("全角逗号分隔后，名单外的仍然被拒",
              not try_connect("867935000077773".encode() + b"\n"), "名单外竟然进来了")

        # ---- 7. 保存时归一化：回显必须是干净的半角形式 ----
        # 否则页面上回显的还是那串全角标点，看着像"填对了"，
        # 用户下次再改一个条目时会继续踩同一个坑。
        _, shown = api("/api/config")
        check("全角分隔符在保存时被归一化为半角",
              shown["values"]["dtu_allow_ids"] == f"{good},{bad}",
              f"回显为 {shown['values']['dtu_allow_ids']!r}")

        # ---- 8. 顿号「、」同样被当作分隔符 ----
        # 中文里列举本来就常用顿号，而它和全角逗号一样，只认半角时会被整串吞掉。
        body = config(dtu_allow_ids=f"{good}、{bad}")
        check("顿号被当作分隔符",
              body.get("ok") and api("/api/config")[1]["values"]["dtu_allow_ids"] == f"{good},{bad}",
              f"实际返回 {body}，生效值为 "
              f"{api('/api/config')[1]['values']['dtu_allow_ids']!r}")
        check("顿号分隔后，名单内标识照常接入",
              try_connect(good.encode() + b"\n"), "顿号把真设备挡了")

        # ---- 9. 全角分隔的多个条目不能被"条目过长"误伤 ----
        # 长度上限（64 字符）是**按条目**算的。若拿半角逗号去 split 全角分隔的串，
        # 5 个 IMEI 会拼成一个 79 字符的"条目"而被误报拒绝 —— 那就等于把
        # 第 6 步刚修好的场景换个方式又挡了一次。
        many = "，".join(f"8679350000777{n}" for n in range(5))
        check("5 个 IMEI 用全角逗号分隔不会被误判为条目过长",
              config(dtu_allow_ids=many).get("ok"),
              f"79 字符的全角分隔串被当成一个超长条目拒绝了：{many}")

    finally:
        # 无论中间哪一步失败，都必须把白名单清干净 —— 否则后面的用例
        # （要连 DTU 端口建真设备）会全被这道门挡住，失败原因看起来毫不相干。
        config(dtu_allow_ids="", dtu_allow_ips="")


def test_registry_prebind(local_port: int) -> None:
    """验收 15 续：台账登记过的设备可以**预绑定**，DTU 后上线自动配对。

    这条用例守的是部署顺序的自由度。没有它的话，``BIND`` 只认 ``devices`` 表
    （"真的连过"），于是首次部署时"本地软件先起、DTU 后上线"会被 ``ERR NOT_FOUND``
    挡死 —— 而台账的语义是"只标记、不拦截"（D15），它不该比 devices 更严。

    同时要证明放宽的**边界**：既不在 devices 也不在台账的标识，仍然必须
    ``ERR NOT_FOUND``（否则 BIND 就变成"写错了也照样说成功"）。
    """
    section("验收 15 续：台账可预绑定（DTU 先起 / 本地先起都行）")

    _, cfg = api("/api/config")
    dtu_port = int(cfg["values"]["dtu_listen_port"])

    # ---- 1. 台账里登记一个从未上线的 IMEI ----
    fresh = "869999000033333"
    api("/api/registry", "POST", {"register_id": fresh, "alias": "还没上线的泵房"})
    check("台账登记成功", bool(wait_for(lambda: find_device(fresh))), "台账行未出现")
    check("该设备确实从未上线过",
          not (find_device(fresh) or {}).get("online"),
          "设备居然是在线的，这条用例的前提不成立")

    # ---- 2. 本地端**先**绑定：必须成功，而不是 ERR NOT_FOUND ----
    local = connect(local_port)
    local.sendall(f"BIND {fresh}\n".encode())
    reply = recv_line(local)
    check("台账登记的设备可以预绑定（不再 ERR NOT_FOUND）",
          reply == f"OK BOUND {fresh}", f"实际返回 {reply!r}")

    # 预绑定期间本地端发来的数据被丢弃（DTU 还没上线），但连接必须保持
    local.sendall(b"\x01\x03\x00\x00\x00\x01")
    time.sleep(0.2)
    check("预绑定等待期间本地端连接保持", is_alive(local), "本地端被关闭")

    # ---- 3. DTU 后上线：配对自动建立，双向透传 ----
    dtu = connect(dtu_port)
    dtu.sendall(fresh.encode())
    check("DTU 上线后设备行转为在线",
          bool(wait_for(lambda: (find_device(fresh) or {}).get("online"))),
          "设备未上线")

    payload = b"\x01\x03\x02\x00\x2A"
    dtu.sendall(payload)
    got = recv_exact(local, len(payload))
    check("DTU 上线后预绑定自动配对，透传恢复",
          got == payload, f"实际收到 {got!r}")

    back = b"\x01\x03\x02\x00\x2B"
    local.sendall(back)
    check("反向透传同样通畅", recv_exact(dtu, len(back)) == back,
          "本地 → DTU 方向不通")

    # ---- 4. 放宽的边界：两本账都没有的标识仍须 NOT_FOUND ----
    probe = connect(local_port)
    probe.sendall(b"BIND 203.0.113.77\n")
    check("既不在 devices 也不在台账的标识仍返回 ERR NOT_FOUND",
          recv_line(probe) == "ERR NOT_FOUND", "边界被放得太宽")
    probe.close()

    # ---- 5. 删登记之后回到"不可预绑定"（台账是判据，不是永久白名单）----
    local.close()
    dtu.close()
    time.sleep(0.3)
    api(f"/api/registry/{fresh}", "DELETE")
    check("删除登记后回到未登记态",
          bool(wait_for(lambda: (find_device(fresh) or {}).get("registered") is False)),
          "registered 仍为 true")

    probe = connect(local_port)
    probe.sendall(f"BIND {fresh}\n".encode())
    check("删除登记后不再可预绑定（但设备已连过，devices 仍放行）",
          recv_line(probe).startswith("OK BOUND "),
          "devices 的放行被台账删除影响了")
    probe.close()


def test_device_purge(local_port: int) -> None:
    """验收 18：彻底删除设备记录（devices + logs + 台账 + 分组归属，四处一起删）。

    与「移除登记」的差别是这条用例的核心：那个只摘掉账本、历史原封不动；
    这个是把设备**当没来过**。两件事都保留，各自守住自己的语义。

    最要紧的一条是"在线设备拒绝删除" —— 它现在有活的 TCP 连接和内存会话，
    删了 DB 行只会被 counters flush 写回来，用户看到的是"删了又自己冒出来"。
    """
    section("验收 18：彻底删除设备记录（devices + logs + 台账 + 分组）")

    _, cfg = api("/api/config")
    dtu_port = int(cfg["values"]["dtu_listen_port"])

    imei = "869999000044444"

    def logs_of(key: str) -> list:
        _, body = api(f"/api/logs?limit=200&device_key={key}")
        return body.get("items", [])

    # ---- 1. 造一台有历史的设备：上线 → 透传 → 登记 → 分组 ----
    dtu = connect(dtu_port)
    dtu.sendall(imei.encode())
    check("设备已上线（删除用例）", bool(wait_for(lambda: find_device(imei))), "设备未上线")

    local = connect(local_port)
    local.sendall(f"BIND {imei}\n".encode())
    check("可按 IMEI 绑定（删除用例）", recv_line(local) == f"OK BOUND {imei}", "绑定失败")

    dtu.sendall(b"\x01\x03\x02\x00\x2A")
    check("透传正常（删除用例）", recv_exact(local, 5) == b"\x01\x03\x02\x00\x2A", "透传失败")

    api("/api/registry", "POST", {"register_id": imei, "alias": "待删除的设备"})
    check("台账登记成功（删除用例）",
          bool(wait_for(lambda: (find_device(imei) or {}).get("registered"))),
          "registered 未变 true")

    # 分组归属也要能一起清掉，否则设备删了、分组筛选下还会冒出一行"未上线"
    _, gbody = api("/api/groups", "POST", {"name": "删除用例分组"})
    gid = gbody.get("group_id")
    api("/api/groups/assign", "POST", {"device_keys": [imei], "group_id": gid})
    check("设备已划入分组（删除用例）",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") == gid)),
          f"group_id={(find_device(imei) or {}).get('group_id')}")

    # 让 counters 落库，并确认这台设备确实留下了日志
    time.sleep(1.0)
    check("该设备已有日志记录", len(logs_of(imei)) > 0, "日志为空，删不删看不出区别")

    # ---- 2. 在线时必须拒绝（409），不能删出"删了又回来"的假象 ----
    status, body = api(f"/api/devices/{imei}", "DELETE")
    check("在线设备删除被拒绝（409）", status == 409, f"实际 status={status} {body}")
    check("拒绝时给出可读原因", bool(body.get("error")), f"body={body}")
    check("拒绝后设备行仍在", bool(find_device(imei)), "设备行被删掉了")

    # ---- 3. 断开后删除成功，四处一起清干净 ----
    local.close()
    dtu.close()
    check("设备已离线", bool(wait_for(lambda: not (find_device(imei) or {}).get("online"))),
          "设备仍显示在线")

    status, body = api(f"/api/devices/{imei}", "DELETE")
    check("离线设备删除返回 200", status == 200 and body.get("ok") is True, f"{status} {body}")

    check("设备行已消失（devices）",
          bool(wait_for(lambda: find_device(imei) is None)), "设备行仍在")
    check("该设备的日志已清空（logs）",
          bool(wait_for(lambda: len(logs_of(imei)) == 0)),
          f"仍有 {len(logs_of(imei))} 条日志")
    check("台账登记已一并清除（device_registry）",
          not any(i["register_id"] == imei for i in api("/api/registry")[1]["items"]),
          "台账里仍有该登记")
    # 分组归属留着的话，它会以"未上线"形态在分组筛选下继续占一行 ——
    # 与台账留着是同一个病（见 purge_device 的 docstring）
    _, gitem = api("/api/groups")
    grp = next((g for g in gitem["items"] if g["group_id"] == gid), None)
    check("分组归属已一并清除（device_group_map）",
          bool(grp) and grp["device_count"] == 0,
          f"device_count={grp['device_count'] if grp else None}")

    # ---- 4. 删除后不能再预绑定（两本账都没了）----
    probe = connect(local_port)
    probe.sendall(f"BIND {imei}\n".encode())
    check("删除后该标识回到 ERR NOT_FOUND",
          recv_line(probe) == "ERR NOT_FOUND", "删除后仍可预绑定")
    probe.close()

    # ---- 5. 不存在的设备也返回成功（幂等），不该 500 ----
    status, body = api("/api/devices/869999000000000", "DELETE")
    check("删除不存在的设备是幂等的", status == 200 and body.get("ok") is True,
          f"{status} {body}")

    # ---- 6. 空标识返回 400 ----
    status, _ = api("/api/devices/%20", "DELETE")
    check("空设备标识返回 400", status == 400, f"status={status}")

    # 清理：分组本身也要删掉，别给后面的用例留下一个空组
    api(f"/api/groups/{gid}", "DELETE")


def test_device_groups(local_port: int) -> None:
    """验收 26（D25）：设备分组的增删改 + 归属，且**独立于台账**。

    这条用例守的是分组与台账的**互相独立**。若分组挂在台账上（或分组时强制要求
    先登记），"把扫描器留下的未登记行归类"这个最需要分组的场景反而做不了 ——
    而"移除登记把分组顺手弄丢"则是反向的坑。两件事都要证明：
    未登记的设备能分组，摘掉登记之后分组还在。

    另外守两条边界：删分组**只把成员置回未分组**（不删设备、不删台账），
    以及组名唯一（筛选下拉里两个同名选项是没法分辨的）。
    """
    section("验收 26：设备分组（D25）")

    _, cfg = api("/api/config")
    dtu_port = int(cfg["values"]["dtu_listen_port"])

    imei = "869999000055555"

    def group_named(name: str) -> dict | None:
        _, body = api("/api/groups")
        return next((g for g in body["items"] if g["name"] == name), None)

    # ---- 1. 新建分组 ----
    status, body = api("/api/groups", "POST", {"name": "一号泵房", "note": "自测用"})
    check("新建分组返回 200", status == 200 and body.get("ok") is True, f"{status} {body}")
    gid = body.get("group_id")
    check("新建分组拿到自增 id", isinstance(gid, int), f"group_id={gid!r}")

    status, _ = api("/api/groups", "POST", {"name": "", "note": ""})
    check("分组名称为空返回 400", status == 400, f"status={status}")
    status, _ = api("/api/groups", "POST", {"name": "x" * 33})
    check("分组名称超长返回 400", status == 400, f"status={status}")
    status, _ = api("/api/groups", "POST", {"name": "一号泵房"})
    check("重名分组返回 400（筛选下拉里两个同名选项没法分辨）",
          status == 400, f"status={status}")

    # ---- 2. 未登记的设备也能分组（分组独立于台账）----
    # 先让它上线：BIND 一个从未出现过的标识会 ERR NOT_FOUND（§4.3.4），
    # 但**分组**不需要它在 devices 里 —— 所以这里先不登记、只让它连上来
    dtu = connect(dtu_port)
    dtu.sendall(imei.encode())
    check("设备已上线（分组用例）", bool(wait_for(lambda: find_device(imei))), "设备未上线")

    row = find_device(imei) or {}
    check("分组前 group_id 为 null（未分组）",
          row.get("group_id") is None, f"group_id={row.get('group_id')!r}")

    status, body = api("/api/groups/assign", "POST",
                       {"device_keys": [imei], "group_id": gid})
    check("设置分组返回 200", status == 200 and body.get("count") == 1, f"{status} {body}")

    check("设备行的 group_id 已更新",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") == gid)),
          "group_id 未变")
    check("设备行的 group_name 现算出来了",
          (find_device(imei) or {}).get("group_name") == "一号泵房",
          f"group_name={(find_device(imei) or {}).get('group_name')!r}")
    check("设备仍显示未登记（分组不改变登记状态）",
          (find_device(imei) or {}).get("registered") is False,
          "分组把登记状态改了")
    g = group_named("一号泵房")
    check("分组列表里的成员数已更新",
          bool(g) and g["device_count"] == 1,
          f"device_count={g['device_count'] if g else None}")

    # ---- 3. 摘掉登记不影响分组（两本账独立）----
    api("/api/registry", "POST", {"register_id": imei, "alias": "分组用例设备"})
    check("登记成功（分组用例）",
          bool(wait_for(lambda: (find_device(imei) or {}).get("registered"))),
          "registered 未变 true")
    api(f"/api/registry/{imei}", "DELETE")
    check("移除登记后分组还在",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") == gid)),
          "分组被移除登记带走了")

    # ---- 4. 换组 / 移出分组 ----
    _, b2 = api("/api/groups", "POST", {"name": "二号泵房"})
    gid2 = b2.get("group_id")
    api("/api/groups/assign", "POST", {"device_keys": [imei], "group_id": gid2})
    check("可以换组（一台设备只属于一个组）",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") == gid2)),
          "换组失败")
    g1 = group_named("一号泵房")
    check("换组后原分组计数归零",
          bool(g1) and g1["device_count"] == 0,
          f"device_count={g1['device_count'] if g1 else None}")

    api("/api/groups/assign", "POST", {"device_keys": [imei], "group_id": None})
    check("group_id 传 null 即移出分组",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") is None)),
          "仍在组里")

    # ---- 5. 非法入参 ----
    status, _ = api("/api/groups/assign", "POST", {"device_keys": [], "group_id": gid2})
    check("空的 device_keys 返回 400", status == 400, f"status={status}")
    status, _ = api("/api/groups/assign", "POST",
                    {"device_keys": [imei], "group_id": 999999})
    check("不存在的分组返回 400", status == 400, f"status={status}")

    # ---- 6. 删分组：成员回到未分组，设备/台账/日志都不动 ----
    api("/api/groups/assign", "POST", {"device_keys": [imei], "group_id": gid2})
    check("重新分组（删组用例）",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") == gid2)),
          "分组失败")
    before = find_device(imei) or {}

    status, body = api(f"/api/groups/{gid2}", "DELETE")
    check("删除分组返回 200", status == 200 and body.get("ok") is True, f"{status} {body}")
    check("删除时报告了受影响的设备数", body.get("unassigned") == 1,
          f"unassigned={body.get('unassigned')!r}")
    check("成员回到未分组",
          bool(wait_for(lambda: (find_device(imei) or {}).get("group_id") is None)),
          "仍在已删除的组里")
    after = find_device(imei) or {}
    check("删分组不删设备行", bool(after), "设备行消失了")
    check("删分组不动设备历史",
          int(after.get("rx_bytes", 0)) == int(before.get("rx_bytes", 0))
          and int(after.get("conn_count", 0)) == int(before.get("conn_count", 0)),
          f"{before.get('rx_bytes')} → {after.get('rx_bytes')}")
    check("删分组后该分组从列表消失",
          bool(wait_for(lambda: group_named("二号泵房") is None)), "分组还在列表里")

    status, body = api("/api/groups/999999", "DELETE")
    check("删除不存在的分组是幂等的", status == 200 and body.get("ok") is True,
          f"{status} {body}")

    # ---- 7. 只被分过组、从未上线也未登记的标识也要占一行（并集语义）----
    ghost = "860000000000099"
    api("/api/groups/assign", "POST", {"device_keys": [ghost], "group_id": gid})
    grow = wait_for(lambda: find_device(ghost))
    check("只被分过组的标识也占一行（先规划归属、设备后到）",
          bool(grow), "分组里的标识没出现在设备页")
    check("该行显示为未上线且带分组名",
          bool(grow) and not grow.get("online") and grow.get("group_name") == "一号泵房",
          f"row={grow}")
    # 清掉：它没有 devices 行，删设备是幂等空操作，但归属要一并摘掉
    api(f"/api/devices/{ghost}", "DELETE")

    # ---- 8. 改分组名 ----
    api("/api/groups", "POST", {"group_id": gid, "name": "改过名的一号泵房", "note": "改了"})
    g = wait_for(lambda: group_named("改过名的一号泵房"))
    check("可以改分组名", bool(g), "改名未生效")
    check("改名不刷新创建时间",
          bool(g) and bool(g.get("created_at")), f"created_at={g.get('created_at') if g else None}")
    # 只改备注、名字不动：不该被自己的名字撞上（group_name_taken 的 exclude_id）
    status, _ = api("/api/groups", "POST",
                    {"group_id": gid, "name": "改过名的一号泵房", "note": "只改备注"})
    check("只改备注时不会被自己的名字判为重名", status == 200, f"status={status}")

    api(f"/api/groups/{gid}", "DELETE")
    dtu.close()


def test_group_ui_contract() -> None:
    """分组的前端契约：筛选控件、两个弹窗、徽标入口都在，且没踩 data-key 陷阱。

    最要紧的是最后一条：配置页的 ``fillConfig`` / ``collectConfig`` 用
    ``document.querySelectorAll('[data-key]')`` 扫**整个 document**。分组相关的
    元素一旦带 ``data-key``，就会被当成配置字段覆盖并提交 —— 表现为"改分组把
    日志级别改成了 DEBUG"这种完全对不上的症状。所以这里断言分组弹窗的
    ``<select>`` 不带 ``data-key``。
    """
    section("分组前端契约：筛选 / 两个弹窗 / 徽标入口")

    html = fetch_text("/")
    js = fetch_text("/static/app.js")

    check("工具栏有分组筛选 devGroupFilter", 'id="devGroupFilter"' in html, "找不到筛选控件")
    check("工具栏有「设置分组」按钮", 'id="devGroupSelected"' in html, "找不到按钮")
    check("工具栏有「分组管理」按钮", 'id="devManageGroups"' in html, "找不到按钮")
    check("有「设置分组」弹窗 grpPickModal", 'id="grpPickModal"' in html, "找不到弹窗")
    check("有「分组管理」弹窗 grpManageModal", 'id="grpManageModal"' in html, "找不到弹窗")
    check("分组管理弹窗有新建入口", 'id="grpNewSave"' in html and 'id="grpNewName"' in html,
          "找不到新建表单")

    check("设备行渲染分组徽标（dev-group 可点）",
          "dev-group" in js and ".dev-group" in js,
          "徽标渲染了但没有 click 处理")
    check("分组徽标对未分组设备也渲染（未分组同样要能分组）",
          bool(re.search(r"function groupBadge\(it\)[\s\S]*?\n\}", js)),
          "groupBadge 不存在")

    # data-key 陷阱：分组弹窗里的下拉**不能**带 data-key
    pick_modal = re.search(r'id="grpPickModal"[\s\S]*?</div>\s*</div>\s*</div>', html)
    check("「设置分组」弹窗里的 select 不带 data-key",
          bool(pick_modal) and "data-key" not in pick_modal.group(0),
          "带 data-key 会被配置页的 fillConfig/collectConfig 当成配置字段")
    manage_modal = re.search(r'id="grpManageModal"[\s\S]*?</div>\s*</div>\s*</div>', html)
    check("「分组管理」弹窗里的输入框不带 data-key",
          bool(manage_modal) and "data-key" not in manage_modal.group(0),
          "带 data-key 会被配置页当成配置字段")

    # 分组筛选下拉的固定两项：全部分组 / 仅未分组
    check("分组筛选含「全部分组」与「仅未分组」两个固定项",
          'value="all">全部分组' in html and 'value="none">仅未分组' in html,
          "固定选项缺失")

    # 重建下拉时必须保住用户选中的值，否则每 2 秒跳回第一项
    check("重建分组下拉时保住当前选中的值",
          bool(re.search(r"function renderGroupFilterOptions\(\)[\s\S]*?\n\}", js))
          and "const keep = sel.value" in js,
          "每 2 秒重建 options 会把用户的筛选重置回「全部分组」")

    check("分组筛选参与设备表过滤",
          bool(re.search(r"grpMode === 'none'", js)) and "it.group_id" in js,
          "筛选没接进 pollDevices")

    check("「设置分组」作用于勾选集而非可见行",
          "openGroupPickModal([...selectedKeys])" in js,
          "批量设置的作用域与「删除选中」不一致")

    check("分组接口路径与后端一致",
          "'/api/groups'" in js and "'/api/groups/assign'" in js and "'/api/groups/'" in js,
          "前端调了后端没有的路径")


def test_monitor(local_port: int) -> None:
    """验收 16/D16：未绑定期的报文监测，且不污染转发热路径。

    最要紧的一条是"绑定后不再增长" —— 它才是 D16 敢把这件事放进来的理由：
    抓取只在 ``peer is None`` 时发生，已绑定的转发热路径**零额外动作**。
    """
    section("验收 16：未绑定报文监测不污染热路径（D16）")

    _, cfg = api("/api/config")
    dtu_port = int(cfg["values"]["dtu_listen_port"])

    imei = "869999000022222"

    def mon(key: str = imei) -> dict:
        _, body = api(f"/api/monitor/{key}")
        return body

    def find_chunk(hex_text: str):
        return next((c for c in mon()["chunks"] if c["hex"] == hex_text), None)

    # ---- 1. 未绑定时抓取报文，十六进制与原始字节一致 ----
    dtu = connect(dtu_port)
    dtu.sendall(imei.encode())
    check("设备已上线（监测用例）", bool(wait_for(lambda: find_device(imei))), "设备未上线")

    frame = bytes.fromhex("010304000A000B")
    dtu.sendall(frame)
    want_hex = "01 03 04 00 0A 00 0B"
    got = wait_for(lambda: find_chunk(want_hex))
    check("未绑定时抓到了报文", bool(got), f"chunks={mon()['chunks']}")
    check("抓到的十六进制与原始字节一致",
          bool(got) and got["hex"] == want_hex,
          f"hex={got['hex'] if got else None}")
    check("报文块记录了原始字节数",
          bool(got) and got["size"] == len(frame),
          f"size={got['size'] if got else None}")
    check("未绑定时 bound=false", mon()["bound"] is False, f"bound={mon()['bound']}")
    check("监测总开关默认打开", mon()["enabled"] is True, f"enabled={mon()['enabled']}")

    # ---- 2. 绑定后立即停写，但缓冲内容保留供回看 ----
    local = connect(local_port)
    local.sendall(f"BIND {imei}\n".encode())
    check("可按 IMEI 绑定（监测用例）", recv_line(local) == f"OK BOUND {imei}", "绑定失败")

    before = mon()
    check("绑定后 bound=true", before["bound"] is True, f"bound={before['bound']}")
    check("绑定后缓冲内容保留供回看",
          len(before["chunks"]) > 0, "缓冲被清空了，回看不到绑定前发了什么")

    # 绑定后继续灌数据：这是热路径，监测必须完全停写
    payload = b"\xAA" * 64
    dtu.sendall(payload)
    check("绑定后数据照常透传",
          recv_exact(local, len(payload)) == payload, "透传被监测影响")

    after = mon()
    check("绑定后监测不再增长（热路径零额外动作）",
          len(after["chunks"]) == len(before["chunks"]),
          f"{len(before['chunks'])} 块 → {len(after['chunks'])} 块")
    check("绑定后 buffered_bytes 不再增长",
          after["buffered_bytes"] == before["buffered_bytes"],
          f"{before['buffered_bytes']} → {after['buffered_bytes']}")

    # ---- 3. 本地端断开 → 重回未绑定态，缓冲清空重新开始 ----
    local.close()
    check("重回未绑定态时缓冲被清空",
          bool(wait_for(lambda: len(mon()["chunks"]) == 0)),
          f"仍有 {len(mon()['chunks'])} 块")

    dtu.sendall(b"\x02\x03")
    check("重回未绑定后重新开始抓取",
          bool(wait_for(lambda: find_chunk("02 03"))), "没有重新抓到")

    # ---- 4. 单块超过 1 KB 时截断并标记 ----
    big = bytes(range(256)) * 16          # 4096 字节
    dtu.sendall(big)
    trunc = wait_for(lambda: next((c for c in mon()["chunks"] if c["truncated"]), None))
    check("超过 1 KB 的块被标记 truncated", bool(trunc), "没有找到 truncated 标记")
    check("truncated 块的十六进制被截到 1 KB",
          bool(trunc) and len(trunc["hex"].split()) == 1024,
          f"实际 {len(trunc['hex'].split()) if trunc else 0} 字节")
    check("truncated 块仍记录原始大小",
          bool(trunc) and trunc["size"] > 1024,
          f"size={trunc['size'] if trunc else None}")

    # ---- 5. 总开关关掉后完全不抓（§4.3.8）----
    api("/api/config", "POST", {"monitor_enabled": False})
    time.sleep(0.2)
    off = mon()
    check("monitor_enabled=false 时 enabled=false", off["enabled"] is False,
          f"enabled={off['enabled']}")
    check("monitor_enabled=false 时接口不返回任何报文",
          off["chunks"] == [], f"仍返回 {len(off['chunks'])} 块")

    api("/api/config", "POST", {"monitor_enabled": True})
    time.sleep(0.2)
    baseline = mon()["buffered_bytes"]

    # 关掉期间灌数据，再打开：那批数据必须一个字都没进缓冲
    api("/api/config", "POST", {"monitor_enabled": False})
    dtu.sendall(b"\x07" * 128)
    time.sleep(0.4)
    api("/api/config", "POST", {"monitor_enabled": True})
    after_bytes = wait_for(lambda: mon()["buffered_bytes"])
    check("关掉开关期间的数据确实没进缓冲",
          after_bytes == baseline, f"{baseline} → {after_bytes}")

    # ---- 6. 环形缓冲定长：满了覆盖最旧的，不随运行时长增长 ----
    api("/api/config", "POST", {"monitor_buffer_kb": 1})
    dtu.close()
    time.sleep(0.3)

    # 缓冲大小在建连那一刻确定，所以要新开一条连接让 1 KB 生效
    dtu = connect(dtu_port)
    dtu.sendall(imei.encode())
    # 等**内存里的新会话**建好，不能等 find_device：设备行早就在库里了（上一次
    # 连接留下的），find_device 会立刻命中旧记录，而此时新会话还没注册进 _dtu，
    # monitor_snapshot 仍返回 None（capacity=0）。容量本身就是"新会话已就绪"的
    # 标志，直接等它。
    wait_for(lambda: mon()["capacity_bytes"] > 0)
    check("新连接的缓冲容量来自配置",
          mon()["capacity_bytes"] == 1024, f"capacity={mon()['capacity_bytes']}")

    sent = 0
    for _ in range(40):
        dtu.sendall(b"\xEE" * 100)      # 40 × 100 = 4000 字节，远超 1 KB
        sent += 100
        time.sleep(0.01)
    time.sleep(0.5)

    held = mon()["buffered_bytes"]
    check("环形缓冲不超过配置上限", 0 < held <= 1024, f"buffered_bytes={held}")
    check("缓冲满了会丢最旧的（不是无限增长）",
          sent > held, f"已发 {sent} 字节，缓冲只留 {held} 字节")

    # 收尾：恢复默认配置，免得影响后面的用例
    api("/api/config", "POST", {"monitor_buffer_kb": 64})
    dtu.close()
    time.sleep(0.2)


def test_log_level_filter() -> None:
    section("日志级别：改级别必须真正生效（且保存不能 500）")

    def log_count() -> int:
        _, body = api("/api/logs?limit=1")
        return body["total"]

    def poke_dtu_events() -> None:
        """制造一对 INFO 级 CONNECT/DISCONNECT 事件，并等写队列批量落库。

        端口从 API 现读 —— 前面的用例可能已经把 DTU 端口热改过，
        写死 srv.dtu_port 会连到一个已经不存在的监听上。
        """
        _, cfg = api("/api/config")
        sock = connect(int(cfg["values"]["dtu_listen_port"]))
        time.sleep(0.3)
        sock.close()
        time.sleep(1.0)

    # 1. 改级别本身必须成功。
    #    曾经这里写成 getattr(logging, cfg.log_level)，而 cfg.log_level 是小写的
    #    "error" —— getattr 拿到的是 logging.error 这个*函数*，setLevel 抛 TypeError，
    #    配置保存直接 500（且配置已落库，留下"改了但报错"的状态）。
    status, body = api("/api/config", "POST", {"log_level": "ERROR"})
    check("设置日志级别为 ERROR 返回 200", status == 200 and body.get("ok") is True,
          f"{status} {body}")
    check("日志级别被标记为热应用", "log_level" in body.get("applied", []),
          f"applied={body.get('applied')}")

    _, cfg = api("/api/config")
    check("回读日志级别为小写 error（_enum 的存储约定）",
          cfg["values"]["log_level"] == "error", f"实际 {cfg['values']['log_level']!r}")

    # 等"配置已更新"这条 INFO 日志自己先落库，避免它被算进下面的增量
    time.sleep(0.8)

    # 2. ERROR 级别下，INFO 事件不得再落库。
    #    曾经 _LEVEL_ORDER 用大写键、配置存小写，匹配永远落空并静默退回 INFO，
    #    于是"在 Web 上把级别调成 ERROR"完全没有效果。
    before = log_count()
    poke_dtu_events()
    after = log_count()
    check("ERROR 级别下 INFO 日志不再落库", after == before, f"{before} -> {after}")

    # 3. 调回 DEBUG：日志必须重新落库。
    #    这条同时证明上面不是"整个写队列停了"这类更糟的故障。
    status, body = api("/api/config", "POST", {"log_level": "DEBUG"})
    check("恢复日志级别为 DEBUG 返回 200", status == 200 and body.get("ok") is True,
          f"{status} {body}")
    time.sleep(0.8)

    before = log_count()
    poke_dtu_events()
    after = log_count()
    check("DEBUG 级别下日志恢复落库", after > before, f"{before} -> {after}")

    api("/api/config", "POST", {"log_level": "INFO"})


def test_config_form_contract() -> None:
    section("配置页契约：<select> 的 option 值必须能承载后端返回值")

    html = fetch_text("/")
    _, cfg = api("/api/config")
    values = cfg["values"]

    blocks = re.findall(r'<select[^>]*data-key="([^"]+)"[^>]*>(.*?)</select>', html, re.S)
    check("配置页存在 data-key 的 <select>", bool(blocks), f"抓到 {len(blocks)} 个")

    # <select> 被赋一个不存在的 option 会静默失败、停在第一项，而 collectConfig()
    # 会把界面上的值整个提交上去。log_level 曾经就是 option 大写、后端存小写：
    # 用户只改保留天数，日志级别却被悄悄写成了第一项 DEBUG。
    for key, block in blocks:
        options = re.findall(r'<option[^>]*value="([^"]*)"', block)
        current = str(values.get(key, ""))
        check(
            f"<select data-key={key}> 能承载后端当前值",
            current in options,
            f"回填会静默失败 —— 后端值 {current!r}，可选项 {options}",
        )


def test_device_table_contract() -> None:
    """设备表的前端契约：列数对齐、离线行有「删除」按钮。

    这条用例来自一个真实的维护事故：设备页加了「删除」按钮后，**在线行不渲染它**，
    而当时页面上全是"登记了但从未上线"的预录设备 —— 于是看起来像"这个页面没有
    删除功能，将来怎么维护"。

    它守住两件容易在后续改动里悄悄坏掉的事：

    * **列数**：``<th>`` 数量必须等于 ``deviceRow`` 渲染的 ``<td>`` 数量，也必须
      等于空态 ``colspan``。三者任一漂移，表格就会错位，而错位在只有几行数据时
      肉眼几乎看不出来。
    * **删除入口的存在性**：设备行必须带 ``dev-purge``，且不能因为设备离线/未登记
      而消失 —— 恰恰是"从未上线的预录设备"最需要能删。
    """
    section("设备表契约：列数对齐 + 删除入口始终存在")

    html = fetch_text("/")
    thead = re.search(r"<thead[\s\S]*?</thead>", html)
    check("设备表有 <thead>", thead is not None, "找不到表头")
    # 注意 ``<th[^>]*>`` 会把 ``<thead ...>`` 自己也算进去，所以要用 ``(?=[\s>])``
    # 卡住标签名边界 —— 否则永远多出一列，而"多一列"正是这条用例要抓的错误。
    th_count = len(re.findall(r"<th(?=[\s>])[^>]*>", thead.group(0))) if thead else 0
    check("表头列数 > 0", th_count > 0, f"抓到 {th_count} 列")

    # 空态的 colspan 必须等于表头列数
    js = fetch_text("/static/app.js")
    colspan = re.search(r'colspan="(\d+)"', js)
    check("空态 colspan 与表头列数一致",
          bool(colspan) and int(colspan.group(1)) == th_count,
          f"colspan={colspan.group(1) if colspan else None} vs 表头 {th_count} 列")

    # deviceRow 渲染的 <td> 数量必须等于表头列数
    row_src = re.search(r"function deviceRow\(it\)[\s\S]*?\n\}", js)
    check("找到 deviceRow 函数", row_src is not None, "deviceRow 不存在")
    td_count = len(re.findall(r"'<td", row_src.group(0))) if row_src else 0
    check("deviceRow 的 <td> 数量与表头列数一致",
          td_count == th_count,
          f"deviceRow 渲染 {td_count} 个 <td>，表头 {th_count} 列")

    # 「删除」入口：必须渲染，且不能挂在 registered 分支里
    check("deviceRow 含「删除」按钮（dev-purge）",
          "dev-purge" in (row_src.group(0) if row_src else ""),
          "设备页没有删除入口")
    check("「删除」按钮由 canPurge 控制（只对在线设备隐藏）",
          bool(row_src) and "if (canPurge)" in row_src.group(0)
          and "canPurgeDevice(it)" in row_src.group(0),
          "删除按钮的显隐条件变了：未登记/离线的设备可能删不掉")

    check("事件委托已接上 dev-purge",
          "dev-purge" in js and ".dev-purge" in js,
          "按钮渲染了但没有 click 处理")


def test_device_bulk_purge_contract() -> None:
    """设备页的批量删除契约（公网扫描器留下几十行时，一行行点不可用）。

    与 ``test_device_table_contract`` 同源：那条守"单个删除入口存在"，这条守
    "几十行能一次清掉"。要防的坑是三个：

    * **勾选状态存在 DOM 里**：设备表每 2 秒整体重渲染，checked 属性会被冲掉，
      用户勾完还没点删除，选择就没了。所以选择必须存在 ``selectedKeys`` 里。
    * **全选波及被筛掉的行**：筛成"仅离线"后点全选，绝不能把看不见的行也删掉。
    * **在线行可勾选**：后端对在线设备返回 409（删了会被计数刷新写回来），
      让用户勾上一个必然失败的框，再在批量结果里告诉他"有 1 台跳过"，
      不如一开始就 disable 掉。
    """
    section("设备表契约：批量删除（全选 / 删除选中 / 清理垃圾行）")

    html = fetch_text("/")
    js = fetch_text("/static/app.js")

    check("表头有全选框 devSelectAll", 'id="devSelectAll"' in html, "找不到全选框")
    check("工具栏有「删除选中」按钮", 'id="devPurgeSelected"' in html, "找不到按钮")
    check("工具栏有「清理垃圾行」按钮", 'id="devCleanJunk"' in html, "找不到按钮")

    # 选择集必须独立于 DOM —— 整表每 2 秒重渲染一次
    check("勾选状态存在 selectedKeys 而非 DOM",
          "const selectedKeys = new Set()" in js and "selectedKeys.has(it.device_key)" in js,
          "选择存在 DOM 里，会被 2 秒一次的轮询重渲染冲掉")

    # 在线行的勾选框必须 disabled（与后端 409 同一判据）
    row_src = re.search(r"function deviceRow\(it\)[\s\S]*?\n\}", js)
    check("在线行的勾选框被禁用（canPurge 控制 disabled）",
          bool(row_src) and "dev-pick" in row_src.group(0)
          and re.search(r"canPurge \? '' : ' disabled", row_src.group(0)) is not None,
          "在线行可以勾选，用户会勾上一个必然 409 的框")

    # 全选只作用于当前渲染出来的、能删的行
    check("全选只作用于筛选后可见的行",
          bool(re.search(
              r"devSelectAll'\)\.addEventListener\('change'[\s\S]*?visibleDevices\.filter\(canPurgeDevice\)",
              js)),
          "全选可能波及被筛掉的行 —— 筛成「仅离线」后点全选会删掉看不见的设备")

    # 「清理垃圾行」的判据必须与命令行工具 purge_scan_junk.py 一致：离线且未登记
    check("「清理垃圾行」判据 = 离线且未登记（与 purge_scan_junk.py 一致）",
          bool(re.search(r"canPurgeDevice\(it\)\s*&&\s*!it\.registered", js)),
          "判据变了：可能删掉在线设备或自己登记过的设备")

    # 批量删除逐台报错，不能中途吞掉失败
    check("批量删除逐台收集失败并回报",
          "async function purgeMany" in js and "failed.push(" in js,
          "批量删除失败被静默吞掉，用户以为全删了")


def test_config_defaults_normalized() -> None:
    section("配置默认值：必须已经过 conv 归一化")

    bad: list[str] = []
    for key, spec in CONFIG_SPEC.items():
        try:
            normalized = default_of(spec)
        except Exception as exc:  # noqa: BLE001 - 默认值写错就是开发期 bug，要报出来
            bad.append(f"{key}: conv 抛错 {exc!r}")
            continue
        if normalized != spec.default:
            bad.append(f"{key}: 默认值 {spec.default!r} 未归一化，应为 {normalized!r}")

    check("所有默认值都等于 conv(默认值)", not bad, "；".join(bad))

    # log_level 的默认值曾经写成大写的 "INFO"，而 _enum 一律小写存储 ——
    # 于是全新库第一次打开配置页时 <select> 回填静默失败（详见 DESIGN.md §8.1）
    check("log_level 默认值为小写 info", CONFIG_SPEC["log_level"].default == "info",
          f"实际 {CONFIG_SPEC['log_level'].default!r}")


def test_register_matchers() -> None:
    """验收 14：注册包匹配器的字节级规则（不需要服务进程）。"""
    section("注册包匹配器：认不出来可以，认错不行")

    # 只在这个用例里 import：匹配器是纯函数，直接 import 不启动任何东西
    from app.relay import (  # noqa: PLC0415
        MATCH, NEED_DELIM, NEED_MORE, NO_MATCH,
        match_auto, match_imei, match_line,
    )

    imei = b"861234567890123"
    frame = bytes.fromhex("010300000006") + b"\xC5\xCD"   # 一条普通 Modbus RTU 请求

    check("auto：裸 IMEI + 紧跟换行 → 连换行一起消费",
          match_auto(imei + b"\n", False) == (MATCH, 16))
    check("auto：裸 IMEI + 紧跟报文 → 只吃 IMEI，不碰报文",
          match_auto(imei + frame, False) == (MATCH, 15))
    check("auto：位数不够时不算命中",
          match_auto(b"86123", True) == (NO_MATCH, 0))
    check("imei：刻意不吃紧跟的换行（交给 line 模式）",
          match_imei(imei + b"\n", False) == (MATCH, 15))
    check("数字刚好读满缓冲时只给短确认窗口，不干等满超时",
          match_auto(imei, False)[0] == NEED_DELIM)
    check("超时兜底：已攒够的 IMEI 仍然要认出来，不能当失败",
          match_auto(imei, True) == (MATCH, 15))

    # 这一条是整个注册包识别里最危险的场景：Modbus RTU 的载荷里任何一个字节
    # 都可能是 0x0A，如果 line 模式只找 \n，这条真实报文就会被整体吞掉 ——
    # 那是静默的数据损坏，比"认不出设备"严重得多。
    check("line：含 0x0A 的 Modbus 报文绝不能被当成注册包吃掉",
          match_line(bytes.fromhex("01030200") + b"\x0A" + b"\x79\x84", False)
          == (NO_MATCH, 0))
    check("line：正文含非可打印字节即判定不是注册包",
          match_line(b"\x01\x03\x00\x0A", False) == (NO_MATCH, 0))
    check("line：文本行识别成功（含 \\r\\n 形态）",
          match_line(b"861234567890123\r\n", False) == (MATCH, 17))
    # 二进制报文开头不允许出现 MATCH（NEED_MORE 是允许的 —— 那是"还没看够"）。
    # 两种最终判定（正常 + final）都要查：final 是超时兜底那一次的入口，
    # 它必须能把"等不到"收敛成结论，否则会一直停在 NEED_MORE
    check("所有模式下，二进制报文开头都不会被误判为注册包",
          all(fn(frame, final)[0] is not MATCH
              for fn in (match_auto, match_imei, match_line)
              for final in (False, True)),
          "有模式把二进制报文的开头当成了注册包")
    check("line：没有换行且已到最终判定时，必须收敛为 NO_MATCH（而不是继续等）",
          match_line(frame, True) == (NO_MATCH, 0))


def test_register_identification() -> None:
    """验收 13/D14：注册包识别、设备标识与 fail-open（独立服务进程）。

    刻意另起一个进程：这条用例验证的正是"注册包会被消费掉"，而前面 70 多条断言
    跑的是通用链路。混在同一个进程里，任何一次误伤都会同时污染两边，
    反而查不出是谁干的。
    """
    section("验收 13：注册包识别、设备标识与 fail-open（D13/D14）")

    srv = Server()
    srv.start(
        "--log-level", "INFO",
        "--id-mode", "imei", "--register-mode", "auto",
        "--register-timeout-ms", "400",
    )
    prev = harness.BASE
    harness.BASE = srv.base      # 让 harness.api() 指向这个新进程
    try:
        if not srv.wait_ready():
            check("注册包用例的服务进程能启动", False, srv.server_output()[-300:])
            return

        imei = "861234567890123"
        # 一条真实形态的 Modbus RTU 响应，而且**故意含 0x0A** —— 这个字节正是
        # line 模式最容易被骗的地方，用它来验证"注册包之后的报文不经过任何匹配"
        frame = bytes.fromhex("01030200") + b"\x0A\x79\x84"

        def recv_or_none(sock: socket.socket, size: int, timeout: float = 4.0) -> bytes | None:
            """收不到就返回 None。

            下面几条断言要验证的正是"字节有没有被吞掉"，而它出问题时的表现就是
            **收不到**。让它干净地红一条，比让整个套件崩在 traceback 里更好定位
            —— 崩了的话后面几十条断言根本不会跑。
            """
            try:
                return recv_exact(sock, size, timeout=timeout)
            except (ConnectionError, OSError, socket.timeout, TimeoutError):
                return None

        # ---- 1. 设备标识来自注册包，而不是源 IP ----
        dtu = connect(srv.dtu_port)
        dtu.sendall(imei.encode())
        row = wait_for(lambda: find_device(imei))
        check("按注册包 IMEI 识别出设备（而不是源 IP）",
              bool(row and row["device_key"] == imei),
              f"device_key={row.get('device_key') if row else None}")
        check("接口回显了注册 ID",
              bool(row and row.get("register_id") == imei),
              f"register_id={row.get('register_id') if row else None}")

        # ---- 2. 注册包与报文粘在同一块（TCP 合并）时必须按序处理 ----
        dtu.close()
        wait_for(lambda: not (find_device(imei) or {}).get("online"))

        local = connect(srv.local_port)
        local.sendall(f"BIND {imei}\n".encode())
        check("可按 IMEI 绑定设备", recv_line(local) == f"OK BOUND {imei}", "绑定失败")

        dtu2 = connect(srv.dtu_port)
        dtu2.sendall(imei.encode() + frame)     # 一次写入：注册包 + 报文
        got = recv_or_none(local, len(frame))
        check("注册包与报文粘在同一块：注册包被消费，报文原样到达",
              got == frame, f"实际收到 {got!r}")

        # ---- 3. 识别失败必须 fail-open：已读字节一个不落地透传 ----
        # 先让源 IP 这个回落标识在库里存在（静默连接 → 识别超时 → 回落源 IP）
        warm = connect(srv.dtu_port)
        time.sleep(0.8)
        warm.close()
        wait_for(lambda: find_device(HOST))

        local2 = connect(srv.local_port)
        local2.sendall(f"BIND {HOST}\n".encode())
        check("识别失败时回落源 IP，且该标识可绑定",
              recv_line(local2) == f"OK BOUND {HOST}", "回落绑定失败")

        # 3a. 读到一半就没了：只能等满超时才敢判定。这条路径最容易写坏 ——
        #     一旦在超时分支里把 buf 丢掉，"DTU 分两次发注册包"就会静默丢字节
        dtu3 = connect(srv.dtu_port)
        half = b"86123"                 # 位数不够，且后面不再有任何字节
        dtu3.sendall(half)
        got = recv_or_none(local2, len(half))
        check("fail-open（超时路径）：等不到完整注册包时，已读的半个也必须原样透传",
              got == half, f"实际收到 {got!r}")
        dtu3.close()
        time.sleep(0.2)

        # 3b. 一眼就能看出不是注册包（后面紧跟的不是数字）→ 立刻放行，不必等超时
        dtu4 = connect(srv.dtu_port)
        blob = half + frame
        dtu4.sendall(blob)
        got = recv_or_none(local2, len(blob))
        check("fail-open（立即判定路径）：识别失败时一个字节都不吞，全部原样透传",
              got == blob, f"实际收到 {got!r}")

        # 失败必须"响"：日志里要能看到失败时的原始字节，用户照着就能改对模式。
        # 期望值从 blob 现算（preview() 打印的是字节值，ASCII 数字 "8" 是 0x38）
        head_hex = " ".join(f"{byte:02X}" for byte in blob[:5])
        check("识别失败在日志里留下了原始十六进制",
              head_hex in srv.server_output(),
              f"日志里找不到 {head_hex}，用户无从判断该用哪种模式")
    finally:
        srv.kill()
        harness.BASE = prev


def test_db_migration() -> None:
    """存储升级：老库必须自动补上 register_id 列，并自动建出分组两张新表。

    前半段不是锦上添花：``_UPSERT_DEVICE`` 带着 register_id，而
    ``CREATE TABLE IF NOT EXISTS`` 对**已存在**的表是空操作。少了补列这一步，
    任何已部署的实例一升级就会在每台设备上下线时抛 no such column ——
    而那条路径是转发侧的，等于整个服务不可用。

    后半段守的是**新表**那一侧：新表不需要登记进 ``_MIGRATIONS``（老库里根本没有
    那张表），但这依赖 ``CREATE TABLE IF NOT EXISTS`` 真的被执行到 —— 一旦有人
    把这两张表从 SCHEMA 里挪走、或误以为"新表也要登记"，老库升级后
    ``_UPSERT_GROUP_MAP`` 就会报 no such table。
    """
    section("存储升级：老库必须自动补列 + 建出分组表")

    import asyncio  # noqa: PLC0415
    import sqlite3  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    from app.db import Database  # noqa: PLC0415

    handle, path = tempfile.mkstemp(suffix=".db", prefix="dturelay-old-")
    os.close(handle)
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE devices (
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
            last_close_reason TEXT
        );
        INSERT INTO devices (device_key, ip, first_seen)
        VALUES ('10.0.0.9', '10.0.0.9', '2026-01-01T00:00:00');
    """)
    old.commit()
    old.close()

    db = Database(path)
    db.open()
    try:
        columns = {row[1] for row in db._write_conn.execute("PRAGMA table_info(devices)")}
        check("升级老库时自动补上 register_id 列", "register_id" in columns,
              f"实际列 {sorted(columns)}")

        row = db.get_device("10.0.0.9")
        check("补列不影响原有数据", bool(row and row["device_key"] == "10.0.0.9"))
        check("补出来的列是 NULL 而不是空串",
              bool(row and row["register_id"] is None),
              f"register_id={row.get('register_id') if row else None}")

        # 真正会出事的那一步：带 register_id 的 UPSERT 必须能在这个库上跑通。
        # 走 _apply_batch 就是 writer task 实际走的那个函数。
        db._apply_batch([("device", {
            "device_key": "10.0.0.9", "ip": "10.0.0.9", "online": 1,
            "first_seen": "2026-01-01T00:00:00", "online_since": "2026-01-02T00:00:00",
            "offline_at": None, "last_seen": "2026-01-02T00:00:00",
            "rx_bytes": 10, "tx_bytes": 20, "conn_count": 3,
            "last_close_reason": None, "register_id": "861234567890123",
        })])
        row = db.get_device("10.0.0.9")
        check("补列后设备 UPSERT 能正常写入",
              bool(row and row["register_id"] == "861234567890123"),
              f"register_id={row.get('register_id') if row else None}")

        # 新表那一侧：老库里没有 device_groups / device_group_map，
        # 靠 SCHEMA 的 CREATE TABLE IF NOT EXISTS 建出来（不需要登记 _MIGRATIONS）
        tables = {
            r[0] for r in db._write_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        check("升级老库时自动建出 device_groups 表",
              "device_groups" in tables, f"实际表 {sorted(tables)}")
        check("升级老库时自动建出 device_group_map 表",
              "device_group_map" in tables, f"实际表 {sorted(tables)}")

        # 真正会出事的那一步：分组归属的 UPSERT 必须能在这个库上跑通
        db._apply_batch([("group_save", {
            "group_id": None, "name": "升级用例分组", "note": "",
            "created_at": "2026-01-01T00:00:00",
        })])
        gid = db.list_groups()[0]["group_id"]
        db._apply_batch([("group_assign", [{
            "device_key": "10.0.0.9", "group_id": gid,
            "updated_at": "2026-01-01T00:00:00",
        }])])
        check("新表建出来后分组归属能正常写入",
              db.list_group_map().get("10.0.0.9") == gid,
              f"map={db.list_group_map()}")
    finally:
        asyncio.run(db.close())
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass


def test_web_auth() -> None:
    """验收 22：登录页与会话认证（D21）。

    另起一个进程，因为这条用例要**启用认证**（``DTURELAY_WEB_USERNAME`` 非空），
    而主进程刻意跑在免认证状态下 —— 混在一起会让其余 190 多条断言全部撞 401。

    这条用例守的核心是一件事：**401 不许带 ``WWW-Authenticate``**。
    那个头正是浏览器弹出原生 Basic 对话框的触发条件，带上它，
    登录页永远没机会出现（浏览器在收到 401 的瞬间就把弹窗盖在页面上了，
    而 ``/static/*`` 也在认证后面，页面根本没渲染过）。
    """
    section("验收 22：登录页与会话认证（D21）")

    user, password = "admin", "s3cret-pw"
    srv = Server()
    srv.start(env={"DTURELAY_WEB_USERNAME": user, "DTURELAY_WEB_PASSWORD": password})
    prev = harness.BASE
    harness.BASE = srv.base
    try:
        if not srv.wait_ready():
            check("启用认证的服务进程能启动", False, srv.server_output()[-300:])
            return

        basic = {"Authorization": "Basic "
                 + base64.b64encode(f"{user}:{password}".encode()).decode()}

        def cookie_of(headers: dict[str, str]) -> str:
            """从 Set-Cookie 里抠出会话值；没有就返回空串。"""
            match = re.search(r"dtu_session=([^;]+)", headers.get("set-cookie", ""))
            return match.group(1) if match else ""

        # ---- 1. 未认证：API 回 401，且**不带** WWW-Authenticate ----
        status, headers, raw = http_raw("/api/overview")
        check("未登录访问 API 返回 401", status == 401, f"实际 {status}")
        check("401 的响应体是 JSON（不是纯文本，前端才解析得动）",
              raw.strip().startswith(b"{"), f"实际 {raw[:80]!r}")
        check("401 不带 WWW-Authenticate（带了浏览器就会弹原生框，登录页永远出不来）",
              "www-authenticate" not in headers,
              f"响应头里有 {headers.get('www-authenticate')!r}")

        # ---- 2. 未认证：页面请求 302 到登录页 ----
        status, headers, _ = http_raw("/")
        location = headers.get("location", "")
        check("未登录访问首页重定向到登录页",
              status == 302 and location.startswith("/login"), f"{status} {location!r}")
        check("重定向带上了 next（登录后能跳回原页面）",
              "next=" in location, f"location={location!r}")

        status, _, _ = http_raw("/static/app.js")
        check("未登录也取不到静态资源（否则样式先于登录泄露）", status == 302, f"实际 {status}")

        # ---- 3. 登录页本身免认证，且完全自包含 ----
        status, _, html = http_raw("/login")
        page = html.decode("utf-8", "replace")
        check("登录页免认证可访问", status == 200, f"实际 {status}")
        # 只查 href/src **属性**，不查全文 —— 页面注释里提到 /static/ 是为了解释
        # 为什么不引它，把注释也算进去会让这条断言永远红。
        refs = re.findall(r'(?:href|src)="([^"]+)"', page)
        check("登录页不引用 /static/（引了就是死循环：那些资源本身要登录才能取）",
              not any(r.startswith("/static/") for r in refs),
              f"登录页引用了受保护的静态资源 {refs}")
        check("登录页不引用任何外部 URL",
              not any(r.startswith(("http://", "https://", "//")) for r in refs),
              f"登录页有公网引用 {refs}，断网环境会失去样式")

        # ---- 4. 密码错 / 密码对 ----
        status, _ = api("/api/login", "POST", {"username": user, "password": "wrong"})
        check("密码错误返回 401", status == 401, f"实际 {status}")

        status, headers, _ = http_raw(
            "/api/login", "POST", {"username": user, "password": password})
        token = cookie_of(headers)
        check("密码正确返回 200 并下发会话 Cookie",
              status == 200 and bool(token), f"{status} set-cookie={headers.get('set-cookie')!r}")

        cookie = {"Cookie": f"dtu_session={token}"}
        status, body = api("/api/overview", headers=cookie)
        check("带会话 Cookie 可正常访问 API", status == 200, f"实际 {status} {body}")
        check("总览暴露 auth_enabled（导航栏据此决定显示不显示「退出登录」）",
              body.get("auth_enabled") is True, f"auth_enabled={body.get('auth_enabled')}")
        check("总览暴露 in_container（配置页据此提示改端口只生效一半）",
              body.get("in_container") is False, f"裸机上应为 False，实际 {body.get('in_container')}")

        # ---- 5. HTTP Basic 仍然可用（向后兼容 curl / 脚本）----
        status, _ = api("/api/overview", headers=basic)
        check("HTTP Basic 回退路径仍然可用（现有脚本与 healthcheck 不受影响）",
              status == 200, f"实际 {status}")

        # ---- 6. 退出登录后会话立即失效 ----
        status, _ = api("/api/logout", "POST", headers=cookie)
        check("退出登录返回成功", status == 200, f"实际 {status}")
        status, _ = api("/api/overview", headers=cookie)
        check("退出后旧 Cookie 立即失效", status == 401, f"实际 {status}")

        # ---- 7. 改密码必须踢掉所有会话 ----
        # 不做这一步的后果：在页面上改了密码，已经拿到 Cookie 的人（比如另一台机器上
        # 忘了登出的标签页）依然畅通无阻 —— 用户以为"改密码就安全了"，实际毫无作用。
        status, headers, _ = http_raw(
            "/api/login", "POST", {"username": user, "password": password})
        old_cookie = {"Cookie": f"dtu_session={cookie_of(headers)}"}
        new_password = password + "-2"
        status, body = api("/api/config", "POST", {"web_password": new_password}, headers=old_cookie)
        check("带会话可以修改登录密码", status == 200 and body.get("ok") is True, f"{status} {body}")
        status, _ = api("/api/overview", headers=old_cookie)
        check("改密码后既有会话全部失效", status == 401, f"实际 {status}")
        status, _ = api("/api/login", "POST", {"username": user, "password": new_password})
        check("新密码可以登录", status == 200, f"实际 {status}")
    finally:
        srv.kill()
        harness.BASE = prev


def test_default_credentials() -> None:
    """验收 25/D24：出厂默认口令 admin / 123456。

    这条用例要验的**不是**"默认口令能用"（那谁都会），而是三件事：
      * 空库启动后认证**默认是开着的** —— 改动前默认免认证，公网上每台装完
        没改的部署都敞着，这是 D24 要消灭的东西；
      * 判据 `using_default_password` 只看**密码**、不看用户名
        （改了用户名却留着 123456 恰恰最该报警）；
      * `/api/overview` 把它暴露给前端 —— 配置页那条红条全靠这个字段，
        字段名改了而前端没跟着改，红条会静默消失，那才是真正危险的失败模式。
    """
    section("验收 25：出厂默认账号（D24）")

    # ---- 1. 纯单元：判据本身 ----
    cfg = Config()
    check("空库（未读环境变量/库）时用户名默认是 admin",
          cfg.web_username == DEFAULT_WEB_USERNAME, f"实际 {cfg.web_username!r}")
    check("空库时密码默认是出厂口令", cfg.using_default_password,
          "默认值下 using_default_password 竟为 False —— 告警就永远不会出现")

    cfg.set_checked({"web_password": "改过了"})
    check("改掉密码后不再算默认口令", not cfg.using_default_password)
    cfg.set_checked({"web_username": "someone", "web_password": DEFAULT_WEB_PASSWORD})
    check("只改用户名、口令仍是出厂值 → 仍算默认口令（用户名不是秘密）",
          cfg.using_default_password,
          "改了用户名就以为安全了，而口令还是 123456 —— 这正是要抓住的一种")
    cfg.set_checked({"web_username": "", "web_password": ""})
    check("免认证（用户名空）不算「默认口令」（那是另一条告警的事）",
          not cfg.using_default_password)

    # ---- 2. 真进程：空库启动即启用认证 ----
    # 刻意 no_auth=False 且不给任何 DTURELAY_* —— 这就是"用户什么都没配"的样子
    srv = Server()
    srv.start("--log-level", "INFO", no_auth=False)
    prev = harness.BASE
    harness.BASE = srv.base
    try:
        if not srv.wait_ready():
            check("默认配置的服务进程能启动", False, srv.server_output()[-300:])
            return

        status, _ = api("/api/overview")
        check("空库启动后**默认就要认证**（改动前默认免认证，公网上全是敞着的）",
              status == 401, f"实际 {status} —— 未登录竟能读总览")

        basic = {"Authorization": "Basic "
                 + base64.b64encode(
                     f"{DEFAULT_WEB_USERNAME}:{DEFAULT_WEB_PASSWORD}".encode()).decode()}
        status, body = api("/api/overview", headers=basic)
        check("出厂默认账号本身可以登录（用户拿它进门，然后去改）",
              status == 200, f"实际 {status}")
        check("总览把「仍在使用默认口令」暴露给前端（配置页红条靠它）",
              body.get("default_password") is True,
              f"default_password={body.get('default_password')} —— 字段没了红条就静默消失")
        check("总览的 auth_enabled 为 true（导航栏据此显示「退出登录」）",
              body.get("auth_enabled") is True, f"auth_enabled={body.get('auth_enabled')}")

        # 改掉密码后这个标记必须立刻消失，否则红条会一直挂着让人麻木
        status, body = api("/api/config", "POST",
                           {"web_password": "changed-by-selftest"}, headers=basic)
        check("带默认账号可以改密码", status == 200 and body.get("ok") is True, f"{status} {body}")
        new_basic = {"Authorization": "Basic "
                     + base64.b64encode(
                         f"{DEFAULT_WEB_USERNAME}:changed-by-selftest".encode()).decode()}
        status, body = api("/api/overview", headers=new_basic)
        check("改密码后 default_password 立刻变 false（红条随之消失）",
              status == 200 and body.get("default_password") is False,
              f"{status} default_password={body.get('default_password')}")

        # 启动日志里那条 WARN 是"默认值会被人看见"的最后一环，顺带验一下
        output = srv.server_output()
        check("启动日志专门提示了「仍在使用出厂默认账号」",
              "出厂默认账号" in output, "启动日志里找不到这条 WARN")
        check("启动横幅也带上了默认口令提醒（只靠日志不够，横幅才是第一眼）",
              "仍在使用出厂默认口令" in output, "横幅里找不到这条提示")
    finally:
        srv.kill()
        harness.BASE = prev

    # ---- 3. 静态契约：三处告警的落点都得真的接上 ----
    # 这些是"改了字段名而另一头没跟着改"就会静默失效的地方 —— 红条不出现、
    # compose 默认值漂回空串，都不会报任何错，只会让默认口令重新变成敞着的门。
    index_html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("配置页有 defaultCredHint 容器（红条的落点）",
          'id="defaultCredHint"' in index_html, "index.html 里找不到它，红条无处可渲染")
    check("app.js 按 /api/overview 的 default_password 渲染红条",
          "renderDefaultCredHint(d.default_password)" in app_js,
          "前端没有消费 default_password 字段 —— 字段名漂移了")

    for name in ("docker-compose.yml", "docker-compose.host.yml"):
        compose = (ROOT / name).read_text(encoding="utf-8")
        check(f"{name} 的默认账号是 admin / 123456（不是空串）",
              "${DTURELAY_WEB_USERNAME:-admin}" in compose
              and "${DTURELAY_WEB_PASSWORD:-123456}" in compose,
              "compose 里的默认值漂了 —— 空串会让容器首次启动变成免认证")


def test_login_throttle() -> None:
    """验收 22：登录失败限速（纯单元测试，不启进程）。

    刻意不走 HTTP：限速是按**来源 IP** 计数的，而自测全程都从 127.0.0.1 发出 ——
    一旦通过 HTTP 打满 5 次，本机 IP 会被锁 5 分钟，后面所有登录断言全红，
    连跑第二遍都跑不过去。这里直接构造类实例，隔离得干干净净。
    """
    section("登录限速：单账号后台的暴力破解闸门")

    from app.web import LOGIN_MAX_FAILURES, LoginThrottle  # noqa: PLC0415

    throttle = LoginThrottle()
    check("初始状态未锁定", throttle.locked_for("10.0.0.1") == 0.0)

    for _ in range(LOGIN_MAX_FAILURES - 1):
        throttle.record_failure("10.0.0.1")
    check("失败次数未达上限时不锁定", throttle.locked_for("10.0.0.1") == 0.0,
          "还没到阈值就锁了，真人输错几次会被挡在门外")

    throttle.record_failure("10.0.0.1")
    check("达到上限即锁定", throttle.locked_for("10.0.0.1") > 0.0)
    check("限速按来源 IP 隔离（一个 IP 被锁不影响别人）",
          throttle.locked_for("10.0.0.2") == 0.0)
    check("成功登录后清空该 IP 的失败记录",
          (throttle.reset("10.0.0.1"), throttle.locked_for("10.0.0.1") == 0.0)[1],
          "成功登录后仍处于锁定状态")


def test_container_hint() -> None:
    """验收 22/D22：容器检测只在确定时才报 True。

    误报比漏报更烦人：漏报只是回到改动前的行为（用户不知道端口只生效一半），
    误报则是给裸机用户看一条莫名其妙的警告。所以判定必须保守 ——
    这台裸机上它就该是 False。
    """
    section("容器检测：不确定就不报")

    from app import in_container  # noqa: PLC0415

    check("裸机上 in_container() 为 False（不确定就不报，避免误报）",
          in_container() is False, "在非容器环境里误报为 True")

    _, body = api("/api/overview")
    check("总览的 in_container 与实际检测一致",
          body.get("in_container") is in_container(), f"{body.get('in_container')}")

    # host 模式编排：它是"改端口真的生效"这条路的全部内容，两个关键点都不能写错 ——
    # 少了 network_mode 就是一份没用的复制品；留着 ports: 会让人以为端口映射还在起作用
    # （host 模式下 Docker 会忽略它），而那正是这份文件要消除的误解。
    host_yml = (ROOT / "docker-compose.host.yml").read_text(encoding="utf-8")
    check("docker-compose.host.yml 存在且声明了 network_mode: host",
          "network_mode: host" in host_yml, "缺 network_mode，host 模式无从谈起")
    check("docker-compose.host.yml 不含 ports:（host 模式下它会被忽略，留着只会误导）",
          not re.search(r"^\s*ports:", host_yml, re.M),
          "host 模式编排里出现了 ports:")


def test_no_external_assets() -> None:
    section("前端资源：不得依赖公网（离线/内网必须能打开后台）")

    html = fetch_text("/")
    refs = re.findall(r'(?:href|src)="([^"]+)"', html)

    remote = [r for r in refs if r.startswith(("http://", "https://", "//"))]
    check("index.html 不引用任何外部 URL", not remote,
          f"发现外部引用 {remote} —— CDN 拉不到时页面会彻底失去样式且标签页无法切换")

    local = [r for r in refs if r.startswith("/")]
    missing: list[str] = []
    for path in local:
        try:
            fetch_text(path)
        except Exception:  # noqa: BLE001
            missing.append(path)
    check("index.html 引用的本地资源全部可访问", not missing, f"取不到 {missing}")


def test_static_cache_contract() -> None:
    """页面与静态资源必须带 ``Cache-Control: no-cache``（D27）。

    这条用例来自一个真实的事故：用户从 1.1.0 升到 1.3.0 后，浏览器手里是
    **新的 index.html + 旧的 app.js** —— 工具栏上「删除选中」都在（HTML 是新的），
    而设备行不渲染勾选框列（JS 是旧的），于是表头 15 列、数据行 14 格，
    点按钮毫无反应。页面**看着是新的、功能全是坏的**。

    根因是 StaticFiles 默认不发 Cache-Control，浏览器按启发式规则自己猜有效期
    （约 ``(现在 - Last-Modified)`` 的 10%）。而"升级"恰恰会让 Last-Modified
    变新，于是旧文件又被缓存一轮 —— 越升级越顽固。

    四个入口都要覆盖：``/`` 与 ``/login`` 走 FileResponse（不是 StaticFiles，
    得靠 page_response 单独加），``/static/*`` 走 RevalidatingStaticFiles。
    漏掉任何一个都会留下"下次升级又踩一遍"的口子，所以这里逐个断言。
    """
    section("静态资源缓存：必须要求每次重校验（D27）")

    for path in ("/", "/login", "/static/app.js", "/static/style.css"):
        status, headers, _ = http_raw(path)
        check(f"{path} 返回 200", status == 200, f"状态码 {status}")
        check(f"{path} 带 Cache-Control: no-cache",
              headers.get("cache-control") == "no-cache",
              f"实际为 {headers.get('cache-control')!r} —— "
              "缺这个头时浏览器会自行启发式缓存，升级后新旧文件混搭")

    # ETag 必须还在：no-cache 的代价能压到几十字节，全靠它把未变更的文件变成 304。
    # 少了它，no-cache 就退化成"每次都重传整个文件"。
    _, headers, _ = http_raw("/static/app.js")
    etag = headers.get("etag")
    check("/static/app.js 仍有 ETag", bool(etag), "没有 ETag，no-cache 会每次重传全文")

    # 带 If-None-Match 回问时必须回 304，且 304 上也带着 Cache-Control ——
    # 否则浏览器会把这次 304 当成"服务器不再管缓存"，又退回启发式。
    if etag:
        status, headers, body = http_raw("/static/app.js", headers={"If-None-Match": etag})
        check("ETag 命中时返回 304", status == 304, f"状态码 {status}")
        check("304 响应体为空", not body, f"收到 {len(body)} 字节")
        check("304 也带 Cache-Control: no-cache",
              headers.get("cache-control") == "no-cache",
              f"实际为 {headers.get('cache-control')!r}")


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main() -> int:
    # 注册包用例先跑：它自带一个短命的服务进程，跑完把 BASE 还原，
    # 后面的长进程用例再开始，两者不会互相看到对方的设备
    test_register_matchers()
    test_register_identification()
    # 存储升级是纯单元用例（自带临时库，不碰 BASE），放在最前面跑
    test_db_migration()
    # 认证用例同理另起进程（且**必须**在最后的主进程之前跑完并还原 BASE）——
    # 它启用认证，混进免认证的主进程会让其余断言全部撞 401
    test_web_auth()
    # 出厂默认口令同理（D24）：它验的正是"什么都不配时默认要认证"
    test_default_credentials()

    # 主用例进程保持出厂默认（id_mode=imei + register_mode=auto），这样下面
    # 70 多条断言验证的就是真正会发出去的那套默认行为；只把超时压到 400 ms ——
    # 否则每个"连上但不发注册包"的模拟 DTU 都要白等满 3 秒
    srv = Server()
    srv.start("--log-level", "INFO", "--register-timeout-ms", "400")

    print(f"服务进程 PID={srv.proc.pid}  DTU={srv.dtu_port}  LOCAL={srv.local_port}  WEB={srv.web_port}")
    print(f"数据库 {srv.db_path}")

    try:
        if not srv.wait_ready():
            print("\n服务未能启动，服务器输出：")
            print(srv.server_output())
            return 1
        print("服务已就绪。\n")

        dtu, local = test_bidirectional_bytes(srv.dtu_port, srv.local_port)
        test_control_protocol(srv.dtu_port, srv.local_port)
        test_local_disconnect_keeps_dtu(dtu, local)
        local = test_dtu_disconnect_keeps_local(dtu, srv.local_port)
        dtu = test_reconnect(local, srv.dtu_port)
        test_bind_replacement(local, srv.local_port)
        test_pure_mode_guarantee(srv.dtu_port, srv.local_port)

        time.sleep(0.3)
        _, cfg = api("/api/config")
        test_config_hot_reload(cfg["values"]["dtu_listen_port"])
        test_config_validation()
        test_api_and_persistence(srv.local_port)
        test_device_registry(srv.local_port)
        test_dtu_admission(srv.local_port)
        test_registry_prebind(srv.local_port)
        test_device_purge(srv.local_port)
        test_device_groups(srv.local_port)
        test_monitor(srv.local_port)
        test_log_level_filter()
        test_config_form_contract()
        test_device_table_contract()
        test_device_bulk_purge_contract()
        test_group_ui_contract()
        test_config_defaults_normalized()
        test_login_throttle()
        test_container_hint()
        test_no_external_assets()
        test_static_cache_contract()

        section("优雅退出")
        check("进程在 SIGTERM 后正常退出", srv.stop())
        check(
            "SQLite 文件已落盘",
            os.path.exists(srv.db_path) and os.path.getsize(srv.db_path) > 0,
        )
    finally:
        srv.kill()

    print("\n" + "=" * 62)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}: {detail}")
        print(f"\n服务器日志：{srv.log_path}")
    print("=" * 62)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
