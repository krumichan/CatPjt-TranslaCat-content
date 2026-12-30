"""FastAPI の実行境界。削除専用経路と通常受付は別々の資格で管理する。"""

import asyncio
import hmac
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .core_session import CoreSession
from .execution import Claim, TranslationExecutor
from .http_api import TranslationFailure, TranslationRequest, TranslationResult, create_app
from .model import SharedModel
from .usage import Denied, Ledger, Limits, Policy, StorageError

_LOG = logging.getLogger("content.maintenance")
_KEY = re.compile(r"[A-Za-z0-9_-]{32,128}")
_NO_STORE = {"Cache-Control": "no-store"}


class _Slot:
    """同じ予約の発信を記録する。削除後に行を作り直す経路は設けない。"""

    def __init__(self, db: Ledger, identity: str):
        self.db = db
        self.identity = identity

    async def record(self, index: int) -> str:
        """送信前に予約の有効性を再検査する。"""
        return await asyncio.to_thread(self.db.record, self.identity, index)

    async def settle(
        self, execution_id: str, *, input_tokens: int, output_tokens: int, provider_calls: int,
    ) -> None:
        """確定した使用量だけを反映する。不明な状態を成功にしない。"""
        if provider_calls != 1 or not await asyncio.to_thread(
            self.db.resolve, execution_id, (input_tokens, output_tokens),
        ):
            raise TranslationFailure("OUTCOME_UNKNOWN")


class _Coordinator:
    """発信中の処理をキャンセルし、別プロセスの実行は台帳の終了確認まで待つ。"""

    def __init__(self, db: Ledger):
        self.db = db
        self.running: dict[int, set[asyncio.Task]] = {}

    @asynccontextmanager
    async def reserve(self, claim: Claim) -> AsyncIterator[_Slot]:
        """予約と精算を短いトランザクションに分け、外部通信中はロックを保持しない。"""
        try:
            identity = await asyncio.to_thread(
                self.db.reserve, claim.owner_id, claim.key, claim.fingerprint,
                claim.scalars, claim.model_batches,
            )
        except Denied as exc:
            raise TranslationFailure(exc.code, retry_after=exc.retry_after) from None
        except StorageError:
            raise TranslationFailure("TEMPORARILY_UNAVAILABLE") from None

        # 失敗と切断も含めて一度だけ終了させる。プロセス停止時は台帳の期限で回収する。
        task = asyncio.current_task()
        items = self.running.setdefault(claim.owner_id, set())
        items.add(task)
        try:
            yield _Slot(self.db, identity)
        except asyncio.CancelledError as exc:
            if exc.args != ("owner-deleted",):
                raise
            raise TranslationFailure("FORBIDDEN") from None
        finally:
            items.discard(task)
            if not items:
                self.running.pop(claim.owner_id, None)
            valid = await asyncio.to_thread(self.db.finish, identity)
        if not valid:
            raise TranslationFailure("FORBIDDEN")

    async def delete(self, owner: int, operation: str, requested: str) -> bool:
        """先に永続化した禁止状態を確認してから、ローカル処理を停止する。"""
        if await asyncio.to_thread(self.db.delete, owner, operation, requested):
            return True
        tasks = tuple(self.running.get(owner, ()))
        for task in tasks:
            task.cancel("owner-deleted")
        if tasks:
            await asyncio.wait(tasks, timeout=1)
        return await asyncio.to_thread(self.db.delete, owner, operation, requested)


async def reconcile(db: Ledger, model: SharedModel | None) -> None:
    """既存 ID の照会と期限切れの削除を行う。再実行や本文を含むログは生成しない。"""
    pending, overdue = await asyncio.to_thread(db.maintain)
    if overdue:
        _LOG.error("CONTENT_PENDING_OVERDUE count=%d", overdue)
        await asyncio.to_thread(db.event, "OVERDUE", overdue)
    if model is None:
        return

    # 一つの不正な応答で他の ID の照合を止めない。照会失敗は次回に持ち越す。
    failed = 0
    for execution in pending:
        try:
            tokens = await model.lookup(execution)
            await asyncio.to_thread(db.resolve, execution, tokens)
        except Exception:
            failed += 1
    if failed:
        _LOG.warning("CONTENT_LOOKUP_UNAVAILABLE count=%d", failed)
        await asyncio.to_thread(db.event, "LOOKUP_FAILED", failed)


