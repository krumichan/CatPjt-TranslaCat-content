"""独立した翻訳・利用量モジュールに対する静的な依存方向を検査する。"""

import ast
import re
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1] / "content"
_MODULES = {"translation", "usage"}


# 独立モジュールは同一パッケージの相対 import と標準ライブラリに限定する。
def _violations(source: str) -> list[int]:
    invalid = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                continue
            if node.level or (node.module or "").split(".")[0] not in sys.stdlib_module_names:
                invalid.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] not in sys.stdlib_module_names for alias in node.names):
                invalid.append(node.lineno)
    return invalid



# 調整層から業務モジュールを参照する場合はパッケージの公開名に限定する。
def _bypasses(source: str) -> list[int]:
    invalid = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            module = (node.module or "").removeprefix("content.")
            if module.split(".")[0] in _MODULES:
                if module not in _MODULES or any(a.name.startswith("_") or a.name == "*" for a in node.names):
                    invalid.append(node.lineno)
            elif not module and any(a.name in _MODULES for a in node.names):
                invalid.append(node.lineno)
            elif module.split(".")[0] in {"sqlite3", "openai", "anthropic"}:
                invalid.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.removeprefix("content.").split(".")[0]
                if root in _MODULES | {"sqlite3", "openai", "anthropic"}:
                    invalid.append(node.lineno)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.search(r"(?i)\b(from|join|update|into|table)\s+[\"\x60\[]?(requests|executions|daily|budget|deletion)\b",
                         node.value):
                invalid.append(node.lineno)
    return invalid


class BoundaryTests(unittest.TestCase):
    """業務モジュール同士の直接依存と外部 SDK の import を拒否する。"""

    def test_real_modules(self) -> None:
        """未登録パッケージを見落とさず、各ファイルの import を調べる。"""
        packages = {file.parent.name for file in _ROOT.glob("*/__init__.py")}
        self.assertEqual(packages, _MODULES)
        for name in _MODULES:
            for file in (_ROOT / name).rglob("*.py"):
                self.assertEqual(_violations(file.read_text("utf-8")), [], str(file))

    def test_forbidden_imports(self) -> None:
        """内部型・保存層・相互参照と外部 SDK に相当する違反例を検出する。"""
        self.assertEqual(_violations("from ._plan import Plan\nimport json"), [])
        for source in (
            "from content.usage._admission import Snapshot",
            "from ..usage import decide",
            "import content.translation._plan as private",
            "from content.usage.repository import save",
            "from external_model_sdk import Client",
        ):
            self.assertEqual(_violations(source), [1])

    def test_entrypoints_only_import_public_interfaces(self) -> None:
        """調整層に対する内部ファイル・非公開型・直接 SQL の持ち込みを検出する。"""
        for path in _ROOT.glob("*.py"):
            self.assertEqual(_bypasses(path.read_text("utf-8")), [], path.name)
        self.assertEqual(_bypasses("from .usage import Ledger"), [])
        for source in (
            "from .usage._ledger import Ledger",
            "from content.translation import _plan",
            "import content.usage._admission",
            "from .usage.repository import save",
            "from . import usage",
            "db.execute('DELETE FROM requests')",
            "db.execute('SELECT owner FROM daily')",
            "db.execute('UPDATE executions SET cost=0')",
            "import openai",
        ):
            self.assertEqual(_bypasses(source), [1], source)

    def test_reject_pair_cycle(self) -> None:
        """相互依存の両方向とも、公開 API を利用していても業務モジュール内では拒否する。"""
        for source in ("from ..usage import decide", "from ..translation import prepare"):
            self.assertEqual(_violations(source), [1])
