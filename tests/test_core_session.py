"""実際の HTTPX リクエストと疑似 Core 応答で認証境界を検査する。"""

import asyncio
import unittest

import httpx

from content.core_session import CoreSession, InvalidSession, SessionUnavailable


class CoreSessionTest(unittest.IsolatedAsyncioTestCase):
    """資格、送信先、期限、ユーザー ID の型を固定する。"""

    async def asyncSetUp(self) -> None:
        self.sent = []
        self.deadline = asyncio.get_running_loop().time() + 29

    # リクエスト内容と試行回数を観測し、実ネットワークには接続しない。
    def _session(self, response: httpx.Response) -> CoreSession:
        def respond(request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            return response

        return CoreSession("https://core.test/", "service-test", transport=httpx.MockTransport(respond))

    async def test_session_get_only_sends_credentials(self) -> None:
        """Core への照会は本文・Cookie なしで固定パスに一度だけ送信する。"""
        session = self._session(httpx.Response(200, json={"userId": 2**63 - 1}))

        owner = await session("Bearer user-test", self.deadline)

        self.assertEqual(owner, 2**63 - 1)
        request, = self.sent
        self.assertEqual(request.method, "GET")
        self.assertEqual(str(request.url), "https://core.test/internal/v1/auth/session")
        self.assertEqual(request.content, b"")
        self.assertNotIn("Cookie", request.headers)
        self.assertEqual(request.headers["authorization"], "Bearer user-test")
        self.assertEqual(request.headers["x-api-key"], "service-test")
        self.assertLessEqual(request.extensions["timeout"]["read"], 2)

    async def test_refuse_redirects_and_distinguish_service_failures(self) -> None:
        """内部キー拒否や転送で利用者のセッションを無効化しない。"""
        for status in (401, 403, 307, 503):
            with self.subTest(status=status):
                self.sent.clear()
                session = self._session(httpx.Response(status, headers={"Location": "https://other.test"}))

                with self.assertRaises(InvalidSession if status == 401 else SessionUnavailable):
                    await session("Bearer user-test", self.deadline)
                self.assertEqual(len(self.sent), 1)

    async def test_malformed_and_oversized_response(self) -> None:
        """利用者を一意に確定できないデータは採用しない。"""
        for body in (
            b'{"userId":false}', b'{"userId":0}', b'{"userId":2.0}', b'{"userId":"4"}',
            b'{"userId":9223372036854775808}', b'{"userId":2,"userId":3}',
            b'{"userId":3,"extra":0}', b'[["userId",3]]', b'{"userId":3}' + b" " * 2048, b"\xff",
        ):
            response = httpx.Response(200, headers={"Content-Type": "application/json"}, content=body)
            with self.assertRaises(SessionUnavailable):
                await self._session(response)("Bearer user-test", self.deadline)

    async def test_invalid_authority_credentials_and_deadline(self) -> None:
        """無効な送信先・認証値・期限では一切送信しない。"""
        for origin in ("file://core", "https://a@b", "https://host/path", "http://host?x"):
            with self.assertRaises(ValueError):
                CoreSession(origin, "service-test")
        with self.assertRaises(ValueError):
            CoreSession("https://core.test", "key\nCookie: other")

        session = self._session(httpx.Response(200, json={"userId": 1}))
        for auth in ("", "Basic other", "Bearer a, Bearer b", "Bearer a\r\nX: b"):
            with self.assertRaises(InvalidSession):
                await session(auth, self.deadline)
        with self.assertRaises(TimeoutError):
            await session("Bearer user-test", self.deadline - 60)
        self.assertFalse(self.sent)

    async def test_connection_failure_is_unavailable(self) -> None:
        """内部接続のエラーメッセージを公開せずに一度で終了する。"""
        async def fail(request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            raise httpx.ConnectTimeout("internal details")

        session = CoreSession("https://core.test", "service-test", transport=httpx.MockTransport(fail))
        with self.assertRaises(SessionUnavailable) as raised:
            await session("Bearer user-test", self.deadline)
        self.assertEqual(str(raised.exception), "")
        self.assertEqual(len(self.sent), 1)
