# 离线部署说明

这个包在服务器上**不需要联网、不需要装 Python、不需要构建环境**，只需要 Docker。

## 三步

```bash
# 1. 拷到服务器并解开
scp dtu-cloud-relay-1.3.1-deploy.tar user@server:/opt/
ssh user@server
cd /opt && tar xf dtu-cloud-relay-1.3.1-deploy.tar
cd dtu-cloud-relay-1.3.1

# 2. 填 Web 后台的账号密码（默认是 admin / 123456，公开口令，务必改掉）
cp .env.example .env && vi .env

# 3. 一条命令搞定：载入镜像 → 启动 → 等健康检查
./deploy.sh
```

跑完看到 `STATUS` 是 `healthy` 就成了，浏览器打开 `http://<服务器IP>:9090`。
**出厂默认账号是 `admin` / `123456`，空库首次启动即为启用认证**（不是免认证），
打开后台会先跳到登录页（不是浏览器那个原生弹窗）。但 `123456` 是公开的，
它只挡得住自动扫描器 —— 装完请立刻改成自己的密码，否则启动日志和配置页会一直提醒。

## 包里有什么

| 文件 | 说明 |
| --- | --- |
| `dtu-cloud-relay-1.3.1-image-amd64.tar.gz` | 镜像本体。`docker load` 载入，不需要 registry |
| `docker-compose.yml` | 默认编排：端口映射 + 具名卷 + 日志轮转。已去掉 `build:`、加上 `pull_policy: never` |
| `docker-compose.host.yml` | **host 网络模式**编排。用它部署时，Web 配置页改端口**真的生效**（见下面「端口」一节） |
| `deploy.sh` | 上面那三步的自动化版本 |
| `.env.example` | 密钥模板，复制成 `.env` 填 |
| `DEPLOY.md` | 本文件 |

## 别忘了放行端口

| 端口 | 用途 | 建议 |
| --- | --- | --- |
| `9000` | DTU 接入 | 对公网开放，现场 DTU 主动连这里 |
| `9001` | 本地采集软件接入 | 对公网开放，建议配合 `local_allow_ips` 白名单 |
| `9090` | Web 管理后台 | **仅对办公网段开放，且务必设密码** |

云服务器除了安全组，本机防火墙（`ufw` / `firewalld`）也要放行。

## 验证装好了

```bash
docker compose ps                                  # STATUS 应为 healthy
docker logs dtu-relay | grep 服务启动               # 应显示监听 9000 / 9001
curl -s localhost:9090/api/health                  # 无认证时返回 {"status":"ok",...}
```

现场 DTU 上电连上来之后，Web 设备页应该立刻长出一行，**第一列是 15 位 IMEI**。
如果显示成源 IP 加黄色「无注册包」，说明注册包格式和 `register_mode` 对不上，
用 `tools/capture_register.py` 抓一次原始字节（见主 README）。

## 改配置

优先级是 **数据库 > 环境变量 > 代码默认值**。这条在容器里最容易踩：

- **首次部署（空库）**：`.env` 里的 `DTURELAY_*` 说了算
- **之后要改**：在 Web 配置页改 —— 写进数据库，端口类改完热生效，不用重建容器
- **改了 `.env` 没反应**：说明库里已经存了该项，环境变量被数据库盖住了。
  要么在页面上改，要么 `docker compose down -v` 清库重来（会丢全部设备与日志）

### 🔴 端口：Web 配置页改不完（默认网络模式）

**在 Web 配置页改 `dtu_listen_port`，容器内部会真的换端口，但宿主机映射不会跟着变**
（Docker 的映射在容器创建时就固定了）。结果就是"服务改了、DTU 连不上"。
服务跑在容器里时，**配置页的「监听配置」卡片顶部会直接给出这条警告**，不用等到 DTU 连不上才猜。

两条路：

```bash
# 路 A：容器内外一起改（保持默认网络模式）
vi docker-compose.yml     # ports: "10067:10067"
vi .env                   # DTURELAY_DTU_LISTEN_PORT=10067
docker compose up -d

# 路 B：改用 host 网络模式 —— 改端口就真的生效，不用重建容器
docker compose -f docker-compose.host.yml up -d
```

