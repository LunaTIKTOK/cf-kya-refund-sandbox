"""Compare local effect controls, not developer effort or isolated production performance."""

import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from delegation import Action, Denied, Gate

ACTION = Action(
    "fixture-agent", "refund", "return-1", 5000, "USD", "ch_SIM", "revision-1"
)


class OrdinaryBackend:
    """Conventional locked transactional row. Same input policy and effect identity."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""CREATE TABLE approval(id TEXT PRIMARY KEY, expiration INTEGER, enabled INTEGER);
          INSERT INTO approval VALUES ('human',1000,1);
          CREATE TABLE evidence(rev TEXT);
          INSERT INTO evidence VALUES ('revision-1');
          CREATE TABLE effects(action_id TEXT PRIMARY KEY);""")
        self.now = 900

    def attempt(self, x, subject):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            expiration, enabled = self.db.execute(
                "SELECT expiration,enabled FROM approval"
            ).fetchone()
            current = self.db.execute("SELECT rev FROM evidence").fetchone()[0]
            if (
                x != ACTION
                or x.actor != subject
                or not enabled
                or self.now >= expiration
                or x.evidence_revision != current
            ):
                return False
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO effects VALUES (?)", (x.action_id,)
                ).rowcount
                == 1
            )


class Parity(unittest.TestCase):
    def test_provider_agnostic_gate_matches_conventional_backend_on_fixture(self):
        scenarios = {
            "valid": True,
            "changed amount": False,
            "wrong actor": False,
            "changed evidence": False,
            "revoke": False,
            "expiry": False,
            "duplicate": False,
        }
        for scenario, expected in scenarios.items():
            with self.subTest(scenario=scenario), TemporaryDirectory() as path:
                p = Path(path)
                now = [900]
                g = Gate(p / "g.sqlite", b"x" * 32, clock=lambda: now[0])
                g.set_evidence("ch_SIM", "revision-1")
                grant = g.issue(ACTION, 1000)
                g.enqueue(grant, ACTION, ACTION.actor)
                b = OrdinaryBackend(p / "b.sqlite")
                try:
                    actual = ACTION
                    subject = ACTION.actor
                    if scenario == "changed amount":
                        actual = replace(actual, amount_minor=5001)
                    if scenario == "wrong actor":
                        subject = "other"
                    if scenario == "changed evidence":
                        g.set_evidence("ch_SIM", "revision-2")
                        with b.db:
                            b.db.execute("UPDATE evidence SET rev='revision-2'")
                    if scenario == "revoke":
                        g.revoke(grant.id)
                        with b.db:
                            b.db.execute("UPDATE approval SET enabled=0")
                    if scenario == "expiry":
                        now[0] = b.now = 1000
                    if scenario == "duplicate":
                        g.simulated_dispatch(grant, actual, subject)
                        self.assertTrue(b.attempt(actual, subject))
                    try:
                        g.simulated_dispatch(grant, actual, subject)
                        signed = True
                    except Denied:
                        signed = False
                    self.assertEqual(
                        (signed, b.attempt(actual, subject)), (expected, expected)
                    )
                finally:
                    b.db.close()


if __name__ == "__main__":
    unittest.main()
