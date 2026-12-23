"""Build the TaskDock 2.2.0 scheduler handoff bundle."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.build_offline_2_1_11 import build


BASELINE = {"automation-workspace": "1.4.1", "miyoushe-sign": "1.3.2",
            "genshin-redeem": "1.1.5", "ai-checkin": "1.4.4",
            "feed-subscriptions": "1.0.3", "webpage-monitor": "1.1.4", "skland-sign": "1.3.1",
            "miyoushe-account": "1.1.2", "genshin-events": "1.0.9", "skland-account": "1.0.3"}
TARGETS = {"automation-workspace": "1.4.3", "miyoushe-sign": "1.3.4",
           "genshin-redeem": "1.1.7", "ai-checkin": "1.4.6",
           "feed-subscriptions": "1.0.4", "webpage-monitor": "1.1.5", "skland-sign": "1.3.2",
           "miyoushe-account": "1.1.3", "genshin-events": "1.0.10", "skland-account": "1.0.4"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output, release="2.2.0", targets=TARGETS,
          maintenance={"scripts/upgrade_installed.py", "docs/offline-2.2.0.md",
                       "plugin_web.py", "public_fetch.py"})
