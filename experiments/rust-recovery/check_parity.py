"""Compile the standalone Rust pilot and check each state against Python."""

from itertools import product
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from recovery import Lookup, recovery_step


def main():
    with TemporaryDirectory() as d:
        binary = str(Path(d) / "parity")
        subprocess.run(["rustc", "--edition=2021", str(HERE / "parity.rs"), "-o", binary],
                       check=True)
        lines = subprocess.check_output([binary], text=True).splitlines()
    cases = list(product((False, True), (False, True), range(3), Lookup))
    for (receipt, unknown, reservation, lookup), actual in zip(cases, lines, strict=True):
        name = re.sub(r"(?<!^)(?=[A-Z])", "_", actual).lower()
        expected = recovery_step(receipt=receipt, unknown=unknown, reservation=reservation,
                                 lookup=lookup).value
        if name != expected:
            raise SystemExit(f"Mismatch: {receipt=} {unknown=} {reservation=} {lookup=}")
    print(f"Matched all {len(cases)} encoded recovery states.")


if __name__ == "__main__":
    main()
