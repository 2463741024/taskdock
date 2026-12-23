import io
import json
import stat
import struct
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from module_runtime import MAX_ARCHIVE
from test_runtime import create_app, plugin_headers


def package(**changes):
    meta = dict(id="upload-example", title="上传示例", version="1.0.0", api=1, requires=[])
    meta.update(changes)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("module.json", json.dumps(meta))
        archive.writestr("__init__.py", "from module_runtime import Addon\ndef create(context):\n    return Addon()\n")
    return output.getvalue()


def full_size_package():
    output = io.BytesIO(package())
    with zipfile.ZipFile(output, "a", zipfile.ZIP_STORED) as archive:
        archive.writestr("padding.txt", b"x" * (MAX_ARCHIVE - 1024))
    with zipfile.ZipFile(output, "a") as archive:
        archive.comment = b"x" * (MAX_ARCHIVE - len(output.getvalue()))
    return output.getvalue()


class PackageUpload(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.app = create_app(root / "data", root / "catalog", background=False, bootstrap=False)
        self.hub = self.app.extensions["taskdock"]
        self.addCleanup(self.hub.close)
        self.client = self.app.test_client()
        self.headers = plugin_headers(self.client)

    def upload(self, raw, filename="plugin.zip", headers=None):
        response = self.client.post("/api/packages/upload", headers=self.headers if headers is None else headers,
                                    data={"file": (io.BytesIO(raw), filename)})
        response.request.input_stream.close()
        return response

    def test_upload_validation_cache_install_and_restart(self):
        raw = package(description="本地上传的插件")
        self.assertEqual(self.upload(raw, headers={}).status_code, 403)
        response = self.upload(raw, "../../plugin.zip")
        self.assertEqual(response.status_code, 201)
        candidate = response.json["package"]
        self.assertEqual(candidate["source"], "cache")
        self.assertEqual(self.hub.installed(), {})
        self.assertEqual(self.hub.active, {})
        self.assertEqual(self.upload(raw).json["package"]["sha256"], candidate["sha256"])
        result = self.client.post("/api/modules", headers=self.headers,
                                  json={**candidate, "action": "install", "background": True})
        self.assertEqual(result.status_code, 202)
        self.hub.installations.thread.join(5)
        self.assertEqual(self.hub.installations.snapshot()["state"], "succeeded")
        self.assertIn("upload-example", self.hub.installed())
        self.assertEqual(self.hub.active, {})
        self.assertEqual(self.hub.installed()["upload-example"]["description"], "本地上传的插件")
        self.assertEqual(len(self.hub.cached_versions()), 1)
        # A new app instance can still resolve the uploaded cache without a source catalog.
        second = create_app(Path(self.temp.name) / "data", Path(self.temp.name) / "catalog",
                            background=False, bootstrap=False)
        try:
            self.assertEqual(len(second.extensions["taskdock"].cached_versions()), 1)
        finally:
            second.extensions["taskdock"].close()

    def test_invalid_archives_and_size_are_rejected(self):
        for raw, filename in [(b"invalid", "bad.zip"), (package(), "bad.txt"),
                              (package(api=999), "bad.zip"), (package(framework={"min": "9.0.0"}), "bad.zip")]:
            with self.subTest(filename=filename, size=len(raw)):
                response = self.upload(raw, filename)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.json)
        response = self.upload(b"x" * (MAX_ARCHIVE + 1))
        self.assertEqual(response.status_code, 413)
        self.assertIn("error", response.json)
        self.assertEqual(self.hub.cached_versions(), [])
        self.assertEqual(self.hub.installed(), {})

    def test_reupload_never_adopts_extra_files_or_an_unverified_old_cache(self):
        from module_runtime import ModuleError
        raw = package()
        meta = self.hub.import_package(raw)
        extra = self.hub.location(meta) / "extra.py"
        extra.touch()
        self.assertEqual(self.upload(raw).status_code, 400)
        extra.unlink()
        original = self.hub.location(meta).parent / "archives" / (meta["sha256"] + ".zip")
        original.unlink()
        with self.assertRaisesRegex(ModuleError, "重新导入"):
            self.hub.install("cache", meta["id"], meta["version"])
        self.hub.import_package(raw)
        self.hub.install("cache", meta["id"], meta["version"])
        self.assertEqual(original.read_bytes(), raw)

    def test_archive_at_size_limit_leaves_room_for_multipart(self):
        raw = full_size_package()
        self.assertEqual(len(raw), MAX_ARCHIVE)
        response = self.upload(raw)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["package"]["id"], "upload-example")

    def test_unsafe_paths_and_zip_bombs_are_rejected(self):
        for name, value in [("../escape.py", "x=1"), ("huge.txt", "x" * 8_000_001)]:
            raw = io.BytesIO(package())
            with zipfile.ZipFile(raw, "a", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(name, value)
            self.assertEqual(self.upload(raw.getvalue()).status_code, 400)
        self.assertEqual(self.hub.cached_versions(), [])
        self.assertFalse((Path(self.temp.name) / "escape.py").exists())

    def test_invalid_members_never_start_cache_writes(self):
        def extra(name, content=b"x", *, mode=0o100644, compression=zipfile.ZIP_DEFLATED):
            raw = io.BytesIO(package())
            with zipfile.ZipFile(raw, "a") as archive:
                part = zipfile.ZipInfo(name)
                if "\\" in name:
                    part.filename = part.orig_filename = name
                part.external_attr = mode << 16
                archive.writestr(part, content, compress_type=compression)
            return raw.getvalue()

        cache = self.hub.root / "packages"
        writes = []
        mkdir, open_path = Path.mkdir, Path.open

        def monitor_mkdir(path, *args, **kwargs):
            if path.is_relative_to(cache):
                writes.append(path)
            return mkdir(path, *args, **kwargs)

        def monitor_open(path, mode="r", *args, **kwargs):
            if path.is_relative_to(cache) and any(c in mode for c in "wax+"):
                writes.append(path)
            return open_path(path, mode, *args, **kwargs)

        cases = {
            "parent": extra("../outside.py"), "absolute": extra("/outside.py"),
            "drive": extra("C:/outside.py"), "separator": extra("dir\\file.py"),
            "device": extra("CON.py"), "case collision": extra("MODULE.json"),
            "link": extra("link.py", mode=0o120777), "suffix": extra("extra.exe"),
            "compressed": extra("text.txt", compression=zipfile.ZIP_BZIP2),
            "oversize": extra("large.txt", b"x" * 8_000_001),
            "file as folder": extra("__init__.py/nested.py"),
            "truncated": package()[:-12], "compile": extra("bad.py", b"def bad("),
            "crc": extra("tail.txt", b"unique-tail", compression=zipfile.ZIP_STORED)
            .replace(b"unique-tail", b"broken-tail"),
        }
        for label, raw in cases.items():
            with self.subTest(label=label), patch.object(Path, "mkdir", monitor_mkdir), \
                    patch.object(Path, "open", monitor_open):
                writes.clear()
                self.assertEqual(self.upload(raw).status_code, 400)
                self.assertEqual(writes, [])
                self.assertEqual(self.hub.installed(), {})
                self.assertEqual(self.hub.cached_versions(), [])
                self.assertEqual(list(cache.rglob("*")), [])

    def test_malicious_zips_fail_before_write_and_leave_no_cache_or_temp(self):
        def add_stored(name, payload):
            output = io.BytesIO(package())
            with zipfile.ZipFile(output, "a", zipfile.ZIP_STORED) as archive:
                archive.writestr(name, payload)
            return output.getvalue()

        def damage(raw, name, mode):
            data = bytearray(raw)
            end = data.rfind(b"PK\x05\x06")
            self.assertGreaterEqual(end, 0)
            pos = struct.unpack_from("<I", data, end + 16)[0]
            while bytes(data[pos:pos + 4]) == b"PK\x01\x02":
                name_len, extra_len, comment_len = struct.unpack_from(
                    "<HHH", data, pos + 28)
                if bytes(data[pos + 46:pos + 46 + name_len]) == name.encode():
                    if mode == "crc":
                        local = struct.unpack_from("<I", data, pos + 42)[0]
                        local_name, local_extra = struct.unpack_from(
                            "<HH", data, local + 26)
                        data[local + 30 + local_name + local_extra] ^= 1
                    else:
                        size = struct.unpack_from("<I", data, pos + 20)[0]
                        struct.pack_into("<I", data, pos + 20, size - 1)
                    return bytes(data)
                pos += 46 + name_len + extra_len + comment_len
            self.fail(f"fixture entry not found: {name}")

        duplicate = io.BytesIO(package())
        with zipfile.ZipFile(duplicate, "a", zipfile.ZIP_STORED) as archive:
            archive.writestr("same.txt", "fixture")
            archive.writestr("SAME.txt", "fixture")

        symlink = io.BytesIO(package())
        link = zipfile.ZipInfo("link.py")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(symlink, "a", zipfile.ZIP_STORED) as archive:
            archive.writestr(link, "fixture-target")

        too_many = io.BytesIO(package())
        with zipfile.ZipFile(too_many, "a", zipfile.ZIP_STORED) as archive:
            for index in range(199):
                archive.writestr(f"extra-{index}.txt", "fixture")

        cases = {
            "absolute": add_stored("/escape.py", "fixture"),
            "device": add_stored("CON.py", "fixture"),
            "ads": add_stored("safe.py:stream", "fixture"),
            "case-duplicate": duplicate.getvalue(),
            "unix-symlink": symlink.getvalue(),
            "over-200": too_many.getvalue(),
            "crc": damage(add_stored("crc.txt", "fixture-crc"), "crc.txt", "crc"),
            "truncated": damage(
                add_stored("cut.txt", "fixture-cut"), "cut.txt", "truncated"),
        }

        package_parent = self.hub.root / "packages" / "upload-example"
        for kind, raw in cases.items():
            with self.subTest(kind=kind):
                self.assertLessEqual(len(raw), MAX_ARCHIVE)
                with patch.object(
                        Path, "open",
                        side_effect=AssertionError("validated archive must not write first")):
                    response = self.upload(raw)

                self.assertEqual(
                    response.status_code, 400,
                    response.get_data(as_text=True),
                )
                self.assertEqual(self.hub.cached_versions(), [])
                with closing(self.hub.db()) as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) FROM cached_versions").fetchone()[0],
                        0,
                    )
                residue = (
                    list(package_parent.iterdir())
                    if package_parent.exists() else []
                )
                self.assertEqual(residue, [])

    def test_unsupported_zip_compression_is_rejected_before_opening_entries(self):
        raw = io.BytesIO(package())
        with zipfile.ZipFile(raw, "a", zipfile.ZIP_BZIP2) as archive:
            archive.writestr("extra.txt", "synthetic fixture")
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("must validate first")):
            response = self.upload(raw.getvalue())
        self.assertEqual(response.status_code, 400)
        self.assertIn("Stored", response.json["error"])
        self.assertEqual(self.hub.cached_versions(), [])

    def test_manifest_has_its_own_size_limit(self):
        response = self.upload(package(padding="x" * 65_536))
        self.assertEqual(response.status_code, 400)
        self.assertIn("清单", response.json["error"])

    def test_missing_dependencies_fail_install_with_visible_job_error(self):
        response = self.upload(package(requires=["missing-dependency"]))
        self.assertEqual(response.status_code, 201)
        result = self.client.post("/api/modules", headers=self.headers,
                                  json={**response.json["package"], "action": "install", "background": True})
        self.assertEqual(result.status_code, 202)
        self.hub.installations.thread.join(5)
        job = self.hub.installations.snapshot()
        self.assertEqual(job["state"], "failed")
        self.assertIn("missing-dependency", job["error"])
        self.assertEqual(self.hub.installed(), {})
