"""Analyzer UI, durable queue and a simulated conditional-write API."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt5.QtGui import QCloseEvent
from PyQt5.QtWidgets import QApplication, QInputDialog, QMessageBox

from analyzer_refactored import ParticipantData, PenDataPlayer
from analysis_sync_queue import drain_analysis_queue, enqueue_analysis_state
from autoscript_api import APIError


class AnalyzerSaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queue = self.root / "queue"
        self.queue.mkdir()
        self.api = Mock()
        self.api.put_run_analysis_state.return_value = {"etag": '"r2"', "revision": 2}
        for mock in (
            patch("analysis_sync_queue.queue_root", return_value=self.queue),
            patch("autoscript_api.AutoScriptAPI", return_value=self.api),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.player = self.open_player()

    def open_player(self):
        player = PenDataPlayer()
        self.addCleanup(player.deleteLater)
        player.set_analysis_context({
            "runs": [{"id": "run", "session_id": "session", "analysis_etag": '"r1"'}],
            "output_dir": str(self.root / player._workspace_id),
        })
        player.participants = [ParticipantData(
            file_path="raw.json", participant_number="1", timestamp="0",
            session_id="session", server_run_id="run",
            words=[{"word": "a", "pen_events": []}, {"word": "b", "pen_events": []}],
        )]
        player._rebuild_flattened_data()
        player._restore_pending_analysis_states()
        return player

    def test_navigation_has_no_writes_and_manual_mode_survives_save(self):
        p = self.player
        p.load_word(0)
        p.load_word(1)
        p._autosave_cloud_analysis_state()
        self.api.put_run_analysis_state.assert_not_called()
        p.train_mode_combo.setCurrentText("Untrainable")
        p._autosave_cloud_analysis_state()
        p.load_word(0)
        p.load_word(1)
        p._autosave_cloud_analysis_state()
        self.api.put_run_analysis_state.assert_called_once()
        self.assertEqual(p.train_mode[1], "untrainable")
        self.assertEqual(p.analysis_context["runs"][0]["analysis_etag"], '"r2"')
        self.assertFalse(p._pending_drafts)

    def test_letter_and_slice_survive_navigation_save_and_reopen(self):
        p = self.player
        events = [
            dict(type=kind, absolute_time=i, x=i, y=i, pressure=1, speed=1)
            for i, kind in enumerate(("press", "move", "move", "release"))
        ]
        p.pen_data[0]["pen_events"] = events
        p.load_word(0)
        p.event_slider.setValue(1)
        with patch.object(QMessageBox, "information"):
            p.slice_stroke_at_current()
        p.canvas.selected_strokes = {1}
        with patch.object(QInputDialog, "getText", return_value=("a", True)):
            p.assign_letter_to_selection()
        p.train_mode_combo.setCurrentText("Untrainable")
        p.load_word(1)
        uploaded = []

        def save(run_id, path, **kwargs):
            uploaded.append(json.loads(path.read_bytes()))
            return {"etag": '"r2"'}

        self.api.put_run_analysis_state.side_effect = save
        p._autosave_cloud_analysis_state()
        reopened = self.open_player()
        reopened.pen_data[0]["pen_events"] = events
        reopened._pending_analysis_states = uploaded
        reopened._last_cloud_state_sha.clear()
        reopened._restore_pending_analysis_states()
        reopened.load_word(0)
        self.assertEqual(reopened.pen_data[0]["stroke_slices"], [1])
        self.assertEqual(reopened.canvas.letters[0].stroke_ids, [1])
        self.assertEqual(reopened.canvas.letters[0].char, "ש")
        self.assertEqual(reopened.train_mode[0], "untrainable")
        reopened._autosave_cloud_analysis_state()
        self.api.put_run_analysis_state.assert_called_once()

    def test_no_acknowledgement_keeps_durable_copy_for_retry(self):
        self.api.put_run_analysis_state.return_value = {}
        self.player.train_mode[0] = "untrainable"
        self.player._autosave_cloud_analysis_state()
        self.assertIn("remains queued", self.player.statusBar().currentMessage())
        self.assertEqual(len(list(self.queue.glob("*.queue.json"))), 1)
        self.assertIn("run", self.player._pending_drafts)

    def test_export_conflict_does_not_mark_saved(self):
        self.api.finalize_run_analysis.side_effect = APIError("stale", status_code=412)
        with patch.object(self.player, "_has_existing_analysis_copies", return_value=False), patch.object(
            QMessageBox, "question", return_value=QMessageBox.Yes
        ), patch.object(QMessageBox, "warning", return_value=QMessageBox.Cancel):
            event = QCloseEvent()
            self.player.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertFalse(self.player.analysis_context_saved)
        self.assertEqual(len(list((self.queue / "conflicts").glob("*.payload.*"))), 1)

    def test_conflict_does_not_silently_close_or_retry_every_tick(self):
        p = self.player
        before = dict(p._last_cloud_state_sha)
        self.api.put_run_analysis_state.side_effect = APIError("stale", status_code=412)
        p.train_mode[0] = "untrainable"
        p._autosave_cloud_analysis_state()
        p._autosave_cloud_analysis_state()
        self.api.put_run_analysis_state.assert_called_once()
        self.assertIn("conflict", p.statusBar().currentMessage())
        self.assertEqual(p._last_cloud_state_sha, before)
        payload = next((self.queue / "conflicts").glob("*.payload.*"))
        state = json.loads(payload.read_bytes())
        self.assertEqual(state["sources"][0]["words"][0]["trainability"], "untrainable")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.Cancel
        ) as warning:
            event = QCloseEvent()
            p.closeEvent(event)
            warning.assert_called_once()
            self.assertFalse(event.isAccepted())
            self.assertEqual(self.api.put_run_analysis_state.call_count, 2)
            warning.return_value = QMessageBox.Yes
            p.closeEvent(event)
            self.assertTrue(event.isAccepted())
            self.assertFalse(p.analysis_context_saved)
        self.assertEqual(p.analysis_context["runs"][0]["analysis_etag"], '"r1"')

    def test_transient_failure_reuses_id_and_requires_acknowledgement(self):
        p = self.player
        p.train_mode[0] = "low-quality"
        self.api.put_run_analysis_state.side_effect = [APIError("offline"), {"etag": '"r2"'}]
        p._autosave_cloud_analysis_state()
        self.assertIn("offline", p.statusBar().currentMessage())
        self.assertEqual(len(list(self.queue.glob("*.queue.json"))), 1)
        p._autosave_cloud_analysis_state()
        p._autosave_cloud_analysis_state()
        first, retry = self.api.put_run_analysis_state.call_args_list
        self.assertEqual(first.kwargs["request_id"], retry.kwargs["request_id"])
        self.assertFalse(p.statusBar().currentMessage())
        self.assertFalse(list(self.queue.glob("*.queue.json")))

    def test_an_older_success_cannot_acknowledge_a_newer_rejected_edit(self):
        p = self.player
        self.api.put_run_analysis_state.side_effect = [
            APIError("lost"), {"etag": '"r2"'}, APIError("rejected", status_code=422),
        ]
        p.train_mode[0] = "low-quality"
        p._autosave_cloud_analysis_state()
        p.train_mode[0] = "untrainable"
        p._autosave_cloud_analysis_state()
        self.assertIn("rejected", p.statusBar().currentMessage())
        self.assertEqual(self.api.put_run_analysis_state.call_args.kwargs["base_etag"], '"r2"')
        self.assertIn("run", p._pending_drafts)

    def test_background_sync_cannot_rebase_another_windows_edits(self):
        source = self.root / "state.json"
        source.write_text("{}")
        for workspace in ("first", "second"):
            enqueue_analysis_state("run", source, base_etag='"r1"', workspace_id=workspace)
        self.api.put_run_analysis_state.side_effect = [
            {"etag": '"r2"'}, APIError("stale", status_code=412)
        ]
        count, errors, _ = drain_analysis_queue(self.api)
        self.assertEqual(count, 1)
        self.assertEqual(errors[0].category, "conflict")
        self.assertEqual(self.api.put_run_analysis_state.call_args.kwargs["base_etag"], '"r1"')

    def test_analyzer_leaves_unrelated_queued_work_alone(self):
        source = self.root / "state.json"
        source.write_text("{}")
        pending = enqueue_analysis_state("run", source, workspace_id="other")
        self.player.train_mode[0] = "low-quality"
        self.player._autosave_cloud_analysis_state()
        self.api.put_run_analysis_state.assert_called_once()
        self.assertTrue(pending.exists())

    def test_local_save_failure_prevents_close(self):
        self.player.analysis_context = None
        with patch.object(self.player, "_save_local_analysis_state", side_effect=OSError("disk full")), patch.object(
            QMessageBox, "warning"
        ) as warning:
            event = QCloseEvent()
            self.player.closeEvent(event)
            self.assertFalse(event.isAccepted())
            warning.assert_called_once()
