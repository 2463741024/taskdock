"""Build the retry plugin upgrade using the existing source allowlist."""
from build_layout_release import RELEASE_DIR, build

if __name__ == "__main__":
    build(RELEASE_DIR / "taskdock-retry-20261130.tar.gz")
