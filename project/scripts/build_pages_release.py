"""Build the reviewed 2.1.7 pages upgrade with the source archive allowlist."""
from build_layout_release import RELEASE_DIR, build

if __name__ == "__main__":
    build(RELEASE_DIR / "taskdock-upgrade-2.1.7-20261130.tar.gz")
