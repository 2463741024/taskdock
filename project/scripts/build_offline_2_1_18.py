"""Build the allowlisted framework-only TaskDock 2.1.18 archive."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.build_offline_2_1_11 import build


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output, release="2.1.18", targets={},
          maintenance={"docs/offline-2.1.18.md"})