**路 B 推荐给"端口肯定要改"的场景**：容器直接用宿主机网络栈，没有 NAT、没有映射，
Web 页改什么宿主机就在听什么。它顺带修好下面那个 `local_allow_ips` 的坑。
代价：仅 Linux 支持（Docker Desktop for Mac/Windows 的 host 模式指的是那台 VM），
且三个端口直接占用宿主机、不再隔离。

最省事的仍然是**别改端口，让现场 DTU 填 `9000`**（默认值），省掉一整类排查。

### 🔴 `local_allow_ips` 在容器里会挡自己（默认网络模式）

容器内看到的来源 IP 是 Docker 网关地址（如 `172.20.0.1`），不是真实客户端 IP。
所以**默认网络模式下这一项留空**，改用云服务器防火墙限制 9001 的入站来源。
走 `docker-compose.host.yml`（host 模式）则这一项可以正常使用。

Web 后台的登录认证不受影响，两种模式都照常可用。

## 登录

**出厂默认账号 `admin` / `123456`** —— 空库首次启动就是启用认证，打开后台会跳到
`/login` 登录页（不是浏览器那个原生弹窗）。登录后发一个会话 Cookie，导航栏右侧有「退出登录」。

> ⚠️ **`123456` 是公开口令，只挡得住自动扫描器** —— 装完请立刻在配置页改成自己的密码。
> 改之前，启动日志、启动横幅和配置页顶部红条会一直提醒。想彻底关掉认证就把
> `DTURELAY_WEB_USERNAME` 与 `DTURELAY_WEB_PASSWORD` **一起留空**（只留一个会被校验拒绝）。

- 进程重启后需要重新登录（会话存内存，不落库）
- 在页面上改密码会让**所有已登录会话立即失效**
- 连续输错 5 次锁 5 分钟（按来源 IP）
- 改了用户名但密码还是 `123456`，**仍然算"在用默认口令"**（判据只看密码）
- `curl -u user:pass` 仍然可用（HTTP Basic 作为回退保留）

## 数据与备份

只有一处持久化状态：`/app/data/`，挂在具名卷 `dtu-relay_relay-data` 上。
容器删了、重建了都不丢，只有 `docker compose down -v` 才会没。

```bash
# 备份（WAL 模式下必须连 -wal 一起拷，只拷 .db 是不完整的）
docker run --rm -v dtu-relay_relay-data:/data -v "$PWD:/backup" alpine \
    tar czf /backup/relay-$(date +%F).tgz -C /data .
```

## 常用运维命令

```bash
docker compose logs -f        # 跟日志（等同裸机跑 run.py 的 stdout）
docker compose restart        # 重启，数据不丢
docker compose down           # 停止并删容器，数据保留在卷里
docker compose down -v        # 停止并删库（设备/日志/配置全清）
docker compose up -d          # 再次启动
```

## 出问题了看这里

| 现象 | 处理 |
| --- | --- |
| 容器一直 `unhealthy` | 设了 `web_username` 后 `/api/health` 返回 401，健康检查脚本已把 401 当存活。若仍不健康，多半是 `web_port` 被改过而健康检查还在探 9090 —— 覆写 `healthcheck.test` 或设 `DTURELAY_WEB_PORT` |
| 启动即报 `unable to open database file` | 只在把具名卷换成 `./data:/app/data` 后出现。容器以非 root（uid 10001）运行，需 `sudo chown -R 10001:10001 ./data` |
| 日志时间戳差 8 小时 | 时区没生效。本镜像已装 `tzdata`，确认用的是本包的镜像 |
| `docker compose up` 报 registry 相关错误 | 镜像没 load 成功。`docker images \| grep dtu-cloud-relay` 确认，没有就重跑 `./deploy.sh` |
| 设备页一直是空的 | DTU 没连上来。确认 9000 已放行，`docker logs dtu-relay \| grep DISCONNECT` 看有没有连过又断了 |

更多排查（心跳包、Modbus 转换、`BIND` 失败等）见主 `README.md` 的故障排查一节。
