import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analyzer_refactored import (
    ParticipantData,
    PenDataPlayer,
    bind_cloud_result_identity,
    build_analysis_state,
    build_trainable_payload,
)
from autoscript_api import APIError


class CloudSourceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.run = {
            'id': 'cloud-run',
            'session_id': 'historical-verbs-p3200-20260818',
            'experiment_id': 'cloud-experiment',
            'source_experiment_name': 'Verbs',
            'participant_number': 3200,
            'participant_age': 28,
            'participant_gender': 'Other',
            'block_count': 4,
            'results': [],
        }
        self.paths = []
        self.sources = []
        for index, legacy_id in enumerate(('01Practice', 'Block01', 'Block02', 'Block03'), 1):
            path = self.root / f'block-{index}.json'
            path.write_text(json.dumps({
                'participant_number': 3200,
                'participant_age': 27,
                'participant_gender': 'Other',
                'timestamp': f'old-timestamp-{index}',
                'session_id': f'legacy-session-{index}',
                'experiment_id': legacy_id,
                'experiment_name': legacy_id,
                'block_id': index,
                'words': [{
                    'word': 'a', 'pen_events': [],
                    'letters': [{'char': 'a', 'stroke_ids': [0]}],
                    'assigned_letters': {'0': 'a'},
                }],
            }), encoding='utf-8')
            source = {
                'id': f'result-{index}', 'run_id': self.run['id'],
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                'block_id': f'cloud-block-{index}',
                'block_index': index, 'block_name': f'Cloud block {index}',
                'result_timestamp': f'20260818_12000{index}',
            }
            self.paths.append(str(path))
            self.sources.append({**source, 'path': str(path)})
            self.run['results'].append(source)

    def tearDown(self):
        self.temporary.cleanup()

    def player(self):
        context_run = {**self.run, 'results': self.sources}
        return SimpleNamespace(
            participants=[],
            analysis_context={
                'api_url': 'https://api.example.test',
                'experiment_id': self.run['experiment_id'],
                'experiment_name': self.run['source_experiment_name'],
                'runs': [context_run],
            },
            _context_sources_by_path={
                os.path.normcase(os.path.abspath(source['path'])): source
                for source in self.sources
            },
            _rebuild_flattened_data=Mock(),
            _restore_local_analysis_state=Mock(return_value=0),
            _try_associate_manual_sources=Mock(return_value=False),
            _restore_pending_analysis_states=Mock(),
            _offer_local_analysis_recovery=Mock(),
            _populate_tree=Mock(),
            _update_loaded_label=Mock(),
            export_btn=Mock(), export_json_btn=Mock(), setFocus=Mock(),
            analysis_save_timer=Mock(isActive=Mock(return_value=True)),
        )

    def test_authoritative_null_block_id_clears_legacy_numeric_id(self):
        participant = ParticipantData.from_file(self.paths[0])
        source = {**self.sources[0], 'block_id': None}
        bind_cloud_result_identity(participant, self.run, source)
        self.assertIsNone(participant.block_id)
        state = build_analysis_state([participant], [0], {}, {}, {}, run_id=self.run['id'])
        self.assertIsNone(state['sources'][0]['block_id'])

    def test_all_four_legacy_sessions_bind_to_one_authoritative_cloud_run(self):
        player = self.player()
        api = Mock()
        api.get_experiment_run.return_value = self.run
        with patch('autoscript_api.AutoScriptAPI', return_value=api), patch(
            'analyzer_refactored.QMessageBox.warning'
        ) as warning:
            count = PenDataPlayer.load_data_paths(player, self.paths, show_summary=False)
        self.assertEqual(count, 4)
        warning.assert_not_called()
        api.get_experiment_run.assert_called_once_with(self.run['id'])
        state = build_analysis_state(player.participants, [0, 1, 2, 3], {}, {}, {}, self.run['id'])
        self.assertEqual(state['session_id'], self.run['session_id'])
        self.assertEqual(state['experiment_id'], self.run['experiment_id'])
        self.assertEqual([item['block_index'] for item in state['sources']], [1, 2, 3, 4])
        self.assertEqual(
            {item['session_id'] for item in state['sources']}, {self.run['session_id']}
        )
        trainable = build_trainable_payload(
            player.participants, [0, 1, 2, 3], {}, {}, {}, self.run['id']
        )
        for index, (participant, record, source) in enumerate(
            zip(player.participants, trainable, self.sources), 1
        ):
            self.assertEqual(participant.age, self.run['participant_age'])
            self.assertEqual(participant.block_id, source['block_id'])
            self.assertEqual(record['timestamp'], source['result_timestamp'])
            self.assertEqual(record['block_index'], index)
            self.assertEqual(record['experiment_name'], self.run['source_experiment_name'])
            self.assertEqual(record['words'][0]['letters'], [{'char': 'a', 'stroke_ids': [0]}])
            self.assertEqual(record['session_id'], self.run['session_id'])

    def test_tampered_raw_is_rejected_before_network_request(self):
        player = self.player()
        Path(self.paths[0]).write_text('{"words":[]}', encoding='utf-8')
        with patch('autoscript_api.AutoScriptAPI') as api, patch(
            'analyzer_refactored.QMessageBox.warning'
        ) as warning:
            count = PenDataPlayer.load_data_paths(player, self.paths[:1], show_summary=False)
        self.assertEqual(count, 0)
        self.assertEqual(player.participants, [])
        api.assert_not_called()
        self.assertIn('checksum', warning.call_args.args[2])

    def test_live_source_checksum_mismatch_is_rejected(self):
        player = self.player()
        run = {**self.run, 'results': [{**self.sources[0], 'sha256': '0' * 64}]}
        api = Mock()
        api.get_experiment_run.return_value = run
        with patch('autoscript_api.AutoScriptAPI', return_value=api), patch(
            'analyzer_refactored.QMessageBox.warning'
        ) as warning:
            count = PenDataPlayer.load_data_paths(player, self.paths[:1], show_summary=False)
        self.assertEqual(count, 0)
        self.assertIn('checksum', warning.call_args.args[2])

    def test_offline_context_keeps_canonical_identity_and_local_letters(self):
        player = self.player()
        api = Mock()
        api.get_experiment_run.side_effect = APIError('offline')
        with patch('autoscript_api.AutoScriptAPI', return_value=api), patch(
            'analyzer_refactored.QMessageBox.warning'
        ) as warning:
            count = PenDataPlayer.load_data_paths(player, self.paths, show_summary=False)
        self.assertEqual(count, 4)
        api.get_experiment_run.assert_called_once()
        warning.assert_not_called()
        self.assertEqual(
            {participant.session_id for participant in player.participants},
            {self.run['session_id']},
        )
        self.assertEqual(player.participants[0].words[0]['assigned_letters'], {'0': 'a'})

    def test_wrong_cloud_run_is_rejected_before_changing_participant(self):
        participant = ParticipantData.from_file(self.paths[0])
        with self.assertRaisesRegex(ValueError, 'different cloud Run'):
            bind_cloud_result_identity(
                participant, self.run, {**self.sources[0], 'run_id': 'another-run'}
            )
        self.assertEqual(participant.session_id, 'legacy-session-1')


if __name__ == '__main__':
    unittest.main()
