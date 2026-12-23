"""Build the reviewed framework 2.1.8 batch without data, credentials or assets."""
from build_layout_release import RELEASE_DIR, build


if __name__ == "__main__":
    build(RELEASE_DIR / "taskdock-upgrade-2.1.8-20261201.tar.gz", extra=("Dockerfile.upgrade",))
