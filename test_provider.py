import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from provider import Provider, ProviderRejected


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.p = Provider(Path(self.scratch.name) / "fake-provider.sqlite3")

    def test_identical_concurrent_calls_are_same_effect(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            rs = list(
                pool.map(
                    lambda _: self.p.refund("a", "fixture", 4000, "a" * 64), range(12)
                )
            )
        self.assertTrue(all(x == rs[0] for x in rs))
        self.assertEqual(self.p.list_receipts(), [rs[0]])
        self.assertEqual(self.p.lookup("a"), rs[0])

    def test_payload_conflict_refused(self):
        self.p.refund("a", "fixture", 4000, "a" * 64)
        with self.assertRaises(ProviderRejected):
            self.p.refund("a", "fixture", 4001, "a" * 64)

    def test_distinct_partials_share_order_cap(self):
        def new(i):
            try:
                return self.p.refund(str(i), "fixture", 4000, "a" * 64)
            except ProviderRejected:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            rs = list(pool.map(new, range(8)))
        self.assertEqual(sum(r is not None for r in rs), 2)
        self.assertEqual(sum(r["amount_cents"] for r in self.p.list_receipts()), 8000)


if __name__ == "__main__":
    unittest.main()
