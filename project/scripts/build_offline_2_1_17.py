"""Build the local TaskDock 2.1.17 framework and eight companion plugin packages."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.build_offline_2_1_11 import build


BASELINE = {
    "ai-checkin": "1.4.3",
    "automation-workspace": "1.4.0",
    "feed-subscriptions": "1.0.2",
    "game-updates": "1.0.5",
    "genshin-events": "1.0.8",
    "mail-delivery": "1.3.8",
    "miyoushe-sign": "1.3.1",
    "webpage-monitor": "1.1.3",
}
TARGETS = {
    "ai-checkin": "1.4.4",
    "automation-workspace": "1.4.1",
    "feed-subscriptions": "1.0.3",
    "game-updates": "1.0.6",
    "genshin-events": "1.0.9",
    "mail-delivery": "1.3.9",
    "miyoushe-sign": "1.3.2",
    "webpage-monitor": "1.1.4",
}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output, release="2.1.17", targets=TARGETS,
          maintenance={"scripts/upgrade_installed.py", "docs/offline-2.1.17.md"})
