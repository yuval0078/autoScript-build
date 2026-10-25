"""Read-only discovery of recoverable Analyzer edits in the local sync queue.

Selecting a candidate does not apply edits, retry requests, or modify the saved
files. The caller must ask the user before restoring ``candidate.state`` into
the currently loaded workspace and use the normal save flow afterwards.
"""

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import zipfile

from analysis_local_state import file_sha256


MAX_STATE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class RecoveryCandidate:
    """A verified editable state together with information for a restore prompt."""

    state: dict
    metadata_path: Path
    payload_path: Path
    location: str
    created_at: float
    kind: str


def _canonical_sources(run, participants):
    run_id = str(run.get("id") or "")
    session_id = run.get("session_id")
    if not run_id or not isinstance(session_id, str) or not session_id:
        return None
    sources = {}
    indexes = set()
    experiment_ids = set()
    for participant in participants:
        result_id = getattr(participant, "source_result_id", None)
        digest = getattr(participant, "source_sha256", None)
        words = getattr(participant, "words", None)
        block_index = getattr(participant, "block_index", None)
        if (
            str(getattr(participant, "server_run_id", None)) != run_id
            or getattr(participant, "session_id", None) != session_id
            or not isinstance(result_id, str)
            or not result_id
            or result_id in sources
            or not isinstance(digest, str)
            or len(digest) != 64
            or not isinstance(words, list)
            or type(block_index) is not int
            or block_index < 1
            or block_index in indexes
        ):
            return None
        # Verification must still apply to the bytes that are loaded now.
        try:
            if file_sha256(participant.file_path) != digest.lower():
                return None
        except (OSError, TypeError, ValueError, AttributeError):
            return None
        experiment_id = getattr(participant, "experiment_id", None)
        if experiment_id is not None:
            experiment_ids.add(str(experiment_id))
        indexes.add(block_index)
        sources[result_id] = {
            "result_id": result_id,
            "raw_sha256": digest.lower(),
            "session_id": session_id,
            "block_id": getattr(participant, "block_id", None),
            "block_index": block_index,
            "block_name": getattr(participant, "block_name", None),
            "word_count": len(words),
        }
    if not sources or len(experiment_ids) != 1:
        return None
    experiment_id = next(iter(experiment_ids))
    if run.get("experiment_id") is not None:
        if str(run["experiment_id"]) != experiment_id:
            return None
        experiment_id = run["experiment_id"]
    if "results" in run:
        results = run["results"]
        if not isinstance(results, list) or len(results) != len(sources):
            return None
        seen = set()
        for result in results:
            if not isinstance(result, dict):
                return None
            result_id = result.get("id")
            source = sources.get(result_id)
            if (
                source is None
                or result_id in seen
                or str(result.get("sha256") or "").lower() != source["raw_sha256"]
            ):
                return None
            if (
                "completed_word_count" in result
                and result["completed_word_count"] != source["word_count"]
            ):
                return None
            seen.add(result_id)
    return experiment_id, sources


def _payload_path(folder, item):
    name = item.get("payload")
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or ":" in name
    ):
        return None
    direct = folder / name
    if direct.is_file():
        candidates = [direct]
    else:
        # Older _move_entry versions appended a suffix to the payload filename
        # without updating metadata. Recover only an unambiguous match.
        candidates = [
            path for path in folder.iterdir()
            if path.is_file() and path.name.startswith(name + ".")
        ]
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    if candidate.resolve().parent != folder.resolve():
        return None
    return candidate


def _load_state(payload_path, kind):
    if kind == "state_put":
        if payload_path.stat().st_size > MAX_STATE_BYTES:
            return None
        data = payload_path.read_bytes()
    elif kind == "finalize":
        with zipfile.ZipFile(payload_path) as archive:
            states = [
                entry for entry in archive.infolist()
                if entry.filename == "analysis_state.json"
            ]
            if len(states) != 1 or states[0].file_size > MAX_STATE_BYTES:
                return None
            data = archive.read(states[0])
    else:
        return None
    return json.loads(data.decode("utf-8-sig"))


