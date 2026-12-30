"""HTTP と翻訳モジュールを接続し、発信前の記録と同一 ID での精算を順序付ける。"""

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol

from .http_api import SegmentResult, TranslationFailure, TranslationRequest, TranslationResult
from .translation import ResultError, assemble, model_input


@dataclass(frozen=True, slots=True)
class Claim:
    """原文を保管せず、利用者ごとの重複・未決照合と利用枠の予約に使う。"""

    owner_id: int = field(repr=False)
    key: str = field(repr=False)
    fingerprint: bytes = field(repr=False)
    scalars: int
    model_batches: int


@dataclass(frozen=True, slots=True)
class ModelCall:
    """AI に渡す許可済みの値。ユーザー識別子、資格情報と原文 URL は含めない。"""

    execution_id: str
    source: str
    target: str
    style: str
    rows: list[dict[str, str]] = field(repr=False)
    deadline: float


@dataclass(frozen=True, slots=True)
class ModelReply:
    """AI が受理し、使用量まで確定した一回分の応答。"""

    rows: object = field(repr=False)
    input_tokens: int
    output_tokens: int
    provider_calls: int


class Reservation(Protocol):
    """予約は発信前に確定する。終了時に未決の発信記録を消してはならない。"""

    async def record(self, index: int) -> str:
        """未発信バッチを一度だけ記録し、コミット済みの実行 ID を返す。"""
        ...

    async def settle(
        self, execution_id: str, *, input_tokens: int, output_tokens: int, provider_calls: int
    ) -> None:
        """発信時の予約日に一度だけ精算する。訳文と原文は渡さない。"""
        ...


Reserve = Callable[[Claim], AbstractAsyncContextManager[Reservation]]
Dispatch = Callable[[ModelCall], Awaitable[ModelReply]]


class TranslationExecutor:
    """認証済み要求を実行する。永続予約・AI の双方を必須とし、代替発信は行わない。"""

    def __init__(self, reserve: Reserve, dispatch: Dispatch, *, fingerprint_key: bytes) -> None:
        """入力指紋にはサーバー専用の秘密鍵を使用する。"""
        if not isinstance(fingerprint_key, bytes) or not fingerprint_key:
            raise ValueError("Missing fingerprint key")
        self._reserve = reserve
        self._dispatch = dispatch
        self._key = fingerprint_key

    async def __call__(self, request: TranslationRequest) -> TranslationResult:
        """予約、認証再確認、最大二並列の発信、原文順の検証を行う。"""
        plan = request.plan
        inputs = [model_input(plan, batch) for batch in plan.batches]
        payload = json.dumps(
            [request.owner_id, plan.text, plan.source, plan.target, plan.style],
            ensure_ascii=False, separators=(",", ":"),
        ).encode()
        claim = Claim(
            request.owner_id, request.key, hmac.digest(self._key, payload, "sha256"),
            len(plan.text), sum(bool(rows) for rows in inputs),
        )

        # 予約失敗時は AI を呼ばない。予約中には外部応答待ちの DB ロックを持たない。
        async with self._reserve(claim) as reservation:
            await request.recheck_session()
            outputs: list[object] = [[] for _ in inputs]
            slots = asyncio.Semaphore(2)

            # 未送信の URL 専用バッチには実行 ID を発行しない。
            async def run(index: int) -> None:
                async with slots:
                    outputs[index] = await self._one(request, reservation, index, inputs[index])

            async with asyncio.TaskGroup() as group:
                for index, rows in enumerate(inputs):
                    if rows:
                        group.create_task(run(index))

            # 不正な出力も課金され得るため、確定した使用量の精算後に内容を検証する。
            try:
                data = assemble(plan, request.request_id, outputs)
            except ResultError as error:
                raise TranslationFailure(error.code) from None

        return TranslationResult(
            data["detectedLanguage"],
            {s["id"]: SegmentResult(s["state"], s["translation"], s["error"])
             for s in data["segments"]},
            tuple((w["code"], w["segmentId"]) for w in data["warnings"]),
        )

    # 使用量が不明な場合は未決のまま残し、同一 ID の確認処理に委ねる。
    async def _one(
        self, request: TranslationRequest, reservation: Reservation,
        index: int, rows: list[dict[str, str]],
    ) -> object:
        clock = asyncio.get_running_loop().time
        if clock() >= request.deadline:
            return "DEADLINE_EXCEEDED"
        execution_id = await reservation.record(index)
        if not execution_id:
            return "OUTCOME_UNKNOWN"

        # 受理が不明な通信失敗を、再実行可能な未受理として扱わない。
        deadline = min(request.deadline, clock() + 12)
        if clock() >= deadline:
            return "DEADLINE_EXCEEDED"
        plan = request.plan
        call = ModelCall(execution_id, plan.source, plan.target, plan.style, rows, deadline)
        try:
            async with asyncio.timeout_at(deadline):
                result = await self._dispatch(call)
        except TimeoutError:
            return "DEADLINE_EXCEEDED"
        except Exception:
            return "OUTCOME_UNKNOWN"

        # 確定値だけを精算する。出力行の形式は翻訳モジュールが検証する。
        if not isinstance(result, ModelReply):
            return "OUTCOME_UNKNOWN"
        amounts = (result.input_tokens, result.output_tokens, result.provider_calls)
        if any(type(n) is not int or n < 0 for n in amounts) or result.provider_calls != 1:
            return "OUTCOME_UNKNOWN"
        await reservation.settle(
            execution_id, input_tokens=result.input_tokens, output_tokens=result.output_tokens,
            provider_calls=result.provider_calls,
        )
        return result.rows if isinstance(result.rows, list) else "INVALID_RESULT"
