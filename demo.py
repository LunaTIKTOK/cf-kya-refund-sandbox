"""Run two independent provider-recovery scenarios with Python's standard library."""
import sys
import unittest

suite = unittest.defaultTestLoader.loadTestsFromNames([
    "test_simnet.NetworkWorkflow.test_commit_reply_timeout_lag_process_restart_then_reconcile",
    "test_simnet.NetworkWorkflow.test_timeout_before_commit_does_not_resubmit_unknown_effect",
])
result = unittest.TextTestRunner(verbosity=2).run(suite)
if result.wasSuccessful():
    print("Simulated provider only: existing refund reconciled; ambiguous effect was not resubmitted.")
sys.exit(0 if result.wasSuccessful() else 1)
