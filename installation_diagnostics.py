"""Support reports for expected and unexpected installer exceptions.

Collect only explicit operational metadata: never locals, environment dumps,
credentials, research files, command-line arguments or source-code lines.
"""

from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import sys
import uuid

from installation_errors import describe_installation_error


def redact_diagnostic_text(value):
    text = str(value)
    # Redact common credential forms if a third-party exception contains them.
    text = re.sub(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", text)
    text = re.sub(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{12,}\b", "[REDACTED]", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[REDACTED]", text)
    names = r"password|passwd|secret|token|access_token|refresh_token|api[_-]?key|authorization|x-amz-signature|x-amz-security-token|x-amz-credential"
    text = re.sub(rf"(?i)(\b(?:{names})\b[\"']?\s*[:=]\s*)([\"'])(.*?)\2",
                  r"\1\2[REDACTED]\2", text)
    text = re.sub(
        rf"(?i)(\b(?:{names})\b[\"']?\s*[:=]\s*[\"']?)([^\s\"'&,;]+)",
        r"\1[REDACTED]", text,
    )
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        prefix = os.environ.get(name)
        if prefix:
            text = re.sub(re.escape(prefix), lambda _: f"%{name}%", text, flags=re.IGNORECASE)
            text = re.sub(re.escape(prefix.replace("\\", "/")), lambda _: f"%{name}%", text, flags=re.IGNORECASE)
    if len(text) > 200_000:
        text = text[:200_000] + "\n[Diagnostic text truncated at 200,000 characters]"
    return text


def _safe_message(error):
    try:
        return str(error)
    except Exception:
        return f"{type(error).__name__} (its error message could not be formatted)"


def _sanitize(value):
    if isinstance(value, dict):
        return {str(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_diagnostic_text(value)


def _exception_data(error, seen=None, depth=0):
    seen = set() if seen is None else seen
    if id(error) in seen or depth > 12:
        return {"type": type(error).__name__, "message": "Exception chain truncated"}
    seen.add(id(error))
    frames, tb = [], error.__traceback__
    while tb is not None:
        frames.append({"file": tb.tb_frame.f_code.co_filename, "line": tb.tb_lineno,
                       "function": tb.tb_frame.f_code.co_name})
        tb = tb.tb_next
    data = {"type": f"{type(error).__module__}.{type(error).__qualname__}",
            "message": _safe_message(error), "notes": [_safe_message(note) for note in getattr(error, "__notes__", [])], "frames": frames}
    for name in ("errno", "winerror", "filename", "filename2"):
        value = getattr(error, name, None)
        if value is not None:
            data[name] = value
    cause = error.__cause__ or (error.__context__ if not error.__suppress_context__ else None)
    if cause is not None:
        data["cause"] = _exception_data(cause, seen, depth + 1)
    children = getattr(error, "exceptions", None)
    if children:
        data["exceptions"] = [_exception_data(child, seen, depth + 1) for child in children]
    return data


def _stack_text(data):
    result = []
    if "cause" in data:
        result.append(_stack_text(data["cause"]))
        result.append("The preceding exception caused the following failure:")
    result.append("Traceback (most recent call last):")
    for frame in data.get("frames", []):
        result.append(f"  File {frame['file']}, line {frame['line']}, in {frame['function']}")
    result.append(f"{data['type']}: {data['message']}")
    result.extend(data.get("notes", []))
    for child in data.get("exceptions", []):
        result.append(_stack_text(child))
    return "\n".join(result)


def build_diagnostic_report(error, *, manager=None, phase="unknown", target=None):
    try:
        summary = describe_installation_error(error)
    except Exception:
        summary = f"AutoScript installation failed: {_safe_message(error)}. Copy the diagnostic details for support."
    report = {
        "schema_version": 1,
        "report_id": uuid.uuid4().hex,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "phase": phase,
        "summary": summary,
        "system": {"python": sys.version.split()[0], "process_bits": struct.calcsize("P") * 8,
                   "frozen": bool(getattr(sys, "frozen", False)), "executable": Path(sys.executable).name},
        "installation": {}, "collection_warnings": [],
    }

    def collect(label, action):
        try:
            return action()
        except Exception as collection_error:
            report["collection_warnings"].append(f"{label}: {type(collection_error).__name__}: {_safe_message(collection_error)}")
            return None

    for name, action in (("os", platform.system), ("os_release", platform.release),
                         ("os_version", platform.version), ("machine", platform.machine)):
        report["system"][name] = collect(name, action)
    if report["system"]["frozen"]:
        def binary_digest():
            with Path(sys.executable).open("rb") as handle:
                return hashlib.file_digest(handle, "sha256").hexdigest()
        report["system"]["installer_binary_sha256"] = collect("installer build fingerprint", binary_digest)
    root = getattr(manager, "root", None) if manager is not None else target
    if root is not None:
        root = Path(root)
        report["installation"]["target"] = str(root)
        report["installation"]["drive"] = root.anchor
        # A constructor can fail before creating the target; query its nearest
        # existing parent without creating any diagnostic directories here.
        def disk_space():
            existing = root
            while not existing.exists() and existing.parent != existing:
                existing = existing.parent
            return shutil.disk_usage(existing)
        disk = collect("disk space", disk_space)
        if disk is not None:
            report["installation"]["disk"] = {"total_bytes": disk.total, "free_bytes": disk.free}
    if manager is not None:
        registry = collect("installed component records", manager.installed_registry)
        if registry is not None:
            report["installation"]["catalog_sequence"] = registry.get("highest_catalog_sequence")
            report["installation"]["components"] = collect("component versions", lambda: {
                name: {key: entry.get(key) for key in ("version", "sha256", "catalog_sequence")}
                for name, entry in registry.get("components", {}).items()
            })
        cap = getattr(manager, "space_limit_bytes", None)
        if cap is not None:
            report["installation"]["diagnostic_space_cap_bytes"] = cap
    report["exception"] = _exception_data(error)
    report["traceback"] = _stack_text(report["exception"])
    return _sanitize(report)


def render_diagnostic_report(report):
    metadata = {key: value for key, value in report.items() if key not in ("summary", "traceback", "exception")}
    return (
        "AutoScript installation diagnostic report\n"
        f"Report ID: {report['report_id']}\n\n"
        f"{report['summary']}\n\n"
        f"{report['traceback']}\n\n"
        "System and installation details:\n"
        + json.dumps(metadata, ensure_ascii=False, indent=2)
    )
