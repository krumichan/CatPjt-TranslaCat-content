"""外部通信を行わず、モデルに渡す区間を保護し、検証済みの結果を原文順に戻す。"""

from collections.abc import Sequence

from ._plan import _LANGUAGES, _URL, Batch, Plan, Segment

_STATUS = {
    "UNSUPPORTED_LANGUAGE": 422,
    "INVALID_RESULT": 502,
    "TEMPORARILY_UNAVAILABLE": 503,
    "DEADLINE_EXCEEDED": 504,
    "OUTCOME_UNKNOWN": 409,
}
_DETECTED = _LANGUAGES | {"mul", "und", "unsupported"}
_Rows = dict[str, tuple[str, str | None]]


class ResultError(ValueError):
    """全体が失敗した場合に本文や外部エラーを含まない HTTP 状態と公開コードを返す。"""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


# 原文に存在しない接頭辞を選び、送信時と復元時に同じ表記を再現する。
def _prefix(plan: Plan) -> str:
    index = 0
    while f"[[TC{index}:" in plan.text:
        index += 1
    return f"[[TC{index}:"


# 同じ URL が何度出ても、原文区間と出現順でマーカーを区別する。
def _mask(text: str, segment: Segment, prefix: str) -> str:
    parts = []
    cursor = segment.start
    for index, (left, right) in enumerate(segment.links):
        parts.extend((text[cursor:left], f"{prefix}{segment.id}:{index}]]"))
        cursor = right
    parts.append(text[cursor:segment.end])
    return "".join(parts)


def model_input(plan: Plan, batch: Batch) -> list[dict[str, str]]:
    """計画内の一バッチを ID と保護済み本文に変換する。空の一覧なら発信しない。"""
    prefix = _prefix(plan)
    return [
        {"id": segment.id, "text": _mask(plan.text, segment, prefix)}
        for segment in batch.segments
        if not segment.unchanged
    ]


# マーカーの所属・位置・個数を検証し、リンクは原文だけから取り出す。
def _restore(text: str, segment: Segment, prefix: str, value: str) -> str | None:
    fields = value.split(prefix)
    if len(fields) != len(segment.links) + 1:
        return None

    # リンク前後に訳すべき文があれば、その範囲を空にしたり移動したりしない。
    parts = [fields[0]]
    urls = []
    cursor = segment.start
    for index, (left, right) in enumerate(segment.links):
        suffix = f"{segment.id}:{index}]]"
        field = fields[index + 1]
        if not field.startswith(suffix):
            return None
        if bool(text[cursor:left].strip()) != bool(parts[-1].strip()):
            return None
        urls.append(text[left:right])
        # 原文のリンク直後に空白がある場合、訳文の文字が URL の一部にならないようにする。
        # マーカーの改変や本文の移動は許さず、原文にあった境界だけを復元する。
        tail = field[len(suffix):]
        if (
            right < segment.end and text[right].isspace() and tail
            and (tail[0].isalpha() or tail[0] in "。、，！？「（")
        ):
            tail = text[right] + tail
        parts.extend((urls[-1], tail))
        cursor = right
    if bool(text[cursor:segment.end].strip()) != bool(parts[-1].strip()):
        return None

    # 復元後に新しい URL が増えた場合や末尾に文字が連結された場合も拒否する。
    restored = "".join(parts)
    return restored if _URL.findall(restored) == urls else None


# 対応言語と翻訳の組を確認する。未対応の明示だけは訳文を null にする。
def _read_row(
    plan: Plan, segment: Segment, prefix: str, language: object, value: object
) -> tuple[str, str | None] | None:
    if not isinstance(language, str) or language not in _DETECTED:
        return None
    if plan.source != "auto" and language != plan.source:
        return None
    if language == "unsupported":
        return (language, None) if value is None else None

    # 行構造と Unicode スカラーの契約を守り、空の訳は採用しない。
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\n" in value
        or "\r" in value
        or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)
    ):
        return None
    restored = _restore(plan.text, segment, prefix, value)
    return (language, restored) if restored is not None else None


