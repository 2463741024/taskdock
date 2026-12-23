"""Validate and install the TaskDock 2.1.11 offline release in a cloned volume."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_maintenance


RELEASE = "2.1.11"
BASELINE = "offline-2.1.11-before.json"
TARGETS = {
    "automation-workspace": "1.3.3",
    "ai-checkin": "1.4.2",
    "game-updates": "1.0.3",
    "mail-delivery": "1.3.4",
}


def main():
    audit_maintenance.main(release=RELEASE, targets=TARGETS, baseline_name=BASELINE)


if __name__ == "__main__":
    main()
