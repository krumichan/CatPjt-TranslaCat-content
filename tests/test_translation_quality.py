"""六方向の合成対訳で構造復元を検査する。実モデルの意味評価は別途行う。"""

import json
import unittest
from itertools import permutations
from pathlib import Path

from content.translation import assemble, prepare

_CASES = Path(__file__).parent / "fixtures" / "translation_quality.json"
_REQUEST = "00000000-0000-4000-8000-000000000001"


class TranslationQualityTests(unittest.TestCase):
    """文章ごとに言語方向、文体、繰り返し、引用、空白を保つことを確認する。"""

    def test_bilingual_fixtures(self) -> None:
        """各方向20件を手動と自動で流し、逆順の固定出力から対訳を復元する。"""
        cases = json.loads(_CASES.read_text(encoding="utf-8"))
        self.assertEqual(len(cases), 20)
        self.assertEqual(len({case["id"] for case in cases}), 20)

        for source, target in permutations(("ko", "ja", "en"), 2):
            for selected in (source, "auto"):
                for case in cases:
                    with self.subTest(
                        name=case["id"], source=source, target=target, selected=selected
                    ):
                        self._check_pair(case, source, target, selected)

    # 固定応答を逆順で渡す。URL だけの区間はモデル出力に含めない。
    def _check_pair(self, case: dict[str, str], source: str, target: str, selected: str) -> None:
        plan = prepare(json.dumps({
            "text": case[source], "sourceLanguage": selected,
            "targetLanguage": target, "style": case["style"],
        }).encode())
        self.assertEqual((plan.source, plan.target, plan.style), (selected, target, case["style"]))
        self.assertEqual(len(plan.batches), 1)
        lines = [line for line in case[target].split("\n") if line]
        pairs = zip(plan.batches[0].segments, lines, strict=True)
        rows = [
            {"id": segment.id, "translation": line, "language": source}
            for segment, line in pairs if not segment.unchanged
        ]

        # 表示側と同じスカラー位置を使い、翻訳文に原文の空白を戻す。
        result = assemble(plan, _REQUEST, [rows[::-1]])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["detectedLanguage"], source if selected == "auto" else None)
        text = plan.text
        for segment in reversed(result["segments"]):
            start, end = segment["start"], segment["end"]
            text = text[:start] + segment["translation"] + text[end:]
        self.assertEqual(text, case[target])
