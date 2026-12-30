"""合成したモデル出力でリンク保護、区間の整合性と公開応答を検証する。"""

import json
import unittest

from content.translation import Plan, ResultError, assemble, model_input, prepare

_REQUEST = "00000000-0000-4000-8000-000000000001"


# JSON の入力検査を通し、公開 API と同じ計画を使う。
def _plan(text: str, source: str = "auto") -> Plan:
    data = {"text": text, "sourceLanguage": source, "targetLanguage": "ko"}
    return prepare(json.dumps(data).encode())


# モデルの行を合成する。番号は計画上の一から始まる区間番号。
def _row(number: int, value: str | None, language: str = "en") -> dict[str, str | None]:
    return {"id": f"p{number:03d}", "translation": value, "language": language}


class ResultTests(unittest.TestCase):
    """外部通信なしでモデル入力と公開結果の境界を照合する。"""

    # 失敗理由には外部からの値を含めず、決められたコードだけを公開する。
    def _reject(
        self, plan: Plan, outputs: list[object], status: int = 502, code: str = "INVALID_RESULT"
    ) -> None:
        with self.assertRaises(ResultError) as error:
            assemble(plan, _REQUEST, outputs)
        self.assertEqual((error.exception.status, error.exception.code), (status, code))
        self.assertEqual(str(error.exception), code)

    def test_complete_contract(self) -> None:
        """短い挨拶の応答を OpenAPI の例と照合する。"""
        result = assemble(_plan("Hello!"), _REQUEST, [[_row(1, "안녕하세요!")]])
        self.assertEqual(result, {
            "requestId": _REQUEST,
            "status": "complete",
            "detectedLanguage": "en",
            "segments": [{
                "id": "p001", "start": 0, "end": 6, "state": "translated",
                "translation": "안녕하세요!", "error": None,
            }],
            "warnings": [],
        })

    def test_manual_order_and_offsets(self) -> None:
        """同一行を別 ID で扱い、手動指定と LF 化後の原文位置を維持する。"""
        plan = _plan("  🐾x\r\n\r🐾x ", "en")
        result = assemble(plan, _REQUEST, [[_row(2, "둘"), _row(1, "하나")]])

        self.assertIsNone(result["detectedLanguage"])
        self.assertEqual(
            [(s["id"], s["start"], s["end"], s["translation"]) for s in result["segments"]],
            [("p001", 2, 4, "하나"), ("p002", 6, 8, "둘")],
        )
        self._reject(plan, [[_row(1, "하나", "ja"), _row(2, "둘")]])

    def test_urls_never_sent(self) -> None:
        """URL 単独は未送信で成功し、同じ URL もマーカーの衝突なく復元する。"""
        url = "https://example.org/path?x=1#y"
        plan = _plan(url)
        self.assertEqual(model_input(plan, plan.batches[0]), [])
        result = assemble(plan, _REQUEST, [[]])
        self.assertEqual(result["detectedLanguage"], "und")
        self.assertEqual(result["segments"][0]["translation"], url)
        self.assertEqual(result["warnings"], [])

        # 原文に似た表記があっても本物のマーカーと区別する。
        plan = _plan(f"{url}\n[[TC0:p002:0]] See {url} and {url}")
        payload = model_input(plan, plan.batches[0])
        self.assertEqual([item["id"] for item in payload], ["p002"])
        masked = payload[0]["text"]
        self.assertNotIn(url, masked)
        self.assertEqual(len(set(masked.split()[::2])), 3)

        translated = masked.replace("See", "참고").replace("and", "그리고")
        segments = assemble(plan, _REQUEST, [[_row(2, translated)]])["segments"]
        self.assertEqual(segments[0]["state"], "unchanged")
        self.assertEqual(segments[1]["translation"], f"[[TC0:p002:0]] 참고 {url} 그리고 {url}")

    def test_link_delimiter_before_translated_text(self) -> None:
        """日本語の後続文がマーカーに続く場合も、元の URL と次の文を分離する。"""
        plan = _plan("See https://example.org/info?a=1&b=2 before leaving")
        marker = model_input(plan, plan.batches[0])[0]["text"].split()[1]
        result = assemble(plan, _REQUEST, [[_row(1, f"出発前に{marker}をご確認ください。")]])

        self.assertEqual(
            result["segments"][0]["translation"],
            "出発前にhttps://example.org/info?a=1&b=2 をご確認ください。",
        )
        self._reject(plan, [[_row(1, f"確認{marker}https://example.org/extra")]])
        self._reject(plan, [[_row(1, f"確認{marker}/extra")]])

    def test_malformed_links(self) -> None:
        """欠落・追加・改変・順序交換・別区間への移動・URL の直接出力を拒否する。"""
        plan = _plan("See https://example.org/a and http://example.org/b\nMore")
        masked = model_input(plan, plan.batches[0])[0]["text"]
        _, first, _, second = masked.split()

        for value in (
            f"참고 {first}",
            f"참고 {first} 그리고 {first}",
            f"참고 {first} 그리고 {second} {first}",
            f"참고 {first} 그리고 {second[:-1]}",
            f"참고 {second} 그리고 {first}",
            f"{first} 그리고 {second} 참고",
            f"참고 {first} 그리고 {second}/extra",
            f"참고 {first} 그리고 {second} https://example.org/extra",
            "참고 https://example.org/a 그리고 http://example.org/b",
        ):
            with self.subTest(value=value):
                self._reject(plan, [[_row(1, value), _row(2, "더 보기")]])
        self._reject(plan, [[_row(1, masked), _row(2, first)]])
        self._reject(_plan("Link"), [[_row(1, "https://example.org")]])

    def test_invalid_shape_and_values(self) -> None:
        """不正な構造、重複 ID、無効な言語や空・複数行の訳を採用しない。"""
        plan = _plan("A\nB")
        one, two = _row(1, "가"), _row(2, "나")
        self._reject(plan, [])
        self._reject(plan, [[one], [two]])
        for output in (None, {}, "private", [one], [one, one], [one, _row(3, "다")]):
            self._reject(plan, [output])

        for row in (
            None, [], {"id": "p001"}, one | {"new": 1}, one | {"id": []},
            one | {"language": {}}, _row(1, "가", "fr"), _row(1, "가", "unsupported"),
        ):
            self._reject(plan, [[row, two]])
        for value in (None, 1, [], "", " ", "가\n", "가\r나", "\ud800"):
            self._reject(plan, [[one | {"translation": value}, two]])

    def test_detected_languages_and_warnings(self) -> None:
        """目標言語は原文を使い、曖昧な行と混在の警告を区別する。"""
        plan = _plan("내일 다시 만나요.\nOK\nTomorrow")
        rows = [_row(1, "다른 내용", "ko"), _row(2, "네", "und"), _row(3, "내일")]
        result = assemble(plan, _REQUEST, [rows])

        self.assertEqual(result["detectedLanguage"], "mul")
        self.assertEqual(result["segments"][0]["translation"], "내일 다시 만나요.")
        self.assertEqual(result["segments"][0]["state"], "unchanged")
        self.assertEqual(result["warnings"], [
            {"code": "ALREADY_TARGET", "segmentId": "p001"},
            {"code": "LOW_CONFIDENCE", "segmentId": "p002"},
            {"code": "MIXED_LANGUAGE", "segmentId": None},
        ])

    def test_partial_unsupported(self) -> None:
        """一部だけ未対応の場合は正常な訳と全体の混在警告を維持する。"""
        plan = _plan("See you tomorrow.\nÀ demain.")
        rows = [_row(1, "내일 만나요."), _row(2, None, "unsupported")]
        result = assemble(plan, _REQUEST, [rows])
        self.assertEqual((result["status"], result["detectedLanguage"]), ("partial", "mul"))
        self.assertEqual(result["segments"][1], {
            "id": "p002", "start": 18, "end": 27, "state": "failed",
            "translation": None, "error": "UNSUPPORTED_LANGUAGE",
        })
        self.assertEqual(result["warnings"], [{"code": "MIXED_LANGUAGE", "segmentId": None}])

    def test_failures_stay_in_their_batch(self) -> None:
        """先頭バッチの一行が壊れても他のバッチと未送信の URL は残す。"""
        plan = _plan("https://example.org\n" + "A\n" * 16)
        broken = [_row(i, "가") for i in range(2, 16)] + [_row(17, "다")]
        result = assemble(plan, _REQUEST, [broken, [_row(17, "나")]])

        self.assertEqual(result["status"], "partial")
        segments = result["segments"]
        self.assertEqual(segments[0]["state"], "unchanged")
        self.assertEqual([s["error"] for s in segments[1:16]], ["INVALID_RESULT"] * 15)
        self.assertEqual(segments[-1]["translation"], "나")

    def test_total_failure_precedence(self) -> None:
        """全失敗時は期限超過と未決を優先し、それ以外は最初の理由を返す。"""
        plan = _plan("x\n" * 17)
        unavailable = "TEMPORARILY_UNAVAILABLE"
        self._reject(plan, [unavailable, "INVALID_RESULT"], 503, unavailable)
        self._reject(plan, [unavailable, "OUTCOME_UNKNOWN"], 409, "OUTCOME_UNKNOWN")
        self._reject(plan, ["OUTCOME_UNKNOWN", "DEADLINE_EXCEEDED"], 504, "DEADLINE_EXCEEDED")
        self._reject(_plan("À"), [[_row(1, None, "unsupported")]], 422, "UNSUPPORTED_LANGUAGE")
