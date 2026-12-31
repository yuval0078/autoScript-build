"""Durable, content-preserving queue for Analyzer cloud synchronization."""

from contextlib import contextmanager
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from app_paths import ensure_dir, user_data_dir


def queue_root():
    return ensure_dir(user_data_dir() / "analysis_upload_queue")


class QueueBusyError(RuntimeError):
    pass


class AnalysisSyncError(str):
    """Readable queue error with enough context for accurate save feedback."""

    def __new__(cls, message, *, category="temporary", status_code=None, request_id=None):
        value = super().__new__(cls, message)
        value.category = category
        value.status_code = status_code
        value.request_id = request_id
        return value


def analysis_sync_error_message(errors):
    """Describe pending operations separately from uploads that cannot retry."""
    categories = {getattr(error, "category", "temporary") for error in errors}
    messages = [
        "The analysis was saved safely on this computer, but one or more uploads "
        "did not complete."
    ]
    if "rejected" in categories:
        messages.append(
            "The API rejected an upload. Its files were preserved in the quarantine "
            "folder and will not retry automatically."
        )
    if "conflict" in categories:
        messages.append(
            "An upload conflicts with a newer server version. Its files were preserved "
            "in the conflicts folder and will not retry automatically."
        )
    if "authentication" in categories:
        messages.append(
            "Sign in again in the main application to retry the pending uploads."
        )
    if "permission" in categories:
        messages.append(
            "The current account does not have permission to upload this analysis. "
            "The pending upload remains saved locally."
        )
    if categories & {"temporary", "busy"}:
        messages.append(
            "Pending uploads affected by a temporary connection, server, or queue "
            "error will retry automatically."
        )
    messages.append("\n".join(str(error) for error in errors))
    title = (
        "Analysis Upload Failed"
        if categories - {"temporary", "busy"}
        else "Analysis Queued"
    )
    return title, "\n\n".join(messages)


@contextmanager
def _queue_lock(root):
    lock_path = root / ".queue.lock"
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise QueueBusyError("The Analyzer sync queue is busy.") from exc
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise QueueBusyError("The Analyzer sync queue is busy.") from exc
        locked = True
        yield
    finally:
        if locked:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def _copy_payload(root, source):
    payload_name = f"{uuid.uuid4().hex}.payload"
    destination = root / payload_name
    temporary = destination.with_suffix(".part")
    shutil.copy2(source, temporary)
    temporary.replace(destination)
    return payload_name


def _remove_entry(root, path, item):
    payload = item.get("payload") if isinstance(item, dict) else None
    path.unlink(missing_ok=True)
    if payload:
        (root / payload).unlink(missing_ok=True)


def _entries(root):
    values = []
    for path in root.glob("*.queue.json"):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            values.append((float(item.get("created_at", 0)), path.name, path, item))
        except (OSError, ValueError, TypeError):
            values.append((0, path.name, path, None))
    return sorted(values)


def _enqueue(
    kind,
    run_id,
    source_path,
    base_etag,
    request_id=None,
    existing_policy=None,
    workspace_id=None,
):
    if kind == "finalize":
        existing_policy = str(existing_policy or "keep").strip().lower()
        if existing_policy not in {"keep", "replace"}:
            raise ValueError("existing_policy must be 'keep' or 'replace'.")
    root = queue_root()
    request_id = str(request_id or uuid.uuid4())
    with _queue_lock(root):
        superseded = []
        # A new draft supersedes only an older unsent draft. A finalization
        # contains the newest draft and therefore supersedes all queued drafts.
        for _created, _name, path, item in _entries(root):
            if not isinstance(item, dict) or item.get("run_id") != str(run_id):
                continue
            # Windows editing the same Run have independent base revisions.
            if item.get("workspace_id") != workspace_id:
                continue
            if item.get("request_id") == request_id:
                return path
            if (
                (
                    item.get("kind") == "state_put"
                    or (kind == "finalize" and item.get("kind") == "finalize")
                )
                and int(item.get("attempt_count", 0)) == 0
                and kind in {"state_put", "finalize"}
            ):
                superseded.append((path, item))
        payload_name = _copy_payload(root, Path(source_path))
        item_id = uuid.uuid4().hex
        item_path = root / f"{item_id}.queue.json"
        metadata = {
            "kind": kind,
            "created_at": time.time(),
            "run_id": str(run_id),
            "request_id": request_id,
            "workspace_id": workspace_id,
            "base_etag": base_etag,
            "payload": payload_name,
            "attempt_count": 0,
        }
        if kind == "finalize":
            metadata["existing_policy"] = existing_policy
        _atomic_json(item_path, metadata)
        # The replacement is durable before the older unsent draft is removed.
        for old_path, old_item in superseded:
            _remove_entry(root, old_path, old_item)
    return item_path


def enqueue_analysis_state(
    run_id, state_path, base_etag=None, request_id=None, *, workspace_id=None,
):
    return _enqueue(
        "state_put", run_id, state_path, base_etag, request_id, workspace_id=workspace_id,
    )


def enqueue_analysis_finalize(
    run_id,
    bundle_path,
    base_etag=None,
    request_id=None,
    existing_policy="keep",
    *,
    workspace_id=None,
):
    return _enqueue(
        "finalize",
        run_id,
        bundle_path,
        base_etag,
        request_id,
        existing_policy,
        workspace_id,
    )


