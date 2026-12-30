"""Content 専用の永続台帳。複数プロセスが同じホストの同一 DB ファイルを使用する。"""

import hmac
import sqlite3
import time
from sqlite3 import Error as StorageError
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ._admission import Limits, Snapshot, decide

_DAY = 86_400_000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, request_key TEXT NOT NULL, fingerprint BLOB NOT NULL,
    state TEXT NOT NULL, created INTEGER NOT NULL, deadline INTEGER NOT NULL, expires INTEGER NOT NULL,
    day INTEGER NOT NULL, chars INTEGER NOT NULL, batches INTEGER NOT NULL, unit INTEGER NOT NULL,
    input_price INTEGER NOT NULL, output_price INTEGER NOT NULL, UNIQUE(owner,request_key)
);
CREATE INDEX IF NOT EXISTS recent ON requests(owner,created);
CREATE INDEX IF NOT EXISTS unresolved ON requests(owner,fingerprint,state);
CREATE INDEX IF NOT EXISTS expiry ON requests(expires);
CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    batch INTEGER NOT NULL, sent INTEGER NOT NULL, acceptance TEXT NOT NULL, cost INTEGER,
    UNIQUE(request_id,batch)
);
CREATE INDEX IF NOT EXISTS outstanding ON executions(acceptance,sent);
CREATE TABLE IF NOT EXISTS daily (
    owner INTEGER NOT NULL, day INTEGER NOT NULL, quantity INTEGER NOT NULL, chars INTEGER NOT NULL,
    PRIMARY KEY(owner,day)
);
CREATE INDEX IF NOT EXISTS daily_expiry ON daily(day);
CREATE TABLE IF NOT EXISTS budget (
    day INTEGER PRIMARY KEY, settled INTEGER NOT NULL, reserved INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    created INTEGER NOT NULL, event TEXT NOT NULL, total INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS event_expiry ON events(created);
CREATE TABLE IF NOT EXISTS deployment (
    id INTEGER PRIMARY KEY CHECK(id=1), key_check BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS deletion (
    tag BLOB PRIMARY KEY, operation BLOB NOT NULL, expires INTEGER NOT NULL
);
PRAGMA user_version=1;
"""


class Denied(Exception):
    """呼び出し元に公開できる固定コードと待ち時間。入力やキーを含めない。"""

    def __init__(self, code: str, retry_after: int | None = None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Policy:
    """整数の最小通貨単位で予約し、実行時点の単価で精算する。"""

    limits: Limits
    input_price: int | None
    output_price: int | None
    max_input: int
    max_output: int
    retention_hours: int = 24
    aggregate_hours: int = 24
    alert_hours: int = 72
    log_days: int = 7

    def __post_init__(self) -> None:
        """設定の誤りで公開契約を超えないよう、期間と実行上限を検査する。"""
        if not (1 <= self.retention_hours <= 24 and 1 <= self.aggregate_hours <= 24
                and 1 <= self.alert_hours <= 72 and 1 <= self.max_output <= 8192
                and 1 <= self.log_days <= 7):
            raise ValueError("Invalid policy")

    def unit(self) -> int:
        """一バッチの最大費用。未設定や整数範囲外の価格では発信させない。"""
        amounts = (self.input_price, self.output_price, self.max_input, self.max_output,
                   self.limits.daily_budget)
        if any(type(n) is not int or not 0 < n < 2**60 for n in amounts):
            raise Denied("TEMPORARILY_UNAVAILABLE")
        result = self.input_price * self.max_input + self.output_price * self.max_output
        if result >= 2**59:
            raise Denied("TEMPORARILY_UNAVAILABLE")
        return result


class Ledger:
    """短い書き込みトランザクションだけで状態を遷移させる。ネットワーク I/O は外で行う。"""

    def __init__(
        self, path: Path, policy: Policy, key: bytes, *, clock: Callable[[], float] = time.time,
    ):
        """既存の専用ディレクトリを使用する。秘密鍵は退会時の一時的な照合にも使う。"""
        if not path.is_absolute() or not key:
            raise ValueError("Invalid ledger configuration")
        self._path = path
        self._clock = clock
        self._policy = policy
        self._key = key

        # 未知の版を上書きしない。外部の DB や認証テーブルには接続しない。
        with self._write() as (db, _):
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise ValueError("Unknown ledger version")
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)

            # 別の鍵で同じ DB を開くと、退会禁止と未決照合をすり抜けるため起動を止める。
            proof = hmac.digest(key, b"content-ledger-key-check", "sha256")
            db.execute("INSERT OR IGNORE INTO deployment VALUES(1,?)", (proof,))
            stored = db.execute("SELECT key_check FROM deployment WHERE id=1").fetchone()[0]
            if not hmac.compare_digest(proof, stored):
                raise ValueError("Ledger key changed")

    # 予約の確認・更新を直列化し、キャンセルや例外では未確定の変更をロールバックする。
    @contextmanager
    def _write(self) -> Iterator[tuple[sqlite3.Connection, int]]:
        db = sqlite3.connect(self._path, timeout=1)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db, int(self._clock() * 1000)
        finally:
            db.close()

    # ユーザー ID を退会後の応答照合に直接保存しない。
    def _tag(self, owner: int) -> bytes:
        return hmac.digest(self._key, f"delete/{owner}".encode(), "sha256")

    def ready(self) -> None:
        """台帳が書き込み可能で、削除用のデータ構造が存在することを確認する。"""
        with self._write() as (db, _):
            db.execute("SELECT tag FROM deletion LIMIT 1").fetchone()

    def reserve(self, owner: int, key: str, fingerprint: bytes, chars: int, batches: int) -> str:
        """新規受付だけに利用枠を確保する。キー一致・入力衝突・未決は変化させない。"""
        policy = self._policy
        with self._write() as (db, now):
            day = now // _DAY
            self._recover(db, now, owner)
            db.execute("DELETE FROM deletion WHERE tag=? AND expires<=?", (self._tag(owner), now))
            if db.execute("SELECT 1 FROM deletion WHERE tag=? AND expires>?",
                          (self._tag(owner), now)).fetchone():
                raise Denied("FORBIDDEN")

            # 旧日付の未決も確認し、キーの作り直しや期限切れによる二重発信を防ぐ。
            existing = db.execute(
                "SELECT fingerprint,state FROM requests WHERE owner=? AND request_key=?", (owner, key),
            ).fetchone()
            if existing:
                if not hmac.compare_digest(existing["fingerprint"], fingerprint):
                    raise Denied("KEY_CONFLICT")
                raise Denied({"unknown": "OUTCOME_UNKNOWN", "finished": "ALREADY_PROCESSED",
                              "released": "ALREADY_PROCESSED"}.get(existing["state"], "IN_PROGRESS"))
            if db.execute(
                "SELECT 1 FROM requests WHERE owner=? AND fingerprint=? AND state='unknown'",
                (owner, fingerprint),
            ).fetchone():
                raise Denied("OUTCOME_UNKNOWN")

            # 直近 60 秒は UTC 日付をまたぐ。進行中の前日分も同時実行に数える。
            active = db.execute(
                "SELECT count(*) FROM requests WHERE owner=? AND state IN ('reserved','sent')",
                (owner,),
            ).fetchone()[0]
            count, oldest = db.execute(
                "SELECT count(*),min(created) FROM requests WHERE owner=? AND created>?",
                (owner, now - 60_000),
            ).fetchone()
            quantity, used = db.execute(
                "SELECT quantity,chars FROM daily WHERE owner=? AND day=?", (owner, day),
            ).fetchone() or (0, 0)
            settled, reserved = db.execute(
                "SELECT settled,reserved FROM budget WHERE day=?", (day,),
            ).fetchone() or (0, 0)

            # サービス予算は他の利用者の予約も含む。すべて同じ書き込みロックで確定する。
            unit = policy.unit()
            usage = Snapshot(active=active, recent_requests=count, daily_requests=quantity,
                             daily_scalars=used, settled_cost=settled, reserved_cost=reserved)
            admission = decide(policy.limits, usage, scalars=chars, maximum_cost=batches * unit)
            if admission.code:
                until = (day + 1) * _DAY
                if admission.code == "RATE_LIMIT":
                    until = (oldest or now) + 60_000
                if admission.code == "BUSY":
                    until = now + 1000
                raise Denied(admission.code, max(1, (until - now + 999) // 1000))

            identity = str(uuid4())
            db.execute(
                "INSERT INTO requests VALUES(?,?,?,?,'reserved',?,?,?,?,?,?,?,?,?)",
                (identity, owner, key, fingerprint, now, now + 30_000,
                 now + policy.retention_hours * 3_600_000, day, chars, batches, unit,
                 policy.input_price, policy.output_price),
            )
            db.execute(
                "INSERT INTO daily VALUES(?,?,1,?) ON CONFLICT(owner,day) DO UPDATE SET "
                "quantity=quantity+1, chars=chars+excluded.chars", (owner, day, chars),
            )
            db.execute(
                "INSERT INTO budget VALUES(?,0,?) ON CONFLICT(day) DO UPDATE SET "
                "reserved=reserved+excluded.reserved", (day, admission.reserve_cost),
            )
            return identity

    def record(self, identity: str, index: int) -> str:
        """削除・期限・同じバッチの重複を拒否し、一意な ID を送信前にコミットする。"""
        with self._write() as (db, now):
            req = self._active(db, identity, now)
            count = db.execute("SELECT count(*) FROM executions WHERE request_id=?",
                               (identity,)).fetchone()[0]
            if count >= req["batches"]:
                raise Denied("IN_PROGRESS")
            execution = str(uuid4())
            db.execute("INSERT INTO executions VALUES(?,?,?,?,'pending',NULL)",
                       (execution, identity, index, now))
            db.execute("UPDATE requests SET state='sent' WHERE id=?", (identity,))
            return execution

    # 退会の開始後や有効期限を過ぎた要求に、新しい権利を与えない。
    def _active(self, db: sqlite3.Connection, identity: str, now: int) -> sqlite3.Row:
        req = db.execute(
            "SELECT * FROM requests WHERE id=? AND state IN ('reserved','sent')", (identity,),
        ).fetchone()
        if not req or db.execute("SELECT 1 FROM deletion WHERE tag=?",
                                 (self._tag(req["owner"]),)).fetchone():
            raise Denied("FORBIDDEN")
        if req["deadline"] <= now:
            raise Denied("DEADLINE_EXCEEDED")
        return req

    def resolve(self, execution: str, tokens: tuple[int, int] | None) -> bool:
        """受理済みの確定使用量、または明示的な未受理(None)だけを一度反映する。"""
        with self._write() as (db, now):
            row = db.execute(
                "SELECT r.* FROM requests r JOIN executions e ON e.request_id=r.id "
                "WHERE e.id=? AND e.acceptance='pending'", (execution,),
            ).fetchone()
            if not row:
                return False

            # 使用量は実行予約時の単価と UTC 日に帰属させる。失効した日次行は復活させない。
            cost = 0
            if tokens is not None:
                if len(tokens) != 2 or any(type(n) is not int or n < 0 for n in tokens):
                    return False
                cost = tokens[0] * row["input_price"] + tokens[1] * row["output_price"]
                if cost > row["unit"]:
                    return False
            db.execute("UPDATE executions SET acceptance=?,cost=? WHERE id=?",
                       ("accepted" if tokens is not None else "rejected", cost, execution))
            db.execute("UPDATE budget SET reserved=reserved-?,settled=settled+? WHERE day=?",
                       (row["unit"], cost, row["day"]))

            # 既に終了した要求だけを再判定する。先に返ったバッチで並行実行の枠を解放しない。
            if row["state"] == "unknown":
                self._finish(db, row, now)
            return True

    def finish(self, identity: str) -> bool:
        """成功・切断・失敗の全経路で未発信分を解放し、退会後の結果を拒否する。"""
        with self._write() as (db, now):
            row = db.execute("SELECT * FROM requests WHERE id=?", (identity,)).fetchone()
            if not row or row["state"] not in ("reserved", "sent"):
                return False
            self._finish(db, row, now)
            return not db.execute("SELECT 1 FROM deletion WHERE tag=?",
                                  (self._tag(row["owner"]),)).fetchone()

    # 終了と再起動回収で同じ計算を使用する。未確定分の費用は解放しない。
    @staticmethod
    def _finish(db: sqlite3.Connection, row: sqlite3.Row, now: int) -> None:
        statuses = [r[0] for r in db.execute(
            "SELECT acceptance FROM executions WHERE request_id=?", (row["id"],),
        )]
        if row["state"] != "unknown":
            amount = (row["batches"] - len(statuses)) * row["unit"]
            db.execute("UPDATE budget SET reserved=reserved-? WHERE day=?", (amount, row["day"]))

        # 全て未受理であることが確定したときだけ利用者ごとの予約も戻す。
        state = "unknown" if "pending" in statuses else "finished"
        if all(value == "rejected" for value in statuses):
            state = "released"
            db.execute(
                "UPDATE daily SET quantity=quantity-1,chars=chars-? WHERE owner=? AND day=?",
                (row["chars"], row["owner"], row["day"]),
            )
        if state != "unknown" and row["expires"] <= now:
            db.execute("DELETE FROM requests WHERE id=?", (row["id"],))
        else:
            db.execute("UPDATE requests SET state=? WHERE id=?", (state, row["id"]))

    # 障害で取り残された予約は期限後に回収する。未決の実行 ID は削除対象から除く。
    def _recover(self, db: sqlite3.Connection, now: int, owner: int | None = None) -> None:
        scope = " AND owner=?" if owner is not None else ""
        values = (now, owner) if owner is not None else (now,)
        rows = db.execute(
            "SELECT * FROM requests WHERE deadline<=? AND state IN ('reserved','sent')" + scope,
            values,
        ).fetchall()
        for row in rows:
            self._finish(db, row, now)
        db.execute("DELETE FROM requests WHERE expires<=? AND state IN ('released','finished')" + scope,
                   values)

    def event(self, code: str, total: int = 1) -> None:
        """固定コードと件数のみを保存し、任意の本文や識別子は受け付けない。"""
        if code not in ("OVERDUE", "LOOKUP_FAILED") or type(total) is not int or total < 1:
            raise ValueError("Invalid operational event")
        with self._write() as (db, now):
            db.execute("INSERT INTO events VALUES(?,?,?)", (now, code, total))

    def maintain(self) -> tuple[list[str], int]:
        """期限切れを消し、再発信を伴わない照合対象と警報件数だけを返す。"""
        with self._write() as (db, now):
            self._recover(db, now)
            oldest = (now - self._policy.aggregate_hours * 3_600_000) // _DAY
            db.execute("DELETE FROM daily WHERE day<?", (oldest,))
            db.execute("DELETE FROM budget WHERE day<?", (oldest,))
            db.execute("DELETE FROM deletion WHERE expires<=?", (now,))
            db.execute("DELETE FROM events WHERE created<=?", (now - self._policy.log_days * _DAY,))
            db.execute("UPDATE requests SET chars=0 WHERE expires<=? AND state='unknown'", (now,))

            # 進行中の要求を照会しない。72 時間以上の未決にも同じ ID を使用する。
            rows = db.execute(
                "SELECT e.id,e.sent FROM executions e JOIN requests r ON r.id=e.request_id "
                "WHERE e.acceptance='pending' AND r.state='unknown' ORDER BY e.sent",
            ).fetchall()
            limit = now - self._policy.alert_hours * 3_600_000
            return [r["id"] for r in rows], sum(r["sent"] <= limit for r in rows)

    def delete(self, owner: int, operation: str, requested: str) -> bool:
        """新規受付を停止し、進行中の処理の終了を待ってから所有する記録を消す。"""
        tag = self._tag(owner)
        proof = hmac.digest(self._key, tag + f"/{operation}/{requested}".encode(), "sha256")
        with self._write() as (db, now):
            previous = db.execute("SELECT operation FROM deletion WHERE tag=?", (tag,)).fetchone()
            if previous and not hmac.compare_digest(previous[0], proof):
                raise Denied("KEY_CONFLICT")
            db.execute("INSERT OR IGNORE INTO deletion VALUES(?,?,?)", (tag, proof, now + _DAY))
            self._recover(db, now, owner)

            # 発信済みの処理を強制的に未受理にはしない。集計済み予算に個人識別子はない。
            if db.execute("SELECT 1 FROM requests WHERE owner=? AND state IN ('reserved','sent')",
                          (owner,)).fetchone():
                return False
            db.execute("DELETE FROM requests WHERE owner=?", (owner,))
            db.execute("DELETE FROM daily WHERE owner=?", (owner,))
            return True
