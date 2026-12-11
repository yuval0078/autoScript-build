"""Stable bootstrap that launches the active Main Interface component."""

from __future__ import annotations

import subprocess
import sys
import argparse
import json
from pathlib import Path

from component_runtime import component_launch_command, create_update_manager
from component_installation import install_bundled_components
from component_versions import COMPONENT_NAMES
from installation_errors import describe_installation_error, record_failure, show_installation_failure
from installation_diagnostics import build_diagnostic_report, render_diagnostic_report


def launch_interface(arguments=None, *, manager=None):
    command = component_launch_command(
        "interface",
        arguments or [],
        source_script="main_interface.py",
        legacy_executable="AutoScriptInterface.exe",
        manager=manager,
    )
    if command is None:
        raise FileNotFoundError(
            "The AutoScript Interface is not installed. Reinstall the AutoScript bootstrap."
        )
    exit_code = subprocess.call(command)
    if exit_code != 0:
        raise RuntimeError(f"The AutoScript Interface exited unexpectedly with code {exit_code}.")
    return exit_code


def diagnostic_self_test_failure():
    """An explicit diagnostic probe; never executed during normal installation."""
    try:
        raise KeyError("Diagnostic self-test: nested unexpected failure")
    except KeyError as error:
        raise RuntimeError("Diagnostic self-test: unexpected installer exception") from error


def _install_complete_distribution(directory, manager):
    from qt_bootstrap import ensure_qt_platform_plugin_path

    ensure_qt_platform_plugin_path()
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication, QProgressDialog

    app = QApplication.instance() or QApplication(sys.argv[:1])
    dialog = QProgressDialog("Preparing AutoScript components…", None, 0, 100)
    dialog.setWindowTitle("AutoScript Setup")
    dialog.setWindowModality(Qt.ApplicationModal)
    dialog.setMinimumDuration(0)
    dialog.setValue(0)
    dialog.show()
    app.processEvents()

    def progress(component, value):
        dialog.setLabelText(f"Installing {component.title()}…")
        dialog.setValue(value)
        app.processEvents()

    try:
        install_bundled_components(directory, manager=manager, progress=progress)
    finally:
        dialog.close()


def main(arguments=None):
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    diagnostic_report = None
    show_error_dialog = False
    test_copy = False
    manager = None
    target = None
    phase = "initializing installation store"
    try:
        if arguments[:1] in (["--install-bundle"], ["--diagnostic-self-test"]):
            parser = argparse.ArgumentParser()
            mode = parser.add_mutually_exclusive_group(required=True)
            mode.add_argument("--install-bundle", type=Path)
            mode.add_argument("--diagnostic-self-test", action="store_true")
            parser.add_argument("--root", required=True, type=Path)
            parser.add_argument("--report", required=True, type=Path)
            parser.add_argument("--space-limit-bytes", type=int, help="Diagnostic cap on actual free space; never increases it")
            parser.add_argument("--show-error-dialog", action="store_true", help="Display the same copyable support dialog after saving a diagnostic failure")
            parser.add_argument("--copy-details-self-test", action="store_true", help="Explicit self-test of the real diagnostic window and clipboard; requires --diagnostic-self-test")
            args = parser.parse_args(arguments)
            diagnostic_report = args.report
            show_error_dialog = args.show_error_dialog
            test_copy = args.copy_details_self_test
            if test_copy and not args.diagnostic_self_test:
                raise ValueError("--copy-details-self-test requires --diagnostic-self-test")
            show_error_dialog = show_error_dialog or test_copy
            target = args.root
            manager = create_update_manager(root=args.root)
            manager.space_limit_bytes = args.space_limit_bytes
            if args.diagnostic_self_test:
                phase = "running diagnostic self-test"
                diagnostic_self_test_failure()
            phase = "installing or repairing components"
            install_bundled_components(args.install_bundle, manager=manager, online_fallback=False)
            phase = "writing diagnostic success report"
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps({
                "status": "ok", "components": {
                    name: entry["version"]
                    for name, entry in manager.installed_registry()["components"].items()
                },
            }, indent=2), encoding="utf-8")
            return 0
        manager = create_update_manager()
        target = manager.root
        phase = "checking installation payload"
        distribution = Path(sys.executable).resolve().parent / "installation"
        if (
            getattr(sys, "frozen", False)
            and distribution.is_dir()
        ):
            phase = "installing or repairing components"
            _install_complete_distribution(distribution, manager)
        elif (
            getattr(sys, "frozen", False)
            and manager.get_installed_component("interface") is None
            and not (Path(sys.executable).resolve().parent / "AutoScriptInterface.exe").is_file()
        ):
            raise FileNotFoundError(
                "The installation payload is missing beside AutoScriptLauncher.exe. "
                "Extract ALL files from the complete setup ZIP into one local folder, then run the launcher there."
            )
        phase = "launching the AutoScript Interface"
        return launch_interface(arguments, manager=manager)
    except Exception as exc:
        report = build_diagnostic_report(exc, manager=manager, phase=phase, target=target)
        details = render_diagnostic_report(report)
        message = report["summary"] + f"\n\nReport ID: {report['report_id']}"
        directory = manager.root / "diagnostics" if manager is not None else None
        log = record_failure(details, directory=directory, report_id=report["report_id"])
        if log is not None:
            message += f"\n\nError details were saved to: {log}"
        diagnostic_data = {
            "status": "error", "error": message,
            "diagnostics": report, "diagnostic_text": details,
            "log_path": str(log) if log is not None else None,
        }
        if diagnostic_report is not None:
            try:
                diagnostic_report.parent.mkdir(parents=True, exist_ok=True)
                diagnostic_report.write_text(json.dumps(diagnostic_data, indent=2), encoding="utf-8")
                print(details, file=sys.stderr)
                if not show_error_dialog:
                    return 2
            except OSError as report_error:
                message += f"\nThe diagnostic report could not be saved: {report_error}"
                details += f"\nThe diagnostic report could not be saved: {report_error}"
        dialog_result = show_installation_failure(message, details=details, test_copy=test_copy)
        if test_copy and diagnostic_report is not None:
            try:
                diagnostic_data["dialog_self_test"] = dialog_result
                diagnostic_report.write_text(json.dumps(diagnostic_data, indent=2), encoding="utf-8")
            except OSError:
                pass
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
