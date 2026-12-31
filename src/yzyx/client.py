"""有知有行网页版（yx.youzhiyouxing.cn）客户端（读 + 受限写，细粒度并发锁）。

数据通道（2026-11-29 实测定案）：Phoenix LiveView 服务端渲染，
带 session Cookie 直接 GET 页面 HTML 即可读到账本数据，无需 JS / websocket。
写入（新增盘点记录）走 LiveView Channels 协议，见 live.py；删除被硬禁。

锁粒度优化：跨进程 flock 仅包裹每次 get_html() 的 HTTP 往返（约 0.3s）：
加锁 -> 重读最新 cookie.txt -> GET -> 吸收轮换 _weasley_key 并立刻回写 -> 解锁。
避免 WebSocket 长连接期间长期霸占文件锁，支持多工具真正并发执行且不互相覆盖令牌。
Windows 无 fcntl 时自动降级为进程内线程锁。

Cookie 来源（按优先级）：
1. 环境变量 YZYX_COOKIE（整串 Cookie header 值，仅临时调试用）
2. 环境变量 YZYX_COOKIE_FILE 指向的文件
3. 默认文件 ~/.config/yzyx/cookie.txt

Cookie 文件格式：一行，`_weasley_key=<值>; _weasley_web_user_remember_me=<值>`
（也兼容 Netscape cookie jar 格式的制表符分隔行。）
"""
from __future__ import annotations

import os
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

import httpx

BASE = "https://yx.youzhiyouxing.cn"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")
DEFAULT_COOKIE_FILE = Path.home() / ".config" / "yzyx" / "cookie.txt"


class AuthError(RuntimeError):
    """Cookie 缺失或已失效（被重定向到首页/出现未登录提示）。"""


_THREAD_LOCK = threading.Lock()


@contextmanager
def _cookie_file_lock(cookie_path: Path | None):
    if cookie_path is None:
        yield
        return
    lock_path = cookie_path.with_name(cookie_path.name + ".lock")
    with _THREAD_LOCK:
        f = None
        try:
            if fcntl is not None:
                f = open(lock_path, "a+")  # noqa: SIM115
                deadline = time.monotonic() + 30.0
                while True:
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            print(f"警告：等 Cookie 锁超时，本次不加锁继续（{lock_path}）",
                                  file=sys.stderr)
                            f.close()
                            f = None
                            break
                        time.sleep(0.05)
            yield
        finally:
            if f is not None and fcntl is not None:
                try:
                    fcntl.flock(f, fcntl.LOCK_UN)
                except OSError:
                    pass
                f.close()


def _read_cookie_file(path: Path) -> str:
    if not path.exists():
        raise AuthError(
            f"找不到 Cookie 文件：{path}\n"
            "请先在浏览器登录 yx.youzhiyouxing.cn，再把 _weasley_key 与 "
            "_weasley_web_user_remember_me 两个 Cookie 存入该文件（一行，name=value; name=value 格式）。")
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        raise AuthError(f"Cookie 文件是空的：{path}")
    # Netscape 格式兜底：取制表符分隔的 name/value 列拼回 header
    if "\t" in raw:
        pairs = []
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5] and parts[6]:
                pairs.append(f"{parts[5]}={parts[6]}")
        if pairs:
            return "; ".join(pairs)
    return raw.splitlines()[0].strip()


def load_cookie() -> tuple[str, Path | None]:
    """返回 (cookie 字符串, 来源文件路径或 None)。"""
    env = os.environ.get("YZYX_COOKIE", "").strip()
    if env:
        return env, None
    path = Path(os.environ.get("YZYX_COOKIE_FILE", "") or DEFAULT_COOKIE_FILE)
    return _read_cookie_file(path), path


def parse_cookie_header(header: str) -> dict[str, str]:
    jar = {}
    for pair in header.split(";"):
        pair = pair.strip()
        if "=" in pair:
            k, v = pair.split("=", 1)
            jar[k.strip()] = v.strip()
    return jar


def env_proxy() -> str | None:
    return (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or None)


class Client:
    def __init__(self, cookie: str | None = None):
        if cookie is not None:
            self.cookie, self.cookie_path = cookie, None
        else:
            self.cookie, self.cookie_path = load_cookie()
        self._auth_failed = False
        self.jar = parse_cookie_header(self.cookie)
        proxy = env_proxy()
        self.http = httpx.Client(
            base_url=BASE,
            headers={"User-Agent": UA, "Cookie": self.cookie},
            follow_redirects=False,
            timeout=httpx.Timeout(30.0),
            trust_env=False,
            proxy=proxy,
            verify=ssl.create_default_context(),
        )

    def _reload_from_disk(self) -> None:
        if self.cookie_path is None:
            return
        try:
            fresh = _read_cookie_file(self.cookie_path)
            if fresh and fresh != self.cookie:
                self.cookie = fresh
                self.jar = parse_cookie_header(fresh)
                self.http.headers["Cookie"] = self.cookie
        except OSError:
            pass

    def _flush_to_disk(self) -> None:
        if self.cookie_path is None or self._auth_failed:
            return
        try:
            current = self.cookie_path.read_text(encoding="utf-8").strip()
            if current != self.cookie:
                self.cookie_path.write_text(self.cookie + "\n", encoding="utf-8")
        except OSError:
            pass

    def _absorb_cookies(self, resp: httpx.Response) -> bool:
        """吸收服务端轮换的 Cookie（_weasley_key 每次响应都会轮换，
        websocket 握手必须用最新值，否则 join 回 stale）。"""
        get_list = getattr(resp.headers, "get_list", None)
        if not get_list:
            return False
        changed = False
        for sc in get_list("set-cookie"):
            first = sc.split(";", 1)[0]
            if "=" in first:
                k, v = first.split("=", 1)
                k, v = k.strip(), v.strip()
                if not v:
                    continue
                if self.jar.get(k) != v:
                    self.jar[k] = v
                    changed = True
        if changed:
            self.cookie = "; ".join(f"{k}={v}" for k, v in self.jar.items())
            self.http.headers["Cookie"] = self.cookie
        return changed

    def get_html(self, path: str) -> str:
        with _cookie_file_lock(self.cookie_path):
            self._reload_from_disk()
            resp = self.http.get(path)
            if resp.status_code in (301, 302, 303, 307, 308):
                self._auth_failed = True
                raise AuthError(
                    f"GET {path} 被重定向到 {resp.headers.get('location', '?')}，"
                    "Cookie 多半已失效，请重新登录后刷新 Cookie 文件。")
            changed = self._absorb_cookies(resp)
            resp.raise_for_status()
            html = resp.text
            if "你还没登录" in html:
                self._auth_failed = True
                raise AuthError("页面提示未登录，Cookie 已失效，请重新登录后刷新 Cookie 文件。")
            if changed:
                self._flush_to_disk()
            return html

    def close(self):
        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
