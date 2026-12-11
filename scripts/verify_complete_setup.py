"""Validate the actual packaged Windows installer without cloud login or real disk exhaustion."""

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import time
import zipfile


def wait_for_window(process, title, timeout=30):
    user32 = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    matches = []

    @callback_type
    def window(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == process.pid:
            text = ctypes.create_unicode_buffer(2048)
            user32.GetWindowTextW(hwnd, text, len(text))
            if text.value == title:
                matches.append(hwnd)
        return True

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert process.poll() is None, f"Process exited before creating {title}: {process.returncode}"
        user32.EnumWindows(window, 0)
        if matches:
            return matches[0]
        time.sleep(0.1)
    raise AssertionError(f"Window was not created: {title}")


def verify(setup, workspace, report):
    workspace.mkdir(parents=True, exist_ok=False)
    extracted = workspace / "extracted"
    extracted.mkdir()
    with zipfile.ZipFile(setup) as archive:
        archive.extractall(extracted)
    installation = extracted / "installation"
    launcher = extracted / "AutoScriptLauncher.exe"
    root = workspace / "בדיקת התקנה נקייה"
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    results = {}

    def run(name, store=root, *, expect_success=True, extra=()):
        output = workspace / f"{name}.json"
        process = subprocess.run(
            [str(launcher), "--install-bundle", str(installation), "--root", str(store),
             "--report", str(output), *extra],
            startupinfo=startup, timeout=300, capture_output=True,
        )
        if not output.exists():
            raise AssertionError(f"{name}: no diagnostic report; exit {process.returncode}; stderr {process.stderr!r}")
        data = json.loads(output.read_text(encoding="utf-8"))
        if expect_success:
            assert process.returncode == 0 and data["status"] == "ok", data
        else:
            assert process.returncode == 2 and data["status"] == "error", data
            assert data.get("error", "").strip(), "Failure has no reason"
        results[name] = data
        print(f"{name}: {data['status']}", flush=True)
        return data

    low_root = workspace / "no-space"
    failed = run("insufficient-space", low_root, expect_success=False, extra=("--space-limit-bytes", "0"))
    assert "Not enough free disk space" in failed["error"] and "Required:" in failed["error"]
    assert not list((low_root / "state" / "active").glob("*.json"))

    data = run("fresh-offline-install")
    assert data["components"] == {"interface": "0.5", "builder": "0.2", "runner": "0.2", "analyzer": "0.8"}, data
    pointer_dir = root / "state" / "active"
    pointers = {p.name: p.read_bytes() for p in pointer_dir.glob("*.json")}
    assert len(pointers) == 4
    for content in pointers.values():
        entry = json.loads(content)["current"]
        assert (root / entry["path"] / entry["entrypoint"]).is_file()
    run("repeat-install")
    assert pointers == {p.name: p.read_bytes() for p in pointer_dir.glob("*.json")}

    research = root / "research-annotations.json"
    research.write_text("existing research annotations must be preserved", encoding="utf-8")
    analyzer = root / "components" / "analyzer" / "0.8" / "Analyzer.exe"
    original_exe = analyzer.read_bytes()
    analyzer.unlink()
    run("repair-missing-analyzer")
    assert analyzer.read_bytes() == original_exe
    for name, content in pointers.items():
        if name != "analyzer.json":
            assert (pointer_dir / name).read_bytes() == content

    dll = root / "components" / "analyzer" / "0.8" / "_analyzer" / "PyQt5" / "Qt5" / "bin" / "Qt5Core.dll"
    original_dll = dll.read_bytes()
    dll.write_bytes(bytes([original_dll[0] ^ 1]) + original_dll[1:])
    run("repair-modified-runtime")
    assert dll.read_bytes() == original_dll
    assert research.read_text(encoding="utf-8") == "existing research annotations must be preserved"

    catalog_path = installation / "autoscript-update-catalog.json"
    catalog_bytes = catalog_path.read_bytes()
    catalog = json.loads(catalog_bytes)
    analyzer_zip = installation / catalog["components"]["analyzer"]["url"].rsplit("/", 1)[-1]
    disabled = analyzer_zip.with_suffix(".zip.disabled")
    assert analyzer_zip.resolve().parent == installation.resolve() and not disabled.exists()
    analyzer_zip.rename(disabled)
    try:
        missing_root = workspace / "incomplete-package"
        failed = run("missing-payload-reason", missing_root, expect_success=False)
        assert "analyzer" in failed["error"] and "Extract" in failed["error"]
        assert not list((missing_root / "state" / "active").glob("*.json"))
    finally:
        disabled.rename(analyzer_zip)

    catalog_path.write_bytes(catalog_bytes + b" ")
    try:
        failed = run("invalid-signature-reason", workspace / "tampered-package", expect_success=False)
        assert "signature" in failed["error"].lower() and "Download" in failed["error"]
    finally:
        catalog_path.write_bytes(catalog_bytes)

    # Missing payload during an ordinary double-click path must display an actual
    # native error dialog, even though there is no diagnostic --report argument.
    broken_start = workspace / "incomplete-extraction"
    broken_start.mkdir()
    shutil.copy2(launcher, broken_start / launcher.name)
    shutil.copytree(extracted / "_launcher", broken_start / "_launcher")
    gui_environment = dict(os.environ)
    gui_environment["LOCALAPPDATA"] = str(workspace / "isolated-gui-local")
    gui_environment["APPDATA"] = str(workspace / "isolated-gui-roaming")
    gui_environment.pop("AUTOSCRIPT_API_TOKEN", None)
    gui_process = subprocess.Popen([str(broken_start / launcher.name)], env=gui_environment, startupinfo=startup)
    try:
        hwnd = wait_for_window(gui_process, "AutoScript Installation Failed")
        texts = []
        child_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @child_type
        def child(control, _):
            value = ctypes.create_unicode_buffer(8192)
            ctypes.windll.user32.GetWindowTextW(control, value, len(value))
            texts.append(value.value)
            return True

        ctypes.windll.user32.EnumChildWindows.argtypes = [wintypes.HWND, child_type, wintypes.LPARAM]
        ctypes.windll.user32.EnumChildWindows(hwnd, child, 0)
        reason = "\n".join(texts)
        assert "installation payload is missing" in reason and "Extract ALL files" in reason, reason
        ctypes.windll.user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        ctypes.windll.user32.SendMessageW(hwnd, 0x111, 1, 0)  # Native dialog's OK button.
        assert gui_process.wait(timeout=15) == 2
        results["native_failure_dialog"] = {"reason_visible": True, "recovery_action_visible": True}
        print("native-failure-dialog: ok", flush=True)
    finally:
        if gui_process.poll() is None:
            gui_process.terminate()
            gui_process.wait(timeout=15)

    # A real native main window proves the repaired runtime loads successfully.
    environment = dict(os.environ)
    environment.pop("AUTOSCRIPT_API_TOKEN", None)
    environment["APPDATA"] = str(workspace / "isolated-roaming")
    Path(environment["APPDATA"]).mkdir()
    process = subprocess.Popen([str(analyzer)], env=environment, startupinfo=startup)
    try:
        wait_for_window(process, "Stroke Analyzer - Pen Data Player")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=15)
    results["analyzer_main_window"] = True
    with setup.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    summary = {"status": "ok", "package": str(setup), "sha256": digest,
               "unicode_install_path": True, "research_data_preserved": True, "checks": results}
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Validation completed: {report}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    verify(args.setup.resolve(), args.workspace.resolve(), args.report.resolve())
