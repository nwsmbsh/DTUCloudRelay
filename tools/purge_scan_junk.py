#!/usr/bin/env python3
"""清理设备页上的"垃圾接入"（公网扫描器留下的假设备）。

## 为什么会有垃圾

9000 端口必须对公网开放（现场 DTU 主动连进来），而它**默认没有任何准入门槛**：
任何连上来的 TCP 都会在设备页占一行。典型特征就是截图里那样 ——

    设备标识 = 源 IP、状态「无注册包」、累计接收几十字节、累计发送 0 B

那是扫描器，不是你的设备。真正的门槛是后台的「DTU 接入标识白名单」
（``dtu_allow_ids``）：扫描器永远发不出合法 IMEI，填上你自己的 IMEI 就能挡干净。

## 这个脚本干什么

已经落库的那些垃圾行**不会被白名单追溯清除** —— 白名单只管新连接。这个脚本调用
后台 REST API 把历史垃圾行删掉，判定标准与页面上「删除」按钮**完全一致**：

    删 —— 不在线、且台账里没登记（即扫描器留下的那类行）
    留 —— 在线设备（后台 409 拒绝，删了也会被下一次 counters flush 写回来）
    留 —— 台账里登记过的设备（那是你自己录的部署清单）

删除是彻底的：devices 行 + 该设备的日志 + 台账登记一起删（同页面上「删除」按钮，
不是「移除登记」）。

## ⚠️ 默认只预览，不删

一条**离线**的真设备（比如你的 DTU 刚好断了）同样满足"离线且未登记"，所以这个
脚本默认只列出来给你看。确认名单里没有真设备，再加 ``--apply`` 真删。

## 用法

    # 0. 顺手体检：白名单到底生效了没有（见下面「环境变量被数据库压掉」）
    python tools/purge_scan_junk.py --url http://127.0.0.1:9090 --show-config

    # 1. 预览（默认就是预览，不删任何东西）
    python tools/purge_scan_junk.py --url http://127.0.0.1:9090

    # 2. 确认名单里全是扫描器后，真删
    python tools/purge_scan_junk.py --url http://127.0.0.1:9090 --apply

    # 后台设了用户名密码时（也支持 --user 不传密码，会提示输入）
    python tools/purge_scan_junk.py --url http://你的服务器:9090 -u admin

    # 更保守：只删标识以某段开头的
    python tools/purge_scan_junk.py --url http://127.0.0.1:9090 --match 45.198.224.

## 环境变量被数据库压掉（"设置不起作用"的最常见原因）

配置优先级是 **数据库 > 环境变量 > 代码默认值**（app/config.py）。而 Web 配置页
保存时会把表单里**所有**字段一起提交，于是：

  1. 你在页面上改过一次任何配置并保存 → 20 多个字段（含当时为空的
     ``dtu_allow_ids = ""``）全部落库；
  2. 之后你在 docker-compose.yml 里加 ``DTURELAY_DTU_ALLOW_IDS=<你的IMEI>`` 重启
     —— **不生效**，因为库里那条空串优先级更高。

``--show-config`` 会把库里实际存了什么、当前生效的是什么打出来，一眼可判。
判断出是这个原因后，直接在**配置页**把 IMEI 填进「DTU 接入标识白名单」并保存即可
（页面写库，永远优先）。

只依赖标准库，不用装 requests。认证走 HTTP Basic —— 后台的登录页是给浏览器用的，
脚本用 Basic 最省事（web.py 里刻意保留了这条回退路径）。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

#: 与准入直接相关的配置项，--show-config 会重点标出来
ADMISSION_KEYS = ("dtu_allow_ids", "dtu_allow_ips", "local_allow_ips", "id_mode", "register_mode")


def request(url: str, method: str = "GET", auth: str | None = None, payload=None):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Basic " + auth
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw).get("error", raw)
        except (ValueError, AttributeError):
            detail = raw
        if exc.code == 401:
            detail = "需要登录（加 -u 用户名，或检查密码）"
        raise SystemExit(f"请求失败 {method} {url} → HTTP {exc.code}：{detail}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"连不上 {url}：{exc.reason}") from None
    return json.loads(body) if body else {}


def is_junk(row: dict, match: str) -> bool:
    """判定一行是不是扫描器垃圾。任何一条不满足就保留 —— 宁可少删，不可误删。"""
    if row.get("online"):
        return False                       # 在线：后台会 409 拒绝，且删了也会被写回来
    if row.get("registered"):
        return False                       # 台账里登记过：那是你自己录的设备
    if match and not str(row.get("device_key", "")).startswith(match):
        return False                       # 指定了前缀就只删匹配的
    return True


def show_config(base: str, auth: str | None) -> int:
    """打印准入相关配置的**当前生效值**，用于诊断"设置不起作用"。"""
    values = request(f"{base}/api/config", auth=auth).get("values", {})
    print("当前生效的准入相关配置（来自 /api/config）：")
    for key in ADMISSION_KEYS:
        print(f"  {key:<16} = {values.get(key)!r}")

    ids = str(values.get("dtu_allow_ids") or "").strip()
    print()
    if not ids:
        print("❌ 标识白名单是空的 —— 公网 9000 端口上任何连上来的 TCP 都会占一行。")
        print("   去「系统配置 → DTU 接入标识白名单」填上你的 IMEI（逗号分隔）并保存。")
        print("   注意：**识别不出注册包的连接在名单非空时会被直接拒绝**，所以")
        print("   先确认设备页上那台真 DTU 的标识是 15 位 IMEI，再把它填进去。")
        print()
        print("   如果你在 docker-compose.yml 里设了 DTURELAY_DTU_ALLOW_IDS 却没生效：")
        print("   那就是被数据库里的旧值压掉了（优先级 数据库 > 环境变量）。")
        print("   判断方法：上面这行如果是空串而你 env 里明明写了 IMEI，就是这个原因 ——")
        print("   直接去配置页填、点保存即可（页面写库，永远优先）。")
    else:
        print(f"✅ 标识白名单已生效：{ids}")
        print("   名单外的连接（含所有扫描器）会被拒，且**不在设备页留行**。")
        print("   被拒时日志里有一条「DTU 接入被标识白名单拒绝」")
        print("   —— 若真 DTU 也连不上了，先去「实时日志」里找这条。")
        print()
        print("   已经落库的历史垃圾行不会被追溯清除，用本脚本（不加 --show-config）清理。")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="清理设备页上由公网扫描器留下的假设备（默认只预览；在线/已登记的绝不删）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--url", default="http://127.0.0.1:9090", help="后台地址")
    ap.add_argument("-u", "--user", default="", help="后台用户名（未启用认证时留空）")
    ap.add_argument("-p", "--password", default="", help="后台密码（省略则交互输入）")
    ap.add_argument("--match", default="", help="只处理设备标识以此开头的行（如 45.198.224.）")
    ap.add_argument("--apply", action="store_true", help="真的删除（不加则只预览）")
    ap.add_argument("--show-config", action="store_true", help="只体检准入配置是否生效，不碰设备")
    args = ap.parse_args(argv)

    base = args.url.rstrip("/")
    auth = None
    if args.user:
        password = args.password or getpass.getpass(f"后台密码（{args.user}）：")
        auth = base64.b64encode(f"{args.user}:{password}".encode()).decode()

    if args.show_config:
        return show_config(base, auth)

    data = request(f"{base}/api/devices", auth=auth)
    items = data.get("items", [])
    targets = [row for row in items if is_junk(row, args.match)]

    print(f"设备页共 {len(items)} 行，判定为垃圾（离线且未登记）的 {len(targets)} 行：")
    for row in targets:
        print(
            f"  - {row.get('device_key')}"
            f"  源IP={row.get('ip') or '—'}"
            f"  累计收={row.get('rx_bytes', 0)}B"
            f"  重连={row.get('conn_count', 0)}次"
            f"  下线原因={row.get('last_close_reason') or '—'}"
        )
    if not targets:
        print("没有需要清理的行（在线设备与台账已登记的设备都不会被删）。")
        return 0

    if not args.apply:
        print()
        print("⚠️  以上均**未删除**。请先逐行确认里面没有你的真设备")
        print("   （真 DTU 若刚好离线、且没在台账里登记，同样会落进这个名单）。")
        print("   确认无误后，加上 --apply 再跑一次。")
        print("   想缩小范围：--match <标识前缀>，例如 --match 45.198.224.")
        return 0

    failed = 0
    for row in targets:
        key = urllib.parse.quote(str(row["device_key"]), safe="")
        try:
            request(f"{base}/api/devices/{key}", method="DELETE", auth=auth)
            print(f"  已删除 {row['device_key']}")
        except SystemExit as exc:
            failed += 1
            print(f"  删除失败 {row['device_key']}：{exc}")
    print(f"\n完成：成功 {len(targets) - failed} 行，失败 {failed} 行。")
    print("记得去「系统配置」把 DTU 接入标识白名单填上，否则新的垃圾还会继续来。")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
