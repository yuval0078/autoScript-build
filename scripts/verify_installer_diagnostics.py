"""Exercise packaged diagnostics and real clipboard copying; preserve existing clipboard formats.

The installer runs its own explicit UI self-test through its native window
procedure. This harness does not send input to Windows apps or transmit reports.
"""

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time


class PreserveClipboard:
    def __init__(self):
        self.user = ctypes.windll.user32
        self.kernel = ctypes.windll.kernel32
        self.ole = ctypes.windll.ole32
        self.user.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
        self.user.CreateWindowExW.restype = wintypes.HWND
        self.user.OpenClipboard.argtypes = [wintypes.HWND]
        self.user.GetClipboardData.argtypes = [wintypes.UINT]
        self.user.GetClipboardData.restype = wintypes.HANDLE
        self.user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        self.user.SetClipboardData.restype = wintypes.HANDLE
        self.user.EnumClipboardFormats.argtypes = [wintypes.UINT]
        self.user.EnumClipboardFormats.restype = wintypes.UINT
        self.user.DestroyWindow.argtypes = [wintypes.HWND]
        self.kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self.kernel.GlobalLock.restype = ctypes.c_void_p
        self.kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        self.kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
        self.ole.OleDuplicateData.argtypes = [wintypes.HANDLE, wintypes.WORD, wintypes.UINT]
        self.ole.OleDuplicateData.restype = wintypes.HANDLE
        self.window = self.user.CreateWindowExW(0, "STATIC", "AutoScript clipboard test owner", 0,
                                               0, 0, 1, 1, None, None, None, None)
        if not self.window:
            raise OSError("Could not create the hidden clipboard owner for this test")
        self.saved = []
        self.restored = False

    def open(self):
        for _ in range(20):
            if self.user.OpenClipboard(self.window):
                return
            time.sleep(0.05)
        raise OSError("Clipboard is busy; diagnostics test did not modify it")

    def __enter__(self):
        self.open()
        try:
            format_id = self.user.EnumClipboardFormats(0)
            while format_id:
                handle = self.user.GetClipboardData(format_id)
                duplicate = self.ole.OleDuplicateData(handle, format_id, 0) if handle else None
                if not duplicate:
                    raise OSError(f"Cannot preserve clipboard format {format_id}; no copy test was started")
                self.saved.append((format_id, duplicate))
                format_id = self.user.EnumClipboardFormats(format_id)
        finally:
            self.user.CloseClipboard()
        return self

    def text(self):
        self.open()
        try:
            handle = self.user.GetClipboardData(13)
            if not handle:
                raise AssertionError("Copy details produced no Unicode clipboard text")
            address = self.kernel.GlobalLock(handle)
            if not address:
                raise OSError("Could not read copied diagnostic text")
            try:
                return ctypes.wstring_at(address)
            finally:
                self.kernel.GlobalUnlock(handle)
        finally:
            self.user.CloseClipboard()

    def __exit__(self, *_):
        self.open()
        try:
            if not self.user.EmptyClipboard():
                raise OSError("Could not restore the original clipboard")
            for format_id, handle in self.saved:
                if not self.user.SetClipboardData(format_id, handle):
                    raise OSError(f"Could not restore original clipboard format {format_id}")
            self.restored = True
        finally:
            self.user.CloseClipboard()
            self.user.DestroyWindow(self.window)


