"""Build the TaskDock 2.3.0 upgrade archive."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.build_offline_2_1_11 import build


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output, release="2.3.0",
          targets={"automation-workspace": "1.4.4", "mail-delivery": "1.3.10"},
          maintenance={"docs/offline-2.3.0.md", "plugin_web.py", "public_fetch.py",
                       "scripts/upgrade_installed.py", "scripts/backup_volume.py"})
