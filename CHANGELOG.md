# 更新日志

本项目自 `1.3.1` 起以 MIT 许可证开源，本文件从该版本开始记录。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [1.3.1] - 2026-12-04

首个开源版本。

### 核心功能

- 云端双向 TCP 透传：DTU 与本地开发机分别主动连入，云端只搬字节、不解析任何协议
- 设备识别：注册包（IMEI）/ 源 IP / `ip:port` 三种模式
- 注册包识别：`auto` / `line` / `imei` / `none`，识别失败一律 fail-open
- Web 管理后台：总览 / 设备 / 日志 / 配置，登录认证（保留 HTTP Basic 兼容）
- 设备台账、设备分组、批量删除、未绑定期报文监测
- 无人值守部署：`BIND` 预绑定 + 客户端退避重试
- Docker 镜像与两种编排（默认网络模式 / host 网络模式）
- 本地调试工具：`local_client.py`、`gui_client.py`（内置 Modbus RTU / DL/T 645 协议主站）

### 安全

- 出厂默认账号 + 启动告警提醒改密
- 登录限速（连续失败 5 次锁 5 分钟）
- `dtu_allow_ids` / `dtu_allow_ips` / `local_allow_ips` 接入白名单
