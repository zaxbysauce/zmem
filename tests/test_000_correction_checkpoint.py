"""Run the amended correction checkpoint first in hosted CI."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).with_name("test_product_correct.py")), run_name="__main__")
