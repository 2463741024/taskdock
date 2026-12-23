"""Select only the reviewed recipient-list plugins for an offline upgrade."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_maintenance


RELEASE = "2.1.12"
TARGETS = {
    "automation-workspace": "1.3.7",
    "mail-delivery": "1.3.8",
    "game-updates": "1.0.5",
    "genshin-events": "1.0.8",
}
BASELINE = "offline-mail-recipients-before.json"


if __name__ == "__main__":
    audit_maintenance.main(release=RELEASE, targets=TARGETS, baseline_name=BASELINE)
