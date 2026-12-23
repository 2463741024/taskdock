import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WORKSPACE = TESTS.parent
PROJECT = WORKSPACE / "project" if (WORKSPACE / "project" / "app.py").is_file() else WORKSPACE
sys.path[:0] = [str(PROJECT), str(TESTS)]
