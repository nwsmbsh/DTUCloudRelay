# DTUCloudRelay —— 单进程透传服务
#
# 镜像里只有运行必需的三样东西：app/、run.py、requirements.txt。
# tools/ 与 docs/ 刻意不打包（见 docs/DESIGN.md §10）—— 它们是开发期验证工具，
# 在容器里既没有部署价值，也跑不了完整链路（selftest 要拉起子进程 + 随机端口）。
#
# Docker 在这里只是**分发方式**，不改变项目形态：仍然是单进程、单 event loop、
# 标准库 sqlite3，没有 ORM、没有 sidecar、没有编排依赖。

FROM python:3.13-slim

# 时区。日志时间戳用的是本地时间（app/__init__.py 的 now_iso），容器默认 UTC
# 会让日志和现场对不上 —— 排障时最容易踩的一个坑。
# tzdata 必须显式装：TZ 只是个环境变量，真正的时区数据在 /usr/share/zoneinfo，
# 没有它 TZ 就是个摆设，localtime() 照样返回 UTC。
ENV TZ=Asia/Shanghai
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

# LANG 必须显式设成 UTF-8。容器里 locale 常常是 C/POSIX，此时日志里的中文会
# 全部退化成 '?' —— harden_stdio() 只保证"不因编码崩掉"，不保证"还看得懂"。
ENV LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 依赖单独一层：之后只改业务代码时不会触发重装。
# fastapi / uvicorn[standard] 全都有 manylinux 预编译 wheel（含 uvloop、httptools），
# 所以不需要 gcc，单阶段构建就够，不用 multi-stage。
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY app/ ./app/
COPY run.py ./
COPY docker/healthcheck.py /usr/local/bin/healthcheck.py

# 非 root 运行。data 目录在这里就建好并归 relay 所有 —— 具名卷首次挂载时会
# 继承镜像里该路径的属主，否则容器内的非 root 用户根本写不了库文件。
RUN useradd --create-home --uid 10001 relay \
 && mkdir -p /app/data \
 && chown -R relay:relay /app
USER relay

# SQLite 库 + WAL + 备份都在这一个目录里，是唯一的持久化状态
VOLUME ["/app/data"]

EXPOSE 9000 9001 9090

# 健康检查单独放一个脚本：带 web_username 时 /api/health 会返回 401，
# 一行式的 shell 检查会把"服务活着但要求认证"误判成不健康（详见该文件注释）
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "/usr/local/bin/healthcheck.py"]

# exec 形式：python 直接成为 PID 1，docker stop 的 SIGTERM 直达进程。
# uvicorn 的 serve() 会装 SIGTERM/SIGINT 处理器，于是走
# relay.stop() → db.flush() → db.close() 的优雅退出路径，不会丢 WAL。
CMD ["python", "run.py"]
