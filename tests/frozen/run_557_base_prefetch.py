"""Exact pre-change canonical prefetch preservation check for issue #557."""
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "prefetch"

def main():
    with tempfile.TemporaryDirectory(prefix="zmem557-parity-") as scratch:
        directory = Path(scratch)
        generated = directory / "generated.json"
        subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(FIXTURES / "generate.py"),
             "--store", str(directory / "store.sqlite"), "--expected", str(generated)],
            cwd=ROOT, stdin=subprocess.DEVNULL, check=True, timeout=100,
        )
        expected = FIXTURES / "expected-envelope.json"
        assert generated.stat().st_size < 65536 and expected.stat().st_size < 65536
        actual = generated.read_bytes()
        if actual != expected.read_bytes():
            raise SystemExit("PREFETCH_ENVELOPE_BASELINE_MISMATCH")
        print("BASE_MATCH", hashlib.sha256(actual).hexdigest())

if __name__ == "__main__":
    main()
