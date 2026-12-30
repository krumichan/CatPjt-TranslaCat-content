"""HTTP 境界・実ファイルの台帳・模擬 Core/AI を接続する。"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from content.core_session import CoreSession
from content.model import SharedModel
from content.runtime import build_app, create_service, reconcile
from content.usage import Ledger, Limits, Policy

_DELETE = "/internal/v1/content/owners/42"
_CAP = "/internal/v1/content/account-deletion/capability"
_PATH = "/api/v1/content/translations"
_AUTH = {"X-API-KEY": "D" * 32}


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    """実サービスの認証情報を使わず、境界を越えたデータと実行回数を確認する。"""

    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.sqlite"
        self.policy = Policy(Limits(daily_budget=5_000_000), 1, 4, 16384, 8192)
        self.db = Ledger(self.path, self.policy, b"F" * 32)
        self.operations = []
        self.lookup = []
        self.mode = "ok"
        self.started = asyncio.Event()
        self.session = CoreSession("https://core.test", "K" * 32, transport=httpx.MockTransport(self._core))
        self.model = SharedModel("https://ai.test", "A" * 32, 8192, transport=httpx.MockTransport(self._ai))
        self.payload = {"operationId": str(uuid4()), "requestedAtUtc": "2026-12-30T14:00:00Z"}
        self.client = self._client(self.db)

    # DB を再度開いたときにも既存 ID で照合する。
    def _client(self, db):
        app = build_app(db, cleanup_key="D" * 32, fingerprint_key=b"F" * 32,
                        model=self.model, authenticate=self.session)
        client = httpx.AsyncClient(base_url="https://content.test", transport=httpx.ASGITransport(app=app))
        self.addAsyncCleanup(client.aclose)
        return client

    # Core には本文を一切渡さない。
    def _core(self, req):
        self.assertEqual(req.url.path, "/internal/v1/auth/session")
        self.assertEqual(req.headers["X-API-KEY"], "K" * 32)
        self.assertEqual(req.content, b"")
        return httpx.Response(200, json={"userId": 42})

    # 実行時だけ翻訳結果を返し、受理確認は ID と使用量に限定する。
    async def _ai(self, req):
        self.assertEqual(req.headers["X-API-KEY"], "A" * 32)
        self.assertNotIn("authorization", req.headers)
        if req.method == "GET":
            identifier = req.url.path.split("/")[-1]
            self.lookup.append(identifier)
            if self.mode == "missing":
                return httpx.Response(404)
            return httpx.Response(200, json={
                "executionId": identifier, "acceptance": "accepted",
                "providerCalls": 1, "inputTokens": 40, "outputTokens": 9,
            })

        command = json.loads(req.content)
        self.assertNotEqual(req.headers["X-Execution-Id"], command["traceId"])
        self.operations.append(dict(command, executionId=req.headers["X-Execution-Id"]))
        self.started.set()
        if self.mode == "lost":
            raise httpx.ReadError("synthetic disconnect")
        if self.mode == "wait":
            await asyncio.Event().wait()
        rows = json.loads(command["messages"][0]["content"])
        source = command["instructions"].split("Source=")[1].split(".")[0]
        return httpx.Response(200, json={
            "output": {"segments": [
                {"id": row["id"], "language": "en" if source == "auto" else source,
                 "translation": row["text"].replace("Hello", "안녕")}
                for row in rows
            ]}, "inputTokens": 40, "outputTokens": 9, "providerCalls": 1,
        })

    # 既定では同じ入力を新しいキーで送信する。
    async def _post(self, client, key=None):
        return await client.post(
            _PATH, headers={"Authorization": "Bearer test", "Idempotency-Key": key or str(uuid4())},
            json={"text": "Hello https://private.invalid/\n\nHello", "targetLanguage": "ko"},
        )

    async def test_manual_schema_is_scoped_to_each_request(self):
        """手動指定は原語だけを許可し、次の自動検出には全候補を残す。"""
        for source in ("en", "ja", "auto"):
            reply = await self.client.post(
                _PATH,
                headers={"Authorization": "Bearer test", "Idempotency-Key": str(uuid4())},
                json={"text": "Hello", "sourceLanguage": source, "targetLanguage": "ko"},
            )
            self.assertEqual(reply.status_code, 200)

        languages = [
            op["responseSchema"]["properties"]["segments"]["items"]["properties"]["language"]["enum"]
            for op in self.operations
        ]
        for operation in self.operations:
            segments = operation["responseSchema"]["properties"]["segments"]
            self.assertEqual((segments["minItems"], segments["maxItems"]), (1, 1))
            self.assertEqual(segments["items"]["properties"]["id"]["enum"], ["p001"])
        self.assertEqual(languages[:2], [["en"], ["ja"]])
        self.assertCountEqual(languages[2], ["ko", "ja", "en", "mul", "und", "unsupported"])

    async def test_pending_alert_at_72_hours(self):
        """期限で件数だけを通知し、経過時間だけで予約を解放したり再発信したりしない。"""
        now = 5 * 86400
        ledger = Ledger(self.path, self.policy, b"F" * 32, clock=lambda: now)
        claim = ledger.reserve(42, "pending", b"test", 20, 1)
        execution = ledger.record(claim, 0)
        ledger.finish(claim)

        now += 72 * 3600 - 1
        with self.assertNoLogs("content.maintenance", level="ERROR"):
            await reconcile(ledger, None)

        now += 1
        with self.assertLogs("content.maintenance", level="ERROR") as captured:
            await reconcile(ledger, None)
        self.assertEqual(captured.output, ["ERROR:content.maintenance:CONTENT_PENDING_OVERDUE count=1"])
        self.assertEqual(ledger.maintain(), ([execution], 1))
        self.assertEqual(self.operations, [])

    async def test_success_and_duplicate(self):
        """保護された段落だけを発信し、同一キー再送で二重課金しない。"""
        key = str(uuid4())
        reply = await self._post(self.client, key)
        again = await self._post(self.client, key)

        self.assertEqual(reply.status_code, 200)
        schema = self.operations[0]["responseSchema"]["properties"]["segments"]
        self.assertEqual((schema["minItems"], schema["maxItems"]), (2, 2))
        self.assertEqual(schema["items"]["properties"]["id"]["enum"], ["p001", "p002"])
        self.assertNotIn("private.invalid", json.dumps(schema))
        self.assertEqual(reply.json()["segments"][0]["translation"], "안녕 https://private.invalid/")
        self.assertEqual(reply.json()["segments"][1]["start"], len("Hello https://private.invalid/\n\n"))
        self.assertEqual(again.json()["code"], "ALREADY_PROCESSED")
        self.assertEqual(len(self.operations), 1)
        first = self.operations[0]
        self.assertNotIn("private.invalid", str(first))
        self.assertTrue(first["strict"])
        self.assertEqual(first["maxProviderCalls"], 1)
        self.assertLessEqual(first["remainingMilliseconds"], 12000)
        for private in [b"Hello", b"private.invalid", "안녕".encode(), b"Bearer test"]:
            self.assertNotIn(private, self.path.read_bytes())

    async def test_lost_reply_then_restart(self):
        """404 では確定せず、同一 ID の受理確認後にも追加のモデル実行を発生させない。"""
        self.mode = "lost"
        key = str(uuid4())
        lost = await self._post(self.client, key)
        self.assertEqual(lost.json()["code"], "OUTCOME_UNKNOWN")
        fresh = Ledger(self.path, self.policy, b"F" * 32)
        client = self._client(fresh)

        self.mode = "missing"
        await reconcile(fresh, self.model)
        blocked = await self._post(client)
        self.assertEqual(blocked.json()["code"], "OUTCOME_UNKNOWN")
        self.mode = "ok"
        await reconcile(fresh, self.model)
        await reconcile(fresh, self.model)

        self.assertEqual((await self._post(client, key)).json()["code"], "ALREADY_PROCESSED")
        self.assertEqual(len(self.operations), 1)
        self.assertEqual(self.lookup, [self.operations[0]["executionId"]] * 2)

    async def test_delete_cancels_and_prevents_resurrection(self):
        """退会時に実行中の要求を停止し、同一操作の再送にだけ完了を返す。"""
        self.mode = "wait"
        running = asyncio.create_task(self._post(self.client))
        await asyncio.wait_for(self.started.wait(), 3)

        response = await self.client.request("DELETE", _DELETE, json=self.payload, headers=_AUTH)
        self.assertEqual(response.json(), {
            "ownerId": 42, "operationId": self.payload["operationId"], "status": "COMPLETED",
        })
        self.assertEqual((await running).status_code, 403)
        self.assertEqual((await self._post(self.client)).status_code, 403)
        self.assertEqual(len(self.operations), 1)
        self.assertFalse(self.db.resolve(self.operations[0]["executionId"], (12, 15)))

    async def test_cleanup_only(self):
        """翻訳機能を無効にしても、専用キーによる準備確認と削除を維持する。"""
        env = {"CONTENT_DELETE_KEY": "D" * 32, "CONTENT_FINGERPRINT_KEY": "F" * 32,
               "CONTENT_DB": str(self.path)}
        with patch.dict(os.environ, env, clear=True):
            app = create_service()
        async with httpx.AsyncClient(
            base_url="http://local", transport=httpx.ASGITransport(app=app),
        ) as client:
            self.assertEqual((await self._post(client)).status_code, 404)
            self.assertEqual((await client.get(_CAP)).status_code, 403)
            self.assertTrue((await client.get(_CAP, headers=_AUTH)).json()["ready"])
            for _ in range(2):
                reply = await client.request("DELETE", _DELETE, json=self.payload, headers=_AUTH)
                self.assertEqual(reply.json()["status"], "COMPLETED")
            conflict = dict(self.payload, operationId=str(uuid4()))
            response = await client.request("DELETE", _DELETE, json=conflict, headers=_AUTH)
            self.assertEqual(response.status_code, 409)

    async def test_concurrent_same_key(self):
        """応答待ちに同じキーを再送しても二度目の発信と予約は発生しない。"""
        self.mode = "wait"
        key = str(uuid4())
        pending = asyncio.create_task(self._post(self.client, key))
        try:
            await asyncio.wait_for(self.started.wait(), 3)
            duplicate = await self._post(self.client, key)
            busy = await self._post(self.client)

            self.assertEqual(duplicate.json()["code"], "IN_PROGRESS")
            self.assertEqual(busy.json()["code"], "BUSY")
            self.assertEqual(len(self.operations), 1)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_owner_is_part_of_identity(self):
        """他アカウントの終了状態や結果を同じクライアントキーで取得できない。"""
        key = str(uuid4())
        await self._post(self.client, key)
        self.session = CoreSession(
            "https://core.test", "K" * 32,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"userId": 43})),
        )
        other = await self._post(self._client(self.db), key)

        self.assertEqual(other.status_code, 200)
        self.assertEqual(len(self.operations), 2)

    async def test_all_manual_directions_and_cost_ceiling(self):
        """六方向を手動指定しても入力が命令にならず、予算超過では AI を呼ばない。"""
        for source in ("ko", "ja", "en"):
            for target in {"ko", "ja", "en"} - {source}:
                reply = await self.client.post(
                    _PATH, headers={"Authorization": "Bearer test", "Idempotency-Key": str(uuid4())},
                    json={"text": "Hello", "sourceLanguage": source, "targetLanguage": target},
                )
                self.assertEqual(reply.status_code, 200)
                self.assertIn(f"Source={source}. Target={target}.", self.operations[-1]["instructions"])

        limited = Policy(Limits(daily_budget=1), 1, 2, 100, 50)
        client = self._client(Ledger(self.path, limited, b"F" * 32))
        result = await self._post(client)
        self.assertEqual(result.json()["code"], "SERVICE_BUDGET_EXCEEDED")
        self.assertEqual(result.status_code, 429)
        self.assertEqual(len(self.operations), 6)

    async def test_budget_missing(self):
        """単価・全体予算が未確定ならモデルに一度も送らない。"""
        policy = Policy(Limits(daily_budget=None), None, None, 16384, 8192)
        client = self._client(Ledger(self.path, policy, b"F" * 32))
        result = await self._post(client)

        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()["code"], "TEMPORARILY_UNAVAILABLE")
        self.assertEqual(self.operations, [])
