"""Build the allowlisted TaskDock 2.1.12 offline upgrade archive."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.build_offline_2_1_11 import build
from scripts.offline_2_1_12 import RELEASE, TARGETS


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output, release=RELEASE, targets=TARGETS)
