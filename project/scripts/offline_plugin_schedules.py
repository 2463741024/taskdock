"""Upgrade the three plugins that transfer schedule ownership."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_maintenance


TARGETS = {
    "automation-workspace": "1.4.0",
    "genshin-redeem": "1.1.5",
    "miyoushe-sign": "1.3.1",
}


if __name__ == "__main__":
    audit_maintenance.main(release="2.1.12", targets=TARGETS,
                           baseline_name="offline-plugin-schedules-before.json")
