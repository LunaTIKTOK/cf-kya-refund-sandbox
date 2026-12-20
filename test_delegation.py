import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from delegation import Action, Denied, Gate


class Tests(unittest.TestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.now = 100
        self.gate = Gate(
            str(Path(td.name) / "test.db"),
            b"synthetic fixture key only; not for use outside tests",
            clock=lambda: self.now,
        )
        self.act = Action(
            "agentA", "refund", "refund-1", 500, "CAD", "charge-1", "rev-1"
        )
        self.gate.set_evidence("charge-1", "rev-1")
        self.grant = self.gate.issue(self.act, 200)

    def queue(self):
        self.gate.enqueue(self.grant, self.act, "agentA")

    def dispatch(self):
        self.gate.simulated_dispatch(self.grant, self.act, "agentA")

    def test_binds_every_field(self):
        for key, bad in dict(
            actor="agentB",
            action="void",
            action_id="r2",
            amount_minor=501,
            currency="USD",
            original_charge="charge-2",
            evidence_revision="rev-2",
        ).items():
            with self.subTest(key=key), self.assertRaises(Denied):
                self.gate.enqueue(self.grant, replace(self.act, **{key: bad}), "agentA")
        with self.assertRaises(Denied):
            self.gate.enqueue(self.grant, self.act, "agentB")
        with self.assertRaises(Denied):
            self.gate.enqueue(replace(self.grant, expires=300), self.act, "agentA")
        with self.assertRaises(Denied):
            self.gate.enqueue(
                replace(self.grant, action=replace(self.act, amount_minor=501)),
                replace(self.act, amount_minor=501),
                "agentA",
            )

    def test_requires_queue(self):
        with self.assertRaises(Denied):
            self.dispatch()

    def test_revoke_before_dispatch(self):
        self.queue()
        self.gate.revoke(self.grant.id)
        with self.assertRaisesRegex(Denied, "revoked"):
            self.dispatch()
        self.assertEqual(self.gate.effect_count(), 0)

    def test_revocation_does_not_undo_committed_effect(self):
        self.queue()
        self.dispatch()
        self.gate.revoke(self.grant.id)
        self.assertEqual(self.gate.effect_count(), 1)

    def test_rechecks_evidence_and_expiry(self):
        self.queue()
        self.gate.set_evidence("charge-1", "rev-2")
        with self.assertRaisesRegex(Denied, "evidence"):
            self.dispatch()
        self.now = 200
        with self.assertRaisesRegex(Denied, "expired"):
            self.dispatch()
        self.assertEqual(self.gate.effect_count(), 0)

    def test_exactly_one_effect_across_independent_agents(self):
        self.queue()
        act2 = replace(self.act, actor="agentB")
        g2 = self.gate.issue(act2, 200)
        self.gate.enqueue(g2, act2, "agentB")

        def attempt(i):
            try:
                self.dispatch() if i % 2 else self.gate.simulated_dispatch(
                    g2, act2, "agentB"
                )
                return 1
            except Denied:
                return 0

        with ThreadPoolExecutor(max_workers=12) as p:
            self.assertEqual(sum(p.map(attempt, range(36))), 1)
        self.assertEqual(self.gate.effect_count(), 1)

    def test_revocation_race_is_serializable(self):
        self.queue()

        def try_dispatch():
            try:
                self.dispatch()
                return 1
            except Denied:
                return 0

        with ThreadPoolExecutor(max_workers=2) as p:
            contenders = [
                p.submit(try_dispatch),
                p.submit(self.gate.revoke, self.grant.id),
            ]
            outcome = contenders[0].result()
            contenders[1].result()
        self.assertEqual(self.gate.effect_count(), outcome)
        with self.assertRaisesRegex(Denied, "revoked"):
            self.dispatch()

    def test_distinct_business_action_can_pass(self):
        self.queue()
        self.dispatch()
        act2 = replace(self.act, action_id="refund-2", amount_minor=200)
        g2 = self.gate.issue(act2, 200)
        self.gate.enqueue(g2, act2, "agentA")
        self.gate.simulated_dispatch(g2, act2, "agentA")
        self.assertEqual(self.gate.effect_count(), 2)
