# CF-KYA Refund Sandbox

**What happens if a refund is recorded, but the payment provider times out before confirming it?**

This localhost simulation shows how a workflow can recover the existing refund without dispatching a second one. It uses synthetic orders, a separate mock provider, and local SQLite. No live accounts, customer records, wallets, or money.

## Run the demo

Python 3.10+; no packages, API keys, or internet required.

```sh
python -B demo.py
```

The test drives the workflow through its CLI. The mock provider records a refund, the reply times out, the mock is restarted, and the workflow later reconciles the same receipt. It also verifies that an unconfirmed request is not retried blindly.

## Test the controls

```sh
python -B -m unittest discover -v
```

The signed test path checks that approval covers the exact actor, action, amount, currency, and order version at dispatch. The fixture revocation and effect checks run under one local write lock. This deliberately separates an agent's suggestion from what the executor may do.

**Comparison:** a conventional backend and the gate each passed the same seven constructed controls. This is parity, not evidence that the gate is safer, faster, or easier to integrate.

**Limits:** a mock payment provider is not Stripe test mode. Fixture actor labels are not authenticated identities. This demonstrates local recovery and policy checks, not production payment safety or exactly-once processing across arbitrary providers. Do not expose the mock server or use real credentials.

This is a clean synthetic demo, not the full private prototype history. See [Work Receipts](https://github.com/LunaTIKTOK/work-receipts) for the related buyer-side verification demo.
