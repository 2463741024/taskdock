"""Validate and install the TaskDock 2.1.12 offline release in a cloned volume."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_maintenance


RELEASE = "2.1.12"
BASELINE = "offline-2.1.12-before.json"
TARGETS = {
    "automation-workspace": "1.3.4",
    "ai-checkin": "1.4.3",
    "webpage-monitor": "1.1.3",
}


if __name__ == "__main__":
    audit_maintenance.main(release=RELEASE, targets=TARGETS, baseline_name=BASELINE)
