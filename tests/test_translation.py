"""翻訳入力・計画の境界と原文位置を確認する。"""

import json
import unittest

from content.translation import InputError, Plan, prepare


# テスト用の合成文を公開 API と同じ UTF-8 JSON に変換する。
def _body(text: str, **fields: object) -> bytes:
    return json.dumps({"targetLanguage": "en", "text": text, **fields}).encode()


# 元の区間順序で位置と ID を確認するため、全バッチを平坦化する。
def _spans(plan: Plan) -> list[tuple[str, int, int]]:
    return [(s.id, s.start, s.end) for batch in plan.batches for s in batch.segments]


class TranslationTests(unittest.TestCase):
    """認証後、発信前の入力処理に限定した検証。"""

    # 例外メッセージが固定コードだけであることも確認する。
    def _reject(self, body: bytes, status: int, code: str) -> None:
        with self.assertRaises(InputError) as error:
            prepare(body)
        self.assertEqual((error.exception.status, str(error.exception)), (status, code))

    def test_directions_and_options(self) -> None:
        """三言語の相互翻訳、同一言語の拒否、既定値を確認する。"""
        for source in ("ja", "en", "ko"):
            for target in ("ja", "en", "ko"):
                request = _body("x", sourceLanguage=source, targetLanguage=target)
                if source == target:
                    self._reject(request, 422, "SAME_LANGUAGE")
                else:
                    plan = prepare(request)
                    self.assertEqual((plan.source, plan.target), (source, target))

        auto = prepare(_body("hello"))
        self.assertEqual((auto.source, auto.style), ("auto", "natural"))
        self.assertEqual(prepare(_body("x", style="business")).style, "business")
        self._reject(_body("x", targetLanguage="es"), 422, "UNSUPPORTED_LANGUAGE")
        self._reject(_body("x", sourceLanguage="fr"), 422, "UNSUPPORTED_LANGUAGE")

    def test_rejects_invalid_json_and_fields(self) -> None:
        """不正な型、重複、未知フィールド、壊れたエンコードを拒否する。"""
        for body in (
            b'{"text":"a","text":"b","targetLanguage":"en"}',
            b'{"text":"\xff","targetLanguage":"en"}',
            b'{"text":null,"targetLanguage":"en"}',
            b'{"text":"a"}',
            b'[]',
            _body("\ud800"),
            _body("x", style=0),
            _body("x", sourceLanguage=[]),
            _body("x", targetLanguage=""),
            _body("x", ownerId=42),
            _body("x", style="formal"),
        ):
            self._reject(body, 400, "INVALID_REQUEST")
        self._reject(_body(" \r\n\t"), 422, "EMPTY_TEXT")
        self._reject(_body(""), 422, "EMPTY_TEXT")

    def test_bytes_and_scalars(self) -> None:
        """UTF-8 のバイト上限と LF 変換後のスカラー上限を区別する。"""
        wire = _body("a").ljust(65536)
        self.assertEqual(prepare(wire).text, "a")
        self._reject(wire + b" ", 413, "BODY_LIMIT")

        raw = "🐾" * 4998 + "\r\n끝"
        self.assertEqual(len(prepare(_body(raw)).text), 5000)
        self._reject(_body(raw + " "), 413, "TEXT_LIMIT")

    def test_newlines_repetition_and_privacy(self) -> None:
        """繰り返し・外側の空白・補助文字を保ち、本文を repr に出さない。"""
        plan = prepare(_body("  🐾가  \r\n\r🐾가\n"))
        self.assertEqual(plan.text, "  🐾가  \n\n🐾가\n")
        self.assertEqual(_spans(plan), [("p001", 2, 4), ("p002", 8, 10)])
        self.assertNotIn("🐾가", repr(plan))

    def test_segments(self) -> None:
        """以前の64区間を超えても128区間までは受け付ける。"""
        for count in (64, 65, 128):
            plan = prepare(_body("\n".join(["가"] * count)))
            self.assertEqual(_spans(plan)[-1][0], f"p{count:03d}")
            self.assertEqual(len(plan.batches), (count + 15) // 16)
        self._reject(_body("가\n" * 129), 422, "SEGMENT_LIMIT")

    def test_independent_batch_limit(self) -> None:
        """128区間以内でも文字数の制約で9バッチを要する入力は拒否する。"""
        lines = ["가" * 1000, "나" * 1000] + ["다"] * 126
        self.assertEqual(len(prepare(_body("\n".join(lines[:114]))).batches), 8)
        self._reject(_body("\n".join(lines[:115])), 422, "SEGMENT_LIMIT")

    def test_url_and_long_line_boundaries(self) -> None:
        """URL の途中を避け、単独 URL と文中リンクを識別する。"""
        url = "https://example.org/path"
        plan = prepare(_body("x" * 995 + url + "\nSee " + url))
        segments = plan.batches[0].segments
        self.assertEqual(segments[0].end, 995)
        self.assertTrue(segments[1].unchanged)
        self.assertFalse(segments[2].unchanged)
        start, end = segments[2].links[0]
        self.assertEqual(plan.text[start:end], url)
        self._reject(_body(url + "x" * 1000), 422, "SEGMENT_LIMIT")

    def test_long_line_split(self) -> None:
        """長文分割は利用できる最後の空白を優先する。"""
        text = "a" * 800 + "  " + "b" * 800
        self.assertEqual(_spans(prepare(_body(text))), [("p001", 0, 800), ("p002", 802, 1602)])
