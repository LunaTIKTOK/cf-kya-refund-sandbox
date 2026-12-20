"""Independent, local-only mock provider. No network, accounts, or credentials."""

import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path


class ProviderRejected(Exception):
    """Deterministic rejection, not a lost response."""


class Provider:
    FIXTURE_ORDER_CAP_CENTS = 8000

    def __init__(self, path):
        self.path = Path(path)

    def _open(self):
        d = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        d.row_factory = sqlite3.Row
        d.execute("PRAGMA synchronous=FULL")
        d.execute("""CREATE TABLE IF NOT EXISTS refunds (
            op_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
            digest TEXT NOT NULL,
            receipt_id TEXT NOT NULL UNIQUE
        )""")
        return d

    def lookup(self, op_id):
        with closing(self._open()) as d:
            row = d.execute(
                "SELECT * FROM refunds WHERE op_id = ?", (op_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_receipts(self):
        with closing(self._open()) as d:
            return [
                dict(row) for row in d.execute("SELECT * FROM refunds ORDER BY rowid")
            ]

    def refund(self, op_id, order_id, amount_cents, digest):
        if (
            not isinstance(op_id, str)
            or not op_id
            or len(op_id) > 256
            or not isinstance(order_id, str)
            or not order_id
            or len(order_id) > 256
            or type(amount_cents) is not int
            or not 0 < amount_cents <= 10**9
            or not isinstance(digest, str)
            or not re.fullmatch("[a-f0-9]{64}", digest)
        ):
            raise ProviderRejected("invalid simulated request")
        with closing(self._open()) as d:
            d.execute("BEGIN IMMEDIATE")
            old = d.execute(
                "SELECT * FROM refunds WHERE op_id = ?", (op_id,)
            ).fetchone()
            if old:
                if (old["order_id"], old["amount_cents"], old["digest"]) != (
                    order_id,
                    amount_cents,
                    digest,
                ):
                    raise ProviderRejected("same operation, different refund payload")
                d.commit()
                return dict(old)
            reserved = d.execute(
                "SELECT coalesce(sum(amount_cents), 0) FROM refunds WHERE order_id = ?",
                (order_id,),
            ).fetchone()[0]
            if reserved + amount_cents > self.FIXTURE_ORDER_CAP_CENTS:
                raise ProviderRejected("simulated order cap exceeded")
            receipt = "sim_" + hashlib.sha256(op_id.encode("utf-8")).hexdigest()
            d.execute(
                "INSERT INTO refunds VALUES (?,?,?,?,?)",
                (op_id, order_id, amount_cents, digest, receipt),
            )
            d.commit()
            return dict(
                op_id=op_id,
                order_id=order_id,
                amount_cents=amount_cents,
                digest=digest,
                receipt_id=receipt,
            )
