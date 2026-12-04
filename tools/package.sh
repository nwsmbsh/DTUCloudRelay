#!/usr/bin/env bash
# 生成离线部署包（dist/）。把 dist/ 里的 tar 拷到服务器就能部署 ——
# 服务器不需要联网、不需要装 Python、不需要构建环境。
#
#   bash tools/package.sh                  # 按本机架构打包（默认）
#   bash tools/package.sh --arch arm64     # 目标服务器是 ARM
#   bash tools/package.sh --no-build       # 复用本地已有镜像，不重新构建
#
# 产出：
#   dist/dtu-cloud-relay-<ver>-image-<arch>.tar.gz   仅镜像，docker load 即用
#   dist/dtu-cloud-relay-<ver>-deploy.tar            完整离线包（镜像 + 编排 + 脚本 + 说明）
#   dist/dtu-cloud-relay-<ver>-src.tar.gz            源码包，服务器上自行 build（跨架构用）
#   dist/SHA256SUMS
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"

ARCH=""
DO_BUILD=1
while [ $# -gt 0 ]; do
    case "$1" in
        --arch)     ARCH=${2:?--arch 需要一个值}; shift 2 ;;
        --no-build) DO_BUILD=0; shift ;;
        -h|--help)  sed -n '2,15p' "$0"; exit 0 ;;
        *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
done

VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' app/__init__.py | head -1)
[ -n "$VERSION" ] || { echo "读不到 app/__init__.py 里的 __version__" >&2; exit 1; }
IMAGE="dtu-cloud-relay:$VERSION"
NAME="dtu-cloud-relay-$VERSION"

command -v docker >/dev/null || { echo "没装 docker" >&2; exit 1; }
docker info >/dev/null 2>&1 || {
    echo "docker 守护进程没起来（Windows 上先启动 Docker Desktop）" >&2; exit 1; }

PLATFORM_ARGS=()
[ -n "$ARCH" ] && PLATFORM_ARGS=(--platform "linux/$ARCH")

if [ "$DO_BUILD" = 1 ]; then
    echo "==> 构建镜像 $IMAGE ${ARCH:+（linux/$ARCH）}"
    docker build "${PLATFORM_ARGS[@]}" -t "$IMAGE" .
else
    docker image inspect "$IMAGE" >/dev/null 2>&1 \
        || { echo "本地没有 $IMAGE，去掉 --no-build 重新跑" >&2; exit 1; }
    echo "==> 复用已有镜像 $IMAGE"
fi

IMAGE_ARCH=$(docker image inspect "$IMAGE" --format '{{.Architecture}}')
IMG_TAR="$NAME-image-$IMAGE_ARCH.tar.gz"

DIST="$ROOT/dist"
STAGE="$DIST/.stage"
rm -rf "$DIST"
mkdir -p "$STAGE/$NAME"

echo "==> 导出镜像（docker save | gzip，几百 MB，慢一点）..."
docker save "$IMAGE" | gzip -9 > "$STAGE/$NAME/$IMG_TAR"

# 发行版编排文件由开发用 compose **派生**而来，不另存一份：
#   - 删掉 `build: .`      —— 服务器上没有源码，只有镜像
#   - 加 `pull_policy: never` —— 镜像已在本地，禁止去 Docker Hub 拉。
#     否则一旦镜像缺失，用户看到的是一句莫名其妙的 registry 404，
#     而不是"镜像没 load 成功"。
echo "==> 派生发行版 docker-compose.yml"
sed -e '/^    build: \.$/d' \
    -e "s|^    image: .*$|    image: $IMAGE\n    pull_policy: never|" \
    docker-compose.yml > "$STAGE/$NAME/docker-compose.yml"

sed "s|__IMAGE__|$IMAGE|g" docker/deploy.sh > "$STAGE/$NAME/deploy.sh"
chmod +x "$STAGE/$NAME/deploy.sh"
# host 网络模式的编排也一起发 —— 用它部署时 Web 页改端口才真的生效（见 README）
sed -e '/^    build: \.$/d' \
    -e "s|^    image: .*$|    image: $IMAGE\n    pull_policy: never|" \
    docker-compose.host.yml > "$STAGE/$NAME/docker-compose.host.yml"
cp .env.example docker/DEPLOY.md "$STAGE/$NAME/"

echo "==> 打包 deploy.tar"
tar -cf "$DIST/$NAME-deploy.tar" -C "$STAGE" "$NAME"

# tar 里已经有一份镜像了，把文件挪出来当独立产物，避免磁盘上留两份
mv "$STAGE/$NAME/$IMG_TAR" "$DIST/$IMG_TAR"
rm -rf "$STAGE"

echo "==> 打包源码包（服务器上自行 build 时用）"
tar --exclude='./dist' --exclude='./data' --exclude='*/__pycache__' --exclude='*.pyc' \
    -czf "$DIST/$NAME-src.tar.gz" \
    ./app ./run.py ./requirements.txt ./Dockerfile ./docker-compose.yml \
    ./docker-compose.host.yml ./.dockerignore ./.env.example ./docker ./README.md ./docs

echo "==> 计算校验和"
( cd "$DIST" && sha256sum ./*.tar ./*.tar.gz > SHA256SUMS && cat SHA256SUMS )

echo
echo "==> 完成，产出在 dist/"
ls -lh "$DIST"
