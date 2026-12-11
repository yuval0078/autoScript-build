import errno
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import autoscript_launcher
from installation_diagnostics import build_diagnostic_report, redact_diagnostic_text, render_diagnostic_report
from installation_errors import record_failure, show_installation_failure
from installation_failure_dialog import copy_text_to_clipboard


class InstallationDiagnosticsTests(unittest.TestCase):
    def unexpected_error(self):
        private_local = "LOCAL_VALUE_MUST_NOT_BE_INCLUDED"
        try:
            try:
                raise KeyError("unrecognized result")
            except KeyError as inner:
                error = RuntimeError("unexpected installer failure")
                error.add_note("Component: analyzer. Failed while extracting files.")
                raise error from inner
        except RuntimeError as error:
            return error

    def test_unexpected_error_includes_chained_stack_and_phase_without_locals_or_source_lines(self):
        report = build_diagnostic_report(self.unexpected_error(), phase="installing components")
        text = render_diagnostic_report(report)
        self.assertRegex(report["report_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(report["phase"], "installing components")
        self.assertEqual(report["exception"]["type"], "builtins.RuntimeError")
        self.assertEqual(report["exception"]["cause"]["type"], "builtins.KeyError")
        self.assertTrue(report["exception"]["frames"])
        self.assertIn("unexpected_error", text)
        self.assertIn("Component: analyzer", text)
        self.assertIn("Traceback", text)
        self.assertNotIn("LOCAL_VALUE_MUST_NOT_BE_INCLUDED", text)
        self.assertNotIn('raise KeyError(', text)

    def test_collects_versions_and_disk_but_not_arbitrary_registry_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = SimpleNamespace(root=Path(temporary), space_limit_bytes=None,
                installed_registry=lambda: {"highest_catalog_sequence": 32, "secret": "do-not-copy-this",
                    "components": {"analyzer": {"version": "0.8", "sha256": "a" * 64,
                                                   "catalog_sequence": 32, "research_data": "excluded"}}})
            report = build_diagnostic_report(self.unexpected_error(), manager=manager)
            self.assertEqual(report["installation"]["components"]["analyzer"]["version"], "0.8")
            self.assertGreaterEqual(report["installation"]["disk"]["free_bytes"], 0)
            self.assertNotIn("do-not-copy-this", render_diagnostic_report(report))
            self.assertNotIn("research_data", render_diagnostic_report(report))

    def test_diagnostic_collection_failures_do_not_replace_original_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = SimpleNamespace(root=Path(temporary), space_limit_bytes=None,
                                      installed_registry=MagicMock(side_effect=OSError("unreadable registry")))
            with patch("installation_diagnostics.shutil.disk_usage", side_effect=OSError("disk query blocked")):
                report = build_diagnostic_report(self.unexpected_error(), manager=manager)
            self.assertIn("unexpected installer failure", report["traceback"])
            self.assertTrue(any("unreadable registry" in warning for warning in report["collection_warnings"]))
            self.assertTrue(any("disk query blocked" in warning for warning in report["collection_warnings"]))

    def test_unprintable_exception_still_generates_diagnostics(self):
        class BrokenException(Exception):
            def __str__(self):
                raise RuntimeError("broken formatter")
        report = build_diagnostic_report(BrokenException())
        self.assertIn("BrokenException", render_diagnostic_report(report))
        self.assertIn("could not be formatted", report["traceback"])

    def test_common_credential_patterns_and_profile_paths_are_redacted(self):
        content = (
            'Authorization: Bearer abcDEf123456.abcdef123456\n'
            'password="a secret phrase" token=exampleToken1234 api_key=exampleApiKey1234\n'
            'sk-proj-abcdefghijklmnopqrstuvwxyz0123456789\n'
            'https://example.invalid?X-Amz-Signature=exampleSignature1234&ok=1\n'
            'C:\\Users\\Example\\AppData\\Local\\AutoScript\\state'
        )
        with patch.dict("os.environ", {"USERPROFILE": "C:\\Users\\Example", "LOCALAPPDATA": "C:\\Users\\Example\\AppData\\Local"}):
            clean = redact_diagnostic_text(content)
        for value in ("abcDEf123456", "a secret phrase", "exampleToken1234", "exampleApiKey1234", "abcdefghijklmnopqrstuvwxyz", "exampleSignature1234", "Users\\Example"):
            self.assertNotIn(value, clean)
        self.assertIn("[REDACTED]", clean)
        self.assertIn("%LOCALAPPDATA%", clean)

    def test_detailed_reports_are_saved_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = build_diagnostic_report(self.unexpected_error())
            second = build_diagnostic_report(ValueError("different failure"))
            one = record_failure(render_diagnostic_report(first), directory=temporary, report_id=first["report_id"])
            two = record_failure(render_diagnostic_report(second), directory=temporary, report_id=second["report_id"])
            self.assertNotEqual(one, two)
            self.assertIn(first["report_id"], one.read_text(encoding="utf-8"))
            self.assertIn("Traceback", one.read_text(encoding="utf-8"))

    def test_unexpected_failure_has_detailed_json_and_copyable_gui_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "unexpected.json"
            with patch("autoscript_launcher.record_failure", return_value=None), patch("autoscript_launcher.show_installation_failure") as show:
                status = autoscript_launcher.main(["--diagnostic-self-test", "--root", temporary,
                                                  "--report", str(output), "--show-error-dialog"])
            self.assertEqual(status, 2)
            data = json.loads(output.read_text(encoding="utf-8"))
            self.assertIn("diagnostics", data)
            self.assertIn("diagnostic_self_test_failure", data["diagnostic_text"])
            self.assertIn("KeyError", data["diagnostic_text"])
            show.assert_called_once()
            self.assertEqual(show.call_args.kwargs["details"], data["diagnostic_text"])
            self.assertIn(data["diagnostics"]["report_id"], show.call_args.args[0])

    def test_no_writable_disk_keeps_full_report_in_gui_memory(self):
        with patch("autoscript_launcher.create_update_manager", side_effect=OSError(errno.ENOSPC, "full disk")), \
             patch("autoscript_launcher.record_failure", return_value=None), \
             patch("autoscript_launcher.show_installation_failure") as show:
            self.assertEqual(autoscript_launcher.main([]), 2)
        self.assertIn("full disk", show.call_args.kwargs["details"])
        self.assertIn("Traceback", show.call_args.kwargs["details"])

    def test_abnormal_interface_exit_becomes_a_reportable_exception(self):
        with patch("autoscript_launcher.component_launch_command", return_value=["Interface.exe"]), \
             patch("autoscript_launcher.subprocess.call", return_value=17):
            with self.assertRaisesRegex(RuntimeError, "code 17"):
                autoscript_launcher.launch_interface()

    def test_clipboard_failure_releases_memory_and_does_not_claim_success(self):
        user, kernel = MagicMock(), MagicMock()
        user.OpenClipboard.return_value = 1
        user.EmptyClipboard.return_value = 0
        kernel.GlobalAlloc.return_value = 123
        kernel.GlobalLock.return_value = 456
        with patch("installation_failure_dialog.ctypes.windll.user32", user), \
             patch("installation_failure_dialog.ctypes.windll.kernel32", kernel), \
             patch("installation_failure_dialog.ctypes.memmove"):
            with self.assertRaisesRegex(OSError, "could not copy"):
                copy_text_to_clipboard("diagnostic report")
        kernel.GlobalFree.assert_called_once_with(123)
        user.CloseClipboard.assert_called_once()

    def test_native_fallback_retains_detailed_report_and_copy_instruction(self):
        with patch("installation_failure_dialog.show_native_failure_dialog", side_effect=RuntimeError("window unavailable")), \
             patch("ctypes.windll.user32.MessageBoxW", return_value=1) as box:
            show_installation_failure("failure reason", details="full diagnostic traceback")
        self.assertIn("full diagnostic traceback", box.call_args.args[1])
        self.assertIn("Ctrl+C", box.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
