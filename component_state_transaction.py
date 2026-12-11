"""Commit the legacy registry and active pointer together, with crash recovery.

All new bytes and rollback bytes are written before either live file changes.
Rollback uses rename rather than writing JSON, including when the disk is full.
The journal is removed only after both live files have been replaced.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid

from component_versions import COMPONENT_NAMES


class StateRecoveryError(RuntimeError):
    pass


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _restore(manager, directory, journal):
    if journal.get("schema_version") != 1 or journal.get("component") not in COMPONENT_NAMES:
        raise StateRecoveryError("Installation recovery journal is invalid.")
    destinations = {
        "pointer": manager.active_pointer_path(journal["component"]),
        "registry": manager.registry_path,
    }
    for name, destination in destinations.items():
        old = journal[name]
        if not isinstance(old, dict) or type(old.get("exists")) is not bool:
            raise StateRecoveryError("Installation recovery record is invalid.")
        backup = directory / f"{name}.old"
        if old["exists"]:
            digest = old.get("sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise StateRecoveryError("Installation recovery checksum is invalid.")
            if backup.is_file() and not backup.is_symlink():
                if _digest(backup) != digest:
                    raise StateRecoveryError("Installation recovery backup is damaged.")
                os.replace(backup, destination)
            elif not destination.is_file() or destination.is_symlink() or _digest(destination) != digest:
                raise StateRecoveryError("Installation recovery backup is missing.")
        else:
            destination.unlink(missing_ok=True)


def recover_state_transactions(manager):
    root = manager.state_dir / "transactions"
    if not root.exists():
        return
    if root.is_symlink() or root.resolve().parent != manager.state_dir.resolve():
        raise StateRecoveryError("Unsafe installation recovery root.")
    for directory in sorted(root.iterdir()):
        if directory.is_symlink() or directory.resolve().parent != root.resolve():
            raise StateRecoveryError("Unsafe installation recovery directory.")
        if not directory.is_dir() or not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            raise StateRecoveryError("Unexpected installation recovery directory.")
        journal_path = directory / "journal.json"
        if journal_path.exists():
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                _restore(manager, directory, journal)
                journal_path.unlink()
            except Exception as exc:
                raise StateRecoveryError(
                    f"Could not recover an interrupted installation: {exc}. "
                    "Free disk space, close other AutoScript processes and run setup again."
                ) from exc
        shutil.rmtree(directory, ignore_errors=True)


def commit_component_state(manager, component, pointer, registry):
    root = manager.state_dir / "transactions"
    if root.is_symlink():
        raise StateRecoveryError("Unsafe installation recovery root.")
    root.mkdir(exist_ok=True)
    directory = root / uuid.uuid4().hex
    directory.mkdir()
    journal = {"schema_version": 1, "component": component}
    journal_path = directory / "journal.json"
    destinations = {"pointer": manager.active_pointer_path(component), "registry": manager.registry_path}
    try:
        for name, path in destinations.items():
            if path.is_symlink():
                raise StateRecoveryError("Installation state must not be a symbolic link.")
            exists = path.exists()
            old = path.read_bytes() if exists else None
            journal[name] = {"exists": exists, "sha256": hashlib.sha256(old).hexdigest() if exists else None}
            if exists:
                manager._atomic_write_bytes(directory / f"{name}.old", old)
        manager._atomic_write_json(directory / "pointer.new", pointer)
        manager._atomic_write_json(directory / "registry.new", registry)
        manager._atomic_write_json(journal_path, journal)
        try:
            os.replace(directory / "pointer.new", destinations["pointer"])
            os.replace(directory / "registry.new", destinations["registry"])
            journal_path.unlink()
        except Exception as exc:
            try:
                _restore(manager, directory, journal)
                journal_path.unlink()
            except Exception as recovery_error:
                raise StateRecoveryError(
                    f"Saving installation state failed: {exc}. Recovery could not finish: "
                    f"{recovery_error}. Close AutoScript, free disk space and rerun setup; "
                    "the recovery journal has been preserved."
                ) from exc
            raise
    finally:
        # Preserve an unfinished journal, including after process interruption.
        if not journal_path.exists():
            shutil.rmtree(directory, ignore_errors=True)
