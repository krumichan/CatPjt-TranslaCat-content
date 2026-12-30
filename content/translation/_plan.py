"""外部通信の前に本文を検査し、原文のスカラー位置を保った実行計画を作る。"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

_LANGUAGES = {"ko", "ja", "en"}
_STYLES = {"natural", "literal", "business"}
_FIELDS = {"sourceLanguage", "targetLanguage", "text", "style"}
_BODY_BYTES = 65_536
_MAX_TEXT = 5_000
_MAX_SEGMENT = 1_000
_MAX_SEGMENTS = 128
_MAX_BATCHES = 8
_BATCH_SIZE = 16
_BATCH_CHARS = 2_000
_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_SPACE = re.compile(r"\s+")


class InputError(ValueError):
    """入力本文を含めずに HTTP 状態と公開エラーコードを返す。"""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True, slots=True)
class Segment:
    """正規化した原文の半開区間。リンクの位置も原文基準で保持する。"""

    id: str
    start: int
    end: int
    links: tuple[tuple[int, int], ...]

    @property
    def unchanged(self) -> bool:
        """URL 単独の区間はモデルに送らず原文を採用する。"""
        return self.links == ((self.start, self.end),)


@dataclass(frozen=True, slots=True)
class Batch:
    """原文の順序を保つ区間のまとまり。"""

    segments: tuple[Segment, ...]


@dataclass(frozen=True, slots=True)
class Plan:
    """処理中だけ使う計画。診断用の文字列表現に本文を含めない。"""

    text: str = field(repr=False)
    source: str
    target: str
    style: str
    batches: tuple[Batch, ...]


# JSON の後勝ちによる値のすり替えを防ぐため、辞書化の前に重複を拒否する。
def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputError(400, "INVALID_REQUEST")
    return result


# 正規化前のバイト数と UTF-8、JSON キー、全フィールドの型を検査する。
def _read(body: bytes) -> dict[str, str]:
    if len(body) > _BODY_BYTES:
        raise InputError(413, "BODY_LIMIT")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise InputError(400, "INVALID_REQUEST") from None

    if (
        not isinstance(data, dict)
        or data.keys() - _FIELDS
        or not {"text", "targetLanguage"} <= data.keys()
        or not all(isinstance(value, str) for value in data.values())
        or any(data.get(key) == "" for key in ("sourceLanguage", "targetLanguage", "style"))
    ):
        raise InputError(400, "INVALID_REQUEST")
    return data


# 長い行は空白を優先する。URL は全体を一つの区間に収める。
def _ranges(text: str) -> Iterator[tuple[int, int, tuple[tuple[int, int], ...]]]:
    offset = 0
    for line in text.split("\n"):
        start = offset + len(line) - len(line.lstrip())
        end = offset + len(line.rstrip())
        offset += len(line) + 1
        if start >= end:
            continue

        links = tuple(m.span() for m in _URL.finditer(text, start, end))
        if any(right - left > _MAX_SEGMENT for left, right in links):
            raise InputError(422, "SEGMENT_LIMIT")

        while start < end:
            stop = min(start + _MAX_SEGMENT, end)
            if stop < end:
                # URL の途中で切れる場合だけ、その先頭まで戻す。
                crossing = next((a for a, b in links if a < stop < b), None)
                if crossing is not None:
                    stop = crossing
                elif not text[stop].isspace():
                    breaks = list(_SPACE.finditer(text, start, stop))
                    if breaks:
                        stop = breaks[-1].start()

            while stop > start and text[stop - 1].isspace():
                stop -= 1
            yield start, stop, tuple((a, b) for a, b in links if start <= a and b <= stop)
            start = stop
            while start < end and text[start].isspace():
                start += 1


# 件数・文字数のいずれかを超える前にバッチを区切り、計画全体を検証する。
def _batches(text: str) -> tuple[Batch, ...]:
    batches: list[Batch] = []
    current: list[Segment] = []
    size = 0
    for index, (start, end, links) in enumerate(_ranges(text), start=1):
        if len(current) == _BATCH_SIZE or size + end - start > _BATCH_CHARS:
            batches.append(Batch(tuple(current)))
            current = []
            size = 0

        if index > _MAX_SEGMENTS or len(batches) >= _MAX_BATCHES:
            raise InputError(422, "SEGMENT_LIMIT")
        current.append(Segment(f"p{index:03d}", start, end, links))
        size += end - start

    if current:
        batches.append(Batch(tuple(current)))
    return tuple(batches)


def prepare(body: bytes) -> Plan:
    """認証後の JSON 本文を計画に変換する。無効な要求は予約前に InputError で拒否する。"""
    data = _read(body)
    source = data.get("sourceLanguage", "auto")
    target = data["targetLanguage"]
    style = data.get("style", "natural")
    if target not in _LANGUAGES or (source != "auto" and source not in _LANGUAGES):
        raise InputError(422, "UNSUPPORTED_LANGUAGE")
    if source == target:
        raise InputError(422, "SAME_LANGUAGE")
    if style not in _STYLES:
        raise InputError(400, "INVALID_REQUEST")

    # 改行を統一してから文字数と位置を計算する。単独サロゲートは許可しない。
    text = data["text"].replace("\r\n", "\n").replace("\r", "\n")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        raise InputError(400, "INVALID_REQUEST")
    if len(text) > _MAX_TEXT:
        raise InputError(413, "TEXT_LIMIT")
    if not text.strip():
        raise InputError(422, "EMPTY_TEXT")

    return Plan(text, source, target, style, _batches(text))
