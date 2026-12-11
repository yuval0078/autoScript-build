"""Actionable setup failures shared by GUI, diagnostics and update dialogs."""

import errno
import os
from pathlib import Path
import sys
import tempfile
import uuid
import re

from component_update_manager import (
    CatalogExpiredError, CompatibilityError, DownloadVerificationError,
    InstallStateError, InsufficientDiskSpaceError, NetworkUnavailableError,
    SignatureVerificationError, UnsafeComponentArchiveError, UpdateLockError,
)


def describe_installation_error(error):
    chain, current = [], error
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    system_error = next((item for item in chain if isinstance(item, OSError)), None)
    if isinstance(error, InsufficientDiskSpaceError):
        reason = str(error)
    elif system_error and (system_error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
                           or getattr(system_error, "winerror", None) in (39, 112, 1816)):
        reason = (
            "The disk ran out of free space during installation. Free space on the installation drive "
            "and run setup again. Components already installed successfully are preserved."
        )
    elif system_error and (isinstance(system_error, PermissionError)
                           or getattr(system_error, "winerror", None) in (5, 32, 33)):
        reason = (
            "Windows denied access to an installation file, or another program has locked it. "
            "Close all AutoScript windows and retry. Check folder permissions and security-software notifications."
        )
    elif isinstance(error, NetworkUnavailableError):
        reason = "Setup could not reach the update service. Check the internet connection and access to GitHub, then retry."
    elif isinstance(error, CatalogExpiredError):
        reason = "The signed installation catalog has expired. Check the computer date, connect to the internet or obtain a current setup package."
    elif isinstance(error, (SignatureVerificationError, DownloadVerificationError, UnsafeComponentArchiveError)):
        reason = "Setup could not verify the package. A file is damaged, incomplete or does not match the signed release. Download and extract the complete setup again."
    elif isinstance(error, UpdateLockError):
        reason = "Another AutoScript installation or update is running. Wait for it to finish, close other AutoScript processes and retry."
    elif isinstance(error, CompatibilityError):
        reason = "This component requires a newer compatible AutoScript installer. Obtain a current complete setup package."
    elif isinstance(error, InstallStateError):
        reason = "Setup could not read or repair the installation records or package files. The details below identify the affected file or recovery step."
    else:
        reason = "AutoScript installation failed. The details below identify the reason."
    details = str(error).strip() or type(error).__name__
    notes = [note for item in chain for note in getattr(item, "__notes__", [])]
    if system_error and str(system_error) not in details:
        details += f"\n{system_error}"
    return f"{reason}\n\nReason: {details}" + ("\n" + "\n".join(notes) if notes else "")


def record_failure(message, directory=None, report_id=None):
    """Best effort: a full or read-only disk must not suppress the error dialog."""
    candidates = [Path(directory)] if directory is not None else []
    try:
        candidates.append(Path(tempfile.gettempdir()) / "AutoScript")
    except OSError:
        pass
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            filename = (
                f"installation-error-{report_id}.txt"
                if report_id and re.fullmatch(r"[0-9a-f]{32}", report_id)
                else "last-installation-error.txt"
            )
            path = candidate / filename
            path.write_text(message, encoding="utf-8")
            return path
        except OSError:
            continue
    return None


def show_installation_failure(message, details=None, *, test_copy=False):
    details = message if details is None else details
    # Native Windows errors remain usable even when the Qt runtime is damaged.
    if os.name == "nt":
        try:
            from installation_failure_dialog import show_native_failure_dialog
            result = show_native_failure_dialog(message, details, test_copy=test_copy)
            if result:
                return result
        except Exception as error:
            if test_copy:
                return {"backend": "native", "copy_succeeded": False, "dialog_error": str(error)}
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, message + "\n\nPress Ctrl+C to copy this dialog.\n\n" + details,
                "AutoScript Installation Failed", 0x10,
            )
            return
        except Exception:
            pass
    try:
        from qt_bootstrap import ensure_qt_platform_plugin_path
        ensure_qt_platform_plugin_path()
        from PyQt5.QtWidgets import QApplication, QMessageBox
        app = QApplication.instance() or QApplication(sys.argv[:1])
        dialog = QMessageBox(QMessageBox.Critical, "AutoScript Installation Failed", message)
        dialog.setDetailedText(details)
        copy = dialog.addButton("Copy details", QMessageBox.ActionRole)
        dialog.addButton(QMessageBox.Close)
        copy.clicked.connect(lambda: app.clipboard().setText(details))
        dialog.exec_()
        return
    except Exception:
        pass
    print(details, file=sys.stderr)