# キーを先に照合し、転送元の別サービス資格や重複した値を受け付けない。
def _authorized(request: Request, key: str) -> bool:
    values = request.headers.getlist("x-api-key")
    return len(values) == 1 and values[0].isascii() and hmac.compare_digest(key, values[0])


# 削除の本文は二項目だけを許す。受信の途中でも上限を適用する。
async def _operation(request: Request) -> tuple[str, str]:
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise ValueError()
    body = bytearray()
    async with asyncio.timeout(2):
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024:
                raise ValueError()
            body.extend(chunk)
    pairs = json.loads(body.decode(), object_pairs_hook=list)
    if not isinstance(pairs, list) or len(pairs) != 2 or not all(isinstance(p, tuple) for p in pairs):
        raise ValueError()
    payload = dict(pairs)
    if set(payload) != {"operationId", "requestedAtUtc"}:
        raise ValueError()
    operation, requested = payload["operationId"], payload["requestedAtUtc"]
    if not isinstance(operation, str) or str(UUID(operation)) != operation or not isinstance(requested, str):
        raise ValueError()
    if datetime.fromisoformat(requested).utcoffset() != timedelta(0):
        raise ValueError()
    return operation, requested


def build_app(
    db: Ledger, *, cleanup_key: str, fingerprint_key: bytes, model: SharedModel | None,
    authenticate: Callable | None, languages: frozenset[str] = frozenset({"ko", "ja", "en"}),
) -> FastAPI:
    """セッションとモデルの両方が有効な場合だけ通常の翻訳を受け付ける。"""
    coordinator = _Coordinator(db)
    if not _KEY.fullmatch(cleanup_key):
        raise ValueError("Invalid cleanup key")

    # 翻訳を停止しても、未決照合・期限切れ削除と Core の退会経路は維持する。
    if authenticate is not None and model is not None:
        executor = TranslationExecutor(coordinator.reserve, model, fingerprint_key=fingerprint_key)

        async def execute(request: TranslationRequest) -> TranslationResult:
            """運用設定で停止した言語を予約前に拒否する。"""
            plan = request.plan
            if plan.target not in languages or (plan.source != "auto" and plan.source not in languages):
                raise TranslationFailure("UNSUPPORTED_LANGUAGE")
            return await executor(request)

        app = create_app(authenticate, execute)
    else:
        app = FastAPI(openapi_url=None, redirect_slashes=False)

    # メンテナンス時の一時的な DB 障害を検出し、次の周期で再確認する。
    async def maintain() -> None:
        while True:
            try:
                async with asyncio.timeout(300):
                    await reconcile(db, model)
            except (TimeoutError, StorageError):
                _LOG.error("CONTENT_MAINTENANCE_UNAVAILABLE")
            await asyncio.sleep(300)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        """プロセスの停止時には照合処理を残さない。"""
        job = asyncio.create_task(maintain())
        try:
            yield
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    app.router.lifespan_context = lifespan

    @app.get("/internal/v1/content/account-deletion/capability")
    async def capability(request: Request) -> JSONResponse:
        """Core 専用資格と台帳の書き込みが有効な時だけ退会可能と応答する。"""
        if not _authorized(request, cleanup_key):
            return JSONResponse({}, 403, headers=_NO_STORE)
        try:
            await asyncio.to_thread(db.ready)
        except StorageError:
            return JSONResponse({}, 503, headers=_NO_STORE)
        return JSONResponse({"ready": True, "version": "content-account-deletion-v1"}, headers=_NO_STORE)

    @app.delete("/internal/v1/content/owners/{owner}")
    async def delete_owner(owner: str, request: Request) -> JSONResponse:
        """所有者と作業 ID が一致した要求だけに回収状態を返す。"""
        if not _authorized(request, cleanup_key):
            return JSONResponse({}, 403, headers=_NO_STORE)
        try:
            if not re.fullmatch(r"[1-9][0-9]{0,18}", owner) or int(owner) >= 2**63:
                raise ValueError()
            operation, requested = await _operation(request)
            done = await coordinator.delete(int(owner), operation, requested)
        except (ValueError, TimeoutError, RecursionError):
            return JSONResponse({}, 400, headers=_NO_STORE)
        except Denied:
            return JSONResponse({}, 409, headers=_NO_STORE)
        except StorageError:
            return JSONResponse({}, 503, headers=_NO_STORE)
        return JSONResponse({
            "ownerId": int(owner), "operationId": operation, "status": "COMPLETED" if done else "PENDING",
        }, headers=_NO_STORE)

    return app


