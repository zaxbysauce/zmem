"""Run a #612 acceptance suite early in this hosted checkpoint."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).with_name("test_correction_atomicity.py")), run_name="__main__")
