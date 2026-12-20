"""Each interaction goes through the installed demo CLI in a separate process."""

import concurrent.futures
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CLI = Path(__file__).with_name("orch.py")


class Workflow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def call(self, *args, expect=0):
        p = subprocess.run(
            [sys.executable, "-B", str(CLI), "--state-dir", str(self.state), *args],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(p.returncode, expect, f"{args}: {p.stderr} {p.stdout}")
        return json.loads(p.stdout) if p.stdout else None

    def proposed(self, case):
        self.call("propose", case, "--actor", "proposer", "--model", "model-A")

    def approve(self, case, *ttl):
        self.proposed(case)
        self.call("review", case, "--actor", "challenger", "--model", "model-B")
        self.call("approve", case, *ttl)

    def test_crash_reconcile_model_change_and_legitimate_partial(self):
        self.approve("return-1")
        r = self.call(
            "propose",
            "return-1",
            "--actor",
            "challenger",
            "--model",
            "replacement-model",
        )
        self.assertEqual(r["result"], "duplicate")
        self.call("dispatch", "return-1", "--crash-after-provider-commit", expect=86)
        s = self.call("status")
        self.assertEqual(len(s["provider_receipts"]), 1)
        self.assertIsNone(s["workflows"][0]["receipt"])
        self.assertTrue(s["audit_valid"])
        self.assertIn("dispatch_intent", [a["kind"] for a in s["audit"]])
        # A subsequent revoke must not produce a second effect or erase the one that occurred.
        self.call("revoke", "return-1")
        r = self.call("dispatch", "return-1")
        self.assertEqual(r["result"], "reconciled")
        self.assertEqual(r["receipt"], s["provider_receipts"][0])
        self.assertEqual(
            self.call("dispatch", "return-1")["result"], "already_acknowledged"
        )
        self.approve("return-2")
        self.assertEqual(self.call("dispatch", "return-2")["result"], "committed")
        self.approve("return-3")
        self.assertEqual(
            self.call("dispatch", "return-3", expect=2)["reason"], "order refund cap"
        )
        s = self.call("status")
        self.assertTrue(s["audit_valid"])
        self.assertEqual(
            sorted(r["amount_cents"] for r in s["provider_receipts"]), [2500, 5000]
        )
        self.assertIn(
            ("model-A", "model-B"),
            [(w["proposal_model"], w["review_model"]) for w in s["workflows"]],
        )

    def test_revocation_after_intent_but_before_effect(self):
        self.approve("return-1")
        self.call("dispatch", "return-1", "--crash-after-intent", expect=85)
        s = self.call("status")
        self.assertEqual(s["provider_receipts"], [])
        self.assertEqual(s["workflows"][0]["intent"], 1)
        self.call("revoke", "return-1")
        self.assertEqual(
            self.call("dispatch", "return-1", expect=2)["reason"], "approval revoked"
        )
        self.assertEqual(self.call("status")["provider_receipts"], [])

    def test_separate_actor_and_approval_required(self):
        self.proposed("return-1")
        self.call(
            "review",
            "return-1",
            "--actor",
            "proposer",
            "--model",
            "new-label",
            expect=2,
        )
        self.call("approve", "return-1", expect=2)
        self.assertEqual(
            self.call("dispatch", "return-1", expect=2)["reason"],
            "independent review and approval required",
        )
        self.assertEqual(self.call("status")["provider_receipts"], [])

    def test_expired_approval(self):
        self.approve("return-1", "--ttl", "1")
        time.sleep(1.05)
        self.assertEqual(
            self.call("dispatch", "return-1", expect=2)["reason"], "approval expired"
        )
        self.assertEqual(self.call("status")["provider_receipts"], [])

    def test_audit_mutation_denies_dispatch(self):
        self.approve("return-1")
        with sqlite3.connect(self.state / "orchestration.sqlite") as db:
            db.execute("UPDATE audit SET hash = 'corrupted' WHERE seq=1")
        self.assertFalse(self.call("status")["audit_valid"])
        self.assertEqual(
            self.call("dispatch", "return-1", expect=2)["reason"], "audit chain invalid"
        )
        self.assertEqual(self.call("status")["provider_receipts"], [])

    def test_concurrent_dispatches_are_deduplicated(self):
        self.approve("return-1")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(lambda _: self.call("dispatch", "return-1"), range(6))
            )
        self.assertEqual(sum(x["result"] == "committed" for x in results), 1)
        self.assertEqual(sum(x["result"] == "already_acknowledged" for x in results), 5)
        self.assertEqual(len(self.call("status")["provider_receipts"]), 1)

    def test_provider_cap_protects_unacknowledged_commit(self):
        self.approve("return-1")
        self.call("dispatch", "return-1", "--crash-after-provider-commit", expect=86)
        # Locally no refund acknowledged yet. Commit a different return, then try to
        # over-refund the same order relative to actual provider state.
        self.approve("return-2")
        self.call("dispatch", "return-2")
        self.approve("return-3")
        self.assertEqual(
            self.call("dispatch", "return-3", expect=2)["reason"],
            "simulated order cap exceeded",
        )
        self.assertEqual(len(self.call("status")["provider_receipts"]), 2)


if __name__ == "__main__":
    unittest.main()