# 未設定の価格をゼロと解釈しない。契約より緩い上限は起動時に拒否する。
def _number(env: Mapping[str, str], name: str, default: int | None = None) -> int | None:
    raw = env.get("CONTENT_" + name, "")
    if not raw:
        return default
    if not re.fullmatch("[1-9][0-9]{0,17}", raw) or (default is not None and int(raw) > default):
        raise ValueError("Invalid setting " + name)
    return int(raw)


def create_service() -> FastAPI:
    """ASGI ファクトリー。運用資格・予算・AI の受理契約を確認してから受付を有効にする。"""
    env = os.environ
    active = env.get("CONTENT_ENABLED", "false") == "true"
    connected = env.get("CONTENT_AI_CONTRACT_READY", "false") == "true"
    if active and not connected:
        raise ValueError("Content AI contract not enabled")
    names = ["CONTENT_DELETE_KEY", "CONTENT_FINGERPRINT_KEY"]
    if active:
        names.append("CONTENT_CORE_KEY")
    if connected:
        names.append("CONTENT_AI_KEY")
    secrets = [env.get(name, "") for name in names]
    if any(not _KEY.fullmatch(s) for s in secrets) or len(set(secrets)) != len(secrets):
        raise ValueError("Missing or duplicated credentials")

    # 日次予算と token 単価は未設定の場合に 503 で遮断する。契約範囲内で値を制限する。
    limits = Limits(
        daily_budget=_number(env, "DAILY_BUDGET"),
        daily_scalars=_number(env, "DAILY_SCALARS", 50_000),
        daily_requests=_number(env, "DAILY_REQUESTS", 100),
        per_minute=_number(env, "PER_MINUTE", 10),
    )
    policy = Policy(
        limits, _number(env, "INPUT_PRICE"), _number(env, "OUTPUT_PRICE"), 16_384,
        _number(env, "MAX_OUTPUT", 8192), _number(env, "RETENTION_HOURS", 24),
        _number(env, "AGGREGATE_HOURS", 24), _number(env, "ALERT_HOURS", 72),
        _number(env, "LOG_DAYS", 7),
    )
    languages = frozenset(env.get("CONTENT_LANGUAGES", "ko,ja,en").split(","))
    if not languages <= {"ko", "ja", "en"} or len(languages) < 2:
        raise ValueError("Invalid languages")

    # 各オリジンは利用者の入力から作らない。照会専用の設定でも AI を新規実行しない。
    key = env["CONTENT_FINGERPRINT_KEY"].encode()
    db = Ledger(Path(env["CONTENT_DB"]), policy, key)
    auth = CoreSession(env["CONTENT_CORE_ORIGIN"], env["CONTENT_CORE_KEY"]) if active else None
    model = SharedModel(
        env["CONTENT_AI_ORIGIN"], env["CONTENT_AI_KEY"], policy.max_output,
    ) if connected else None
    return build_app(
        db, cleanup_key=env["CONTENT_DELETE_KEY"], fingerprint_key=key, model=model,
        authenticate=auth, languages=languages,
    )