def _canonicalize_state(state, run, experiment_id, canonical_sources):
    if (
        not isinstance(state, dict)
        or state.get("schema_version") != "1.1"
        or state.get("run_id") != str(run["id"])
        or not isinstance(state.get("sources"), list)
        or len(state["sources"]) != len(canonical_sources)
    ):
        return None
    repaired = deepcopy(state)
    seen = set()
    for source in repaired["sources"]:
        if not isinstance(source, dict):
            return None
        result_id = source.get("result_id")
        if not isinstance(result_id, str):
            return None
        expected = canonical_sources.get(result_id)
        words = source.get("words")
        if (
            expected is None
            or result_id in seen
            or str(source.get("raw_sha256") or "").lower() != expected["raw_sha256"]
            or type(source.get("word_count")) is not int
            or source["word_count"] != expected["word_count"]
            or not isinstance(words, list)
            or len(words) != expected["word_count"]
            or any(not isinstance(annotation, dict) for annotation in words)
        ):
            return None
        seen.add(result_id)
        source.update(expected)
    repaired["sources"].sort(key=lambda source: source["block_index"])
    repaired["run_id"] = str(run["id"])
    repaired["session_id"] = run["session_id"]
    repaired["experiment_id"] = experiment_id
    identity_rows = [
        {
            "id": source["result_id"],
            "sha256": source["raw_sha256"],
            "block_index": source["block_index"],
        }
        for source in repaired["sources"]
    ]
    repaired["source_fingerprint"] = hashlib.sha256(
        json.dumps(
            identity_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    return repaired


def find_latest_recoverable_analysis(run, participants, queue_dir=None):
    """Find the latest complete local state for one verified canonical cloud Run.

    ``participants`` contains all raw results for the selected Run, verified and
    bound by ``bind_cloud_result_identity``. Their bytes, immutable result IDs,
    checksums, and word counts must all match a candidate. Session and Block
    labels from old Analyzer versions may be repaired using this verified
    identity. A newer incompatible/corrupt item never hides an older valid one.

    Returns a ``RecoveryCandidate`` or ``None``. Files in pending, quarantine,
    and conflicts are inspected in place and are never rewritten or removed.
    """
    canonical = _canonical_sources(run, participants)
    if canonical is None:
        return None
    experiment_id, sources = canonical
    if queue_dir is None:
        from analysis_sync_queue import queue_root

        queue_dir = queue_root()
    root = Path(queue_dir)
    candidates = []
    for location, folder in (
        ("pending", root),
        ("quarantine", root / "quarantine"),
        ("conflicts", root / "conflicts"),
    ):
        if not folder.is_dir():
            continue
        for metadata_path in folder.glob("*.queue.json"):
            try:
                item = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
                if not isinstance(item, dict) or item.get("run_id") != str(run["id"]):
                    continue
                created_at = float(item.get("created_at", 0))
                if not math.isfinite(created_at) or created_at < 0:
                    continue
                payload_path = _payload_path(folder, item)
                if payload_path is None:
                    continue
                state = _canonicalize_state(
                    _load_state(payload_path, item.get("kind")),
                    run, experiment_id, sources,
                )
                if state is not None:
                    candidates.append(RecoveryCandidate(
                        state=state,
                        metadata_path=metadata_path,
                        payload_path=payload_path,
                        location=location,
                        created_at=created_at,
                        kind=item["kind"],
                    ))
            except (
                OSError, ValueError, TypeError, KeyError, RuntimeError,
                zipfile.BadZipFile, NotImplementedError,
            ):
                # Preserve malformed or concurrently moved entries for manual
                # inspection, and keep looking for the latest valid snapshot.
                continue
    return max(
        candidates,
        key=lambda candidate: (candidate.created_at, str(candidate.metadata_path)),
        default=None,
    )
