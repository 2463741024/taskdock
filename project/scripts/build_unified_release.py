"""Build the reviewed 2.1.6 upgrade using the existing source archive allowlist."""
from build_layout_release import RELEASE_DIR, build


if __name__ == "__main__":
    build(RELEASE_DIR / "taskdock-upgrade-2.1.6-20261129.tar.gz")
