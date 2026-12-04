#!/usr/bin/env python3
"""把 `docker save` 的产物转成**经典 docker-archive**，供老版本 Docker load。

为什么需要这个：Docker 29 用 containerd 镜像存储时，`docker save` 不再输出经典的
`manifest.json + *.tar` 布局，而是 **OCI layout**（`oci-layout` / `index.json` /
`blobs/sha256/…`），并且那些 layer blob 是 **gzip 压缩**的。老版本 Docker
（20.10 / 24 / 25 等，服务器上很常见）读这种包时把它当成经典格式，直接把一个
gzip 流当裸 tar 解析 —— 于是报：

    invalid tar header / unexpected EOF

报错点很迷惑：包本身完好（SHA256 校验通过、本机新版 Docker 也能 load），
坏的是**格式约定**，不是文件。所以这里做一次格式降级。

用法（通常由 tools/package.sh 调用，不直接手跑）：

    python tools/oci2docker.py -o dist/xxx-image-amd64.tar.gz dtu-cloud-relay:1.3.1

产出：经典 docker-archive，外层 gzip。层保持原始（gzip）字节不动 —— docker load
的加载器会自己识别 gzip，所以既省一次解压重压，包体也更小。
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile

# OCI layout 里 blob 的存放前缀
_BLOB_PREFIX = "blobs/"
_INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"


def _is_gzip(head: bytes) -> bool:
    return head[:2] == b"\x1f\x8b"


def _read_member(tf: tarfile.TarFile, name: str) -> bytes:
    f = tf.extractfile(name)
    if f is None:
        raise SystemExit(f"OCI 归档里找不到 {name}")
    return f.read()


def _resolve_manifest(tf: tarfile.TarFile, digest: str) -> dict:
    """从 index.json 的 digest 一路走到真正的 image manifest。

    单平台镜像的 index.json 常常再指向一层 index（多平台），所以这里递归，
    直到拿到带 `layers` 的那一层。顺带校验它是 amd64/linux 之外的情况也照常处理 ——
    我们不挑平台，因为 docker save 出来的就只有本机那一个平台。
    """
    for _ in range(4):  # 防御性上限，正常两层就到
        raw = _read_member(tf, _BLOB_PREFIX + digest.replace(":", "/"))
        doc = json.loads(raw)
        if doc.get("mediaType") == _INDEX_MEDIA or "manifests" in doc:
            digest = doc["manifests"][0]["digest"]
            continue
        if "layers" in doc and "config" in doc:
            return doc
        raise SystemExit(f"无法识别的 manifest：{list(doc)[:6]}")
    raise SystemExit("index.json 嵌套过深，放弃")


def convert(src_tar: str, out_path: str) -> None:
    with tarfile.open(src_tar, "r:") as tf:
        names = set(tf.getnames())
        # 已经是经典格式（老 Docker 或关掉 containerd 存储时）—— 原样透传
        if "oci-layout" not in names:
            print("    归档已是经典 docker-archive 格式，跳过转换")
            with open(src_tar, "rb") as fin, gzip.open(out_path, "wb", 9) as fout:
                while chunk := fin.read(1 << 20):
                    fout.write(chunk)
            return

        index = json.loads(_read_member(tf, "index.json"))
        manifest = _resolve_manifest(tf, index["manifests"][0]["digest"])

        config_digest = manifest["config"]["digest"]
        config_hex = config_digest.split(":")[1]
        config_blob = _read_member(tf, _BLOB_PREFIX + config_digest.replace(":", "/"))

        # RepoTags 用镜像原名即可（docker load 靠它打标签）
        repo_tag = os.environ.get("OCI2DOCKER_REPO_TAG", "")

        layers = []
        for layer in manifest["layers"]:
            digest = layer["digest"]
            hexd = digest.split(":")[1]
            blob = _read_member(tf, _BLOB_PREFIX + digest.replace(":", "/"))
            # OCI blob 是 **gzip 压缩**的，而经典 docker-archive 约定层是**裸 tar**。
            # 这里必须解开：老版本 Docker 的加载器对层不做 gzip 嗅探，一个 gzip 流
            # 喂给 tar 解析器就是当初那句 `invalid tar header` —— 换个位置再犯一次。
            # （新版 Docker 两种都认，所以只测新版会漏掉这个问题。）
            if _is_gzip(blob[:2]):
                blob = gzip.decompress(blob)
            layers.append((hexd, blob))

    # 经典 docker-archive 的成员名与布局
    out_tf = tarfile.open(out_path + ".tmp", "w", format=tarfile.GNU_FORMAT)

    def add(name: str, data: bytes) -> None:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mtime = 0
        info.mode = 0o644
        out_tf.addfile(info, io.BytesIO(data))

    add(f"{config_hex}.json", config_blob)
    for hexd, blob in layers:
        add(f"{hexd}.tar", blob)

    manifest_json = json.dumps(
        [{"Config": f"{config_hex}.json", "RepoTags": [repo_tag], "Layers": [f"{h}.tar" for h, _ in layers]}],
        separators=(",", ":"),
    ).encode()
    add("manifest.json", manifest_json)

    repo, _, tag = repo_tag.partition(":")
    add("repositories", json.dumps({repo: {tag: config_hex}}, separators=(",", ":")).encode())
    out_tf.close()

    # 外层 gzip。层本身已是 gzip 字节，这里再套一层是"双 gzip"，
    # 压缩比收益很小但换来的是和原来一致的 *.tar.gz 产物名与使用方式。
    with open(out_path + ".tmp", "rb") as fin, gzip.open(out_path, "wb", 9) as fout:
        while chunk := fin.read(1 << 20):
            fout.write(chunk)
    os.unlink(out_path + ".tmp")


def main() -> int:
    ap = argparse.ArgumentParser(description="docker save → 经典 docker-archive")
    ap.add_argument("image", help="镜像名，如 dtu-cloud-relay:1.3.1")
    ap.add_argument("-o", "--output", required=True, help="输出文件（.tar.gz）")
    ap.add_argument("--platform", default="", help="传给 docker save 的 --platform")
    args = ap.parse_args()

    os.environ.setdefault("OCI2DOCKER_REPO_TAG", args.image)

    with tempfile.TemporaryDirectory() as tmp:
        raw = os.path.join(tmp, "save.tar")
        print(f"    docker save {args.image} ...")
        cmd = ["docker", "save", "-o", raw]
        if args.platform:
            cmd += ["--platform", args.platform]
        cmd.append(args.image)
        if subprocess.run(cmd).returncode != 0:
            return 1
        print(f"    转换为经典 docker-archive ...")
        convert(raw, args.output)

    print(f"    产出 {args.output}（{os.path.getsize(args.output) / 1e6:.0f} MB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
