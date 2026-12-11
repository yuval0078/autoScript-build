"""Assemble a Windows setup ZIP using existing, signed release archives.

No component is rebuilt or re-signed. Build Launcher.spec, then supply the
launcher directory, a current signed catalog, and its four published archives.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from component_installation import BundleFetcher, CATALOG_FILENAME
from component_runtime import create_update_manager
from component_versions import COMPONENT_NAMES


def create_complete_setup(*, launcher_directory, payload_directory, output, trust_path=None):
    launcher_directory, payload_directory, output = map(
        Path, (launcher_directory, payload_directory, output)
    )
    if not (launcher_directory / "AutoScriptLauncher.exe").is_file():
        raise ValueError("Build the complete-setup launcher first.")
    with tempfile.TemporaryDirectory(prefix="autoscript-setup-validation-") as temporary:
        manager = create_update_manager(
            root=temporary, trust_config_path=trust_path or ROOT / "update_trust.json",
            fetcher=BundleFetcher(payload_directory),
        )
        catalog = manager.load_catalog(allow_offline=False)
        archives = []
        for name in COMPONENT_NAMES:
            definition = catalog.components[name]
            path = manager.fetcher.files[definition.url]
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if path.stat().st_size != definition.size or digest.hexdigest() != definition.sha256:
                raise ValueError(f"Signed archive checksum/size mismatch: {name}")
            with zipfile.ZipFile(path) as archive:
                manager._validated_archive_entries(archive)
                if definition.entrypoint not in archive.namelist() or "component.json" not in archive.namelist():
                    raise ValueError(f"Archive lacks entrypoint/descriptor: {name}")
            archives.append(path)

    output.parent.mkdir(parents=True, exist_ok=True)
    # Never overwrite a previously delivered setup; use a new output name.
    with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(launcher_directory.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(launcher_directory).as_posix())
        for path in archives:
            archive.write(path, f"installation/{path.name}", compress_type=zipfile.ZIP_STORED)
        for filename in (CATALOG_FILENAME, f"{CATALOG_FILENAME}.sig"):
            archive.write(payload_directory / filename, f"installation/{filename}")
        archive.writestr("START-HERE.txt", (
            "AutoScript complete setup for Windows x64\n\n"
            "1. Extract ALL files from this ZIP to a local folder.\n"
            "2. Double-click AutoScriptLauncher.exe.\n"
            "3. Setup checks free space and installs or repairs Main Interface, Builder, Runner and Analyzer,\n"
            "   then opens AutoScript. No Python or administrator access is required.\n"
            "4. Sign in with your existing AutoScript account.\n\n"
            "Keep using AutoScriptLauncher.exe from this folder. Existing data and annotations\n"
            "are preserved. Healthy components are kept. Damaged components are repaired from a verified release.\n"
            "If installation fails, the error states the reason and recovery action.\n"
            "Choose Copy details to copy the full diagnostic report, including unexpected errors.\n"
            "You can paste the report into a text file or message yourself. Nothing is sent automatically.\n"
            "Free space is checked on the installation drive, normally C:, even if this ZIP is on another drive.\n"
            "The included signed catalog expires at " + catalog.expires_at.isoformat() + ".\n"
            "Fresh installations after that date retrieve current signed metadata online.\n"
        ))
    digest = hashlib.sha256()
    with output.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    output.with_suffix(output.suffix + ".sha256").write_text(
        f"{digest.hexdigest()}  {output.name}\n", encoding="ascii"
    )
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--launcher-directory", type=Path, required=True)
    parser.add_argument("--payload-directory", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(create_complete_setup(**vars(args)))


if __name__ == "__main__":
    main()
