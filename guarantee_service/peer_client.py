"""与外方联调：提交索赔、查询银行回执。

联调约定（docs/exchange.md 外方接口联调）：

* 用 POST 提交应用 JSON，GET 经同一地址查询；
* 查询推进这段联调记录，最后一个回执可以重复查；
* ``drop_first_reply`` 表示外方第一次匹配 POST 后关闭连接，此时改查当前回执；
* 重送相同请求可读当前回执；换内容仍占用旧请求号时返回 409；
* 外方重启后重新开始一轮。

客户端要能在半途断连、重复提交与重启之间收敛到同一个可对账事实。
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass
from http.client import HTTPException, RemoteDisconnected
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class PeerError(RuntimeError):
    """外方接口交互失败。"""


class PeerConflict(PeerError):
    """同一请求号提交了不同内容。"""


@dataclass
class PeerResult:
    path: str
    status: int
    body: dict
    recovered: bool = False  # 是否经 GET 补回被断连截断的回执


class PeerClient:
    def __init__(self, base_url: str, *, timeout: float = 5.0, attempts: int = 4):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.attempts = attempts

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    def submit(self, path: str, payload: dict) -> PeerResult:
        """提交请求并返回当前回执。

        第一次 POST 若被外方断连，视为已受理但回执未到，立即改查；
        409 单独暴露给调用方，不能当作通用重试吞掉。
        """
        last_error: Exception | None = None
        for attempt in range(self.attempts):
            try:
                return self._post(path, payload)
            except PeerConflict:
                raise
            except _ReplyLost:
                # 请求已发出，回执丢失：查询当前回执
                try:
                    body = self.query(path)
                    return PeerResult(path, 200, body, recovered=True)
                except PeerError as exc:
                    last_error = exc
            except PeerError as exc:
                last_error = exc
            # 指数式短退避
            self._sleep(0.2 * (2 ** attempt))
        raise PeerError(f"提交 {path} 失败：{last_error}")

    def _post(self, path: str, payload: dict) -> PeerResult:
        data = json.dumps(payload).encode("utf-8")
        request = Request(
            self._url(path), data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = json.load(response)
                return PeerResult(path, response.status, body)
        except HTTPError as exc:
            if exc.code == 409:
                raise PeerConflict(f"请求 {path} 与外方已有请求号内容不符") from exc
            detail = _safe_body(exc)
            raise PeerError(f"{path} 返回 {exc.code}：{detail}") from exc
        except (RemoteDisconnected, ConnectionResetError, ConnectionAbortedError,
                BrokenPipeError, socket.timeout) as exc:
            raise _ReplyLost(str(exc)) from exc
        except URLError as exc:
            raise PeerError(f"连接外方失败：{exc.reason}") from exc
        except (HTTPException, OSError, ValueError) as exc:
            raise _ReplyLost(str(exc)) from exc

    def query(self, path: str) -> dict:
        request = Request(self._url(path), method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 404:
                raise PeerError(f"{path} 尚无已受理请求") from exc
            raise PeerError(f"{path} 查询返回 {exc.code}") from exc
        except (URLError, HTTPException, OSError, ValueError) as exc:
            raise PeerError(f"{path} 查询失败：{exc}") from exc

    def _sleep(self, seconds: float) -> None:
        import time

        time.sleep(seconds)


class _ReplyLost(PeerError):
    pass


def _safe_body(exc: HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")
    except Exception:  # pragma: no cover - 只为诊断
        return ""
