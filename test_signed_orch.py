"""Integration tests: signed delegation must control the actual sandbox dispatch CLI."""

import json
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

from provider import Provider
from stripe_rail import fixture_event, fixture_refund
from test_stripe_rail import StripeRail

HERE = Path(__file__).resolve().parent


class SignedBoundary(StripeRail):
    # Only the new integration cases; do not re-run inherited rail tests.
    def setUp(self):
        super().setUp()
        self.grant_key = self.root / "grant.key"
        self.grant_key.write_text("simdg_" + secrets.token_hex(32))

    def cli(self, url, *args, code=0, override=None):
        flags = (
            ("--delegation-key-file", str(self.grant_key))
            if override is None
            else override
        )
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "orch.py"),
                "--state-dir",
                str(self.workflow),
                "--stripe-fixture-url",
                url,
                *flags,
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=6,
        )
        self.assertEqual(res.returncode, code, (args, res.stdout, res.stderr))
        return json.loads(res.stdout)

    def authorize(self, url, case="return-1"):
        self.cli(url, "propose", case, "--actor", "proposer", "--model", "one")
        self.cli(url, "review", case, "--actor", "challenger", "--model", "two")
        self.cli(url, "approve", case)

    def test_approved_and_signed_gate_delivers_two_valid_partials(self):
        with self.server() as url:
            for case, amount in (("return-1", 5000), ("return-2", 2500)):
                self.authorize(url, case)
                self.assertEqual(
                    self.cli(url, "dispatch", case, code=3)["result"], "pending"
                )
                matching = [
                    row
                    for row in Provider(self.provider).list_receipts()
                    if row["amount_cents"] == amount
                ]
                self.assertEqual(len(matching), 1)
                row = matching[0]
                self.deliver(url, fixture_event(fixture_refund(row)))
                self.assertEqual(
                    self.cli(url, "dispatch", case)["result"], "reconciled"
                )
            self.assertEqual(len(Provider(self.provider).list_receipts()), 2)
            self.assertEqual(
                sum(
                    a["kind"] == "delegation_bound"
                    for a in self.cli(url, "status")["audit"]
                ),
                2,
            )

    def test_only_grant_revoked_ordinary_approval_cannot_dispatch(self):
        with self.server() as url:
            self.authorize(url)
            self.cli(url, "revoke-grant", "return-1")
            r = self.cli(url, "dispatch", "return-1", code=2)
            self.assertIn("authorization revoked", r["reason"])
            self.assertEqual(self.cli(url, "status")["workflows"][0]["revoked"], 0)
            self.assertEqual(Provider(self.provider).list_receipts(), [])

    def test_evidence_changed_and_bad_token_deny_actual_dispatch(self):
        with self.server() as url:
            self.authorize(url)
            with sqlite3.connect(self.workflow / "orchestration.sqlite") as d:
                raw = d.execute("SELECT token FROM signed_grants").fetchone()[0]
                x = json.loads(raw)
                x["mac"] = "0" * 64
                d.execute("UPDATE signed_grants SET token=?", (json.dumps(x),))
            self.assertIn(
                "bad binding authenticator",
                self.cli(url, "dispatch", "return-1", code=2)["reason"],
            )
            with sqlite3.connect(self.workflow / "orchestration.sqlite") as d:
                d.execute("UPDATE signed_grants SET token=?", (raw,))
            self.cli(url, "change-evidence", "return-1")
            self.assertIn(
                "current evidence missing or changed",
                self.cli(url, "dispatch", "return-1", code=2)["reason"],
            )
            self.assertEqual(Provider(self.provider).list_receipts(), [])

    def test_state_is_bound_and_cannot_drop_signing_key(self):
        with self.server() as url:
            self.authorize(url)
            r = self.cli(url, "dispatch", "return-1", code=2, override=())
            self.assertIn("binding", r["reason"])
            self.assertEqual(Provider(self.provider).list_receipts(), [])

    def test_grant_revoke_after_intent_stops_any_provider_effect(self):
        with self.server() as url:
            self.authorize(url)
            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "orch.py"),
                    "--state-dir",
                    str(self.workflow),
                    "--stripe-fixture-url",
                    url,
                    "--delegation-key-file",
                    str(self.grant_key),
                    "dispatch",
                    "return-1",
                    "--crash-after-intent",
                ],
                check=False,
                timeout=6,
            )
            self.assertEqual(p.returncode, 85)
            self.cli(url, "revoke-grant", "return-1")
            self.assertIn(
                "authorization revoked",
                self.cli(url, "dispatch", "return-1", code=2)["reason"],
            )
            self.assertEqual(Provider(self.provider).list_receipts(), [])

    def test_grant_revoke_after_possible_commit_reconciles_without_second_post(self):
        with self.server() as url:
            row = self.start(url)
            self.cli(url, "revoke-grant", "return-1")
            self.deliver(url, fixture_event(fixture_refund(row)))
            self.assertEqual(
                self.cli(url, "dispatch", "return-1")["result"], "reconciled"
            )
            self.assertEqual(len(Provider(self.provider).list_receipts()), 1)


# unittest discovers methods inherited from StripeRail. Keep this suite focused on
# new boundaries by constructing the explicit suite in load_tests.
def load_tests(loader, tests, pattern):
    import unittest

    own = sorted(name for name in SignedBoundary.__dict__ if name.startswith("test_"))
    return unittest.TestSuite(SignedBoundary(name) for name in own)
