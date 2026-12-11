import errno
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import autoscript_launcher
import component_state_transaction
from component_installation import BundleFetcher, install_bundled_components
from component_update_manager import (
    CatalogExpiredError, CompatibilityError, DownloadVerificationError,
    InstallStateError, InsufficientDiskSpaceError, NetworkUnavailableError,
    SignatureVerificationError, UpdateLockError,
)
from installation_errors import describe_installation_error, record_failure
from tests import test_component_installation as complete
from tests import test_component_updates as fixtures


class InstallationResilienceTests(unittest.TestCase):
    setUp = complete.CompleteInstallationTests.setUp
    tearDown = complete.CompleteInstallationTests.tearDown
    manager = complete.CompleteInstallationTests.manager
    bundle = complete.CompleteInstallationTests.bundle

    def test_whole_setup_rejects_insufficient_space_before_installing_any_component(self):
        directory = self.bundle()
        manager = self.manager()
        manager.space_limit_bytes = 0
        with self.assertRaises(InsufficientDiskSpaceError) as raised:
            install_bundled_components(directory, manager=manager, online_fallback=False)
        self.assertEqual(manager.installed_registry()["components"], {})
        self.assertFalse(any(manager.staging_dir.iterdir()))
        message = describe_installation_error(raised.exception)
        for detail in ("Required:", "available:", str(manager.root), "Free space"):
            self.assertIn(detail, message)

    def test_space_is_checked_again_after_archive_copy_before_extraction(self):
        directory = self.bundle()
        manager = self.manager(fetcher=BundleFetcher(directory))
        catalog = manager.load_catalog()
        original = manager._download_archive

        def consume_remaining_space(*args, **kwargs):
            original(*args, **kwargs)
            manager.space_limit_bytes = 0

        with patch.object(manager, "_download_archive", side_effect=consume_remaining_space):
            with self.assertRaises(InsufficientDiskSpaceError):
                manager.install_component(catalog, "analyzer")
        self.assertIsNone(manager.get_installed_component("analyzer"))
        self.assertFalse(any(manager.staging_dir.iterdir()))

    def test_disk_full_mid_copy_or_extraction_cleans_staging_and_can_resume(self):
        for phase in ("copy", "extract"):
            with self.subTest(phase=phase):
                directory = self.bundle(sequence=1 if phase == "copy" else 2)
                manager = self.manager(root=self.root / phase, fetcher=BundleFetcher(directory))
                catalog = manager.load_catalog()

                def fail_copy(definition, destination, progress=None):
                    destination.with_suffix(".part").write_bytes(b"partial")
                    raise OSError(errno.ENOSPC, "Disk filled during archive copy")

                def fail_extract(archive, destination, progress=None):
                    destination.mkdir()
                    (destination / "partial.dll").write_bytes(b"partial")
                    raise OSError(errno.ENOSPC, "Disk filled during extraction")

                method = "_download_archive" if phase == "copy" else "_safe_extract_component"
                with patch.object(manager, method, side_effect=fail_copy if phase == "copy" else fail_extract):
                    with self.assertRaises(OSError) as raised:
                        manager.install_component(catalog, "analyzer")
                self.assertIsNone(manager.get_installed_component("analyzer"))
                self.assertFalse(any(manager.staging_dir.iterdir()))
                message = describe_installation_error(raised.exception)
                self.assertIn("ran out of free space", message)
                self.assertIn("Component: analyzer", message)
                manager.install_component(catalog, "analyzer")
                self.assertIsNone(manager.installation_problem("analyzer"))

    def test_missing_modified_or_unreadable_component_files_are_repaired(self):
        archive = fixtures.archive_bytes("Analyzer.exe", b"original-exe", component="analyzer",
                                         extra_entries=[("_analyzer/runtime.dll", b"original-dll")])
        for index, defect in enumerate(("missing-exe", "missing-dll", "same-size-corruption", "bad-pointer", "bad-inventory"), 1):
            with self.subTest(defect=defect):
                directory = self.bundle(sequence=index, archive_overrides={"analyzer": archive})
                manager = self.manager(root=self.root / defect)
                install_bundled_components(directory, manager=manager, online_fallback=False)
                entry = manager.get_installed_component("analyzer")
                component_root = manager.root / entry.relative_path
                research = manager.root / "research-annotations.json"
                research.write_text("preserve annotations", encoding="utf-8")
                if defect == "missing-exe":
                    (component_root / "Analyzer.exe").unlink()
                elif defect == "missing-dll":
                    (component_root / "_analyzer/runtime.dll").unlink()
                elif defect == "same-size-corruption":
                    (component_root / "_analyzer/runtime.dll").write_bytes(b"x" * len(b"original-dll"))
                elif defect == "bad-pointer":
                    manager.active_pointer_path("analyzer").write_text("not-json", encoding="utf-8")
                else:
                    (component_root / ".autoscript-files.json").write_text("not-json", encoding="utf-8")
                self.assertIsNotNone(manager.installation_problem("analyzer"))
                repaired = install_bundled_components(directory, manager=manager, online_fallback=False)
                self.assertEqual([item.name for item in repaired], ["analyzer"])
                self.assertIsNone(manager.installation_problem("analyzer"))
                self.assertEqual((component_root / "_analyzer/runtime.dll").read_bytes(), b"original-dll")
                self.assertEqual(research.read_text(encoding="utf-8"), "preserve annotations")

    def upgrade_fixture(self):
        first = self.bundle(sequence=1)
        second = self.bundle(sequence=2, versions={"analyzer": "0.1"})
        manager = self.manager(fetcher=BundleFetcher(first))
        manager.install_component(manager.load_catalog(), "analyzer")
        manager.fetcher = BundleFetcher(second)
        catalog = manager.load_catalog()
        return manager, catalog, second

    def test_persistent_full_disk_during_commit_restores_both_records_without_allocating(self):
        manager, catalog, directory = self.upgrade_fixture()
        pointer_before = manager.active_pointer_path("analyzer").read_bytes()
        registry_before = manager.registry_path.read_bytes()
        original_replace = component_state_transaction.os.replace
        original_write = manager._atomic_write_bytes
        disk_full = [False]

        def replace(source, destination):
            if Path(source).name == "registry.new":
                disk_full[0] = True
                raise OSError(errno.ENOSPC, "Disk filled while committing registry")
            return original_replace(source, destination)

        def write(*args, **kwargs):
            if disk_full[0]:
                raise OSError(errno.ENOSPC, "Disk remains full; no new writes allowed")
            return original_write(*args, **kwargs)

        with patch("component_state_transaction.os.replace", side_effect=replace), patch.object(manager, "_atomic_write_bytes", side_effect=write):
            with self.assertRaises(OSError):
                manager.install_component(catalog, "analyzer")
        self.assertEqual(manager.active_pointer_path("analyzer").read_bytes(), pointer_before)
        self.assertEqual(manager.registry_path.read_bytes(), registry_before)
        self.assertEqual(manager.get_installed_component("analyzer").version, "0.0")
        self.assertFalse(list(manager.state_dir.glob("transactions/*/journal.json")))
        self.assertFalse(any(manager.staging_dir.iterdir()))
        manager.install_component(catalog, "analyzer")
        self.assertEqual(manager.get_installed_component("analyzer").version, "0.1")

    def test_interrupted_commit_is_recovered_on_next_start(self):
        manager, catalog, directory = self.upgrade_fixture()
        pointer_before = manager.active_pointer_path("analyzer").read_bytes()
        registry_before = manager.registry_path.read_bytes()
        original = component_state_transaction.os.replace

        def interrupt(source, destination):
            if Path(source).name == "registry.new":
                raise KeyboardInterrupt("Simulated process termination")
            return original(source, destination)

        with patch("component_state_transaction.os.replace", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                manager.install_component(catalog, "analyzer")
        self.assertTrue(list(manager.state_dir.glob("transactions/*/journal.json")))
        recovered = self.manager(root=manager.root, fetcher=BundleFetcher(directory))
        self.assertEqual(recovered.active_pointer_path("analyzer").read_bytes(), pointer_before)
        self.assertEqual(recovered.registry_path.read_bytes(), registry_before)
        self.assertFalse(list(recovered.state_dir.glob("transactions/*/journal.json")))
        recovered.install_component(recovered.load_catalog(), "analyzer")
        self.assertIsNone(recovered.installation_problem("analyzer"))

    def test_recovery_can_resume_if_restoring_second_file_was_temporarily_blocked(self):
        manager, catalog, directory = self.upgrade_fixture()
        original = component_state_transaction.os.replace
        before = manager.registry_path.read_bytes()

        def interrupt(source, destination):
            if Path(source).name == "registry.new":
                raise KeyboardInterrupt("Simulated termination")
            return original(source, destination)

        with patch("component_state_transaction.os.replace", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                manager.install_component(catalog, "analyzer")

        def block_recovery(source, destination):
            if Path(source).name == "registry.old":
                raise PermissionError(errno.EACCES, "Recovery registry temporarily locked")
            return original(source, destination)

        with patch("component_state_transaction.os.replace", side_effect=block_recovery):
            with self.assertRaisesRegex(InstallStateError, "temporarily locked"):
                self.manager(root=manager.root, fetcher=BundleFetcher(directory))
        self.assertTrue(list(manager.state_dir.glob("transactions/*/journal.json")))
        recovered = self.manager(root=manager.root, fetcher=BundleFetcher(directory))
        self.assertEqual(recovered.get_installed_component("analyzer").version, "0.0")
        self.assertEqual(recovered.registry_path.read_bytes(), before)
        self.assertFalse(list(recovered.state_dir.glob("transactions/*/journal.json")))

    def test_failure_preparing_commit_leaves_live_records_unchanged(self):
        manager, catalog, directory = self.upgrade_fixture()
        pointer_before = manager.active_pointer_path("analyzer").read_bytes()
        registry_before = manager.registry_path.read_bytes()
        original = manager._atomic_write_bytes

        def fail(path, content):
            if Path(path).name == "registry.old":
                raise OSError(errno.ENOSPC, "Disk full preparing rollback backup")
            return original(path, content)

        with patch.object(manager, "_atomic_write_bytes", side_effect=fail):
            with self.assertRaises(OSError) as raised:
                manager.install_component(catalog, "analyzer")
        self.assertEqual(manager.active_pointer_path("analyzer").read_bytes(), pointer_before)
        self.assertEqual(manager.registry_path.read_bytes(), registry_before)
        self.assertIn("preparing rollback backup", describe_installation_error(raised.exception))
        self.assertFalse(list(manager.state_dir.glob("transactions/*/journal.json")))

    def test_permission_failure_during_repair_preserves_original_payload(self):
        directory = self.bundle()
        manager = self.manager(fetcher=BundleFetcher(directory))
        catalog = manager.load_catalog()
        entry = manager.install_component(catalog, "analyzer")
        exe = manager.root / entry.relative_path / entry.entrypoint
        exe.write_bytes(b"damaged")
        original = component_state_transaction.os.replace

        def locked(source, destination):
            if Path(source).name == "extracted":
                raise PermissionError(errno.EACCES, "Antivirus or another process locked the component")
            return original(source, destination)

        with patch("component_state_transaction.os.replace", side_effect=locked):
            with self.assertRaises(PermissionError) as raised:
                manager.install_component(catalog, "analyzer")
        self.assertEqual(exe.read_bytes(), b"damaged")
        self.assertIn("denied access", describe_installation_error(raised.exception))
        manager.install_component(catalog, "analyzer")
        self.assertIsNone(manager.installation_problem("analyzer"))

    def test_gui_failure_always_receives_the_reason(self):
        with (
            patch("autoscript_launcher.create_update_manager", side_effect=OSError(errno.ENOSPC, "no space creating installation directory")),
            patch("autoscript_launcher.record_failure", return_value=None),
            patch("autoscript_launcher.show_installation_failure") as show,
        ):
            self.assertEqual(autoscript_launcher.main([]), 2)
            show.assert_called_once()
            self.assertIn("no space creating installation directory", show.call_args.args[0])
            self.assertIn("Free space", show.call_args.args[0])

    def test_diagnostic_failure_report_contains_reason_and_recovery_action(self):
        directory = self.bundle()
        manager = self.manager()
        report = self.root / "diagnostic.json"
        with patch("autoscript_launcher.create_update_manager", return_value=manager), patch("autoscript_launcher.record_failure", return_value=None):
            code = autoscript_launcher.main(["--install-bundle", str(directory), "--root", str(manager.root),
                                              "--report", str(report), "--space-limit-bytes", "0"])
        self.assertEqual(code, 2)
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "error")
        self.assertIn("Not enough free disk space", data["error"])
        self.assertIn("Required:", data["error"])

    def test_unwritable_error_report_does_not_hide_the_original_failure(self):
        report = self.root / "error.json"
        original = Path.write_text

        def write(path, *args, **kwargs):
            if path == report:
                raise PermissionError(errno.EACCES, "report path is read-only")
            return original(path, *args, **kwargs)

        with (
            patch("autoscript_launcher.create_update_manager", side_effect=OSError(errno.ENOSPC, "original full-disk failure")),
            patch("autoscript_launcher.record_failure", return_value=None),
            patch("autoscript_launcher.show_installation_failure") as show,
            patch.object(Path, "write_text", write),
        ):
            self.assertEqual(autoscript_launcher.main(["--install-bundle", str(self.root), "--root", str(self.root), "--report", str(report)]), 2)
            self.assertIn("original full-disk failure", show.call_args.args[0])
            self.assertIn("report path is read-only", show.call_args.args[0])

    def test_unavailable_temp_directory_does_not_suppress_failure_message(self):
        with patch("installation_errors.tempfile.gettempdir", side_effect=OSError(errno.ENOSPC, "No writable temporary directory")):
            self.assertIsNone(record_failure("The original installation failure"))

    def test_failure_categories_include_specific_reasons_and_actions(self):
        cases = [
            (CatalogExpiredError("expired at a known time"), "computer date"),
            (NetworkUnavailableError("GitHub timed out"), "internet connection"),
            (SignatureVerificationError("untrusted signature"), "signed release"),
            (DownloadVerificationError("wrong SHA-256"), "Download and extract"),
            (UpdateLockError("update lock busy"), "Wait for it to finish"),
            (CompatibilityError("minimum updater 9.0"), "newer compatible"),
            (ValueError("invalid package JSON"), "invalid package JSON"),
        ]
        for error, action in cases:
            with self.subTest(error=type(error).__name__):
                message = describe_installation_error(error)
                self.assertIn(str(error), message)
                self.assertIn(action, message)


if __name__ == "__main__":
    unittest.main()
