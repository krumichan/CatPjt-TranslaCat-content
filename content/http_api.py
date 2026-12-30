"""貼り付け翻訳の FastAPI 入口。呼び出し元の資格と公開レスポンスをここで分離する。"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect
from starlette.types import Receive

from .core_session import InvalidSession, SessionUnavailable, valid_bearer
from .translation import InputError, Plan, prepare

_PATH = "/api/v1/content/translations"
_BODY_BYTES = 65_536
_RESPONSE_BYTES = 512 * 1024
_TOTAL_SECONDS = 30
_RESPONSE_SECONDS = 1
_JSON = re.compile(rb'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I)
_KEY = re.compile(rb"[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}", re.I)
_STATUS = {
    "INVALID_REQUEST": 400,
    "INVALID_KEY": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "IN_PROGRESS": 409,
    "ALREADY_PROCESSED": 409,
    "KEY_CONFLICT": 409,
    "OUTCOME_UNKNOWN": 409,
    "BODY_LIMIT": 413,
    "TEXT_LIMIT": 413,
    "UNSUPPORTED_MEDIA": 415,
    "EMPTY_TEXT": 422,
    "SAME_LANGUAGE": 422,
    "UNSUPPORTED_LANGUAGE": 422,
    "SEGMENT_LIMIT": 422,
    "RATE_LIMIT": 429,
    "DAILY_LIMIT": 429,
    "BUSY": 429,
    "SERVICE_BUDGET_EXCEEDED": 429,
    "INVALID_RESULT": 502,
    "TEMPORARILY_UNAVAILABLE": 503,
    "DEADLINE_EXCEEDED": 504,
}
_SEGMENT_ERRORS = {
    "INVALID_RESULT", "UNSUPPORTED_LANGUAGE", "TEMPORARILY_UNAVAILABLE",
    "DEADLINE_EXCEEDED", "OUTCOME_UNKNOWN",
}
_Authenticate = Callable[[str, float], Awaitable[int]]


class TranslationFailure(Exception):
    """実行層の公開可能な失敗。429 では再要求までの正の秒数を指定する。"""

    def __init__(self, code: str, *, retry_after: int | None = None) -> None:
        if type(code) is not str or code not in _STATUS:
            raise ValueError("Unknown error code")
        if _STATUS[code] == 429 and (type(retry_after) is not int or not 1 <= retry_after <= 2**31 - 1):
            raise ValueError("Missing retry delay")
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class TranslationRequest:
    """予約後、発信直前に recheck_session を待つ。期限は応答準備を除くループ絶対時刻。"""

    owner_id: int = field(repr=False)
    request_id: str
    key: str = field(repr=False)
    plan: Plan = field(repr=False)
    deadline: float
    recheck_session: Callable[[], Awaitable[None]] = field(repr=False)


@dataclass(frozen=True, slots=True)
class SegmentResult:
    """一つの区間に対応する結果。失敗時だけ translation が None になる。"""

    state: str
    translation: str | None = field(repr=False)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TranslationResult:
    """リンク復元と業務検証後の結果。警告はコードと対象区間 ID の組で指定する。"""

    detected_language: str | None
    segments: Mapping[str, SegmentResult] = field(repr=False)
    warnings: tuple[tuple[str, str | None], ...] = ()


_Execute = Callable[[TranslationRequest], Awaitable[TranslationResult]]


# ヘッダーを一つに限定する。重複した資格・長さ・キーを結合しない。
def _headers(request: Request) -> tuple[str, str, int | None]:
    selected = {}
    for name, value in request.headers.raw:
        name = name.lower()
        if name in {b"content-type", b"content-length", b"authorization", b"idempotency-key"}:
            if name in selected:
                raise TranslationFailure("INVALID_REQUEST")
            selected[name] = value

    if not _JSON.fullmatch(selected.get(b"content-type", b"")):
        raise TranslationFailure("UNSUPPORTED_MEDIA")
    raw_length = selected.get(b"content-length")
    length = None
    if raw_length is not None:
        if not raw_length.isdigit() or len(raw_length) > 20:
            raise TranslationFailure("INVALID_REQUEST")
        length = int(raw_length)
        if length > _BODY_BYTES:
            raise TranslationFailure("BODY_LIMIT")

    # 表記違いで同じキーが再実行されないように UUID を正規化する。
    authorization = selected.get(b"authorization", b"")
    if not authorization.isascii() or not valid_bearer(authorization.decode("ascii")):
        raise InvalidSession()
    raw_key = selected.get(b"idempotency-key", b"")
    if not _KEY.fullmatch(raw_key):
        raise TranslationFailure("INVALID_KEY")
    return authorization.decode("ascii"), str(UUID(raw_key.decode("ascii"))), length


# Content-Length がない場合にも受信途中でバイト上限を適用する。
async def _body(request: Request, expected: int | None) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(chunk) + len(data) > _BODY_BYTES:
            raise TranslationFailure("BODY_LIMIT")
        data.extend(chunk)

    if expected is not None and len(data) != expected:
        raise TranslationFailure("INVALID_REQUEST")
    return bytes(data)


# 信頼済みの計画から原文位置を付け直す。未定義のエラーや内部フィールドは返さない。
def _response(request: TranslationRequest, result: TranslationResult) -> dict[str, object]:
    plan = request.plan
    expected = [segment for batch in plan.batches for segment in batch.segments]
    ids = {segment.id for segment in expected}
    languages = {"ko", "ja", "en", "mul", "und"} if plan.source == "auto" else {None}
    if (
        not isinstance(result, TranslationResult)
        or result.detected_language not in languages
        or not isinstance(result.segments, Mapping)
        or len(result.segments) != len(ids)
        or set(result.segments) != ids
        or not isinstance(result.warnings, tuple)
        or len(result.warnings) > 3 * (len(ids) + 1)
    ):
        raise TranslationFailure("INVALID_RESULT")

    # 応答順は原文順に固定し、保持区間や改行の改変を検出する。
    segments, errors = [], []
    remaining = _RESPONSE_BYTES
    for segment in expected:
        item = result.segments[segment.id]
        if not isinstance(item, SegmentResult):
            raise TranslationFailure("INVALID_RESULT")
        text = item.translation
        if item.state == "failed":
            if item.error not in _SEGMENT_ERRORS or text is not None:
                raise TranslationFailure("INVALID_RESULT")
            errors.append(item.error)
        elif (
            item.state not in {"translated", "unchanged"}
            or item.error is not None
            or not isinstance(text, str)
            or len(text) > remaining
            or not text.strip()
            or "\n" in text
            or "\r" in text
            or (item.state == "unchanged" and text != plan.text[segment.start:segment.end])
            or (segment.unchanged and item.state != "unchanged")
        ):
            raise TranslationFailure("INVALID_RESULT")
        remaining -= len(text) if text is not None else 0
        segments.append({
            "id": segment.id, "start": segment.start, "end": segment.end,
            "state": item.state, "translation": text, "error": item.error,
        })

    # 全件失敗時は不明な受理状態を優先し、誤った再送を防ぐ。
    if len(errors) == len(expected):
        for code in ("DEADLINE_EXCEEDED", "OUTCOME_UNKNOWN"):
            if code in errors:
                raise TranslationFailure(code)
        raise TranslationFailure(errors[0])
    warnings = []
    for code, target in result.warnings:
        if code not in {"ALREADY_TARGET", "MIXED_LANGUAGE", "LOW_CONFIDENCE"}:
            raise TranslationFailure("INVALID_RESULT")
        if target is not None and target not in ids:
            raise TranslationFailure("INVALID_RESULT")
        warnings.append({"code": code, "segmentId": target})
    return {
        "requestId": request.request_id,
        "status": "partial" if errors else "complete",
        "detectedLanguage": result.detected_language,
        "segments": segments,
        "warnings": warnings,
    }


# 切断を検出したら実行層をキャンセルし、新たなバッチの開始を防ぐ。
async def _connected(operation: Awaitable[TranslationResult], receive: Receive) -> TranslationResult:
    work = asyncio.ensure_future(operation)
    listener = asyncio.create_task(receive())
    try:
        done, _ = await asyncio.wait((listener, work), return_when=asyncio.FIRST_COMPLETED)
        if listener in done and listener.result()["type"] == "http.disconnect":
            raise ClientDisconnect()
        return await work
    finally:
        listener.cancel()
        work.cancel()
        await asyncio.gather(listener, work, return_exceptions=True)


# 認証が完了するまでは本文を読まない。Core には認証ヘッダー以外を渡さない。
async def _translate(
    request: Request,
    request_id: str,
    deadline: float,
    authenticate: _Authenticate,
    execute: _Execute,
) -> Response:
    authorization, key, length = _headers(request)
    owner = await authenticate(authorization, deadline)
    plan = prepare(await _body(request, length))

    # 予約後に実行層が同一アカウントの継続を確認できるようにする。
    async def recheck() -> None:
        if await authenticate(authorization, deadline) != owner:
            raise InvalidSession()

    operation = TranslationRequest(owner, request_id, key, plan, deadline, recheck)
    try:
        result = await _connected(execute(operation), request.receive)
    except (InvalidSession, SessionUnavailable, ClientDisconnect, TranslationFailure, TimeoutError):
        raise
    except Exception:
        # 実行中の予期しない障害では、未発信と断定できない。
        raise TranslationFailure("OUTCOME_UNKNOWN") from None

    try:
        response = JSONResponse(_response(operation, result), headers={"Cache-Control": "no-store"})
        if len(response.body) > _RESPONSE_BYTES:
            raise TranslationFailure("INVALID_RESULT")
        return response
    except (AttributeError, TypeError, ValueError, KeyError):
        raise TranslationFailure("INVALID_RESULT") from None


# 公開コードだけを返す。Retry-After は制限に該当する場合に限る。
def _failure(request_id: str, code: str, retry_after: int | None = None) -> Response:
    status = _STATUS[code]
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if status == 429:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        {"requestId": request_id, "code": code, "retryable": status in {429, 503}},
        status_code=status,
        headers=headers,
    )


# 入力待ちと認証も処理期限に含め、応答生成と送信の時間を確保する。
async def _deadline() -> float:
    return asyncio.get_running_loop().time() + _TOTAL_SECONDS - _RESPONSE_SECONDS


def create_app(authenticate: _Authenticate, execute: _Execute) -> FastAPI:
    """Core 認証と、予約・発信・精算を担当する実行層を指定して翻訳 API を作成する。"""
    app = FastAPI(openapi_url=None, redirect_slashes=False)

    @app.post(_PATH)
    async def translate(request: Request, deadline: float = Depends(_deadline)) -> Response:
        """重複キーや無効な UTF-8 を検出するため、JSON 自動変換の前に本文を検査する。"""
        request_id = str(uuid4())
        try:
            async with asyncio.timeout_at(deadline):
                return await _translate(request, request_id, deadline, authenticate, execute)
        except ClientDisconnect:
            return Response(status_code=499, headers={"Cache-Control": "no-store"})
        except InvalidSession:
            return _failure(request_id, "UNAUTHENTICATED")
        except TimeoutError:
            return _failure(request_id, "DEADLINE_EXCEEDED")
        except (SessionUnavailable, OSError):
            return _failure(request_id, "TEMPORARILY_UNAVAILABLE")
        except InputError as error:
            return _failure(request_id, error.code)
        except TranslationFailure as error:
            return _failure(request_id, error.code, error.retry_after)

    return app
