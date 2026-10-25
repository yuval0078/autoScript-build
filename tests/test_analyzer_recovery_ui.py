import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from analyzer_refactored import PenDataPlayer, QMessageBox


class AnalyzerRecoveryUiTests(unittest.TestCase):
    def test_saved_edits_require_user_choice_and_keep_cloud_precondition(self):
        for choice in (QMessageBox.Yes, QMessageBox.No):
            with self.subTest(choice=choice):
                player = PenDataPlayer.__new__(PenDataPlayer)
                player.analysis_context = {"runs": [{"id": "run", "analysis_etag": '"r2"'}]}
                player.participants = [SimpleNamespace(server_run_id="run")]
                player.written_words = {}; player.word_correctness = {}; player.train_mode = {}
                player.analysis_context_saved = True
                player._offered_recovery_paths = set()
                candidate = SimpleNamespace(metadata_path=Path("local.queue.json"),
                    created_at=1792900000, state={"sources": ["saved-edits"]})
                with patch("analysis_recovery.find_latest_recoverable_analysis", return_value=candidate), patch(
                    "analyzer_refactored.build_analysis_state", return_value={"sources": ["current-edits"]}
                ), patch("analyzer_refactored.apply_analysis_state", return_value=3) as apply, patch(
                    "analyzer_refactored.QMessageBox.question", return_value=choice
                ):
                    restored = player._offer_local_analysis_recovery()
                self.assertEqual(player.analysis_context["runs"][0]["analysis_etag"], '"r2"')
                if choice == QMessageBox.Yes:
                    self.assertEqual(restored, 3)
                    apply.assert_called_once()
                    self.assertFalse(player.analysis_context_saved)
                else:
                    self.assertEqual(restored, 0)
                    apply.assert_not_called()
