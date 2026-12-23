"""Package the reviewed game reminder batch without runtime data or credentials."""
from build_layout_release import RELEASE_DIR, build


if __name__ == "__main__":
    build(RELEASE_DIR / "taskdock-upgrade-2.1.9-20261202.tar.gz", extra=("Dockerfile.upgrade",))
