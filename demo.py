"""Run the two refund-recovery scenarios that explain this sandbox."""

import unittest

SCENARIOS = (
    "test_simnet.NetworkWorkflow.test_commit_reply_timeout_lag_process_restart_then_reconcile",
    "test_simnet.NetworkWorkflow.test_timeout_before_commit_does_not_resubmit_unknown_effect",
)


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromNames(SCENARIOS)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        return 1
    print(
        "Simulated provider only: existing refund reconciled; ambiguous effect was not resubmitted."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
