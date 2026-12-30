"""実行層を置換して FastAPI の認証・入力・応答・切断の契約を検証する。"""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx

from content.core_session import InvalidSession, SessionUnavailable
from content.http_api import (
    SegmentResult,
    TranslationFailure,
    TranslationRequest,
    TranslationResult,
    create_app,
)

_PATH = "/api/v1/content/translations"
_KEY = "B55B5281-0D40-4235-91FE-A1D75F98F36A"
_HEADERS = {
    "Authorization": "Bearer user-test",
    "Content-Type": "application/json; charset=UTF-8",
    "Idempotency-Key": _KEY,
}
_BODY = b'{"text":"Hello!","targetLanguage":"ko"}'


class TranslationApiTest(unittest.IsolatedAsyncioTestCase):
    """ネットワーク不要の HTTP テスト。AI に接続しない。"""

    async def asyncSetUp(self) -> None:
        self.authenticate = AsyncMock(return_value=42)
        self.result = TranslationResult("en", {"p001": SegmentResult("translated", "안녕하세요!")})
        self.execute = AsyncMock(return_value=self.result)
        self.app = create_app(self.authenticate, self.execute)
        self.client = httpx.AsyncClient(
            base_url="http://content.test",
            transport=httpx.ASGITransport(app=self.app),
        )
        self.addAsyncCleanup(self.client.aclose)

    # すべての失敗で機密情報が含まれない同じレスポンス形式を検証する。
    def _error(self, response: httpx.Response, status: int, code: str) -> None:
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers["cache-control"], "no-store")
        problem = response.json()
        self.assertEqual(UUID(problem["requestId"]).version, 4)
        self.assertEqual(problem, {
            "requestId": problem["requestId"], "code": code, "retryable": status in (429, 503),
        })

    async def test_request_identity_and_complete_response(self) -> None:
        """利用者と要求キーを実行に固定し、追跡 ID をサーバー側で作成する。"""
        before = asyncio.get_running_loop().time()
        response = await self.client.post(_PATH, headers=_HEADERS, content=_BODY)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        request, = self.execute.await_args.args
        self.authenticate.assert_awaited_once_with("Bearer user-test", request.deadline)
        self.assertEqual(request.owner_id, 42)
        self.assertEqual(request.key, _KEY.lower())
        self.assertNotEqual(request.request_id, request.key)
        self.assertTrue(before + 29 <= request.deadline <= asyncio.get_running_loop().time() + 29)
        self.assertEqual(request.plan.text, "Hello!")
        self.assertNotIn("Hello!", repr(request))
        self.assertNotIn("user-test", repr(request))
        self.assertEqual(response.json(), {
            "requestId": request.request_id, "status": "complete",
            "detectedLanguage": "en", "warnings": [],
            "segments": [{
                "id": "p001", "start": 0, "end": 6, "state": "translated",
                "translation": "안녕하세요!", "error": None,
            }],
        })

    async def test_refused_session_never_reads_body(self) -> None:
        """認証に失敗した要求では本文を取得せず、実行も予約もしない。"""
        consumed = asyncio.Event()

        async def secret():
            consumed.set()
            yield _BODY

        for failure, status, code in (
            (InvalidSession(), 401, "UNAUTHENTICATED"),
            (SessionUnavailable(), 503, "TEMPORARILY_UNAVAILABLE"),
        ):
            self.authenticate.side_effect = failure
            response = await self.client.post(_PATH, headers=_HEADERS, content=secret())
            self._error(response, status, code)
        self.assertFalse(consumed.is_set())
        self.execute.assert_not_awaited()

    async def test_account_change_before_dispatch(self) -> None:
        """予約中にアカウントが変更されたらモデルを呼ばない。"""
        dispatched = asyncio.Event()

        async def dispatch(request: TranslationRequest) -> TranslationResult:
            await request.recheck_session()
            dispatched.set()
            return self.result

        self.authenticate.side_effect = [42, 43]
        self.execute.side_effect = dispatch
        response = await self.client.post(_PATH, headers=_HEADERS, content=_BODY)

        self._error(response, 401, "UNAUTHENTICATED")
        self.assertFalse(dispatched.is_set())
        self.assertEqual(self.authenticate.await_count, 2)

    async def test_reject_ambiguous_or_invalid_headers(self) -> None:
        """認証・型・冪等キー・長さを検証してから Core に問い合わせる。"""
        for replacement, status, code in (
            ({"Authorization": "Basic other"}, 401, "UNAUTHENTICATED"),
            ({"Content-Type": "text/plain"}, 415, "UNSUPPORTED_MEDIA"),
            ({"Idempotency-Key": _KEY.replace("-4235-", "-1235-")}, 400, "INVALID_KEY"),
            ({"Content-Length": "65537"}, 413, "BODY_LIMIT"),
        ):
            response = await self.client.post(_PATH, headers=_HEADERS | replacement, content=_BODY)
            self._error(response, status, code)
        for name, value in _HEADERS.items():
            headers = [*_HEADERS.items(), (name, value)]
            response = await self.client.post(_PATH, headers=headers, content=_BODY)
            self._error(response, 400, "INVALID_REQUEST")
        self.authenticate.assert_not_awaited()
        self.execute.assert_not_awaited()

    async def test_chunk_limit_and_duplicate_json_keys(self) -> None:
        """Content-Length のない分割送信も上限内に制限する。"""
        async def chunks(extra: int):
            yield _BODY
            yield b" " * (65_536 - len(_BODY) + extra)

        response = await self.client.post(_PATH, headers=_HEADERS, content=chunks(0))
        self.assertEqual(response.status_code, 200)
        response = await self.client.post(_PATH, headers=_HEADERS, content=chunks(1))
        self._error(response, 413, "BODY_LIMIT")
        duplicate = b'{"text":"a","text":"b","targetLanguage":"en"}'
        response = await self.client.post(_PATH, headers=_HEADERS, content=duplicate)
        self._error(response, 400, "INVALID_REQUEST")
        self.execute.assert_awaited_once()

    async def test_partial_results_recover_original_order(self) -> None:
        """原文の順序とスカラー位置を保持し、失敗位置だけを示す。"""
        self.execute.return_value = TranslationResult("mul", {
            "p002": SegmentResult("failed", None, "OUTCOME_UNKNOWN"),
            "p001": SegmentResult("translated", "하나"),
        }, (("MIXED_LANGUAGE", None),))
        response = await self.client.post(
            _PATH, headers=_HEADERS, json={"text": " 😀 \r\nsecond", "targetLanguage": "ko"},
        )

        body = response.json()
        self.assertEqual(body["status"], "partial")
        self.assertEqual([s["id"] for s in body["segments"]], ["p001", "p002"])
        self.assertEqual([s["start"] for s in body["segments"]], [1, 4])
        self.assertEqual(body["warnings"], [{"code": "MIXED_LANGUAGE", "segmentId": None}])

    async def test_invalid_internal_results_never_serialized(self) -> None:
        """任意の辞書、過大な出力、未知の ID、警告、改行を公開しない。"""
        for result in (
            {"internal": "secret"},
            TranslationResult("en", {"p001": SegmentResult("translated", "a" * 524_289)}),
            TranslationResult("en", {"p001": SegmentResult("translated", "a\nb")}),
            TranslationResult("en", {"p001": SegmentResult("unchanged", "secret")}),
            TranslationResult("en", {"p002": SegmentResult("translated", "secret")}),
            TranslationResult("en", self.result.segments, (("LOW_CONFIDENCE", "p002"),)),
        ):
            self.execute.return_value = result
            response = await self.client.post(_PATH, headers=_HEADERS, content=_BODY)
            self._error(response, 502, "INVALID_RESULT")

    async def test_public_failure_and_unknown_outcome(self) -> None:
        """結果が不明な発信は再試行可能な障害に変換しない。"""
        for error, status, code in (
            (TranslationFailure("FORBIDDEN"), 403, "FORBIDDEN"),
            (TranslationFailure("BUSY", retry_after=3), 429, "BUSY"),
            (RuntimeError("internal details"), 409, "OUTCOME_UNKNOWN"),
            (TimeoutError(), 504, "DEADLINE_EXCEEDED"),
        ):
            self.execute.side_effect = error
            response = await self.client.post(_PATH, headers=_HEADERS, content=_BODY)
            self._error(response, status, code)
            self.assertEqual(response.headers.get("retry-after"), "3" if status == 429 else None)

    async def test_timeout_cancels_execution(self) -> None:
        """認証からの全体期限で実行中の処理にキャンセルを伝える。"""
        cancelled = asyncio.Event()

        async def blocked(request: TranslationRequest) -> TranslationResult:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.execute.side_effect = blocked
        with patch("content.http_api._TOTAL_SECONDS", 1.1):
            response = await self.client.post(_PATH, headers=_HEADERS, content=_BODY)
        self._error(response, 504, "DEADLINE_EXCEEDED")
        self.assertTrue(cancelled.is_set())
