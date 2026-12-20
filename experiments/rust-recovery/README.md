# Rust recovery pilot

A small deterministic state machine for a synthetic refund after a lost reply.
It separates a known result from an unavailable lookup, a reserved send, and
a truly fresh attempt. A missing receipt after an uncertain attempt never
means it is safe to submit again. "Recheck approval" is not permission to act.

```sh
python3 -B experiments/rust-recovery/check_parity.py
rustc --edition=2021 --test experiments/rust-recovery/recovery.rs -o /tmp/recovery-tests
/tmp/recovery-tests
python3 -B -m unittest discover
python3 -B demo.py
```

The Python coordinator uses the extracted decision helper, and the Rust result
is matched against that helper over all 48 encoded combinations. The tests
do not establish a formal proof or a production guarantee. Neither this Rust
module nor its parity driver accesses a provider, a wallet or real funds.
Receipt verification, local transactions, approval checks, signing, and the
synthetic provider remain in their existing Python components.