def _move_entry(root, path, item, folder, reason):
    target_root = ensure_dir(root / folder)
    suffix = uuid.uuid4().hex[:8]
    destination = target_root / f"{path.stem}.{suffix}.queue.json"
    path.replace(destination)
    payload_name = item.get("payload") if isinstance(item, dict) else None
    if payload_name:
        payload = root / payload_name
        if payload.is_file():
            preserved_name = f"{payload.name}.{suffix}"
            payload.replace(target_root / preserved_name)
            # Metadata must continue to identify the actual preserved file so
            # rejected/conflicting uploads can be inspected or recovered.
            _atomic_json(destination, {**item, "payload": preserved_name})
    (target_root / f"{destination.name}.error.txt").write_text(
        str(reason), encoding="utf-8"
    )


def drain_analysis_queue(api, *, workspace_id=None):
    """Drain queued operations.

    Returns ``(completed_count, errors, outcomes)``. Outcomes are successful
    server response dictionaries keyed by Run ID, allowing a live Analyzer to
    advance its ETag without rereading the state. The local _queue_request_id
    identifies exactly which change was acknowledged. The Interface drains all
    workspaces, while an Analyzer window only manages its own uploads.
    """
    root = queue_root()
    completed = 0
    errors = []
    outcomes = {}
    try:
        with _queue_lock(root):
            entries = _entries(root)
            if workspace_id is not None:
                entries = [
                    entry for entry in entries
                    if isinstance(entry[3], dict) and entry[3].get("workspace_id") == workspace_id
                ]
            for entry_index, (_created, _name, path, item) in enumerate(entries):
                if not isinstance(item, dict):
                    _move_entry(root, path, {}, "quarantine", "Invalid queue metadata.")
                    errors.append(AnalysisSyncError(
                        f"Quarantined invalid Analyzer queue item {path.name}.",
                        category="rejected",
                    ))
                    continue
                try:
                    payload = root / item["payload"]
                    if not payload.is_file():
                        raise ValueError(f"Queued payload is missing: {item['payload']}")
                    # Persist the attempt before network I/O. If the server commits
                    # and the response is lost, a later autosave must retain this
                    # exact idempotency key and replay it first.
                    item["attempt_count"] = int(item.get("attempt_count", 0)) + 1
                    item["last_attempt_at"] = time.time()
                    _atomic_json(path, item)
                    if item.get("kind") == "state_put":
                        response = api.put_run_analysis_state(
                            item["run_id"],
                            payload,
                            base_etag=item.get("base_etag"),
                            request_id=item["request_id"],
                        )
                    elif item.get("kind") == "finalize":
                        response = api.finalize_run_analysis(
                            item["run_id"],
                            payload,
                            base_etag=item.get("base_etag"),
                            request_id=item["request_id"],
                            existing_policy=item.get("existing_policy", "keep"),
                        )
                    else:
                        raise ValueError(f"Unknown Analyzer queue kind: {item.get('kind')!r}")
                    if item.get("workspace_id") and (
                        not isinstance(response, dict) or not response.get("etag")
                    ):
                        # A lost acknowledgement must replay the same request, even
                        # when the server may already have committed the write.
                        raise RuntimeError("Cloud save did not return a revision. Upload remains queued.")
                    outcomes[item["run_id"]] = {
                        **(response or {}), "_queue_request_id": item["request_id"]
                    }
                    _remove_entry(root, path, item)
                    completed += 1
                    next_etag = (response or {}).get("etag")
                    if next_etag:
                        # Operations queued while this request was in flight were
                        # based on the previous revision. Advance them durably
                        # before making the next request.
                        for _later_created, _later_name, later_path, later_item in entries[entry_index + 1:]:
                            if (
                                isinstance(later_item, dict)
                                and later_item.get("run_id") == item.get("run_id")
                                and later_item.get("workspace_id") == item.get("workspace_id")
                                and later_path.is_file()
                            ):
                                later_item["base_etag"] = next_etag
                                _atomic_json(later_path, later_item)
                except (KeyError, TypeError, ValueError) as exc:
                    _move_entry(root, path, item, "quarantine", exc)
                    errors.append(AnalysisSyncError(
                        f"Quarantined invalid Analyzer queue item: {exc}",
                        category="rejected",
                        request_id=item.get("request_id"),
                    ))
                except Exception as exc:
                    status_code = getattr(exc, "status_code", None)
                    if status_code == 412:
                        _move_entry(root, path, item, "conflicts", exc)
                        errors.append(AnalysisSyncError(
                            "Analyzer edits conflicted with a newer cloud revision; "
                            "the local payload was preserved in the conflicts folder.",
                            category="conflict",
                            request_id=item.get("request_id"),
                            status_code=status_code,
                        ))
                        continue
                    if status_code in {400, 404, 409, 410, 413, 415, 422}:
                        _move_entry(root, path, item, "quarantine", exc)
                        errors.append(AnalysisSyncError(
                            f"Analyzer upload was rejected and quarantined: {exc}",
                            category="rejected", request_id=item.get("request_id"),
                            status_code=status_code,
                        ))
                        continue
                    category = {
                        401: "authentication", 403: "permission",
                    }.get(status_code, "temporary")
                    errors.append(AnalysisSyncError(
                        str(exc), category=category, status_code=status_code,
                    ))
                    break
    except QueueBusyError as exc:
        errors.append(AnalysisSyncError(str(exc), category="busy"))
    return completed, errors, outcomes
