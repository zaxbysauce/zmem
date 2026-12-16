"""Restore the normal script import path under the R640 embedded Python."""
from pathlib import Path
import runpy
import sys

script, test_case = sys.argv[1:]
script = Path(script).resolve(strict=True)
if (script.name, test_case) != ("test_hermes_hooks_feedback.py", "SourceRefExistsTest"):
    raise SystemExit("unexpected frozen provider check")
sys.path.insert(0, str(script.parent))
print("embedded provider sys.path[0]=" + sys.path[0], flush=True)
sys.argv = [str(script), test_case]
runpy.run_path(str(script), run_name="__main__")
