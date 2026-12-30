"""FastAPI から予約・AI 境界を経由して公開応答に戻るまでを合成データで検査する。"""

import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from content.execution import ModelCall, ModelReply, TranslationExecutor
from content.http_api import TranslationFailure, create_app


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    """本番の鍵・保存先・プロバイダーを使用せず、境界の呼び出し順序を検査する。"""

    async def asyncSetUp(self) -> None:
        self.claims = []
        self.recorded = []
        self.calls = []
        self.settled = []
        self.active = self.peak = 0
        self.busy = False
        self.auth = AsyncMock(return_value=1)
        self.dispatch = AsyncMock(side_effect=self._model)
        self.executor = TranslationExecutor(
            self._reserve, self.dispatch, fingerprint_key=b"synthetic-test-only",
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.auth, self.executor)),
            base_url="http://content.test",
        )
        self.addAsyncCleanup(self.client.aclose)

    # 予約成立と同じタイミングで記録機能を公開する。
    @asynccontextmanager
    async def _reserve(self, claim):
        if self.busy:
            raise TranslationFailure("BUSY", retry_after=3)
        self.claims.append(claim)
        yield self

    async def record(self, index):
        """発信前の ID 登録とセッション再確認の順序を検査する。"""
        self.assertGreaterEqual(self.auth.await_count, 2)
        key = str(uuid4())
        self.recorded.append(key)
        return key

    async def settle(self, execution_id, **amounts):
        """実行 ID と使用量だけを受け取る。"""
        self.settled.append((execution_id, amounts))

    # バッチ内の逆順応答と非同期の待ち時間を再現する。
    async def _model(self, call: ModelCall):
        self.assertIn(call.execution_id, self.recorded)
        self.assertGreater(call.deadline, asyncio.get_running_loop().time())
        self.assertLessEqual(call.deadline - asyncio.get_running_loop().time(), 12)
        self.calls.append(call)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        rows = [
            {"id": row["id"], "language": "en", "translation": row["text"].replace("Go", "이동")}
            for row in reversed(call.rows)
        ]
        return ModelReply(rows, 12, 9, 1)

    # リクエストキーを変えても同一入力の指紋が変化しないことを検査できるようにする。
    async def _post(self, text, **options):
        return await self.client.post(
            "/api/v1/content/translations",
            json={"text": text, "targetLanguage": "ko", **options},
            headers={"Authorization": "Bearer test", "Idempotency-Key": str(uuid4())},
        )

    async def test_concurrent_order_and_privacy(self):
        """三バッチを二並列以下で処理し、URL と区間順を復元する。"""
        response = await self._post("Go https://test.invalid/x" + "\nGo" * 32)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.peak, 2)
        self.assertEqual(len(self.recorded), 3)
        self.assertEqual(self.claims[0].model_batches, 3)
        self.assertCountEqual(self.recorded, [key for key, _ in self.settled])
        self.assertNotIn("test.invalid", str([call.rows for call in self.calls]))
        self.assertNotIn("Go", repr(self.claims))
        segments = response.json()["segments"]
        self.assertEqual(segments[0]["translation"], "이동 https://test.invalid/x")
        self.assertEqual(segments[-1]["id"], "p033")

    async def test_normalized_identity(self):
        """改行表記と再発行キーは無視し、文体と所有者の変更を区別する。"""
        for text in ("Go\r\nGo", "Go\nGo"):
            await self._post(text)
        await self._post("Go\nGo", style="business")
        self.auth.return_value = 2
        await self._post("Go\nGo")

        first, same, changed, other = (c.fingerprint for c in self.claims)
        self.assertEqual(first, same)
        self.assertEqual(len({first, changed, other}), 3)

    async def test_session_changed(self):
        """予約後に所有者が変わった場合は未発信で終了する。"""
        self.auth.side_effect = [1, 2]
        response = await self._post("Go")

        self.assertEqual(response.status_code, 401)
        self.assertEqual(len(self.claims), 1)
        self.assertEqual(self.recorded, [])
        self.dispatch.assert_not_awaited()

    async def test_url_only(self):
        """URL だけの場合は AI に送信せず原文を返す。"""
        response = await self._post("https://test.invalid/")

        self.assertEqual(response.json()["segments"][0]["state"], "unchanged")
        self.assertEqual(self.claims[0].model_batches, 0)
        self.assertEqual(self.recorded, [])

    async def test_partial_unknown_never_resent(self):
        """一方だけ応答を失っても成功済みバッチを維持し、再実行しない。"""
        self.dispatch.side_effect = [OSError(), ModelReply(
            [{"id": "p017", "language": "en", "translation": "이동"}], 1, 1, 1,
        )]
        response = await self._post("\n".join(["Go"] * 17))

        self.assertEqual(response.json()["status"], "partial")
        self.assertEqual(response.json()["segments"][0]["error"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.dispatch.await_count, 2)
        self.assertEqual(len(self.settled), 1)

    async def test_deadline_and_missing_usage(self):
        """時間切れと不正な使用量は、いずれも精算せず再試行不可とする。"""
        self.dispatch.side_effect = [TimeoutError(), ModelReply([], True, 2, 1)]
        for status in (504, 409):
            response = await self._post("Go")
            self.assertEqual(response.status_code, status)
            self.assertFalse(response.json()["retryable"])
        self.assertEqual(self.settled, [])

    async def test_bill_invalid_output_once(self):
        """使用量が確定した不正な応答は、一度だけ精算してから拒否する。"""
        self.dispatch.side_effect = None
        self.dispatch.return_value = ModelReply("OUTCOME_UNKNOWN", 12, 9, 1)
        response = await self._post("Go")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.settled, [
            (self.recorded[0], {"input_tokens": 12, "output_tokens": 9, "provider_calls": 1}),
        ])

    async def test_no_dispatch_when_reservation_rejected(self):
        """上限で予約できない要求には待ち時間を返し、実行 ID を作らない。"""
        self.busy = True
        response = await self._post("Go")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "3")
        self.assertEqual(self.recorded, [])
