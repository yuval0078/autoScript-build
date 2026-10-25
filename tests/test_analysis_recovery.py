from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

from analysis_recovery import find_latest_recoverable_analysis


class AnalysisRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.queue = self.root / "queue"
        self.queue.mkdir()
        self.run = {
            "id": "run-1",
            "session_id": "canonical-session",
            "experiment_id": "experiment-1",
            "results": [],
        }
        self.participants = []
        self.annotations = [{
            "letters": [{"char": "א", "stroke_ids": [0]}],
            "assigned_letters": {"0": "א"},
            "stroke_slices": [2],
            "written_word": "א",
            "correct": True,
            "trainability": "trainable",
            "custom_annotation": {"keep": [1, 2, 3]},
        }]
        for block_index in (1, 2):
            path = self.root / f"raw-{block_index}.json"
            path.write_text(json.dumps({"words": [{"word": str(block_index)}]}))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            participant = SimpleNamespace(
                file_path=str(path),
                server_run_id="run-1",
                source_result_id=f"result-{block_index}",
                source_sha256=digest,
                experiment_id="experiment-1",
                session_id="canonical-session",
                block_id=f"block-{block_index}",
                block_index=block_index,
                block_name=f"Canonical block {block_index}",
                words=[{"word": str(block_index)}],
            )
            self.participants.append(participant)
            self.run["results"].append({
                "id": participant.source_result_id,
                "sha256": digest,
                "completed_word_count": 1,
            })
        self.state = {
            "schema_version": "1.1",
            "analyzer_version": "0.6",
            "run_id": "run-1",
            "session_id": None,
            "experiment_id": "raw-legacy-id",
            "source_fingerprint": "old-fingerprint",
            "sources": [
                {
                    "result_id": participant.source_result_id,
                    "raw_sha256": participant.source_sha256,
                    "session_id": None,
                    "block_id": "old-block-id",
                    "block_index": 99,
                    "block_name": "Old block name",
                    "word_count": 1,
                    "words": deepcopy(self.annotations),
                }
                for participant in reversed(self.participants)
            ],
        }

    def _write_entry(
        self, name="entry", state=None, created_at=10,
        location="quarantine", kind="state_put", payload_suffix="",
    ):
        folder = self.queue if location == "pending" else self.queue / location
        folder.mkdir(exist_ok=True)
        payload_path = folder / f"{name}.payload{payload_suffix}"
        state = self.state if state is None else state
        if kind == "finalize":
            with zipfile.ZipFile(payload_path, "w") as archive:
                archive.writestr("analysis_state.json", json.dumps(state))
                archive.writestr("analysis.csv", "untouched CSV")
        else:
            payload_path.write_text(json.dumps(state), encoding="utf-8")
        metadata_path = folder / f"{name}.queue.json"
        metadata_path.write_text(json.dumps({
            "kind": kind,
            "created_at": created_at,
            "run_id": "run-1",
            "request_id": name,
            "base_etag": '"old-revision"',
            "payload": f"{name}.payload",
        }), encoding="utf-8")
        return metadata_path, payload_path

    def _find(self):
        return find_latest_recoverable_analysis(self.run, self.participants, self.queue)

    def test_repairs_canonical_metadata_without_changing_annotations_or_originals(self):
        metadata_path, payload_path = self._write_entry()
        original_metadata = metadata_path.read_bytes()
        original_payload = payload_path.read_bytes()
        original_state = deepcopy(self.state)
        candidate = self._find()
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.location, "quarantine")
        self.assertEqual(candidate.metadata_path, metadata_path)
        self.assertEqual(candidate.payload_path, payload_path)
        self.assertEqual(candidate.state["run_id"], "run-1")
        self.assertEqual(candidate.state["session_id"], "canonical-session")
        self.assertEqual(candidate.state["experiment_id"], "experiment-1")
        for source, participant in zip(candidate.state["sources"], self.participants):
            self.assertEqual(source["words"], self.annotations)
            for key in ("session_id", "block_id", "block_index", "block_name"):
                self.assertEqual(source[key], getattr(participant, key))
        identity_rows = [{
            "id": participant.source_result_id,
            "sha256": participant.source_sha256,
            "block_index": participant.block_index,
        } for participant in self.participants]
        fingerprint = hashlib.sha256(json.dumps(
            identity_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        self.assertEqual(candidate.state["source_fingerprint"], fingerprint)
        self.assertEqual(metadata_path.read_bytes(), original_metadata)
        self.assertEqual(payload_path.read_bytes(), original_payload)
        self.assertEqual(self.state, original_state)
        candidate.state["sources"][0]["words"][0]["letters"].clear()
        self.assertEqual(payload_path.read_bytes(), original_payload)

    def test_reads_finalize_zip_without_extracting_or_changing_original(self):
        _metadata, payload = self._write_entry(kind="finalize", location="conflicts")
        original = payload.read_bytes()
        candidate = self._find()
        self.assertEqual(candidate.kind, "finalize")
        self.assertEqual(candidate.location, "conflicts")
        self.assertEqual(candidate.state["sources"][0]["words"], self.annotations)
        self.assertEqual(payload.read_bytes(), original)
        self.assertFalse((payload.parent / "analysis_state.json").exists())

    def test_selects_latest_saved_state_across_all_three_locations(self):
        self._write_entry("old", created_at=1, location="quarantine")
        self._write_entry("newest", created_at=30, location="pending")
        self._write_entry("middle", created_at=20, location="conflicts")
        candidate = self._find()
        self.assertEqual(candidate.created_at, 30)
        self.assertEqual(candidate.location, "pending")
        self.assertEqual(candidate.metadata_path.name, "newest.queue.json")

    def test_ignores_newer_invalid_state_and_keeps_older_valid_state(self):
        self._write_entry("valid", created_at=1)
        damaged = deepcopy(self.state)
        damaged["sources"][0]["raw_sha256"] = "0" * 64
        self._write_entry("invalid", state=damaged, created_at=2)
        self.assertEqual(self._find().metadata_path.name, "valid.queue.json")

    def test_recovers_payload_filename_suffix_from_old_queue_move_bug(self):
        _metadata, payload = self._write_entry(payload_suffix=".abcdef12")
        candidate = self._find()
        self.assertEqual(candidate.payload_path, payload)
        self.assertTrue(payload.is_file())

    def test_ambiguous_legacy_payload_suffix_is_not_recovered(self):
        _metadata, payload = self._write_entry(payload_suffix=".abcdef12")
        payload.with_name("entry.payload.12345678").write_bytes(payload.read_bytes())
        self.assertIsNone(self._find())

    def test_rejects_state_for_different_run(self):
        state = deepcopy(self.state)
        state["run_id"] = "run-2"
        self._write_entry(state=state)
        self.assertIsNone(self._find())

    def test_rejects_queue_metadata_for_different_run(self):
        metadata, _payload = self._write_entry()
        item = json.loads(metadata.read_text())
        item["run_id"] = "run-2"
        metadata.write_text(json.dumps(item))
        self.assertIsNone(self._find())

    def test_rejects_checksum_mismatch(self):
        self.state["sources"][0]["raw_sha256"] = "0" * 64
        self._write_entry()
        self.assertIsNone(self._find())

    def test_rejects_replaced_raw_file_despite_cached_checksum(self):
        self._write_entry()
        Path(self.participants[0].file_path).write_text("different data")
        self.assertIsNone(self._find())

    def test_rejects_unverified_participant(self):
        self._write_entry()
        self.participants[0].server_run_id = None
        self.assertIsNone(self._find())

    def test_requires_every_current_cloud_result(self):
        self.state["sources"].pop()
        self._write_entry()
        self.assertIsNone(self._find())

    def test_rejects_duplicate_result_id(self):
        self.state["sources"][1] = deepcopy(self.state["sources"][0])
        self._write_entry()
        self.assertIsNone(self._find())

    def test_rejects_unknown_result_id(self):
        self.state["sources"][0]["result_id"] = "other-result"
        self._write_entry()
        self.assertIsNone(self._find())

    def test_rejects_word_count_or_annotation_count_mismatch(self):
        for key, value in (("word_count", 2), ("words", []), ("word_count", True)):
            with self.subTest(key=key, value=value):
                state = deepcopy(self.state)
                state["sources"][0][key] = value
                self._write_entry(state=state)
                self.assertIsNone(self._find())

    def test_requires_all_selected_cloud_result_participants(self):
        self._write_entry()
        self.participants.pop()
        self.assertIsNone(self._find())

    def test_rejects_current_cloud_result_checksum_mismatch(self):
        self._write_entry()
        self.run["results"][0]["sha256"] = "0" * 64
        self.assertIsNone(self._find())

    def test_rejects_corrupt_or_missing_payload_and_retains_metadata(self):
        for kind in ("state_put", "finalize"):
            with self.subTest(kind=kind):
                metadata, payload = self._write_entry(kind=kind)
                payload.write_bytes(b"corrupt payload")
                self.assertIsNone(self._find())
                self.assertTrue(metadata.is_file())
                self.assertTrue(payload.is_file())
                payload.unlink()
                self.assertIsNone(self._find())
                self.assertTrue(metadata.is_file())

    def test_finalize_zip_requires_unambiguous_analysis_state(self):
        _metadata, payload = self._write_entry(kind="finalize")
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("elsewhere/analysis_state.json", json.dumps(self.state))
        self.assertIsNone(self._find())

    def test_cannot_follow_payload_path_outside_queue(self):
        metadata, payload = self._write_entry()
        item = json.loads(metadata.read_text())
        item["payload"] = "../outside.payload"
        metadata.write_text(json.dumps(item))
        self.root.joinpath("outside.payload").write_bytes(payload.read_bytes())
        self.assertIsNone(self._find())

    def test_missing_or_corrupt_metadata_does_not_stop_search(self):
        self.queue.joinpath("broken.queue.json").write_text("{invalid json")
        self._write_entry("valid", location="pending")
        self.assertEqual(self._find().metadata_path.name, "valid.queue.json")

    def test_legacy_context_can_use_unanimous_verified_experiment_id(self):
        self._write_entry()
        self.run.pop("experiment_id")
        self.run.pop("results")
        self.assertEqual(self._find().state["experiment_id"], "experiment-1")

    def test_missing_queue_is_no_candidate_and_does_not_create_it(self):
        missing = self.root / "missing"
        self.assertIsNone(find_latest_recoverable_analysis(
            self.run, self.participants, missing
        ))
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
