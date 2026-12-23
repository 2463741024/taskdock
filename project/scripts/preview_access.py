"""Preview the real access flow using temporary data and loopback listeners only."""
import argparse
import signal
import sys
import tempfile
import threading
from pathlib import Path

from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import create_app
from lan_access import SETUP_PORT, set_password


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8891)
    parser.add_argument("--ready", action="store_true", help="Preview the initialized login screen")
    parser.add_argument("--https", action="store_true", help="Use temporary TLS and an initialized password")
    args = parser.parse_args()
    ready = args.ready or args.https
    with tempfile.TemporaryDirectory(prefix="taskdock-access-") as data:
        app = create_app(data, ROOT / "catalog", lan_host="192.0.2.1",
                         allow_setup=not ready, secure_cookie=args.https, bootstrap=False, background=False)
        if ready:
            set_password(Path(data) / "lan-password.hash", "preview-only-passphrase")
        def shutdown(_signal, _frame):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, shutdown)
        setup = None
        if not ready:
            setup = make_server("127.0.0.1", SETUP_PORT, app, threaded=True)
            worker = threading.Thread(target=setup.serve_forever, daemon=True)
            worker.start()
        try:
            app.run(host="127.0.0.1", port=args.port, threaded=True, use_reloader=False,
                    ssl_context="adhoc" if args.https else None)
        finally:
            if setup:
                setup.shutdown()
                setup.server_close()
                worker.join(2)
            app.extensions["taskdock"].close()


if __name__ == "__main__":
    main()
