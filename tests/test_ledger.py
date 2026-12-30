"""同一永続 DB の競合、再起動、日付境界と受理不明時の予約を検査する。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from content.usage import Denied, Ledger, Limits, Policy


class LedgerTests(unittest.TestCase):
    """時刻を制御し、各接続が同じ DB を開く条件で確認する。"""

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "usage.db"
        self.now = 5 * 86400
        self.policy = Policy(Limits(daily_budget=1_000_000), 1, 2, 100, 50)
        self.db = self._open()

    # プロセス再起動相当の新しい台帳を作成する。
    def _open(self):
        return Ledger(self.path, self.policy, b"test-key", clock=lambda: self.now)

    # 永続レコードを別接続から読み戻す。
    def _rows(self, query):
        db = sqlite3.connect(self.path)
        try:
            return db.execute(query).fetchall()
        finally:
            db.close()

    # 確定応答まで処理して同時実行枠を解放する。
    def _complete(self, key, chars=1):
        claim = self.db.reserve(7, str(key), b"fake", chars, 1)
        self.db.resolve(self.db.record(claim, 0), (2, 3))
        self.db.finish(claim)

    def test_parallel_budget(self):
        """別所有者・別接続でも予算枠の最後の一件だけが通る。"""
        self.policy = Policy(Limits(daily_budget=200), 1, 2, 100, 50)
        ledgers = [self._open(), self._open()]

        # 二つの所有者が最後の枠を同時に予約する。
        def take(owner):
            try:
                ledgers[owner].reserve(owner + 1, "a", b"same", 1, 1)
            except Denied as error:
                return error.code
            return "ok"

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(take, [0, 1]))

        self.assertCountEqual(replies, ["ok", "SERVICE_BUDGET_EXCEEDED"])
        self.assertEqual(self._rows("SELECT settled,reserved FROM budget"), [(0, 200)])

    def test_user_and_key_exclusion(self):
        """同一キー・異なる入力・新規同時実行を区別する。"""
        self.db.reserve(7, "key", b"a", 1, 1)
        for key, fp, code in (
            ("key", b"a", "IN_PROGRESS"), ("key", b"b", "KEY_CONFLICT"), ("new", b"b", "BUSY"),
        ):
            with self.assertRaisesRegex(Denied, code):
                self._open().reserve(7, key, fp, 1, 1)
        self.assertEqual(self._rows("SELECT quantity,chars FROM daily"), [(1, 1)])

    def test_restart_unknown_retained(self):
        """未決を 72 時間経過後も再送せず、元の ID で一度だけ精算する。"""
        request = self.db.reserve(7, "a", b"b", 42, 2)
        execution = self.db.record(request, 0)
        self.now += 31
        recovered = self._open()

        self.assertEqual(recovered.maintain(), ([execution], 0))
        self.assertEqual(self._rows("SELECT reserved FROM budget"), [(200,)])
        self.now += 72 * 3600
        self.assertEqual(recovered.maintain(), ([execution], 1))
        with self.assertRaisesRegex(Denied, "OUTCOME_UNKNOWN"):
            recovered.reserve(7, "new", b"b", 42, 2)
        self.assertEqual(self._rows("SELECT * FROM daily"), [])
        self.assertTrue(recovered.resolve(execution, (1, 2)))
        self.assertFalse(recovered.resolve(execution, (1, 2)))
        self.assertEqual(self._rows("SELECT * FROM requests"), [])
        self.assertEqual(self._rows("SELECT * FROM budget"), [])

    def test_rejected_releases_only_once(self):
        """未受理が明示された時点で利用者・費用予約を戻す。"""
        request = self.db.reserve(7, "key", b"a", 50, 2)
        token = self.db.record(request, 0)
        self.db.finish(request)

        self.assertTrue(self.db.resolve(token, None))
        self.assertFalse(self.db.resolve(token, None))
        self.assertEqual(self._rows("SELECT quantity,chars FROM daily"), [(0, 0)])
        self.assertEqual(self._rows("SELECT reserved,settled FROM budget"), [(0, 0)])

    def test_utc_and_idempotency_expiry(self):
        """日付またぎでも処理中は新規要求を拒否し、原予約日に精算する。"""
        self.now += 86399
        start = self.now
        request = self.db.reserve(7, "key", b"a", 50, 1)
        token = self.db.record(request, 0)
        self.now += 1
        with self.assertRaisesRegex(Denied, "BUSY"):
            self.db.reserve(7, "next", b"b", 1, 1)

        self.db.resolve(token, (4, 2))
        self.db.finish(request)
        self.assertEqual(self._rows("SELECT day,settled,reserved FROM budget"), [(5, 8, 0)])
        with self.assertRaisesRegex(Denied, "ALREADY_PROCESSED"):
            self.db.reserve(7, "key", b"a", 50, 1)
        self.now = start + 86400
        self.db.maintain()
        self.assertEqual(self._rows("SELECT count(*) FROM requests"), [(0,)])
        self.assertEqual(self._rows("SELECT quantity FROM daily"), [(1,)])
        self.now += 1
        self.db.maintain()
        self.assertEqual(self._rows("SELECT * FROM daily"), [])

    def test_rate_and_daily_boundaries(self):
        """60 秒 10 件、UTC 日 100 件・50,000 文字をちょうど許可する。"""
        for i in range(100):
            if i and i % 10 == 0:
                with self.assertRaisesRegex(Denied, "RATE_LIMIT"):
                    self._complete("extra")
                self.now += 60
            self._complete(i, 500)
        self.now += 60

        with self.assertRaisesRegex(Denied, "DAILY_LIMIT"):
            self._complete("extra")
        self.assertEqual(self._rows("SELECT quantity,chars FROM daily"), [(100, 50_000)])

    def test_log_expiry_and_key_binding(self):
        """識別子を持たない監視記録の期限と別鍵での再起動拒否を確認する。"""
        self.db.event("OVERDUE", 3)
        with self.assertRaises(ValueError):
            self.db.event("not-allowed")
        with self.assertRaisesRegex(ValueError, "Ledger key changed"):
            Ledger(self.path, self.policy, b"different-key")

        self.now += 7 * 86400 - 1
        self.db.maintain()
        self.assertEqual(self._rows("SELECT event,total FROM events"), [("OVERDUE", 3)])
        self.now += 1
        self.db.maintain()
        self.assertEqual(self._rows("SELECT * FROM events"), [])

    def test_delete_during_dispatch(self):
        """削除受付後の二件目の発信と遅れて届く精算で記録を復活させない。"""
        request = self.db.reserve(7, "key", b"a", 3, 2)
        token = self.db.record(request, 0)
        self.assertFalse(self.db.delete(7, "op", "date"))
        with self.assertRaisesRegex(Denied, "FORBIDDEN"):
            self.db.record(request, 1)
        self.assertFalse(self.db.finish(request))

        for _ in range(2):
            self.assertTrue(self.db.delete(7, "op", "date"))
        self.assertFalse(self.db.resolve(token, (12, 3)))
        with self.assertRaisesRegex(Denied, "FORBIDDEN"):
            self.db.reserve(7, "key", b"a", 3, 1)
        with self.assertRaisesRegex(Denied, "KEY_CONFLICT"):
            self.db.delete(7, "other", "date")
        for table in ("requests", "executions", "daily"):
            self.assertEqual(self._rows("SELECT * FROM " + table), [])
