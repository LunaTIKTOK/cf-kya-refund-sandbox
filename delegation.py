"""Synthetic single-database delegation and queue reference; no external dispatch."""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Action:
    actor: str
    action: str
    action_id: str
    amount_minor: int
    currency: str
    original_charge: str
    evidence_revision: str


@dataclass(frozen=True)
class Grant:
    id: str
    action: Action
    expires: int
    mac: str


class Denied(ValueError):
    pass


class Gate:
    """Only trusted fixture harness holds the key and can update authoritative state."""

    def __init__(self, db_path, secret, *, clock=time.time):
        if type(secret) is not bytes or len(secret) < 32:
            raise ValueError("fixture secret must be at least 32 bytes")
        self.db_path, self.secret, self.clock = db_path, secret, clock
        with self._tx() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS evidence(charge TEXT PRIMARY KEY, rev TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS revoked(id TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS queue(id TEXT PRIMARY KEY, digest TEXT NOT NULL)"
            )
            db.execute("""CREATE TABLE IF NOT EXISTS effects(
                action_id TEXT PRIMARY KEY, grant_id TEXT UNIQUE NOT NULL,
                charge TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL)""")

    @contextmanager
    def _tx(self):
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=5)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _payload(self, gid, act, expires):
        parts = (
            gid,
            act.actor,
            act.action_id,
            act.original_charge,
            act.evidence_revision,
        )
        if any(
            type(v) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", v)
            for v in parts
        ):
            raise Denied("invalid identifier")
        if (
            act.action != "refund"
            or not isinstance(act.currency, str)
            or not re.fullmatch(r"[A-Z]{3}", act.currency)
            or type(act.amount_minor) is not int
            or not 0 < act.amount_minor < 2**63
            or type(expires) is not int
            or not 0 < expires < 2**63
        ):
            raise Denied("invalid action or expiry")
        return json.dumps(
            {
                "v": 1,
                "aud": "fixture-refunds",
                "grant": gid,
                "action": asdict(act),
                "expires": expires,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")

    def _mac(self, payload):
        return hmac.digest(self.secret, payload, hashlib.sha256).hex()

    def issue(self, action, expires):
        gid = secrets.token_hex(16)
        return Grant(
            gid, action, expires, self._mac(self._payload(gid, action, expires))
        )

    def set_evidence(self, charge, revision):
        # Fixture trust boundary: keep a new unique revision on every material state change.
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO evidence VALUES (?,?)", (charge, revision)
            )

    def revoke(self, grant_id):
        with self._tx() as db:
            db.execute("INSERT OR IGNORE INTO revoked VALUES (?)", (grant_id,))

    def _check(self, db, grant, actual, subject):
        if actual != grant.action or actual.actor != subject:
            raise Denied("action or authenticated actor not bound")
        payload = self._payload(grant.id, actual, grant.expires)
        if (
            type(grant.mac) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", grant.mac)
            or not hmac.compare_digest(self._mac(payload), grant.mac)
        ):
            raise Denied("bad binding authenticator")
        if self.clock() >= grant.expires:
            raise Denied("authorization expired")
        if db.execute("SELECT 1 FROM revoked WHERE id=?", (grant.id,)).fetchone():
            raise Denied("authorization revoked")
        current = db.execute(
            "SELECT rev FROM evidence WHERE charge=?", (actual.original_charge,)
        ).fetchone()
        if current is None or current[0] != actual.evidence_revision:
            raise Denied("current evidence missing or changed")
        return hashlib.sha256(payload).hexdigest()

    def enqueue(self, grant, actual, subject):
        with self._tx() as db:
            digest = self._check(db, grant, actual, subject)
            db.execute("INSERT OR IGNORE INTO queue VALUES (?,?)", (grant.id, digest))

    def simulated_dispatch(self, grant, actual, subject):
        with self._tx() as db:
            digest = self._check(db, grant, actual, subject)
            if db.execute(
                "SELECT digest FROM queue WHERE id=?", (grant.id,)
            ).fetchone() != (digest,):
                raise Denied("not queued or stale binding")
            try:
                db.execute(
                    "INSERT INTO effects VALUES (?,?,?,?,?)",
                    (
                        actual.action_id,
                        grant.id,
                        actual.original_charge,
                        actual.amount_minor,
                        actual.currency,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Denied("grant or business action already consumed") from exc

    def effect_count(self):
        with self._tx() as db:
            return db.execute("SELECT count(*) FROM effects").fetchone()[0]
