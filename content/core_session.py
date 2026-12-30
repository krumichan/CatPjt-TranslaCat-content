"""Content 専用の資格で Core のセッションを照会する。"""

import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx

_SESSION_PATH = "/internal/v1/auth/session"
_TIMEOUT = 2.0
_MAX_BYTES = 2048
_BEARER = re.compile(r"Bearer [A-Za-z0-9._~+/-]+=*", re.ASCII | re.IGNORECASE)


class InvalidSession(Exception):
    """利用者の認証情報がないか、Core がユーザー認証を拒否した。"""


class SessionUnavailable(Exception):
    """Core への接続・内部資格・応答の検証で失敗した。ユーザーをログアウトさせない。"""


# 別のサービス専用の応答、重複キー、真偽値や丸めた ID を受け付けない。
def _identity(payload: bytes) -> int:
    pairs = json.loads(payload.decode("utf-8"), object_pairs_hook=list)
    if (
        not isinstance(pairs, list)
        or len(pairs) != 1
        or not isinstance(pairs[0], tuple)
        or pairs[0][0] != "userId"
    ):
        raise SessionUnavailable()
    user_id = pairs[0][1]
    if type(user_id) is not int or not 0 < user_id < 2**63:
        raise SessionUnavailable()
    return user_id


def valid_bearer(value: str) -> bool:
    """ヘッダー結合や改行混入を含む Bearer 形式以外を拒否する。"""
    return _BEARER.fullmatch(value) is not None


class CoreSession:
    """起動時に指定した Core の固定オリジンだけにセッション確認を送る。"""

    def __init__(
        self, origin: str, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """内部 HTTP または HTTPS のオリジンと Content 専用キーを受け取る。"""
        if not re.fullmatch(r"[!-~]+", origin) or not re.fullmatch(r"[!-~]+", api_key):
            raise ValueError("Invalid Core session configuration")
        endpoint = urlsplit(origin)
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.port == 0
            or endpoint.path not in {"", "/"}
            or "?" in origin
            or "#" in origin
            or "\\" in origin
        ):
            raise ValueError("Invalid Core origin")
        self._url = httpx.URL(origin.rstrip("/") + _SESSION_PATH)
        self._api_key = api_key
        self._transport = transport

    async def __call__(self, authorization: str, deadline: float) -> int:
        """ループの絶対期限と認証上限の短い方まで待つ。失敗時の再送は行わない。"""
        if not valid_bearer(authorization):
            raise InvalidSession()
        timeout = min(_TIMEOUT, deadline - asyncio.get_running_loop().time())
        if timeout <= 0:
            raise TimeoutError()

        # Cookie を共有せず、本文・プロキシ・リダイレクトを介さない。
        headers = {
            "Authorization": authorization,
            "X-API-KEY": self._api_key,
            "Accept-Encoding": "identity",
        }
        try:
            async with asyncio.timeout(timeout), httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, trust_env=False, transport=self._transport,
            ) as client:
                async with client.stream("GET", self._url, headers=headers) as response:
                    return await _resolve(response)
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            raise SessionUnavailable() from None


# 403 は内部キーの拒否であり、利用者の認証失敗は 401 だけである。
async def _resolve(response: httpx.Response) -> int:
    if response.status_code == 401:
        raise InvalidSession()
    media = response.headers.get("content-type", "").split(";", 1)[0].strip()
    if (
        response.status_code != 200
        or media.lower() != "application/json"
        or response.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        raise SessionUnavailable()

    # 期待する応答は ID 一つだけ。大きな応答は途中で読み取りを中止する。
    payload = bytearray()
    async for chunk in response.aiter_bytes():
        if len(chunk) + len(payload) > _MAX_BYTES:
            raise SessionUnavailable()
        payload.extend(chunk)
    return _identity(bytes(payload))
