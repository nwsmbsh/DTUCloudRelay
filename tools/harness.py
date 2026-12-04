"""自测与压测共用的脚手架：拉起真实服务进程 + socket / HTTP 工具。

刻意用真实子进程 + 真实 socket，而不是在进程内 import 后调用 ——
只有这样才能覆盖到监听绑定、进程退出、SQLite 落盘这些真实行为。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"

#: 当前服务的基础 URL，由 Server.start() 写入，api() 读取
BASE = ""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def http_raw(
    path: str,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """发一个**不跟随重定向**的请求，返回 ``(状态码, 响应头, 响应体)``。

    为什么需要它：认证改成"登录页 + 会话 Cookie"之后，未认证的页面请求返回 302、
    API 请求返回 401 —— 而 ``urllib`` 默认会静默跟随 302，那样测试就永远看不到
    "被重定向到 /login"这个事实，只能看到跟随之后那个 200 的登录页。
    这里用一个不处理重定向的 opener 把中间那一步暴露出来。

    响应头一律小写键，方便断言（``WWW-Authenticate`` 是否存在就是靠它）。
    """
    request = urllib.request.Request(BASE + path, data=None, method=method)
    if payload is not None:
        request.data = json.dumps(payload).encode()
        request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=10) as response:
            raw_headers = {k.lower(): v for k, v in response.headers.items()}
            return response.status, raw_headers, response.read()
    except urllib.error.HTTPError as exc:
        raw_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        return exc.code, raw_headers, exc.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """把 3xx 当普通响应返回，而不是自动跟过去。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def api(
    path: str,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    """调用 Web API。HTTP 错误也返回 (状态码, 解析后的响应体)，不抛异常。"""
    status, _, raw = http_raw(path, method, payload, headers)
    try:
        return status, json.loads(raw or b"{}")
    except json.JSONDecodeError:
        return status, {"raw": raw.decode("utf-8", "replace")}


def fetch_text(path: str) -> str:
    """取回原始文本响应（静态页等非 JSON 内容）。"""
    _, _, raw = http_raw(path)
    return raw.decode("utf-8", "replace")


def healthy() -> bool:
    """服务是否已经能应答。

    **401 也算健康** —— 与 ``docker/healthcheck.py`` 同一套判据：启用了
    ``web_username`` 后 ``/api/health`` 会被认证中间件拦下返回 401，
    而"能返回 401"恰恰证明 HTTP 服务在正常应答。把它当不健康的话，
    任何带认证的测试进程都会在 ``wait_ready()`` 上白等满 20 秒然后全线失败。
    """
    try:
        status, _, _ = http_raw("/api/health")
        return status in (200, 401)
    except Exception:  # noqa: BLE001
        return False


def wait_for(predicate, timeout: float = 8.0, interval: float = 0.15):
    """轮询等待条件成立，超时返回最后一次的求值结果。"""
    deadline = time.time() + timeout
    result = None
    while time.time() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return result


# --------------------------------------------------------------------------- #
# socket 工具
# --------------------------------------------------------------------------- #
def connect(port: int, timeout: float = 5.0) -> socket.socket:
    sock = socket.create_connection((HOST, port), timeout=timeout)
    sock.settimeout(timeout)
    return sock


def recv_exact(sock: socket.socket, size: int, timeout: float = 5.0) -> bytes:
    sock.settimeout(timeout)
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError(f"连接在收到 {len(buf)}/{size} 字节时被关闭")
        buf.extend(chunk)
    return bytes(buf)


def recv_line(sock: socket.socket, timeout: float = 5.0) -> str:
    sock.settimeout(timeout)
    buf = bytearray()
    while not buf.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("连接已关闭")
        buf.extend(chunk)
    return buf.decode("ascii", "replace").strip()


def is_alive(sock: socket.socket, wait: float = 0.6) -> bool:
    """连接是否仍然活着：读到空 = 已关闭；超时 = 仍然连着。"""
    sock.settimeout(wait)
    try:
        data = sock.recv(1)
    except socket.timeout:
        return True
    except OSError:
        return False
    return bool(data)


# --------------------------------------------------------------------------- #
# 服务进程
# --------------------------------------------------------------------------- #
class Server:
    """一个用临时数据库、随机端口拉起来的 run.py 子进程。"""

    def __init__(self) -> None:
        self.dtu_port = free_port()
        self.local_port = free_port()
        self.web_port = free_port()
        self.tmpdir = tempfile.mkdtemp(prefix="dturelay-test-")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.log_path = os.path.join(self.tmpdir, "server.log")
        self.proc: subprocess.Popen | None = None
        self._log_file = None

    @property
    def base(self) -> str:
        return f"http://{HOST}:{self.web_port}"

    def start(
        self,
        *extra_args: str,
        env: dict[str, str] | None = None,
        no_auth: bool = True,
    ) -> None:
        global BASE
        BASE = self.base
        self._log_file = open(self.log_path, "w+", encoding="utf-8")
        child_env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        # **测试进程默认关掉认证**。出厂默认现在是 admin / 123456（D24），
        # 不关的话每条断言都会撞 401 —— 而这里要测的是转发、台账、配置这些
        # 与认证无关的东西。空串不是"没设"：config.apply_env 只跳过 None，
        # 所以空串会真的把用户名覆盖成空 = 免认证。
        # 要验出厂默认本身的用例传 no_auth=False，认证用例自己给 env。
        if no_auth:
            child_env.update({"DTURELAY_WEB_USERNAME": "", "DTURELAY_WEB_PASSWORD": ""})
        if env:
            child_env.update(env)
        self.proc = subprocess.Popen(
            [
                sys.executable, str(ROOT / "run.py"),
                "--db", self.db_path,
                "--host", HOST, "--port", str(self.web_port),
                "--dtu-port", str(self.dtu_port), "--local-port", str(self.local_port),
                *extra_args,
            ],
            cwd=str(ROOT),
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            env=child_env,
        )

    def wait_ready(self, timeout: float = 20.0) -> bool:
        return bool(wait_for(healthy, timeout=timeout))

    def stop(self, timeout: float = 10.0) -> bool:
        """发 SIGTERM 并等待退出。返回是否优雅退出。"""
        if self.proc is None or self.proc.poll() is not None:
            return True
        self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
            return False

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def server_output(self) -> str:
        if self._log_file is None:
            return "(无输出)"
        self._log_file.flush()
        self._log_file.seek(0)
        return self._log_file.read()

    def __enter__(self) -> Server:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.kill()
