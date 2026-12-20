"""CLI subprocesses against a separate process over real loopback sockets."""

import json
import select
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

from provider import Provider
from simnet import NetworkProvider, ProviderUnavailable

HERE = Path(__file__).resolve().parent


class NetworkWorkflow(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.state = self.root / "workflow"
        self.payments = self.root / "provider" / "refunds.sqlite"

    @contextmanager
    def server(self, mode, port=0):
        p = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(HERE / "simnet.py"),
                "--state",
                str(self.payments),
                "--port",
                str(port),
                "--fault",
                mode,
                "--delay",
                ".9",
                "--visibility",
                "3.5",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = select.select([p.stdout], [], [], 5)[0]
            self.assertTrue(ready, "simulated provider startup timed out")
            line = p.stdout.readline()
            self.assertTrue(line, "provider exited during startup")
            yield json.loads(line)["url"]
        finally:
            p.terminate()
            try:
                p.communicate(timeout=4)
            except subprocess.TimeoutExpired:
                p.kill()
                p.communicate(timeout=4)

    def cli(self, url, *argv):
        p = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "orch.py"),
                "--state-dir",
                str(self.state),
                "--provider-url",
                url,
                *argv,
            ],
            capture_output=True,
            text=True,
            timeout=12,
        )
        self.assertTrue(p.stdout, (argv, p.returncode, p.stderr))
        return json.loads(p.stdout)

    def approve(self, url, case):
        self.assertEqual(
            self.cli(url, "propose", case, "--actor", "proposer", "--model", "v1")[
                "result"
            ],
            "proposed",
        )
        self.assertEqual(
            self.cli(
                url, "review", case, "--actor", "challenger", "--model", "other-v1"
            )["result"],
            "reviewed",
        )
        self.assertEqual(self.cli(url, "approve", case)["result"], "approved")

    def test_commit_reply_timeout_lag_process_restart_then_reconcile(self):
        with self.server("after") as url:
            self.approve(url, "return-1")
            before = time.monotonic()
            first = self.cli(url, "dispatch", "return-1")
            self.assertEqual(first["result"], "pending")
            self.assertGreaterEqual(time.monotonic() - before, 0.18)
            durable = Provider(self.payments).list_receipts()
            self.assertEqual(len(durable), 1)
            with self.assertRaises(ProviderUnavailable):
                NetworkProvider(url).lookup(durable[0]["op_id"])
            self.assertEqual(self.cli(url, "dispatch", "return-1")["result"], "pending")
            self.assertEqual(self.cli(url, "revoke", "return-1")["result"], "revoked")
        self.assertEqual(self.cli(url, "dispatch", "return-1")["result"], "pending")
        with self.server("none", int(url.rsplit(":", 1)[1])) as restarted:
            self.assertEqual(restarted, url)
            r = self.cli(restarted, "dispatch", "return-1")
            self.assertEqual(r["result"], "reconciled")
            self.assertEqual(r["receipt"], durable[0])
            self.assertEqual(
                self.cli(restarted, "dispatch", "return-1")["result"],
                "already_acknowledged",
            )
            self.assertEqual(
                NetworkProvider(restarted)._request("/status")[
                    "refund_calls_this_session"
                ],
                0,
            )
            state = self.cli(restarted, "status")
            self.assertTrue(state["audit_valid"])
            self.assertIn("provider_unknown", [a["kind"] for a in state["audit"]])
            self.approve(restarted, "return-2")
            self.assertEqual(
                self.cli(restarted, "dispatch", "return-2")["result"], "committed"
            )
            self.assertEqual(
                [x["amount_cents"] for x in Provider(self.payments).list_receipts()],
                [5000, 2500],
            )

    def test_timeout_before_commit_does_not_resubmit_unknown_effect(self):
        with self.server("before") as url:
            self.approve(url, "return-1")
            self.assertEqual(self.cli(url, "dispatch", "return-1")["result"], "pending")
            self.assertEqual(Provider(self.payments).list_receipts(), [])
            self.assertEqual(self.cli(url, "dispatch", "return-1")["result"], "pending")
            self.assertEqual(
                NetworkProvider(url)._request("/status")["refund_calls_this_session"], 1
            )
            self.assertEqual(Provider(self.payments).list_receipts(), [])

    def test_refuses_real_urls(self):
        for url in (
            "https://api.stripe.com",
            "http://0.0.0.0:9000",
            "http://127.0.0.1:9000@invalid",
            "http://localhost:9999",
            "file:///tmp/provider",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                NetworkProvider(url)


if __name__ == "__main__":
    unittest.main()
