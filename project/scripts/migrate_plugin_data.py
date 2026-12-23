"""First split migration only. Run after offline upgrades, with the main container stopped."""
import argparse
import hashlib
import json
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography.fernet import Fernet
from module_runtime import Hub
from plugin_storage import checked_file, private_file, readonly_database, safe_files, safe_path


def file_digest(path):
    with checked_file(path) as fd, open(fd, "rb", closefd=False) as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def migrate(hub):
    installed = hub.installed()
    loaded = {}

    def load(name):
        namespace = "migration_" + name.replace("-", "_")
        module = hub.load_package(installed[name], namespace)
        loaded[name] = namespace
        return module

    legacy = hub.root / "data/automation-workspace"
    stores = {}
    try:
        ai = installed.get("ai-checkin")
        if ai:
            hub.verify_package(ai)
        if "miyoushe-account" in installed:
            account = load("miyoushe-account")
            stores["miyoushe-account"] = account.Store(hub.root / "data/miyoushe-account")
        if "miyoushe-sign" in installed:
            module = load("miyoushe-sign")
            stores["miyoushe-sign"] = module.Store(
                hub.root / "data/miyoushe-sign", stores["miyoushe-account"].accounts,
                lambda: {"auto_sign": False}, lambda message: None, account.masked, account.role_label)
        if "genshin-redeem" in installed:
            module = load("genshin-redeem")
            stores["genshin-redeem"] = module.Store(hub.root / "data/genshin-redeem", account.miyoushe.GAMES)
        if "mail-delivery" in installed:
            module = load("mail-delivery")
            stores["mail-delivery"] = module.Store(hub.root / "data/mail-delivery",
                                                 lambda message: None)
        tables = {
            "miyoushe-account": ("account", "account_note", "settings"),
            "miyoushe-sign": ("checked", "check_result", "completed_batch"),
            "genshin-redeem": ("redemption", "discovered_code", "redemption_update"),
            "mail-delivery": ("settings", "daily_mail", "redemption_update"),
        }
        source = safe_path(hub.root, legacy / "miyoushe.sqlite3")
        if source.is_file():
            with closing(readonly_database(source)) as old:
                known = {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                cipher = None
                for name, store in stores.items():
                    for table in tables[name]:
                        if table not in known:
                            continue
                        where = ""
                        if table == "settings":
                            key = "device" if name == "miyoushe-account" else "smtp"
                            where = f" WHERE key='{key}'"
                        elif name == "mail-delivery" and table == "redemption_update":
                            where = " WHERE report IS NOT NULL"
                        columns = [row[1] for row in old.execute(f"PRAGMA table_info({table})")]
                        primary = [row[1] for row in old.execute(f"PRAGMA table_info({table})") if row[5]]
                        count = 0
                        with store.connection() as target:
                            for row in old.execute(f"SELECT {','.join(columns)} FROM {table}{where}"):
                                params = tuple(row[columns.index(column)] for column in primary)
                                saved = target.execute(
                                    f"SELECT {','.join(columns)} FROM {table} WHERE "
                                    + " AND ".join(f"{column}=?" for column in primary), params).fetchone()
                                if saved is None:
                                    raise ValueError(f"migration verification missing rows: {name}/{table}")
                                for index, column in enumerate(columns):
                                    before, after = row[index], saved[index]
                                    if (table == "account" and column == "credentials"
                                            or table == "settings" and key == "smtp" and column == "value"):
                                        if cipher is None:
                                            with private_file(legacy / "master.key") as fd, \
                                                    open(fd, "rb", closefd=False) as stream:
                                                cipher = Fernet(stream.read(65))
                                        before = json.loads(cipher.decrypt(before.encode()))
                                        after = store.decrypt(after)
                                    if before != after:
                                        raise ValueError(f"migration verification mismatch: {name}/{table}")
                                count += 1
                        print(name, table, count, "verified", flush=True)
        if ai and (hub.location(ai) / "bridge.mjs").is_file():
            directory = safe_path(hub.root, hub.root / "data/ai-checkin")
            safe_path(directory, directory / ".credit-migrated")
            files = list(safe_files(hub.root, legacy / "credit"))
            for _ in safe_files(directory, directory / "credit"):
                pass
            module = load("ai-checkin")
            bridge = module.CreditBridge(directory, hub.location(ai) / "bridge.mjs")
            try:
                for source in files:
                    target = safe_path(directory / "credit", bridge.directory / source.relative_to(legacy / "credit"))
                    if file_digest(source) != file_digest(target):
                        raise ValueError("AI migration verification mismatch")
                print("ai-checkin", len(files), "files verified", flush=True)
            finally:
                bridge.close()
        print("MIGRATION_VERIFIED", flush=True)
    finally:
        for namespace in loaded.values():
            hub.unload(namespace)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="/data")
    parser.add_argument("--catalog", default="/catalog")
    args = parser.parse_args()
    hub = Hub(args.data, args.catalog)
    try:
        migrate(hub)
    finally:
        hub.close()
