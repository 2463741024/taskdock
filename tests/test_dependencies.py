import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from zipfile import ZipFile

import httpx

from dependency_sources import defaults, probe_custom_mirror, registry, validate
from installation_tasks import InstallationTasks
from plugin_environment import (
    EnvironmentError, EnvironmentManager, PIP_REQUIREMENT, _python_entry_ready, require_supported_pip,
)
from test_runtime import ROOT, create_app, plugin_headers


class Dependencies(unittest.TestCase):
    def ready_python_environment(self, data):
        manager = EnvironmentManager(data, None, InstallationTasks())
        meta = dict(id="sample", version="1.0.0", sha256="a" * 64,
                    runtime={"python": ["example"]})
        directory = manager.directory(meta)
        entry = manager.python(directory)
        entry.parent.mkdir(parents=True)
        entry.touch()
        (directory / "ready.json").write_text(json.dumps(manager.signature(meta)), encoding="ascii")
        return manager, meta, directory, entry

    def test_ready_rejects_reparse_marker_python_entry_and_node_directory(self):
        with tempfile.TemporaryDirectory() as data:
            manager = EnvironmentManager(data, None, InstallationTasks())
            meta = dict(id="sample", version="1.0.0", sha256="a" * 64,
                        runtime={"python": ["example"], "node": {"example": "1.0.0"}})
            directory = manager.directory(meta)
            entry = manager.python(directory)
            entry.parent.mkdir(parents=True)
            entry.touch()
            node = directory / "node/node_modules"
            node.mkdir(parents=True)
            marker = directory / "ready.json"
            marker.write_text(json.dumps(manager.signature(meta)), encoding="ascii")
            self.assertTrue(manager.ready(meta))
            self.assertTrue(manager.ready_for_status(meta))
            self.assertTrue(manager.ready_for_status({}))
            lstat = os.lstat
            for blocked in (marker, entry, node, node.parent, manager.root):
                def inspect(path, **kwargs):
                    result = lstat(path, **kwargs)
                    if Path(path) == blocked:
                        return SimpleNamespace(st_mode=result.st_mode, st_nlink=result.st_nlink,
                                               st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    return result

                with self.subTest(blocked=blocked), patch("os.lstat", side_effect=inspect):
                    self.assertFalse(manager.ready(meta))
                    self.assertFalse(manager.ready_for_status(meta))

    def test_ready_rejects_linked_or_reparse_python_parent_directories(self):
        with tempfile.TemporaryDirectory() as data:
            manager, meta, directory, entry = self.ready_python_environment(data)
            self.assertTrue(manager.ready(meta))
            lstat = os.lstat
            for blocked in (directory, entry.parent.parent, entry.parent):
                for kind in ("symlink", "reparse"):
                    def inspect(path, **kwargs):
                        result = lstat(path, **kwargs)
                        if Path(path) == blocked:
                            return SimpleNamespace(
                                st_mode=(stat.S_IFLNK | 0o777 if kind == "symlink" else result.st_mode),
                                st_nlink=result.st_nlink,
                                st_file_attributes=(stat.FILE_ATTRIBUTE_REPARSE_POINT
                                                    if kind == "reparse"
                                                    else getattr(result, "st_file_attributes", 0)),
                            )
                        return result

                    with self.subTest(blocked=blocked, kind=kind), patch("os.lstat", side_effect=inspect):
                        self.assertFalse(manager.ready(meta))

    def test_ready_and_prepare_accept_python_symlink_to_current_interpreter(self):
        with tempfile.TemporaryDirectory() as data:
            manager, meta, directory, entry = self.ready_python_environment(data)
            lstat, realpath = os.lstat, os.path.realpath
            executable = realpath(sys.executable)

            def inspect(path, **kwargs):
                if isinstance(path, (str, os.PathLike)) and Path(path) == entry:
                    return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_nlink=1)
                return lstat(path, **kwargs)

            def resolve(path):
                return executable if isinstance(path, (str, os.PathLike)) and Path(path) == entry else realpath(path)

            with patch("os.lstat", side_effect=inspect), \
                    patch("plugin_environment.os.path.realpath", side_effect=resolve):
                self.assertTrue(manager.ready(meta))

            entry.unlink()
            marker = directory / "ready.json"
            marker.unlink()

            def create_entry(*_):
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.touch()

            with patch("plugin_environment.require_supported_pip"), \
                    patch.object(manager, "run", side_effect=create_entry), \
                    patch.object(manager, "install_dependencies") as install, \
                    patch("os.lstat", side_effect=inspect), \
                    patch("plugin_environment.os.path.realpath", side_effect=resolve):
                manager.prepare(meta, "local")
                self.assertEqual(manager.snapshot()["sample"], "环境已就绪")
                self.assertTrue(manager.ready(meta))
                install.assert_called_once()

    def test_ready_rejects_python_symlink_to_another_target(self):
        with tempfile.TemporaryDirectory() as data:
            manager, meta, directory, entry = self.ready_python_environment(data)
            lstat, realpath = os.lstat, os.path.realpath
            other = Path(data) / "other-python"
            other.touch()

            def inspect(path, **kwargs):
                if isinstance(path, (str, os.PathLike)) and Path(path) == entry:
                    return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_nlink=1)
                return lstat(path, **kwargs)

            def resolve(path):
                return str(other) if isinstance(path, (str, os.PathLike)) and Path(path) == entry else realpath(path)

            with patch("os.lstat", side_effect=inspect), \
                    patch("plugin_environment.os.path.realpath", side_effect=resolve):
                self.assertFalse(manager.ready(meta))

            entry.unlink()
            (directory / "ready.json").unlink()

            def create_entry(*_):
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.touch()

            with patch("plugin_environment.require_supported_pip"), \
                    patch.object(manager, "run", side_effect=create_entry), \
                    patch.object(manager, "install_dependencies") as install, \
                    patch("os.lstat", side_effect=inspect), \
                    patch("plugin_environment.os.path.realpath", side_effect=resolve), \
                    self.assertRaisesRegex(EnvironmentError, "插件 Python 入口无效"):
                manager.prepare(meta, "local")
            install.assert_not_called()

    def test_python_entry_rejects_invalid_path_components(self):
        with tempfile.TemporaryDirectory() as data:
            _, _, directory, entry = self.ready_python_environment(data)
            invalid = [
                directory / "python" / "bin" / ".." / "python",
                directory / "python" / "bin" / "python\0",
            ]
            if os.name == "nt":
                invalid.extend(entry.parent / name for name in ("CON", "python:stream", "python.", "python "))
            for path in invalid:
                with self.subTest(path=path):
                    self.assertFalse(_python_entry_ready(directory, path))

    def test_prepare_and_remove_reject_redirected_environment_ancestor(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = EnvironmentManager(root, None, InstallationTasks())
            meta = dict(id="sample", version="1.0.0", sha256="a" * 64, runtime={"python": ["example"]})
            outside = root / "other"
            protected = outside / "sample" / manager.directory(meta).name
            protected.mkdir(parents=True)
            marker = protected / "keep"
            marker.touch()
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(manager.root))
            else:
                manager.root.symlink_to(outside, target_is_directory=True)
            with patch("plugin_environment.require_supported_pip", side_effect=EnvironmentError("fixture")), \
                    self.assertRaises(EnvironmentError):
                manager.prepare(meta, "local")
            self.assertTrue(marker.exists())
            with self.assertRaises(EnvironmentError):
                manager.remove("sample")
            self.assertTrue(marker.exists())

    def test_failure_cleanup_rechecks_swapped_parent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = EnvironmentManager(root, None, InstallationTasks())
            meta = dict(id="sample", version="1.0.0", sha256="a" * 64, runtime={"python": ["example"]})
            directory = manager.directory(meta)
            outside = root / "other"
            protected = outside / directory.name
            protected.mkdir(parents=True)

            def swap():
                directory.parent.rename(root / "original")
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(outside), str(directory.parent))
                else:
                    directory.parent.symlink_to(outside, target_is_directory=True)
                raise EnvironmentError("fixture")

            with patch("plugin_environment.require_supported_pip", side_effect=swap), \
                    self.assertRaises(EnvironmentError):
                manager.prepare(meta, "local")
            self.assertTrue(protected.is_dir())

    def test_corrupt_dependency_row_is_retained(self):
        with tempfile.TemporaryDirectory() as data:
            app = create_app(data, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            self.addCleanup(hub.close)
            manager = app.extensions["dock_manager"]
            manager.set_value("dependencies", ["synthetic corrupt value"])
            client = app.test_client()
            result = client.get("/api/dependencies", headers=plugin_headers(client)).json
            self.assertTrue(result["warning"])
            self.assertEqual(result["settings"]["python"]["source"], "official")
            self.assertEqual(manager.get_value("dependencies"), ["synthetic corrupt value"])

    def test_custom_probe_rejects_special_dns_answers_before_network(self):
        with tempfile.TemporaryDirectory() as data:
            remote = Mock(return_value=httpx.Response(200))
            app = create_app(data, ROOT / "catalog", transport=httpx.MockTransport(remote),
                             background=False, bootstrap=False)
            self.addCleanup(app.extensions["taskdock"].close)
            client = app.test_client()
            headers = plugin_headers(client)
            spec = dict(source="custom", custom="https://mirror.example/simple/", fallback=False)
            for value, family in (("127.0.0.1", socket.AF_INET), ("169.254.169.254", socket.AF_INET),
                                  ("::ffff:127.0.0.1", socket.AF_INET6), ("fe80::1", socket.AF_INET6),
                                  ("224.0.0.1", socket.AF_INET), ("::", socket.AF_INET6)):
                address = (value, 443) if family == socket.AF_INET else (value, 443, 0, 0)
                dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 443)),
                       (family, socket.SOCK_STREAM, 6, "", address)]
                with self.subTest(address=value), patch("dependency_sources.socket.getaddrinfo", return_value=dns):
                    response = client.post("/api/dependencies/check", headers=headers,
                                           json={"kind": "python", "settings": spec})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("不支持的地址", response.json["error"])
            remote.assert_not_called()

    def test_custom_probe_pins_lan_address_and_keeps_tls_hostname(self):
        address = ("192.168.1.10", 443)
        dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)]
        sock, tls, connection = MagicMock(), Mock(), MagicMock()
        sock.__enter__.return_value = sock
        connection.getresponse.return_value.__enter__.return_value.status = 302
        with patch("dependency_sources.socket.getaddrinfo", return_value=dns) as resolve, \
                patch("dependency_sources.socket.socket", return_value=sock), \
                patch("dependency_sources.ssl.create_default_context", return_value=tls), \
                patch("dependency_sources.http.client.HTTPSConnection", return_value=connection) as https:
            self.assertEqual(probe_custom_mirror("https://mirror.example/simple/pip/"), 302)
        resolve.assert_called_once_with("mirror.example", 443, type=socket.SOCK_STREAM)
        sock.connect.assert_called_once_with(address)
        tls.wrap_socket.assert_called_once_with(sock, server_hostname="mirror.example")
        self.assertEqual(https.call_args.args[0], "mirror.example")
        connection.request.assert_called_once_with("GET", "/simple/pip/", headers={"Connection": "close"})
        connection.close.assert_called_once()

    def test_registry_validation(self):
        for address in ["http://example.com/simple", "https://user:secret@example.com/",
                        "https://example.com/?token=x", "https://example.com/#secret",
                        "https://example.com:9000/", "https://example.com/\n"]:
            value = defaults()
            value["python"].update(source="custom", custom=address)
            # Leading/trailing whitespace is intentionally normalized.
            if address.endswith("\n"):
                self.assertEqual(validate(value)["python"]["custom"], address.strip())
            else:
                with self.subTest(address=address), self.assertRaises(ValueError):
                    validate(value)
        value = defaults()
        value["python"].update(source="custom", custom="https://mirror.example/simple/")
        self.assertEqual(registry("python", validate(value)["python"]), "https://mirror.example/simple/")
        with self.assertRaises(ValueError):
            validate({"python": value["python"]})

    def test_settings_roundtrip_probe_and_invalid_save_preserves_settings(self):
        requests = []
        def remote(request):
            requests.append(str(request.url))
            return httpx.Response(200, text="package index")
        with tempfile.TemporaryDirectory() as data:
            app = create_app(data, ROOT / "catalog", transport=httpx.MockTransport(remote), background=False, bootstrap=False)
            hub = app.extensions["taskdock"]
            try:
                client = app.test_client()
                headers = plugin_headers(client)
                self.assertEqual(client.get("/api/dependencies").status_code, 403)
                value = defaults()
                value["python"]["source"] = "tsinghua"
                value["npm"]["source"] = "npmmirror"
                self.assertEqual(client.post("/api/dependencies", headers=headers, json=value).status_code, 200)
                self.assertEqual(client.get("/api/dependencies", headers=headers).json["settings"], value)
                self.assertEqual(client.post("/api/dependencies", headers=headers, json={}).status_code, 400)
                self.assertEqual(hub.manager.dependency_settings(), value)
                self.assertEqual(client.post("/api/dependencies/check", headers=headers,
                                            json={"kind": "python", "settings": value["python"]}).status_code, 200)
                self.assertIn("pypi.tuna.tsinghua.edu.cn/simple/pip/", requests[0])
                self.assertEqual(client.post("/api/dependencies/check", headers=headers, json={"kind": {}}).status_code, 400)
            finally:
                hub.close()

    def test_fallback_commands_do_not_mix_sources_and_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as data:
            environment = EnvironmentManager(data, None, InstallationTasks())
            settings = defaults()
            settings["python"]["source"] = "tsinghua"
            with patch.object(environment, "run", side_effect=[EnvironmentError("failed"), None]) as run:
                environment.install_dependencies("python", ["pip", "install", "example==1.0.0"], Path(data), "sample", settings)
                commands = [call.args[0] for call in run.call_args_list]
                self.assertEqual(commands[0][-1], registry("python", settings["python"]))
                self.assertEqual(commands[1][-1], registry("python", defaults()["python"]))
                self.assertNotIn("--extra-index-url", str(commands))
            settings["python"]["fallback"] = False
            with patch.object(environment, "run", side_effect=EnvironmentError("failed")) as run:
                with self.assertRaises(EnvironmentError):
                    environment.install_dependencies("python", ["pip"], Path(data), "sample", settings)
                self.assertEqual(run.call_count, 1)

    def test_npm_fallback_discards_partial_lock_and_cancel_does_not_retry(self):
        with tempfile.TemporaryDirectory() as data:
            directory = Path(data)
            (directory / "node_modules").mkdir()
            (directory / "package-lock.json").touch()
            tasks = InstallationTasks()
            environment = EnvironmentManager(data, None, tasks)
            settings = defaults()
            settings["npm"]["source"] = "npmmirror"
            with patch.object(environment, "run", side_effect=[EnvironmentError("failed"), None]) as run:
                environment.install_dependencies("npm", ["npm", "install", "--ignore-scripts"], directory, "sample", settings)
                self.assertFalse((directory / "package-lock.json").exists())
                self.assertFalse((directory / "node_modules").exists())
                self.assertTrue(run.call_args.args[0][-1].startswith("--registry=https://registry.npmjs.org"))
            with patch.object(environment, "run", side_effect=ValueError("安装已取消")) as run:
                with self.assertRaisesRegex(ValueError, "取消"):
                    environment.install_dependencies("npm", ["npm"], directory, "sample", settings)
                self.assertEqual(run.call_count, 1)

    def test_python_installer_requires_a_supported_framework_pip(self):
        for installed in [None, "24.0", "26.1.9", "26.2rc1", "27.0", "invalid"]:
            with self.subTest(installed=installed), patch("plugin_environment.Distribution.discover",
                    return_value=iter(()) if installed is None else iter((Mock(version=installed),))):
                with self.assertRaisesRegex(EnvironmentError, "框架 Python 需要 pip"):
                    require_supported_pip()
        for installed in ["26.2", "26.2.1", "26.3.post1+local"]:
            with self.subTest(installed=installed), patch("plugin_environment.Distribution.discover",
                    return_value=iter((Mock(version=installed),))):
                require_supported_pip()

    def test_unsupported_pip_prevents_new_install_but_keeps_ready_environment(self):
        with tempfile.TemporaryDirectory() as data:
            environment = EnvironmentManager(data, None, InstallationTasks())
            meta = dict(id="sample", version="1.0.0", sha256="a" * 64, runtime={"python": ["example==1.0.0"]})
            directory = environment.directory(meta)
            with patch("plugin_environment.Distribution.discover",
                       side_effect=lambda **_: iter((Mock(version="24.0"),))) as discover, \
                    patch.object(environment, "run") as run:
                with self.assertRaisesRegex(EnvironmentError, "请重新构建镜像"):
                    environment.prepare(meta, "local")
                self.assertFalse(directory.exists())
                self.assertEqual(environment.snapshot()["sample"], "环境准备失败")
                python = environment.python(directory)
                python.parent.mkdir(parents=True)
                python.touch()
                (directory / "ready.json").write_text(json.dumps(environment.signature(meta)), encoding="ascii")
                environment.prepare(meta, "local")
                self.assertTrue(environment.ready(meta))
                self.assertTrue(python.is_file())
                discover.assert_called_once()
                run.assert_not_called()

    def test_framework_pip_installs_a_local_wheel_without_seeding_plugin_pip(self):
        try:
            require_supported_pip()
        except EnvironmentError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory(prefix="taskdock dependency ") as data:
            root = Path(data)
            wheel = root / "taskdock_fixture-1.0.0-py3-none-any.whl"
            info = "taskdock_fixture-1.0.0.dist-info"
            files = {
                "taskdock_fixture.py": "value = 42\n",
                f"{info}/METADATA": "Metadata-Version: 2.1\nName: taskdock-fixture\nVersion: 1.0.0\n",
                f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            }
            with ZipFile(wheel, "w") as archive:
                for name, value in files.items():
                    archive.writestr(name, value)
                archive.writestr(f"{info}/RECORD", "".join(f"{name},,\n" for name in (*files, f"{info}/RECORD")))
            environment = EnvironmentManager(root, None, InstallationTasks())
            meta = dict(id="sample", version="1.0.0", sha256="b" * 64, runtime={"python": ["taskdock-fixture==1.0.0"]})
            run = environment.run

            def offline(command, directory, name):
                if "venv" in command and os.name == "posix":
                    self.assertIn("--copies", command)
                if "pip" in command:
                    constraint = Path(command[command.index("--constraint") + 1])
                    self.assertEqual(constraint.read_text(encoding="ascii"), PIP_REQUIREMENT + "\n")
                    command = [*command, "--no-index", "--find-links", str(root)]
                run(command, directory, name)

            with patch.object(environment, "run", side_effect=offline):
                environment.prepare(meta, "local")
            directory = environment.directory(meta)
            self.assertTrue(environment.ready(meta))
            self.assertFalse((directory / "python-constraints.txt").exists())
            result = subprocess.run(
                [str(environment.python(directory)), "-I", "-c",
                 "from importlib.util import find_spec; import taskdock_fixture; "
                 "assert find_spec('pip') is None; print(taskdock_fixture.value)"],
                capture_output=True, text=True, check=True, timeout=10,
            )
            self.assertEqual(result.stdout.strip(), "42")

    def test_docker_copy_inputs_are_not_excluded(self):
        ignores = (ROOT / ".dockerignore").read_text().splitlines()
        for filename in ("Dockerfile", "Dockerfile.upgrade"):
            with self.subTest(filename=filename):
                inputs = {name for line in (ROOT / filename).read_text().splitlines()
                          if line.startswith("COPY ") and not line.startswith("COPY --from")
                          for name in line.split()[1:-1]}
                self.assertIn("status_mcp.py", inputs)
                for name in inputs:
                    self.assertTrue((ROOT / name).exists(), name)
                    self.assertIn("!" + name, ignores, name)
