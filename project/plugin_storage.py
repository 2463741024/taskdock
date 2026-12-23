"""Small persistence primitives; business schemas belong to their plugins."""
import ctypes
import errno
import json
import logging
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet


def _inspect_path(root, path):
    # Keep the original components: resolve() would hide a link, even inside root.
    try:
        root, path = Path(root).absolute(), Path(path).absolute()
        if not path.is_relative_to(root) or ".." in path.parts or "\0" in str(path):
            raise ValueError("Path outside the owning directory")
        if os.name == "nt" and any(
                ":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
                for part in path.parts[1:]):
            raise ValueError("Invalid Windows path")
        for component in (*reversed(path.parents), path):
            try:
                info = os.lstat(component)
            except FileNotFoundError:
                return path, None
            if (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                    (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
                raise ValueError("Links and reparse points are not allowed")
            if not stat.S_ISDIR(info.st_mode) and (
                    component != path or path == root or not stat.S_ISREG(info.st_mode)):
                raise ValueError("Invalid path component type")
        return path, info
    except (OSError, TypeError) as exc:
        raise ValueError("Cannot validate data path") from exc


def safe_path(root, path):
    """Check an already joined path (missing components allowed), without following links."""
    return _inspect_path(root, path)[0]


def safe_files(root, directory):
    directory = safe_path(root, directory)
    pending = [directory] if directory.exists() else []
    while pending:
        for child in pending.pop().iterdir():
            safe_path(directory, child)
            if child.is_dir():
                pending.append(child)
            else:
                yield child


def _file_info(path):
    path = Path(path)
    path, info = _inspect_path(path.parent, path)
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ValueError("Private data path must be a regular file")
    return path, info


@contextmanager
def checked_file(path, *, create=False, private=False):
    path, before = _file_info(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    try:
        opened = os.fstat(fd)
        _, after = _file_info(path)
        if (not stat.S_ISREG(opened.st_mode) or after is None or not os.path.samestat(opened, after)
                or (before is not None and not os.path.samestat(before, opened))):
            raise ValueError("Private file changed while opening")
        if private and os.name == "posix" and stat.S_IMODE(opened.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)


def private_file(path, *, create=False):
    return checked_file(path, create=create, private=True)


def _database_path(path):
    path, info = _file_info(path)
    for suffix in ("-journal", "-wal", "-shm"):
        _file_info(path.with_name(path.name + suffix))
    return path, info


def prepare_database(path):
    path, _ = _database_path(path)
    with private_file(path, create=True):
        pass


def readonly_database(path):
    path, _ = _database_path(path)
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _rename_noreplace(source, target):
    """Publish source at target atomically without replacing an existing entry."""
    if os.name == "nt":
        os.rename(source, target)
        return
    if not sys.platform.startswith("linux"):
        raise OSError(errno.EOPNOTSUPP, "Atomic no-replace rename is unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    at_fdcwd, rename_noreplace = -100, 1
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_noreplace) == 0:
        return
    code = ctypes.get_errno()
    raise OSError(code, os.strerror(code), os.fspath(target))


def write_private(path, value, *, replace=False):
    path, _ = _file_info(path)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            staged = Path(stream.name)
            identity = os.fstat(stream.fileno())
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        _file_info(path)
        _, current = _file_info(staged)
        if current is None or not os.path.samestat(identity, current):
            raise ValueError("Staged private file changed")
        if replace:
            os.replace(staged, path)
        else:
            _rename_noreplace(staged, path)
        staged = None
    finally:
        if staged is not None:
            safe_path(path.parent, staged.parent)
            try:
                current = os.lstat(staged)
            except FileNotFoundError:
                pass
            else:
                if os.path.samestat(identity, current):
                    staged.unlink()


def private_secret(path, generate, size_limit):
    path, info = _file_info(path)
    if info is None:
        try:
            write_private(path, generate())
        except FileExistsError:
            pass
    with private_file(path) as fd, open(fd, "rb", closefd=False) as stream:
        return stream.read(size_limit)


def private_cipher(path):
    return Fernet(private_secret(path, Fernet.generate_key, 65))


def connect_database(path):
    path, info = _database_path(path)
    # Closing another descriptor for this inode can release SQLite's POSIX locks.
    if info is None or (os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o600):
        prepare_database(path)
    db = sqlite3.connect(path, timeout=10)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        return db
    except sqlite3.Error:
        db.close()
        raise


def _legacy_source(directory):
    directory = safe_path(directory, directory)
    source = directory.parent / "automation-workspace" / "miyoushe.sqlite3"
    path, info = _database_path(source)
    return path if info is not None else None


def legacy_workspace_schedule(directory):
    source = _legacy_source(directory)
    if source is None:
        return {}, None, ""
    db = readonly_database(source)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='settings' AND type='table'").fetchone():
            return {}, None, ""
        rows = {key: json.loads(value) for key, value in db.execute(
            """SELECT key, value FROM settings WHERE key IN
               ('schedule', 'sign_jitter_minutes', 'scan_at', 'device', 'scheduler_id', 'last_daily_scan')""")}
    finally:
        db.close()
    settings = rows.get("schedule", {})
    settings.update({key: rows[key] for key in ("sign_jitter_minutes", "scan_at") if key in rows})
    return settings, (rows.get("device") or rows.get("scheduler_id") or {}).get("id"), rows.get("last_daily_scan", "")


class Database:
    def __init__(self, directory, schema, *, filename="state.sqlite3"):
        directory = safe_path(directory, directory)
        self.path = safe_path(directory, directory / filename)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cipher = private_cipher(directory / "master.key")
        prepare_database(self.path)
        with self.connection() as db:
            db.executescript(schema)
            db.execute("CREATE TABLE IF NOT EXISTS migration (name TEXT PRIMARY KEY)")

    @contextmanager
    def connection(self):
        db = connect_database(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def encrypt(self, value):
        return self.cipher.encrypt(json.dumps(value).encode()).decode()

    def decrypt(self, value):
        return json.loads(self.cipher.decrypt(value.encode()))

    def migrate_legacy(self, tables, *, settings=(), encrypted=None):
        return WorkspaceMigration(self).run(tables, settings, encrypted or {})


class WorkspaceMigration:
    """Import owned rows from the old workbench database once."""

    def __init__(self, database):
        self.database = database

    def run(self, tables, settings, encrypted):
        database = self.database
        counts = dict(imported=0, duplicate=0, conflict=0, missing=0)
        with database.connection() as target:
            target.execute("BEGIN IMMEDIATE")
            if target.execute("SELECT 1 FROM migration WHERE name='workspace-v1'").fetchone():
                return
            source = _legacy_source(database.path.parent)
            if source is not None:
                old = readonly_database(source)
                try:
                    known = {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    cipher = None
                    for table in tables:
                        if table not in known:
                            counts["missing"] += 1
                            continue
                        columns = [row[1] for row in old.execute(f"PRAGMA table_info({table})")]
                        dest = {row[1] for row in target.execute(f"PRAGMA table_info({table})")}
                        columns = [column for column in columns if column in dest]
                        names = ", ".join(columns)
                        query = f"SELECT {names} FROM {table}"
                        params = ()
                        if table == "settings":
                            query += " WHERE key IN (" + ",".join("?" for _ in settings) + ")"
                            params = settings
                        for row in old.execute(query, params):
                            row = list(row)
                            secrets = [columns.index(column) for column in encrypted.get(table, ())
                                       if table != "settings" or row[columns.index("key")] == "smtp"]
                            expected = row.copy()
                            for index in secrets:
                                if cipher is None:
                                    with private_file(source.parent / "master.key") as fd:
                                        cipher = Fernet(os.read(fd, 65))
                                expected[index] = cipher.decrypt(row[index].encode())
                                row[index] = database.cipher.encrypt(expected[index]).decode()
                            inserted = target.execute(
                                f"INSERT OR IGNORE INTO {table} ({names}) VALUES ({','.join('?' for _ in row)})",
                                row).rowcount
                            if inserted:
                                counts["imported"] += 1
                                continue
                            plain = [idx for idx in range(len(columns)) if idx not in secrets]
                            conditions = " AND ".join(columns[idx] + " IS ?" for idx in plain)
                            matches = target.execute(f"SELECT {names} FROM {table} WHERE {conditions or '1'}",
                                                     [expected[idx] for idx in plain])
                            identical = any(all(database.cipher.decrypt(match[idx].encode()) == expected[idx]
                                                for idx in secrets) for match in matches)
                            counts["duplicate" if identical else "conflict"] += 1
                finally:
                    old.close()
            target.execute("INSERT INTO migration VALUES ('workspace-v1')")
        if counts["conflict"] or counts["missing"]:
            logging.getLogger(__name__).info("Legacy workspace migration %s: %s", database.path.parent.name, counts)
        return counts
