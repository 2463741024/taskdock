"""Export a TaskDock volume and preflight or restore into an empty directory."""
import argparse
import ctypes
import errno
import getpass
import os
import sqlite3
import sys
import tarfile
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module_runtime import ModuleError
from scripts.audit_maintenance import copy_cold_file, file_version, readonly, regular_status


MAGIC = b"TDVOL1\0"
CHUNK = 1024 * 1024
ROOT_FILES = (".initialized", "modules.sqlite3", "lan-password.hash", "catalog.key", "catalog.token")
ROOT_DIRS = ("data", "packages")
DB_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
SIDECARS = ("-wal", "-shm", "-journal")


def publish_new(staged, output):
    """Publish a complete file or directory without replacing an existing target."""
    try:
        if os.name == "nt":
            staged.rename(output)
            return
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux") and (rename := getattr(libc, "renameat2", None)):
            at_fdcwd, rename_noreplace = -100, 1
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            rename.restype = ctypes.c_int
            if rename(at_fdcwd, os.fsencode(staged), at_fdcwd, os.fsencode(output), rename_noreplace) == 0:
                return
            code = ctypes.get_errno()
            if code not in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
                raise OSError(code, os.strerror(code), output)
        if staged.is_file():
            os.link(staged, output)
            return
        raise ModuleError("目标文件系统无法安全发布恢复目录，请选择支持原子重命名的本地卷")
    except FileExistsError:
        raise ModuleError("目标已存在，请选择新的备份文件或恢复目录") from None
    except OSError:
        raise ModuleError("无法发布备份或恢复数据，请检查目标权限和文件系统的原子重命名支持") from None


def cipher(password, header, tag=None):
    salt = header[len(MAGIC):len(MAGIC) + 16]
    key = Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password)
    return Cipher(algorithms.AES(key), modes.GCM(header[-12:], tag))


def encrypt(source, destination, password):
    header = MAGIC + os.urandom(28)
    encryptor = cipher(password, header).encryptor()
    encryptor.authenticate_additional_data(header)
    destination.write(header)
    while chunk := source.read(CHUNK):
        destination.write(encryptor.update(chunk))
    destination.write(encryptor.finalize() + encryptor.tag)


def decrypt(source, destination, password):
    header = source.read(len(MAGIC) + 28)
    if len(header) != len(MAGIC) + 28 or not header.startswith(MAGIC):
        raise ModuleError("备份格式无效")
    payload_at = source.tell()
    total = source.seek(0, os.SEEK_END)
    remaining = total - payload_at - 16
    if remaining <= 0:
        raise ModuleError("备份文件不完整")
    source.seek(-16, os.SEEK_END)
    decryptor = cipher(password, header, source.read(16)).decryptor()
    decryptor.authenticate_additional_data(header)
    source.seek(payload_at)
    while remaining:
        chunk = source.read(min(CHUNK, remaining))
        if not chunk:
            raise ModuleError("备份文件不完整")
        destination.write(decryptor.update(chunk))
        remaining -= len(chunk)
    try:
        destination.write(decryptor.finalize())
    except InvalidTag:
        raise ModuleError("备份口令错误或文件已损坏") from None


def entries(root, plugins=()):
    def walk(path):
        if path.is_symlink() or path.is_junction():
            raise ModuleError("数据卷包含链接，无法建立独立快照")
        if path.is_dir():
            yield path, None
            for child in sorted(path.iterdir()):
                yield from walk(child)
        else:
            yield path, regular_status(path)

    if plugins:
        if any(not name or not name.isascii() or not name.replace("-", "").isalnum() for name in plugins):
            raise ModuleError("插件 ID 无效")
        data = root / "data"
        if not data.is_dir() or data.is_symlink() or data.is_junction():
            raise ModuleError("缺少独立的插件数据目录")
        result = {data: None}
        for name in sorted(set(plugins)):
            path = data / name
            if not path.is_dir():
                raise ModuleError(f"缺少插件业务目录：{name}")
            result.update(walk(path))
        return result
    result = {}
    for name in (*ROOT_FILES, *ROOT_DIRS, *(f"modules.sqlite3{suffix}" for suffix in SIDECARS)):
        path = root / name
        if path.exists() or path.is_symlink():
            result.update(walk(path))
    if result.get(root / "modules.sqlite3") is None:
        raise ModuleError("缺少 TaskDock 模块数据库")
    return result


def quick_check(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ModuleError("SQLite 完整性检查失败")


def is_database(path):
    if path.suffix.lower() in DB_SUFFIXES:
        return True
    with path.open("rb") as file:
        return file.read(16) == b"SQLite format 3\0"


@contextmanager
def coordinate_databases(databases, *, online, deadline):
    with ExitStack() as stack:
        if online:
            for path in sorted(databases):
                if time.monotonic() >= deadline:
                    raise ModuleError("在线备份写入协调超时")
                db = stack.enter_context(closing(sqlite3.connect(path, timeout=0)))
                try:
                    db.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise ModuleError("数据卷仍有写入任务，请稍后重试在线备份") from None
                    raise
        yield


def snapshot(root, destination, *, online=False, window=15, plugins=()):
    if online and not 0 < window <= 60:
        raise ModuleError("在线备份窗口须在 0 至 60 秒之间")
    before = entries(root, plugins)
    def is_sidecar(path):
        return any(path.name.endswith(suffix) and path.with_name(path.name[:-len(suffix)]) in before
                   for suffix in SIDECARS)

    databases = {path for path, info in before.items()
                 if info is not None and not is_sidecar(path) and is_database(path)}
    sidecars = {path.with_name(path.name + suffix) for path in databases for suffix in SIDECARS}
    def check_window(*_):
        if online and time.monotonic() >= deadline:
            raise ModuleError("在线备份写入协调超时")

    def fingerprint(files):
        return {path: file_version(info) if info else None for path, info in files.items()
                if not online or path not in sidecars}

    # Copy packages and keys before reserving the databases and recheck them within the window.
    for path, info in before.items():
        target = destination / path.relative_to(root)
        if info is None:
            target.mkdir(mode=0o700)
        elif path not in databases and path not in sidecars:
            copy_cold_file(path, target, info)
            target.chmod(0o600)
    deadline = time.monotonic() + window
    with coordinate_databases(databases, online=online, deadline=deadline):
        for path in sorted(databases):
            check_window()
            target = destination / path.relative_to(root)
            reader = (closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0))
                      if online else readonly(path, recover_journal=True))
            with reader as source, closing(sqlite3.connect(target)) as db:
                source.backup(db, pages=128, progress=check_window, sleep=0.01)
            target.chmod(0o600)
        check_window()
        stable = fingerprint(before) == fingerprint(entries(root, plugins))
        check_window()
    if not stable:
        raise ModuleError("快照期间数据卷发生变化，请稍后重试")
    for path in databases:
        target = destination / path.relative_to(root)
        with closing(sqlite3.connect(target)) as db:
            quick_check(db)
            db.execute("PRAGMA journal_mode=DELETE")
    return len(databases)


