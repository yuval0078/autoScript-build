import json
import unittest
import base64
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import autoscript_launcher
from component_installation import BundleFetcher, CATALOG_FILENAME, install_bundled_components
from component_update_manager import CatalogExpiredError, DownloadVerificationError, SignatureVerificationError, FetchResponse
from component_versions import COMPONENT_NAMES
from tests import test_component_updates as fixtures
from scripts.create_complete_setup import create_complete_setup


class CompleteInstallationTests(unittest.TestCase):
    setUp = fixtures.ComponentUpdateManagerTests.setUp
    tearDown = fixtures.ComponentUpdateManagerTests.tearDown
    manager = fixtures.ComponentUpdateManagerTests.manager

    def bundle(self, *, sequence=1, versions=None, archive_overrides=None):
        raw, signature, payload, archives = fixtures.catalog_fixture(
            self.private_key, sequence=sequence, versions=versions, archive_overrides=archive_overrides
        )
        directory = self.root / f"bundle-{sequence}"
        directory.mkdir()
        (directory / CATALOG_FILENAME).write_bytes(raw)
        (directory / f"{CATALOG_FILENAME}.sig").write_bytes(signature)
        for name, definition in payload["components"].items():
            (directory / definition["url"].rsplit("/", 1)[-1]).write_bytes(archives[name])
        return directory

    def test_fresh_install_includes_analyzer_runner_and_interface_without_network(self):
        directory = self.bundle()
        manager = self.manager()
        original_fetcher = manager.fetcher
        progress = []
        installed = install_bundled_components(
            directory, manager=manager, online_fallback=False,
            progress=lambda name, value: progress.append((name, value)),
        )
        self.assertEqual({entry.name for entry in installed}, set(COMPONENT_NAMES))
        for name in COMPONENT_NAMES:
            entry = manager.get_installed_component(name)
            self.assertTrue((manager.root / entry.relative_path / entry.entrypoint).is_file())
        self.assertEqual(self.fetcher.calls, [])
        self.assertIs(manager.fetcher, original_fetcher)
        self.assertEqual(progress[-1], ("analyzer", 100))
        self.assertEqual([value for _, value in progress], sorted(value for _, value in progress))

    def test_partial_install_only_adds_missing_components_and_preserves_data(self):
        directory = self.bundle()
        manager = self.manager(fetcher=BundleFetcher(directory))
        catalog = manager.load_catalog()
        interface = manager.install_component(catalog, "interface")
        user_file = self.root / "existing-analysis.json"
        user_file.write_text("research annotations", encoding="utf-8")
        installed = install_bundled_components(directory, manager=manager, online_fallback=False)
        self.assertEqual({entry.name for entry in installed}, {"builder", "runner", "analyzer"})
        self.assertEqual(manager.get_installed_component("interface"), interface)
        self.assertEqual(user_file.read_text(encoding="utf-8"), "research annotations")

    def test_installed_application_still_launches_after_setup_catalog_expires(self):
        directory = self.bundle()
        manager = self.manager()
        install_bundled_components(directory, manager=manager, online_fallback=False)
        manager.clock = lambda: datetime(2028, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(install_bundled_components(directory, manager=manager, online_fallback=False), [])

    def test_expired_catalog_cannot_authorize_a_fresh_offline_install(self):
        directory = self.bundle()
        manager = self.manager(clock=lambda: datetime(2028, 1, 1, tzinfo=timezone.utc))
        with self.assertRaises(CatalogExpiredError):
            install_bundled_components(directory, manager=manager, online_fallback=False)
        self.assertEqual(manager.installed_registry()["components"], {})

    def test_invalid_signature_cannot_install_bundled_executables(self):
        directory = self.bundle()
        path = directory / CATALOG_FILENAME
        payload = json.loads(path.read_bytes())
        payload["sequence"] = 999
        path.write_text(json.dumps(payload), encoding="utf-8")
        manager = self.manager()
        with self.assertRaises(SignatureVerificationError):
            install_bundled_components(directory, manager=manager, online_fallback=False)
        self.assertEqual(manager.installed_registry()["components"], {})

    def test_corrupt_analyzer_is_rejected_and_installation_can_resume(self):
        directory = self.bundle()
        analyzer = directory / "analyzer-0.0.zip"
        content = analyzer.read_bytes()
        analyzer.write_bytes(b"x" * len(content))
        manager = self.manager()
        with self.assertRaises(DownloadVerificationError):
            install_bundled_components(directory, manager=manager, online_fallback=False)
        self.assertIsNone(manager.get_installed_component("analyzer"))
        analyzer.write_bytes(content)
        installed = install_bundled_components(directory, manager=manager, online_fallback=False)
        # Local corruption is now rejected in preflight before any activation.
        self.assertEqual({entry.name for entry in installed}, set(COMPONENT_NAMES))

    def test_older_bundle_uses_new_signed_catalog_without_bypassing_rollback_protection(self):
        old_bundle = self.bundle(sequence=1)
        current_bundle = self.bundle(sequence=2)
        manager = self.manager(fetcher=BundleFetcher(current_bundle))
        current = manager.load_catalog()
        manager.install_component(current, "interface")
        network = fixtures.FakeFetcher()
        network.add(fixtures.CATALOG_URL, FetchResponse(200, {}, (current_bundle / CATALOG_FILENAME).read_bytes()))
        network.add(fixtures.SIGNATURE_URL, FetchResponse(200, {}, (current_bundle / f"{CATALOG_FILENAME}.sig").read_bytes()))
        for definition in current.components.values():
            path = current_bundle / definition.url.rsplit("/", 1)[-1]
            network.add(definition.url, FetchResponse(200, {}, path.read_bytes()))
        with patch("component_installation.HTTPSFetcher", return_value=network):
            installed = install_bundled_components(old_bundle, manager=manager)
        self.assertEqual({entry.name for entry in installed}, {"builder", "runner", "analyzer"})
        self.assertEqual(manager.installed_registry()["highest_catalog_sequence"], 2)

    def test_setup_archive_contains_every_signed_component_and_its_metadata(self):
        directory = self.bundle()
        launcher = self.root / "launcher"
        launcher.mkdir()
        (launcher / "AutoScriptLauncher.exe").write_bytes(b"test launcher")
        trust = self.root / "trust.json"
        trust.write_text(json.dumps({
            "schema_version": 1, "algorithm": "ed25519", "threshold": 1,
            "keys": {"release-key": {"algorithm": "ed25519", "public_key": base64.b64encode(self.public_key).decode()}},
        }), encoding="utf-8")
        output = self.root / "setup.zip"
        create_complete_setup(launcher_directory=launcher, payload_directory=directory,
                              output=output, trust_path=trust)
        with zipfile.ZipFile(output) as archive:
            for name in COMPONENT_NAMES:
                self.assertIn(f"installation/{name}-0.0.zip", archive.namelist())
            self.assertIn(f"installation/{CATALOG_FILENAME}.sig", archive.namelist())
            self.assertIn("AutoScriptLauncher.exe", archive.namelist())
        self.assertTrue(output.with_suffix(".zip.sha256").is_file())
        (directory / "analyzer-0.0.zip").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum/size"):
            create_complete_setup(launcher_directory=launcher, payload_directory=directory,
                                  output=self.root / "invalid.zip", trust_path=trust)
        self.assertFalse((self.root / "invalid.zip").exists())

    def test_launcher_installs_before_starting_managed_interface(self):
        directory = self.bundle()
        directory.rename(self.root / "installation")
        manager = self.manager()

        def install(directory, manager):
            install_bundled_components(directory, manager=manager, online_fallback=False)

        def launch(arguments, *, manager):
            self.assertIsNotNone(manager.get_installed_component("analyzer"))
            self.assertIsNotNone(manager.get_installed_component("runner"))
            self.assertEqual(arguments, ["--example"])
            return 0

        with (
            patch("autoscript_launcher.sys.executable", str(self.root / "AutoScriptLauncher.exe")),
            patch("autoscript_launcher.sys.frozen", True, create=True),
            patch("autoscript_launcher.create_update_manager", return_value=manager),
            patch("autoscript_launcher._install_complete_distribution", side_effect=install) as setup,
            patch("autoscript_launcher.launch_interface", side_effect=launch),
        ):
            self.assertEqual(autoscript_launcher.main(["--example"]), 0)
            setup.assert_called_once()
            setup.reset_mock()
            self.assertEqual(autoscript_launcher.main(["--example"]), 0)
            setup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
