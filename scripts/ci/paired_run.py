"""Run a direct unittest file, keeping its runner stream separate from noise.

Only the default runner stream is mirrored. Explicit streams (for example,
inner test harnesses) and the script's stdout/stderr stay untouched. Never
infer results from interleaved diagnostics or change the script's exit code.
"""
import runpy
import sys
import unittest
from pathlib import Path


class Mirror:
    def __init__(self, receipt, stderr):
        self.receipt = receipt
        self.stderr = stderr

    def write(self, text):
        self.receipt.write(text)
        return self.stderr.write(text)

    def flush(self):
        self.receipt.flush()
        self.stderr.flush()


def main():
    output, script, *args = sys.argv[1:]
    sys.argv = [script, *args]
    sys.path[0] = str(Path(script).resolve().parent)
    original = unittest.TextTestRunner.__init__

    with open(output, "x", encoding="utf-8", newline="\n") as receipt:
        def init(self, stream=None, *pos, **kw):
            if stream is None:
                stream = Mirror(receipt, sys.stderr)
            original(self, stream, *pos, **kw)

        unittest.TextTestRunner.__init__ = init
        try:
            runpy.run_path(script, run_name="__main__")
        finally:
            unittest.TextTestRunner.__init__ = original


if __name__ == "__main__":
    main()
