#!/usr/bin/env bash
# 离线部署：载入镜像 → 检查密钥 → 启动 → 等健康检查。
# 在解压出来的目录里直接执行：  ./deploy.sh
#
# 镜像名在打包时由 tools/package.sh 填进来，不用手改。
set -euo pipefail

IMAGE="__IMAGE__"
cd "$(dirname "$0")"

die() { echo "错误：$*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "服务器上没装 docker"
docker compose version >/dev/null 2>&1 || die "没装 docker compose 插件（需要 docker-compose v2）"
docker info >/dev/null 2>&1 || die "docker 守护进程没起来"

# ---- 1. 载入镜像 ----
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "[1/3] 镜像 $IMAGE 已存在，跳过载入"
else
    tarball=$(ls ./*-image-*.tar.gz 2>/dev/null | head -1 || true)
    [ -n "$tarball" ] || die "当前目录找不到 *-image-*.tar.gz"
    echo "[1/3] 载入镜像 $IMAGE（$(du -h "$tarball" | cut -f1)，需要一会儿）..."
    gunzip -c "$tarball" | docker load
fi

# ---- 2. 密钥 ----
if [ -f .env ]; then
    echo "[2/3] 已存在 .env，沿用"
else
    cp .env.example .env
    chmod 600 .env
    echo "[2/3] 已生成 .env（权限 600）"
fi

set -a; . ./.env; set +a
# 出厂默认是 admin / 123456（D24）：空库首次启动即为**启用认证**，
# 而不是改动前的免认证。但 123456 是公开的，所以这里要催一次。
if [ -z "${DTURELAY_WEB_USERNAME:-}" ]; then
    echo
    echo "  ※ 警告：DTURELAY_WEB_USERNAME 为空 —— Web 后台【免认证】运行。"
    echo "    任何能访问 9090 端口的人都能看到你的全部设备 IP、通信时间与日志。"
    echo "    建议现在编辑 .env 填上用户名与密码，然后重新执行 ./deploy.sh。"
    echo
elif [ "${DTURELAY_WEB_PASSWORD:-}" = "123456" ]; then
    echo
    echo "  ※ 警告：Web 后台仍是出厂默认口令（${DTURELAY_WEB_USERNAME} / 123456）。"
    echo "    这个口令是公开的，只挡得住自动扫描器 —— 请编辑 .env 改成自己的密码，"
    echo "    或在后台的配置页改（改了立即生效，不用重建容器）。"
    echo
fi

# ---- 3. 启动 ----
echo "[3/3] 启动 ..."
docker compose up -d

echo
echo "等待健康检查通过 ..."
for _ in $(seq 1 30); do
    status=$(docker inspect --format '{{.State.Health.Status}}' dtu-relay 2>/dev/null || echo unknown)
    [ "$status" = "healthy" ] && break
    sleep 2
done

docker compose ps
echo
echo "  Web 后台   http://<服务器IP>:9090"
echo "  DTU 接入   9000"
echo "  本地接入   9001"
echo
echo "  放行端口：9000 与 9001 需对公网开放；9090 建议只对办公网段开放。"
echo "  改配置：Web 配置页（写进库、端口类热生效），或改 .env 后 down -v 清库重来。"
echo
echo "  ※ 想改端口就生效？当前用的是默认网络模式，Docker 的端口映射在容器创建时"
echo "    就固定了，改容器内监听不会重写宿主机规则。改用 host 网络模式即可："
echo "        docker compose -f docker-compose.host.yml up -d"
echo "    代价：仅 Linux 支持，且这三个端口直接占用宿主机（见文件内注释）。"