def verify(launcher, store, workspace, installation=None):
    workspace.mkdir(parents=True, exist_ok=False)
    command = [str(launcher)] if launcher.suffix.lower() == ".exe" else [sys.executable, str(launcher)]
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    output = workspace / "unexpected-error.json"
    with PreserveClipboard() as clipboard:
        result = subprocess.run(command + ["--diagnostic-self-test", "--root", str(store),
            "--report", str(output), "--copy-details-self-test"], startupinfo=startup, capture_output=True, timeout=90)
        assert result.returncode == 2, f"Self-test exited with {result.returncode}"
        data = json.loads(output.read_text(encoding="utf-8"))
        assert data["status"] == "error"
        ui = data.get("dialog_self_test", {})
        assert ui.get("backend") == "native" and ui.get("copy_button_created") and ui.get("copy_succeeded"), ui
        assert clipboard.text() == data["diagnostic_text"], "Clipboard differs from the full report"
        assert "diagnostic_self_test_failure" in data["diagnostic_text"]
        assert "KeyError" in data["diagnostic_text"] and "RuntimeError" in data["diagnostic_text"]
        assert data["diagnostics"]["exception"]["cause"]["type"] == "builtins.KeyError"
        assert data["diagnostics"]["phase"] == "running diagnostic self-test"
        log = Path(data["log_path"])
        assert log.is_file() and log.read_text(encoding="utf-8") == data["diagnostic_text"]
        if launcher.suffix.lower() == ".exe":
            assert data["diagnostics"]["system"]["frozen"] is True
            with launcher.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            assert data["diagnostics"]["system"]["installer_binary_sha256"] == digest
    checks = {"unexpected_exception_report": True, "nested_exception_traceback": True,
              "native_copy_button": True, "clipboard_matches_full_report": True,
              "original_clipboard_restored": clipboard.restored, "text_report_saved": True}
    # Even a failed JSON-report write must leave the complete details copyable.
    blocked_parent = workspace / "report-parent-is-a-file"
    blocked_parent.write_text("This is a file, not a writable report directory.", encoding="utf-8")
    logs = store / "diagnostics"
    before_logs = set(logs.glob("installation-error-*.txt"))
    with PreserveClipboard() as blocked_clipboard:
        result = subprocess.run(command + ["--diagnostic-self-test", "--root", str(store),
            "--report", str(blocked_parent / "cannot-write.json"), "--copy-details-self-test"],
            startupinfo=startup, capture_output=True, timeout=90)
        assert result.returncode == 2
        new_logs = set(logs.glob("installation-error-*.txt")) - before_logs
        assert len(new_logs) == 1
        original_details = next(iter(new_logs)).read_text(encoding="utf-8")
        copied = blocked_clipboard.text()
        assert copied.startswith(original_details)
        assert "The diagnostic report could not be saved:" in copied
        assert "diagnostic_self_test_failure" in copied
    checks["copy_works_when_diagnostic_file_cannot_be_saved"] = True
    checks["original_clipboard_restored"] = checks["original_clipboard_restored"] and blocked_clipboard.restored
    if installation is not None:
        low_space = workspace / "no-space.json"
        result = subprocess.run(command + ["--install-bundle", str(installation), "--root", str(workspace / "no-space-store"),
            "--report", str(low_space), "--space-limit-bytes", "0"], startupinfo=startup, capture_output=True, timeout=90)
        assert result.returncode == 2
        known = json.loads(low_space.read_text(encoding="utf-8"))
        assert "InsufficientDiskSpaceError" in known["diagnostic_text"] and "Required:" in known["error"]
        assert known["diagnostics"]["system"]["frozen"] is True
        checks["known_failure_has_full_diagnostics"] = True
        healthy = workspace / "healthy-install.json"
        before = {p.name: p.read_bytes() for p in (store / "state" / "active").glob("*.json")}
        result = subprocess.run(command + ["--install-bundle", str(installation), "--root", str(store),
            "--report", str(healthy)], startupinfo=startup, capture_output=True, timeout=180)
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        assert json.loads(healthy.read_text(encoding="utf-8"))["status"] == "ok"
        after = {p.name: p.read_bytes() for p in (store / "state" / "active").glob("*.json")}
        assert before == after and len(after) == 4
        checks["existing_verified_install_preserved"] = True
    summary = {"status": "ok", "launcher": str(launcher), "checks": checks, "report_id": data["diagnostics"]["report_id"]}
    (workspace / "validation-report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--launcher", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--installation", type=Path)
    args = parser.parse_args()
    verify(args.launcher.resolve(), args.store.resolve(), args.workspace.resolve(),
           args.installation.resolve() if args.installation else None)
