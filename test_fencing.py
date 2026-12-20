"""Additional adapter fencing regression checks without an external provider."""

import tempfile
import unittest
from pathlib import Path

from orch import approve, bind_backend, db_connect, dispatch, init, proposed, review


class Offline(Exception):
    pass


class Fake:
    def __init__(self):
        self.calls = []
        self.lookup_mode = "missing"

    def lookup(self, op_id):
        self.calls.append("lookup")
        if self.lookup_mode == "offline":
            raise Offline()
        if self.lookup_mode == "malformed":
            return {"receipt_id": {"not": "a receipt"}}
        return None

    def refund(self, *_):
        self.calls.append("refund")
        return {"receipt_id": {"not": "a receipt"}}


class Fencing(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.db = db_connect(Path(d.name) / "orch.sqlite")
        self.addCleanup(self.db.close)
        init(self.db)
        self.fake = Fake()
        bind_backend(self.db, "http://127.0.0.1:9910")
        proposed(self.db, "return-1", "proposer", "one")
        review(self.db, "return-1", "challenger", "two")
        approve(self.db, "return-1", 120)

    def act(self):
        return dispatch(
            self.db, self.fake, "return-1", remote=True, unavailable_error=Offline
        )

    def test_invalid_receipt_is_not_persisted_and_ambiguous_attempt_is_not_sent_again(
        self,
    ):
        self.assertEqual(self.act()["result"], "pending")
        self.assertEqual(self.act()["result"], "pending")
        self.assertEqual(self.fake.calls, ["lookup", "refund", "lookup"])
        self.assertIsNone(self.db.execute("SELECT receipt FROM workflow").fetchone()[0])

    def test_unavailable_lookup_does_not_call_effect_even_after_recovery(self):
        self.fake.lookup_mode = "offline"
        self.assertEqual(self.act()["result"], "pending")
        self.fake.lookup_mode = "missing"
        self.assertEqual(self.act()["result"], "pending")
        self.assertEqual(self.fake.calls, ["lookup", "lookup"])

    def test_provider_binding_disallows_switching(self):
        with self.assertRaisesRegex(ValueError, "differs"):
            bind_backend(self.db, "http://127.0.0.1:9911")


if __name__ == "__main__":
    unittest.main()