def export_volume(root, output, password, *, online=False, window=15, plugins=()):
    root, output = Path(root).resolve(), Path(output).absolute()
    if output.is_symlink() or output.exists() or output.resolve().is_relative_to(root):
        raise ModuleError("请指定数据卷以外尚不存在的备份文件")
    with tempfile.TemporaryDirectory(prefix=".taskdock-backup-", dir=output.parent) as directory:
        stage = Path(directory)
        tree = stage / "volume"
        tree.mkdir(mode=0o700)
        if plugins and online:
            raise ModuleError("业务数据导出要求服务停写")
        databases = snapshot(root, tree, online=online, window=window, plugins=plugins)
        with tempfile.TemporaryFile(dir=stage) as plaintext:
            with tarfile.open(fileobj=plaintext, mode="w:gz", compresslevel=4) as archive:
                for item in sorted(tree.iterdir()):
                    archive.add(item, arcname=item.name)
            plaintext.seek(0)
            sealed = stage / "backup"
            with sealed.open("xb") as destination:
                encrypt(plaintext, destination, password)
                destination.flush()
                os.fsync(destination.fileno())
            publish_new(sealed, output)
    return databases


def unpack(source, tree):
    with tarfile.open(fileobj=source, mode="r:gz") as archive:
        seen = set()
        for member in archive:
            safe = tarfile.data_filter(member, tree)
            parts = safe.name.split("/")
            if (not (safe.isfile() or safe.isdir()) or safe.name in seen
                    or parts[0] not in {*ROOT_FILES, *ROOT_DIRS}
                    or (parts[0] in ROOT_FILES and (len(parts) != 1 or not safe.isfile()))):
                raise ModuleError("备份包含不支持的文件")
            seen.add(safe.name)
            archive.extract(safe, tree, set_attrs=False, filter="data")
            target = tree / safe.name
            target.chmod(0o700 if safe.isdir() else 0o600)


def restore_volume(backup, password, output=None):
    if output is not None:
        output = Path(output).absolute()
        if output.exists() or output.is_symlink() or output.parent.resolve() != output.parent:
            raise ModuleError("恢复目标必须是尚不存在的目录")
    backup = Path(backup).resolve()
    with tempfile.TemporaryDirectory(prefix=".taskdock-restore-",
                                     dir=output.parent if output else backup.parent) as directory:
        stage = Path(directory)
        tree = stage / "volume"
        tree.mkdir(mode=0o700)
        with backup.open("rb") as sealed, tempfile.TemporaryFile(dir=stage) as plaintext:
            decrypt(sealed, plaintext, password)
            plaintext.seek(0)
            unpack(plaintext, tree)
        databases = 0
        business = {path.name for path in tree.iterdir()} == {"data"}
        plugins = tuple(path.name for path in (tree / "data").iterdir()) if business else ()
        for path, info in entries(tree, plugins).items():
            if info is not None and is_database(path):
                with readonly(path) as db:
                    quick_check(db)
                databases += 1
        if output is not None:
            publish_new(tree, output)
    return databases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    export = commands.add_parser("export")
    export.add_argument("--data", required=True, help="Stopped volume or coordinated cold copy")
    export.add_argument("--output", required=True)
    export.add_argument("--online", action="store_true", help="Coordinate SQLite writes during snapshot")
    export.add_argument("--window", type=float, default=15, help="Maximum SQLite write reservation in seconds")
    export.add_argument("--plugin", action="append", default=[], help="Export selected business data only; repeat per plugin")
    for action in ("check", "restore"):
        command = commands.add_parser(action)
        command.add_argument("--backup", required=True)
        if action == "restore":
            command.add_argument("--output", required=True)
    args = parser.parse_args()
    password = getpass.getpass("备份口令：").encode()
    try:
        if args.action == "export":
            if len(password.decode()) < 12 or password != getpass.getpass("再次输入备份口令：").encode():
                raise ModuleError("口令至少 12 个字符，两次输入须一致")
            count = export_volume(args.data, args.output, password, online=args.online, window=args.window,
                                  plugins=args.plugin)
            print(f"备份完成，SQLite 快照 {count} 个")
        else:
            print(f"验证成功，SQLite 数据库 {restore_volume(args.backup, password, getattr(args, 'output', None))} 个")
    except ModuleError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, sqlite3.Error, tarfile.TarError):
        parser.exit(1, "无法处理备份，请核对文件完整性、权限和剩余空间。\n")


if __name__ == "__main__":
    main()