# 送信した ID 集合が一対一で一致するまで、同じバッチ内の行を確定しない。
def _validate(plan: Plan, batch: Batch, prefix: str, output: object) -> _Rows | str:
    if isinstance(output, str) and output in _STATUS:
        return output
    expected = {s.id: s for s in batch.segments if not s.unchanged}
    if not isinstance(output, list) or len(output) != len(expected):
        return "INVALID_RESULT"

    # 追加キーや重複・欠落・他バッチの ID は、そのバッチ全体の構造違反とする。
    rows: _Rows = {}
    for item in output:
        if not isinstance(item, dict) or item.keys() != {"id", "language", "translation"}:
            return "INVALID_RESULT"
        key = item["id"]
        if not isinstance(key, str) or key not in expected or key in rows:
            return "INVALID_RESULT"
        row = _read_row(plan, expected[key], prefix, item["language"], item["translation"])
        if row is None:
            return "INVALID_RESULT"
        rows[key] = row
    return rows


# 判別不能や URL だけでは言語を増やさない。既知言語と未対応の併存は混在とする。
def _detected(source: str, languages: set[str]) -> str | None:
    if source != "auto":
        return None
    known = languages - {"und"}
    if len(known) > 1 or "mul" in known:
        return "mul"
    return next(iter(known & _LANGUAGES), "und")


def assemble(plan: Plan, request_id: str, outputs: Sequence[object]) -> dict[str, object]:
    """サーバー発行の追跡 ID と計画順のバッチ結果から公開応答を作る。

    各結果は id・language・translation の行一覧か公開失敗コード。未送信の URL
    専用バッチは空一覧とする。バッチ数の不一致または全区間失敗は ResultError。
    """
    if not isinstance(outputs, (list, tuple)) or len(outputs) != len(plan.batches):
        raise ResultError(502, "INVALID_RESULT")

    # 検証済みの結果だけを原文位置に対応させ、未送信の区間は原文から補う。
    prefix = _prefix(plan)
    segments = []
    warnings = []
    failures = []
    languages = set()
    for batch, output in zip(plan.batches, outputs, strict=True):
        rows = _validate(plan, batch, prefix, output)
        for segment in batch.segments:
            error = None
            state = "translated"
            if segment.unchanged:
                state = "unchanged"
                translation = plan.text[segment.start:segment.end]
            elif isinstance(rows, str):
                error = rows
                translation = None
            else:
                language, translation = rows[segment.id]
                languages.add(language)
                if language == "unsupported":
                    error = "UNSUPPORTED_LANGUAGE"
                elif language == plan.target:
                    state = "unchanged"
                    translation = plan.text[segment.start:segment.end]
                    warnings.append({"code": "ALREADY_TARGET", "segmentId": segment.id})
                elif language == "und":
                    warnings.append({"code": "LOW_CONFIDENCE", "segmentId": segment.id})

            if error is not None:
                state = "failed"
                failures.append(error)
            segments.append({
                "id": segment.id,
                "start": segment.start,
                "end": segment.end,
                "state": state,
                "translation": translation,
                "error": error,
            })

    # 全失敗なら未決の呼び出しを優先し、そのほかは原文順の最初の理由を使う。
    if len(failures) == len(segments):
        code = failures[0]
        if "DEADLINE_EXCEEDED" in failures:
            code = "DEADLINE_EXCEEDED"
        elif "OUTCOME_UNKNOWN" in failures:
            code = "OUTCOME_UNKNOWN"
        raise ResultError(_STATUS[code], code)

    # 言語混在は応答単位の警告にまとめる。
    detected = _detected(plan.source, languages)
    if detected == "mul":
        warnings.append({"code": "MIXED_LANGUAGE", "segmentId": None})
    return {
        "requestId": request_id,
        "status": "partial" if failures else "complete",
        "detectedLanguage": detected,
        "segments": segments,
        "warnings": warnings,
    }
