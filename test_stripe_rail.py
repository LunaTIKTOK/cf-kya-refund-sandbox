"""Simulate a Stripe-shaped test-mode refund across an actual loopback socket."""

import json
import secrets
import select
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

from provider import Provider
from stripe_rail import (
    canonical,
    fixture_event,
    fixture_refund,
    stripe_headers,
)

HERE = Path(__file__).resolve().parent


class StripeRail(unittest.TestCase):
    def setUp(self):
        f = tempfile.TemporaryDirectory()
        self.addCleanup(f.cleanup)
        self.root = Path(f.name)
        self.workflow = self.root / "orch"
        self.provider = self.root / "provider.sqlite"
        self.secret = ("simwh_" + secrets.token_hex(32)).encode()
        self.keypath = self.root / "simsecret"
        self.keypath.write_bytes(self.secret)

    @contextmanager
    def server(self, status="succeeded"):
        p = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(HERE / "stripe_rail.py"),
                "--state",
                str(self.provider),
                "--refund-status",
                status,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertTrue(select.select([p.stdout], [], [], 5)[0])
            yield json.loads(p.stdout.readline())["url"]
        finally:
            p.terminate()
            try:
                p.communicate(timeout=4)
            except subprocess.TimeoutExpired:
                p.kill()
                p.communicate(timeout=4)

    def cli(self, url, *args, code=0):
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "orch.py"),
                "--state-dir",
                str(self.workflow),
                "--stripe-fixture-url",
                url,
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(res.returncode, code, (args, res.stdout, res.stderr))
        return json.loads(res.stdout)

    def start(self, url):
        self.cli(url, "propose", "return-1", "--actor", "proposer", "--model", "one")
        self.cli(url, "review", "return-1", "--actor", "challenger", "--model", "two")
        self.cli(url, "approve", "return-1")
        self.assertEqual(
            self.cli(url, "dispatch", "return-1", code=3)["result"], "pending"
        )
        rows = Provider(self.provider).list_receipts()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def deliver(self, url, event, code=0, signature=None, timestamp=None):
        raw = canonical(event)
        path = self.root / "event.body"
        path.write_bytes(raw)
        sig = (
            stripe_headers(
                self.secret, raw, int(time.time()) if timestamp is None else timestamp
            )
            if signature is None
            else signature
        )
        return self.cli(
            url,
            "stripe-webhook",
            "--body",
            str(path),
            "--signature",
            sig,
            "--secret-file",
            str(self.keypath),
            code=code,
        )

    def test_verified_event_plus_independent_lookup_then_exact_recovery(self):
        with self.server() as url:
            row = self.start(url)
            self.assertIsNone(self.cli(url, "status")["workflows"][0]["receipt"])
            self.assertEqual(
                self.cli(url, "dispatch", "return-1", code=3)["result"], "pending"
            )
            e = fixture_event(fixture_refund(row))
            self.assertEqual(self.deliver(url, e)["result"], "observed")
            self.assertEqual(self.deliver(url, e)["result"], "duplicate_event")
            self.assertIsNone(self.cli(url, "status")["workflows"][0]["receipt"])
            r = self.cli(url, "dispatch", "return-1")
            self.assertEqual(r["result"], "reconciled")
            self.assertEqual(
                r["receipt"]["provider_refund_id"], e["data"]["object"]["id"]
            )
            self.assertEqual(
                self.cli(url, "dispatch", "return-1")["result"], "already_acknowledged"
            )
            self.assertEqual(len(Provider(self.provider).list_receipts()), 1)
            self.assertTrue(self.cli(url, "status")["audit_valid"])

    def test_even_valid_signature_cannot_cross_mode_version_account_or_scope(self):
        with self.server() as url:
            row = self.start(url)
            for field, value in (
                ("livemode", True),
                ("livemode", 0),
                ("account", "acct_other"),
                ("api_version", "2099-01-01.foo"),
            ):
                with self.subTest(field=field, value=value):
                    e = fixture_event(fixture_refund(row))
                    e[field] = value
                    self.assertEqual(self.deliver(url, e, code=2)["result"], "error")
            for field, value in (
                ("amount", 4999),
                ("currency", "cad"),
                ("charge", "ch_SIMWrong"),
            ):
                with self.subTest(field=field):
                    obj = fixture_refund(row)
                    obj[field] = value
                    self.assertEqual(
                        self.deliver(url, fixture_event(obj), code=2)["result"], "error"
                    )
            obj = fixture_refund(row)
            obj["metadata"]["cfkya_digest"] = "0" * 64
            self.assertEqual(
                self.deliver(url, fixture_event(obj), code=2)["result"], "error"
            )
            self.assertEqual(
                self.cli(url, "dispatch", "return-1", code=3)["result"], "pending"
            )
            self.assertIsNone(self.cli(url, "status")["workflows"][0]["receipt"])

    def test_forged_stale_and_conflicting_duplicate_events_rejected(self):
        with self.server() as url:
            row = self.start(url)
            e = fixture_event(fixture_refund(row))
            self.assertEqual(
                self.deliver(
                    url, e, signature=f"t={int(time.time())},v1=" + "0" * 64, code=2
                )["result"],
                "error",
            )
            self.assertEqual(
                self.deliver(url, e, timestamp=int(time.time()) - 310, code=2)[
                    "result"
                ],
                "error",
            )
            self.assertEqual(self.deliver(url, e)["result"], "observed")
            e["data"]["object"]["status"] = "pending"
            self.assertEqual(self.deliver(url, e, code=2)["result"], "error")

    def test_success_event_cannot_override_pending_provider_read(self):
        with self.server("pending") as url:
            row = self.start(url)
            self.assertEqual(
                self.deliver(url, fixture_event(fixture_refund(row)))["result"],
                "observed",
            )
            self.assertEqual(
                self.cli(url, "dispatch", "return-1", code=3)["result"], "pending"
            )
            self.assertIsNone(self.cli(url, "status")["workflows"][0]["receipt"])
            self.assertEqual(len(Provider(self.provider).list_receipts()), 1)

    def test_no_live_url_or_real_webhook_secret(self):
        r = self.cli("https://api.stripe.com", "status", code=2)
        self.assertIn("loopback", r["reason"])
        with self.server() as url:
            row = self.start(url)
            self.keypath.write_bytes(b"whsec_not_a_fixture")
            self.assertIn(
                "simulator-only",
                self.deliver(url, fixture_event(fixture_refund(row)), code=2)["reason"],
            )


if __name__ == "__main__":
    unittest.main()
