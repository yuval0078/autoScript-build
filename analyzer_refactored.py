"""
Stroke Analyzer - Pen Data Player for Experiment Results
Loads pen_data.json and animates recorded strokes

Refactored version with:
- Data classes for better organization
- Utility functions to reduce duplication
- Cached computations for performance
- Letter objects with stroke grouping
- Stroke selection with group mode
"""

import sys
import os
import json
import hashlib
import math
import csv
import time
import argparse
import uuid
import zipfile
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Any, Set
from dataclasses import dataclass, field

from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, 
                             QHBoxLayout, QPushButton, QLabel, QSlider, 
                             QFileDialog, QTreeWidget, QTreeWidgetItem, QSplitter, 
                             QMessageBox, QComboBox, QTreeWidgetItemIterator, QInputDialog,
                             QDialog, QLineEdit, QDialogButtonBox, QFormLayout)
from PyQt5.QtCore import Qt, QTimer, QPointF
from PyQt5.QtGui import QPainter, QPen, QColor, QBrush, QFont, QImage

# =============================================================================
# CONSTANTS
# =============================================================================

HEBREW_KEYBOARD_MAP = {
    'q': '/', 'w': "'", 'e': 'ק', 'r': 'ר', 't': 'א', 'y': 'ט', 'u': 'ו', 'i': 'ן', 'o': 'ם', 'p': 'פ',
    'a': 'ש', 's': 'ד', 'd': 'ג', 'f': 'כ', 'g': 'ע', 'h': 'י', 'j': 'ח', 'k': 'ל', 'l': 'ך', ';': 'ף',
    "'": ',', 'z': 'ז', 'x': 'ס', 'c': 'ב', 'v': 'ה', 'b': 'נ', 'n': 'מ', 'm': 'צ', ',': 'ת', '.': 'ץ',
    '/': '.'
}

TRAIN_MODE_MAP = {"Trainable": "trainable", "Low-Quality Trainable": "low-quality", "Untrainable": "untrainable"}
TRAIN_MODE_DISPLAY = {v: k for k, v in TRAIN_MODE_MAP.items()}

HIT_THRESHOLD_PX = 30
LETTER_Y_OFFSET = 40
CANVAS_PADDING = 50
CANVAS_WORD_SCALE = 1.0


def analyzer_version():
    """Return the independently managed Analyzer producer version."""
    try:
        from component_versions import get_component_version

        return get_component_version("analyzer")
    except Exception:
        return "0.0"

# Selection colors
STROKE_SELECTED_COLOR = QColor(0, 120, 215)  # Blue for selected strokes
STROKE_NORMAL_COLOR = Qt.black
STROKE_FUTURE_COLOR = QColor(200, 200, 200)  # Gray for future strokes
LETTER_COLOR = QColor(0, 100, 0)  # Dark green for letter labels

# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================

def format_time(seconds: float) -> str:
    """Format time in MM:SS.mmm format"""
    minutes = int(seconds // 60)
    secs = seconds % 60
    return f"{minutes:02d}:{secs:06.3f}"

def raw_writing_times_ms(pen_events: List[dict]) -> Tuple[float, float, float]:
    """Return elapsed, airborne and contact milliseconds from raw events only.

    Ignore leading/trailing hover and Analyzer letter/slice metadata. An
    unfinished final stroke ends at its last recorded sample.
    """
    first = last = contact_start = None
    contact_seconds = 0.0
    for event in pen_events:
        timestamp = float(event['absolute_time'])
        kind = event.get('type')
        if kind == 'press' and contact_start is None:
            contact_start = timestamp
            if first is None:
                first = timestamp
        if contact_start is not None:
            last = timestamp
            if kind == 'release':
                contact_seconds += max(0.0, timestamp - contact_start)
                contact_start = None
    if first is None or last is None:
        return 0.0, 0.0, 0.0
    if contact_start is not None:
        contact_seconds += max(0.0, last - contact_start)
    total = max(0.0, last - first) * 1000
    contact = min(total, contact_seconds * 1000)
    return total, max(0.0, total - contact), contact


def map_to_hebrew(char: str) -> str:
    """Convert English keyboard char to Hebrew"""
    return HEBREW_KEYBOARD_MAP.get(char.lower(), char)

def calculate_bounds(pen_events: List[dict]) -> Tuple[float, float, float, float]:
    """Returns (min_x, min_y, max_x, max_y)"""
    if not pen_events:
        return (0, 0, 0, 0)
    xs = [e["x"] for e in pen_events]
    ys = [e["y"] for e in pen_events]
    return min(xs), min(ys), max(xs), max(ys)

def find_stroke_indices(pen_events: List[dict], slice_points: Optional[List[int]] = None) -> Tuple[List[int], List[int]]:
    """Returns (stroke_starts, stroke_ends), with optional virtual split points.

    split point i means: current stroke ends at i, next starts at i+1.
    """
    if not pen_events:
        return [], []

    starts = [i for i, e in enumerate(pen_events) if e["type"] == "press"]

    if slice_points:
        extra_starts = []
        for idx in slice_points:
            try:
                split_idx = int(idx)
            except Exception:
                continue
            next_idx = split_idx + 1
            if 0 < next_idx < len(pen_events):
                extra_starts.append(next_idx)
        starts = sorted(set(starts + extra_starts))

    if not starts:
        starts = [0]

    ends: List[int] = []
    for i, start_idx in enumerate(starts):
        if i + 1 < len(starts):
            ends.append(starts[i + 1] - 1)
        else:
            ends.append(len(pen_events) - 1)

    return starts, ends


def get_stroke_slice_points(word_data: Dict[str, Any]) -> List[int]:
    """Get sanitized stroke split points for a word."""
    raw = word_data.get("stroke_slices", [])
    if not isinstance(raw, list):
        return []

    points: List[int] = []
    for value in raw:
        try:
            points.append(int(value))
        except Exception:
            continue
    return sorted(set(points))

def get_sorted_letter_indices(assigned_letters: Dict[str, str]) -> List[int]:
    """Get sorted integer indices from assigned_letters dict"""
    if not assigned_letters:
        return []
    return sorted(int(k) for k in assigned_letters.keys())

def build_written_word(assigned_letters: Dict[str, str]) -> str:
    """Build word from assigned letters in order (skipping blockers)"""
    if not assigned_letters:
        return ""
    sorted_indices = get_sorted_letter_indices(assigned_letters)
    # Skip empty values (blockers)
    return ''.join(assigned_letters[str(idx)] for idx in sorted_indices if assigned_letters[str(idx)])

def has_blocker(assigned_letters: Dict[str, str]) -> bool:
    """Check if assigned letters contain any blocker (empty value)"""
    if not assigned_letters:
        return False
    return any(not char for char in assigned_letters.values())

def downsample_stroke_events(events: List[dict], target_interval_ms: float = 25, min_distance_px: float = 3) -> List[dict]:
    """Downsample pen events for ML training - reduces data size while preserving stroke shape.
    
    Args:
        events: List of pen events for a single stroke
        target_interval_ms: Minimum time between kept events in milliseconds (default: 25ms = 40Hz)
        min_distance_px: Minimum distance in pixels between kept points (default: 3px)
    
    Returns:
        Filtered list of events with press/release always kept
    """
    if not events or len(events) <= 2:
        return events
    
    filtered = []
    last_kept_event = None
    last_kept_time = None
    
    for i, event in enumerate(events):
        # Always keep press and release events
        if event["type"] in ("press", "release"):
            filtered.append(event)
            last_kept_event = event
            last_kept_time = event.get("absolute_time", 0)
            continue
        
        # For move events, apply filtering
        if last_kept_event is None:
            filtered.append(event)
            last_kept_event = event
            last_kept_time = event.get("absolute_time", 0)
            continue
        
        # Check time threshold
        current_time = event.get("absolute_time", 0)
        time_delta_ms = (current_time - last_kept_time) * 1000 if last_kept_time else 0
        
        # Check distance threshold
        dx = event["x"] - last_kept_event["x"]
        dy = event["y"] - last_kept_event["y"]
        distance = (dx**2 + dy**2)**0.5
        
        # Keep if either threshold exceeded
        if time_delta_ms >= target_interval_ms or distance >= min_distance_px:
            filtered.append(event)
            last_kept_event = event
            last_kept_time = current_time
    
    return filtered

def check_partial_or_full_match(assigned_letters: Dict[str, str], target_word: str) -> bool:
    """Check if assigned letters partially or fully match the target word.
    
    Partial match: assigned letters appear in order in the target word (subsequence),
                   even if there are blockers.
    Full match: assigned letters exactly match the target word.
    
    Args:
        assigned_letters: Dict mapping stroke indices to characters (may include blockers)
        target_word: The original word to match against
    
    Returns:
        True if assigned letters partially or fully match the target word
    """
    if not assigned_letters:
        return False
    
    # Build the written word (skipping blockers)
    written = build_written_word(assigned_letters)
    
    if not written:
        return False
    
    # Full match
    if written == target_word:
        return True
    
    # Partial match: check if written is a subsequence of target_word
    # (all characters appear in order in the target)
    target_idx = 0
    for char in written:
        # Find char in target_word starting from target_idx
        found = False
        while target_idx < len(target_word):
            if target_word[target_idx] == char:
                target_idx += 1
                found = True
                break
            target_idx += 1
        
        if not found:
            return False
    
    return True


def compute_correctness_and_written(assigned_letters: Dict[str, str], original_word: str) -> Tuple[bool, str]:
    """Centralized correctness + written-word computation.
    Returns (is_correct, written_word) applying the rule set:
    - No assigned letters -> correct, written = original
    - Partial/full subsequence match -> correct, written = original
    - Otherwise -> incorrect; written = "" if any blocker else the assigned letters string
    """
    if not assigned_letters:
        return True, original_word

    if check_partial_or_full_match(assigned_letters, original_word):
        return True, original_word

    if has_blocker(assigned_letters):
        return False, ""

    return False, build_written_word(assigned_letters)

def build_letter_segments(assigned_letters: Dict[str, str], num_events: int) -> List[dict]:
    """Build letter segments with first/last event indices"""
    if not assigned_letters:
        return []
    sorted_indices = get_sorted_letter_indices(assigned_letters)
    segments = []
    for i, start_idx in enumerate(sorted_indices):
        end_idx = sorted_indices[i + 1] - 1 if i < len(sorted_indices) - 1 else num_events - 1
        segments.append({
            'char': assigned_letters[str(start_idx)],
            'first_event': start_idx,
            'last_event': end_idx
        })
    return segments

def add_event_ids(pen_events: List[dict]) -> List[dict]:
    """Add event_id to each pen event (starting from 0)"""
    return [{**event, 'event_id': idx} for idx, event in enumerate(pen_events)]

def should_be_low_quality(assigned_letters: Dict[str, str], pen_events: List[dict]) -> bool:
    """Check if word should be marked as low-quality trainable.
    Returns True if:
    - First assigned letter is not on the first stroke, OR
    - Any assigned letter is a blocker (empty value)
    """
    if not assigned_letters or not pen_events:
        return False
    
    # Check for blockers
    if any(not char for char in assigned_letters.values()):
        return True
    
    # Check if first letter starts at first stroke
    sorted_indices = get_sorted_letter_indices(assigned_letters)
    if not sorted_indices:
        return False
    
    first_letter_idx = sorted_indices[0]
    stroke_starts, _ = find_stroke_indices(pen_events)
    
    if stroke_starts and first_letter_idx != stroke_starts[0]:
        return True
    
    return False

# =============================================================================
# LETTER OBJECT
# =============================================================================

@dataclass
class LetterObject:
    """Represents an assigned letter with its associated strokes"""
    char: str  # The Hebrew character (empty string = blocker)
    stroke_ids: List[int]  # List of stroke indices that belong to this letter
    
    def to_dict(self) -> dict:
        return {
            'char': self.char,
            'stroke_ids': self.stroke_ids
        }
    
    @classmethod
    def from_dict(cls, data: dict) -> 'LetterObject':
        return cls(
            char=data.get('char', ''),
            stroke_ids=data.get('stroke_ids', [])
        )

def get_stroke_id_for_event(event_idx: int, stroke_starts: List[int]) -> int:
    """Get the stroke ID (index) for a given event index"""
    for i in range(len(stroke_starts) - 1, -1, -1):
        if event_idx >= stroke_starts[i]:
            return i
    return 0

def letters_to_assigned_letters(letters: List[LetterObject], stroke_starts: List[int]) -> Dict[str, str]:
    """Convert letter objects to legacy assigned_letters format for backward compatibility"""
    assigned = {}
    for letter in letters:
        if letter.stroke_ids:
            # Use the first stroke's start event as the key
            first_stroke_idx = min(letter.stroke_ids)
            if first_stroke_idx < len(stroke_starts):
                event_idx = stroke_starts[first_stroke_idx]
                assigned[str(event_idx)] = letter.char
    return assigned

def assigned_letters_to_letters(assigned_letters: Dict[str, str], stroke_starts: List[int]) -> List[LetterObject]:
    """Convert legacy assigned_letters to letter objects"""
    if not assigned_letters:
        return []
    
    letters = []
    sorted_event_indices = sorted(int(k) for k in assigned_letters.keys())
    
    for event_idx in sorted_event_indices:
        char = assigned_letters[str(event_idx)]
        stroke_id = get_stroke_id_for_event(event_idx, stroke_starts)
        letters.append(LetterObject(char=char, stroke_ids=[stroke_id]))
    
    return letters

# =============================================================================
# DATA CLASSES
# =============================================================================

def _result_identity(data: dict) -> dict:
    """Normalize experiment/block identity from legacy and current run files."""
    data = data if isinstance(data, dict) else {}
    config = data.get('config')
    if not isinstance(config, dict):
        config = {}
    properties = config.get('properties')
    if not isinstance(properties, dict):
        properties = {}

    block_name = (
        data.get('block_name')
        or config.get('block_name')
        or config.get('name')
        or properties.get('experiment_name')
        or data.get('experiment_name')
        or 'Unknown'
    )
    experiment_name = (
        data.get('experiment_name')
        or config.get('experiment_name')
        or block_name
    )

    def positive_int(value, fallback):
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return fallback
        return parsed if parsed >= 1 else fallback

    block_index = positive_int(
        data.get('block_index', data.get('session_experiment_index')),
        1,
    )
    block_count = positive_int(
        data.get('block_count', data.get('session_experiment_count')),
        block_index,
    )
    return {
        'experiment_name': str(experiment_name),
        'experiment_id': data.get('experiment_id', config.get('experiment_id')),
        'block_name': str(block_name),
        'block_id': data.get('block_id', config.get('block_id')),
        'block_index': block_index,
        'block_count': max(block_count, block_index),
    }

@dataclass
class ParticipantData:
    """Encapsulates a participant's data"""
    file_path: str
    participant_number: str
    timestamp: str
    words: List[dict]
    calibration: Any = None
    group: Optional[str] = None
    age: Any = None
    gender: Optional[str] = None
    experiment_name: str = 'Unknown'
    experiment_id: Any = None
    block_name: str = 'Unknown'
    block_id: Any = None
    block_index: int = 1
    block_count: int = 1
    session_id: Optional[str] = None
    server_run_id: Optional[str] = None
    source_result_id: Optional[str] = None
    source_sha256: Optional[str] = None
    
    # Cached computations per word
    _stroke_cache: Dict[int, Tuple[List[int], List[int]]] = field(default_factory=dict, repr=False)
    _bounds_cache: Dict[int, Tuple[float, float, float, float]] = field(default_factory=dict, repr=False)
    
    @classmethod
    def from_file(cls, file_path: str) -> 'ParticipantData':
        """Load participant data from JSON file"""
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        # Handle both old (array) and new (dict with 'words') formats
        if isinstance(data, list):
            return cls(
                file_path=file_path,
                participant_number='Unknown',
                timestamp='Unknown',
                words=data,
                experiment_name='Unknown',
                block_name='Legacy data',
                source_sha256=_file_sha256(file_path),
            )
        else:
            identity = _result_identity(data)
            return cls(
                file_path=file_path,
                participant_number=data.get('participant_number', 'Unknown'),
                timestamp=data.get('timestamp', 'Unknown'),
                words=data.get('words', []),
                calibration=data.get('calibration'),
                group=data.get('group'),
                age=data.get('participant_age'),
                gender=data.get('participant_gender'),
                session_id=data.get('session_id'),
                server_run_id=data.get('server_run_id'),
                source_sha256=_file_sha256(file_path),
                **identity,
            )
    
    def get_stroke_indices(self, word_idx: int) -> Tuple[List[int], List[int]]:
        """Get cached stroke start/end indices for a word"""
        if word_idx not in self._stroke_cache:
            word_data = self.words[word_idx]
            pen_events = word_data.get('pen_events', [])
            slice_points = get_stroke_slice_points(word_data)
            self._stroke_cache[word_idx] = find_stroke_indices(pen_events, slice_points)
        return self._stroke_cache[word_idx]
    
    def get_bounds(self, word_idx: int) -> Tuple[float, float, float, float]:
        """Get cached bounds for a word"""
        if word_idx not in self._bounds_cache:
            pen_events = self.words[word_idx].get('pen_events', [])
            self._bounds_cache[word_idx] = calculate_bounds(pen_events)
        return self._bounds_cache[word_idx]


def bind_cloud_result_identity(participant, run, source):
    """Use verified server metadata for every cloud source, including legacy IDs."""
    digest = _file_sha256(participant.file_path)
    if not source.get('sha256') or digest != str(source['sha256']).lower():
        raise ValueError("Raw result checksum does not match the cloud result.")
    if not run.get('session_id'):
        raise ValueError("Cloud Run has no session ID.")
    if source.get('run_id') and str(source['run_id']) != str(run['id']):
        raise ValueError("Raw result belongs to a different cloud Run.")
    participant.server_run_id = str(run['id'])
    participant.source_result_id = source['id']
    participant.source_sha256 = digest
    participant.session_id = run['session_id']
    for attribute, key in (
        ('experiment_id', 'experiment_id'), ('experiment_name', 'source_experiment_name'),
        ('participant_number', 'participant_number'), ('age', 'participant_age'),
        ('gender', 'participant_gender'), ('block_count', 'block_count'),
    ):
        if run.get(key) is not None:
            setattr(participant, attribute, run[key])
    for key in ('block_id', 'block_index', 'block_name'):
        if key in source and (key == 'block_id' or source[key] is not None):
            setattr(participant, key, source[key])
    if source.get('result_timestamp') is not None:
        participant.timestamp = source['result_timestamp']


def _participant_offsets(participants: List[ParticipantData]) -> List[int]:
    offsets = []
    cursor = 0
    for participant in participants:
        offsets.append(cursor)
        cursor += len(participant.words)
    return offsets


def build_analysis_state(
    participants: List[ParticipantData],
    participant_indices: List[int],
    written_words: Dict[int, str],
    word_correctness: Dict[int, bool],
    train_mode: Dict[int, str],
    run_id: Optional[str] = None,
):
    """Serialize the editable Analyzer workspace for one participant run."""
    offsets = _participant_offsets(participants)
    sources = []
    for participant_index in participant_indices:
        participant = participants[participant_index]
        flat_index = offsets[participant_index]
        words = []
        for word_data in participant.words:
            annotation = {
                "letters": word_data.get("letters", []),
                "assigned_letters": word_data.get("assigned_letters", {}),
                "stroke_slices": word_data.get("stroke_slices", []),
                "trainability": train_mode.get(flat_index, "trainable"),
            }
            if flat_index in written_words:
                annotation["written_word"] = written_words[flat_index]
            if flat_index in word_correctness:
                annotation["correct"] = word_correctness[flat_index]
            words.append(annotation)
            flat_index += 1
        sources.append(
            {
                "result_id": participant.source_result_id,
                "raw_sha256": participant.source_sha256,
                "session_id": participant.session_id,
                "block_id": participant.block_id,
                "block_index": participant.block_index,
                "block_name": participant.block_name,
                "word_count": len(participant.words),
                "words": words,
            }
        )
    sources = sorted(sources, key=lambda item: item.get("block_index") or 0)
    identity_rows = [
        {
            "id": source.get("result_id"),
            "sha256": source.get("raw_sha256"),
            "block_index": source.get("block_index"),
        }
        for source in sources
    ]
    source_fingerprint = hashlib.sha256(
        json.dumps(
            identity_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    session_ids = {source.get("session_id") for source in sources if source.get("session_id")}
    experiment_ids = {
        str(participants[index].experiment_id)
        for index in participant_indices
        if participants[index].experiment_id is not None
    }
    return {
        "schema_version": "1.1",
        "analyzer_version": analyzer_version(),
        "run_id": run_id,
        "experiment_id": next(iter(experiment_ids)) if len(experiment_ids) == 1 else None,
        "session_id": next(iter(session_ids)) if len(session_ids) == 1 else None,
        "source_fingerprint": source_fingerprint,
        "sources": sources,
    }


def _state_digest(state):
    encoded = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _write_analysis_state(path, state):
    path = Path(path)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def apply_analysis_state(
    participants: List[ParticipantData],
    state: dict,
    written_words: Dict[int, str],
    word_correctness: Dict[int, bool],
    train_mode: Dict[int, str],
):
    """Merge a saved workspace into loaded raw results; absent/old state is safe."""
    if not isinstance(state, dict) or not isinstance(state.get("sources"), list):
        return 0
    offsets = _participant_offsets(participants)
    restored = 0
    for source in state["sources"]:
        if not isinstance(source, dict):
            continue
        match = None
        for index, participant in enumerate(participants):
            if source.get("session_id") != participant.session_id:
                continue
            source_result_id = source.get("result_id")
            if source_result_id and source_result_id != participant.source_result_id:
                continue
            source_sha256 = source.get("raw_sha256")
            if source_sha256 and source_sha256 != participant.source_sha256:
                continue
            source_block_id = source.get("block_id")
            if source_block_id and source_block_id == participant.block_id:
                match = index
                break
            if source.get("block_index") == participant.block_index:
                match = index
                break
        if match is None:
            continue
        saved_words = source.get("words", [])
        participant = participants[match]
        for word_index, annotation in enumerate(saved_words[:len(participant.words)]):
            if not isinstance(annotation, dict):
                continue
            word_data = participant.words[word_index]
            for key in ("letters", "assigned_letters", "stroke_slices"):
                if key in annotation:
                    word_data[key] = annotation[key]
            flat_index = offsets[match] + word_index
            if "written_word" in annotation:
                written_words[flat_index] = annotation["written_word"]
            if "correct" in annotation:
                word_correctness[flat_index] = bool(annotation["correct"])
            if annotation.get("trainability"):
                train_mode[flat_index] = annotation["trainability"]
            participant._stroke_cache.pop(word_index, None)
            participant._bounds_cache.pop(word_index, None)
            restored += 1
    return restored


def build_trainable_payload(
    participants: List[ParticipantData],
    participant_indices: List[int],
    written_words: Dict[int, str],
    word_correctness: Dict[int, bool],
    train_mode: Dict[int, str],
    run_id: Optional[str] = None,
):
    """Build a trainable artifact for an explicit set of source files."""
    offsets = _participant_offsets(participants)
    output = []
    for participant_index in participant_indices:
        participant = participants[participant_index]
        flat_idx = offsets[participant_index]
        participant_output = {
            'analyzer_version': analyzer_version(),
            'run_id': run_id or participant.server_run_id,
            'source_result_id': participant.source_result_id,
            'source_sha256': participant.source_sha256,
            'experiment_name': participant.experiment_name,
            'experiment_id': participant.experiment_id,
            'block_name': participant.block_name,
            'block_id': participant.block_id,
            'block_index': participant.block_index,
            'block_count': participant.block_count,
            'session_id': participant.session_id,
            'participant_number': participant.participant_number,
            'participant_age': participant.age,
            'participant_gender': participant.gender,
            'timestamp': participant.timestamp,
            'calibration': participant.calibration,
            'group': participant.group,
            'words': [],
        }
        for word_data in participant.words:
            assigned_letters = word_data.get('assigned_letters', {})
            original_word = word_data.get('word', '')
            written = written_words.get(flat_idx)
            is_correct = word_correctness.get(flat_idx)
            if written is None or is_correct is None:
                is_correct, written = compute_correctness_and_written(
                    assigned_letters, original_word
                )
            trainability = train_mode.get(flat_idx, 'trainable')
            pen_events = word_data.get('pen_events', [])
            slice_points = get_stroke_slice_points(word_data)
            stroke_starts, stroke_ends = find_stroke_indices(
                pen_events, slice_points
            )
            strokes = []
            for start_idx, end_idx in zip(stroke_starts, stroke_ends):
                stroke_events = []
                for event_index in range(start_idx, end_idx + 1):
                    if event_index < len(pen_events):
                        event = pen_events[event_index].copy()
                        event.pop('event_id', None)
                        stroke_events.append(event)
                strokes.append(
                    {
                        'stroke_id': len(strokes),
                        'events': downsample_stroke_events(
                            stroke_events,
                            target_interval_ms=25,
                            min_distance_px=3,
                        ),
                    }
                )
            participant_output['words'].append(
                {
                    'written_word': written,
                    'trainability': trainability,
                    'audio_start_time': word_data.get('audio_start_time'),
                    'audio_end_time': word_data.get('audio_end_time'),
                    'strokes': strokes,
                    'letters': word_data.get('letters', []),
                }
            )
            flat_idx += 1
        output.append(participant_output)
    return output[0] if len(output) == 1 else output


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def write_analysis_finalize_bundle(
    bundle_path,
    *,
    run_id,
    session_id,
    completed,
    source_fingerprint,
    state_path,
    csv_path,
    trainable_path,
):
    """Create the single, checksummed payload used by atomic finalization."""
    sources = {
        "analysis_state.json": Path(state_path),
        "analysis.csv": Path(csv_path),
        "trainable.json": Path(trainable_path),
    }
    manifest = {
        "schema_version": "1.0",
        "analyzer_version": analyzer_version(),
        "run_id": str(run_id),
        "session_id": str(session_id),
        "completed": bool(completed),
        "source_fingerprint": str(source_fingerprint),
        "files": {
            name: {"sha256": _file_sha256(path)} for name, path in sources.items()
        },
    }
    bundle_path = Path(bundle_path)
    temporary = bundle_path.with_suffix(".part")
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2),
        )
        for name, source in sources.items():
            archive.write(source, name)
    temporary.replace(bundle_path)
    return manifest


def write_analysis_csv(
    participants: List[ParticipantData],
    participant_indices: List[int],
    output_path,
):
    """Write the current Analyzer state for selected source files without dialogs."""
    selected = [participants[index] for index in participant_indices]
    max_word_letters = max(
        (
            len(str(word.get('word', '') or ''))
            for participant in selected
            for word in participant.words
        ),
        default=0,
    )
    with open(output_path, 'w', newline='', encoding='utf-8-sig') as csvfile:
        writer = csv.writer(csvfile)
        header = [
            'Exp Step', 'Experiment', 'Experiment ID', 'Block', 'Block ID',
            'Block Index', 'Block Count', 'Session ID', 'Participant', 'Age',
            'Gender', 'Word', 'Group', 'Cell', 'Correct', 'Written Word',
            'Reading End', 'Writing Start', 'Writing End', 'Strokes',
            'Avg Interval', 'Total writing time', 'Total air time', 'Total Stroke time',
        ]
        for letter_index in range(1, max_word_letters + 1):
            header.extend(
                [
                    f'Written Letter {letter_index}',
                    f'Letter {letter_index} Start',
                    f'Letter {letter_index} End',
                ]
            )
        header.append('Screenshot File')
        writer.writerow(header)

        for participant in selected:
            for word_index, word_data in enumerate(participant.words):
                pen_events = word_data.get('pen_events', [])
                audio_start = (
                    word_data.get('audio_start_time')
                    or (pen_events[0]['absolute_time'] if pen_events else 0)
                )
                audio_end = word_data.get('audio_end_time')
                stroke_starts, stroke_ends = find_stroke_indices(
                    pen_events, get_stroke_slice_points(word_data)
                )
                first_stroke_time = (
                    pen_events[stroke_starts[0]]['absolute_time']
                    if stroke_starts else audio_start
                )
                writing_start = (
                    first_stroke_time - audio_start if stroke_starts else 0
                )
                writing_end = (
                    pen_events[stroke_ends[-1]]['absolute_time'] - audio_start
                    if stroke_ends else writing_start
                )
                reading_end = (audio_end - audio_start) if audio_end else 0
                if len(stroke_starts) > 1:
                    intervals = [
                        pen_events[stroke_starts[index]]['absolute_time']
                        - pen_events[stroke_starts[index - 1]]['absolute_time']
                        for index in range(1, len(stroke_starts))
                    ]
                    average_interval = sum(intervals) / len(intervals) * 1000
                else:
                    average_interval = 0

                assigned_letters = word_data.get('assigned_letters', {})
                letter_triplets = []
                if assigned_letters and pen_events:
                    sorted_indices = get_sorted_letter_indices(assigned_letters)
                    last_event_index = (
                        stroke_ends[-1] if stroke_ends else len(pen_events) - 1
                    )
                    for index, start_index in enumerate(sorted_indices):
                        character = assigned_letters[str(start_index)]
                        end_index = (
                            sorted_indices[index + 1] - 1
                            if index < len(sorted_indices) - 1
                            else last_event_index
                        )
                        start_ms = int(
                            (pen_events[start_index]['absolute_time'] - audio_start)
                            * 1000
                        )
                        end_ms = int(
                            (pen_events[end_index]['absolute_time'] - audio_start)
                            * 1000
                        )
                        letter_triplets.append(
                            (character, str(start_ms), str(end_ms))
                        )
                letter_columns = []
                for index in range(max_word_letters):
                    if index < len(letter_triplets):
                        letter_columns.extend(letter_triplets[index])
                    else:
                        letter_columns.extend(['', '', ''])
                original_word = word_data.get('word', '')
                written_word = ''.join(
                    character for character, _start, _end in letter_triplets
                    if character
                )
                if not written_word:
                    correct_value = 'unknown'
                else:
                    correct_value = str(written_word == original_word)
                row = [
                    word_index + 1,
                    participant.experiment_name,
                    participant.experiment_id or '',
                    participant.block_name,
                    participant.block_id or '',
                    participant.block_index,
                    participant.block_count,
                    participant.session_id or '',
                    participant.participant_number,
                    participant.age or '',
                    participant.gender or '',
                    original_word,
                    word_data.get('group', ''),
                    word_data.get('cell', ''),
                    correct_value,
                    written_word,
                    format_time(reading_end),
                    format_time(writing_start),
                    format_time(writing_end),
                    len(stroke_starts),
                    f'{average_interval:.1f}',
                ]
                writer.writerow(row + [f'{value:.3f}' for value in raw_writing_times_ms(pen_events)] + letter_columns + [''])

# =============================================================================
# CANVAS
# =============================================================================

class AnimationCanvas(QWidget):
    """Canvas for drawing animated pen strokes with selection support"""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(800, 600)
        self.setStyleSheet("background-color: white;")
        
        self.pen_events: List[dict] = []
        self.current_event_index = 0
        self.word_info: dict = {}
        
        # Letter objects (new system)
        self.letters: List[LetterObject] = []
        
        # Stroke selection state
        self.selected_strokes: Set[int] = set()  # Set of selected stroke indices
        self.stroke_starts: List[int] = []
        self.stroke_ends: List[int] = []
        
        # Transform state (cached)
        self._transform: Optional[Tuple[float, float, float, float, float, float, float]] = None
        self.parent_player = parent
    
    def load_word_data(self, word_data: dict):
        """Load pen data for a word"""
        self.word_info = {
            "word": word_data.get("word", ""),
            "cell": word_data.get("cell", 0),
            "audio_start_time": word_data.get("audio_start_time"),
            "audio_end_time": word_data.get("audio_end_time")
        }
        self.pen_events = word_data.get("pen_events", [])
        
        # Calculate stroke indices
        slice_points = get_stroke_slice_points(word_data)
        self.stroke_starts, self.stroke_ends = find_stroke_indices(self.pen_events, slice_points)
        
        # Load letters (new format) or convert from legacy assigned_letters
        if "letters" in word_data:
            self.letters = [LetterObject.from_dict(l) for l in word_data["letters"]]
        elif "assigned_letters" in word_data:
            self.letters = assigned_letters_to_letters(
                word_data["assigned_letters"], 
                self.stroke_starts
            )
        else:
            self.letters = []
        
        self.current_event_index = 0
        self._transform = None  # Invalidate cache
        
        # Select first stroke by default
        self.selected_strokes = {0} if self.stroke_starts else set()
        
        self.update()
    
    def set_event_index(self, index: int):
        """Set which events to display (0 to index)"""
        self.current_event_index = max(0, min(index, len(self.pen_events)))
        self.update()
    
    def get_selected_strokes(self) -> List[int]:
        """Get list of selected stroke indices in order"""
        return sorted(self.selected_strokes)
    
    def select_stroke(self, stroke_idx: int, add_to_selection: bool = False):
        """Select a stroke, optionally adding to current selection"""
        if stroke_idx < 0 or stroke_idx >= len(self.stroke_starts):
            return
        
        if add_to_selection:
            if stroke_idx in self.selected_strokes:
                # Clicking selected stroke in group mode: deselect unless it's the only one
                if len(self.selected_strokes) > 1:
                    self.selected_strokes.remove(stroke_idx)
            else:
                self.selected_strokes.add(stroke_idx)
        else:
            # Single selection mode
            self.selected_strokes = {stroke_idx}
        
        # Update event index to first event of first selected stroke
        if self.selected_strokes:
            first_selected = min(self.selected_strokes)
            self.current_event_index = self.stroke_starts[first_selected]
            if self.parent_player:
                self.parent_player.event_slider.blockSignals(True)
                self.parent_player.event_slider.setValue(self.current_event_index)
                self.parent_player.event_slider.blockSignals(False)
                self.parent_player.current_event_index = self.current_event_index
                self.parent_player.canvas.set_event_index(self.current_event_index)
                self.parent_player.update_info()
                self.parent_player._update_canvas_title()
        
        self.update()
    
    def select_next_stroke(self, add_to_selection: bool = False):
        """Select the next stroke (to the left in RTL)"""
        if not self.stroke_starts:
            return
        
        current_max = max(self.selected_strokes) if self.selected_strokes else -1
        next_stroke = current_max + 1
        
        if next_stroke < len(self.stroke_starts):
            self.select_stroke(next_stroke, add_to_selection)
    
    def select_prev_stroke(self, add_to_selection: bool = False):
        """Select the previous stroke (to the right in RTL)"""
        if not self.stroke_starts:
            return
        
        current_min = min(self.selected_strokes) if self.selected_strokes else len(self.stroke_starts)
        prev_stroke = current_min - 1
        
        if prev_stroke >= 0:
            self.select_stroke(prev_stroke, add_to_selection)
    
    def get_stroke_for_event(self, event_idx: int) -> int:
        """Get stroke index for an event index"""
        for i in range(len(self.stroke_starts) - 1, -1, -1):
            if event_idx >= self.stroke_starts[i]:
                return i
        return 0
    
    def _ensure_transform(self) -> Tuple[float, float, float, float, float, float, float]:
        """Ensure transform is calculated, returns (scale, offset_x, offset_y, min_x, min_y, data_width, data_height)"""
        if self._transform is None and self.pen_events:
            min_x, min_y, max_x, max_y = calculate_bounds(self.pen_events)
            data_width = max_x - min_x
            data_height = max_y - min_y

            top_padding = 20
            bottom_padding = 70  # keep room for letter labels row
            side_padding = CANVAS_PADDING

            avail_w = max(1, self.width() - 2 * side_padding)
            avail_h = max(1, self.height() - top_padding - bottom_padding)

            if data_width > 0 and data_height > 0:
                fit_scale = min(avail_w / data_width, avail_h / data_height)
            elif data_width > 0:
                fit_scale = avail_w / data_width
            elif data_height > 0:
                fit_scale = avail_h / data_height
            else:
                fit_scale = 1.0

            scale = max(0.001, min(fit_scale * CANVAS_WORD_SCALE, 1.0))

            scaled_w = data_width * scale
            scaled_h = data_height * scale
            offset_x = (self.width() - scaled_w) / 2.0
            offset_y = top_padding + (avail_h - scaled_h) / 2.0

            self._transform = (scale, offset_x, offset_y, min_x, min_y, data_width, data_height)
        
        return self._transform or (1.0, CANVAS_PADDING, CANVAS_PADDING, 0, 0, 0, 0)
    
    def transform_point(self, x: float, y: float) -> Tuple[float, float]:
        """Transform data coordinates to screen coordinates"""
        scale, offset_x, offset_y, min_x, min_y, _, _ = self._ensure_transform()
        screen_x = (x - min_x) * scale + offset_x
        screen_y = (y - min_y) * scale + offset_y
        return screen_x, screen_y

    def inverse_transform_point(self, screen_x: float, screen_y: float) -> Tuple[float, float]:
        """Transform screen coordinates to data coordinates"""
        scale, offset_x, offset_y, min_x, min_y, _, _ = self._ensure_transform()
        x = (screen_x - offset_x) / scale + min_x if scale > 0 else min_x
        y = (screen_y - offset_y) / scale + min_y if scale > 0 else min_y
        return x, y

    def get_stroke_from_point(self, pos) -> Optional[int]:
        """Find the stroke index closest to the given position"""
        if not self.pen_events:
            return None
        
        scale, _, _, _, _, _, _ = self._ensure_transform()
        click_x, click_y = self.inverse_transform_point(pos.x(), pos.y())
        min_dist = float('inf')
        closest_stroke_idx = None
        current_stroke_idx = 0
        
        for i, event in enumerate(self.pen_events):
            current_stroke_idx = self.get_stroke_for_event(i)
            
            if event["type"] in ("press", "move"):
                dist = math.sqrt((click_x - event["x"])**2 + (click_y - event["y"])**2)
                if dist < min_dist:
                    min_dist = dist
                    closest_stroke_idx = current_stroke_idx
        
        threshold = 50 / scale if scale > 0 else 50
        return closest_stroke_idx if min_dist < threshold else None

    def get_letter_at_position(self, pos) -> Optional[int]:
        """Find letter index at the given screen position (for the letter labels below canvas)"""
        if not self.letters:
            return None
        
        scale, offset_x, offset_y, _, _, _, data_height = self._ensure_transform()
        drawing_bottom = offset_y + data_height * scale
        letters_y_pos = min(int(drawing_bottom + LETTER_Y_OFFSET), self.height() - 10)
        
        # Check if click is near the letters row
        if abs(pos.y() - letters_y_pos) > HIT_THRESHOLD_PX:
            return None
        
        # Calculate average x position for each letter
        for idx, letter in enumerate(self.letters):
            if not letter.stroke_ids:
                continue
            
            # Get events for this letter's strokes
            sum_x, count = 0.0, 0
            for stroke_id in letter.stroke_ids:
                if stroke_id < len(self.stroke_starts):
                    start_evt = self.stroke_starts[stroke_id]
                    end_evt = self.stroke_ends[stroke_id] if stroke_id < len(self.stroke_ends) else len(self.pen_events) - 1
                    
                    for j in range(start_evt, end_evt + 1):
                        if j < len(self.pen_events):
                            evt = self.pen_events[j]
                            if evt["type"] in ("press", "move", "release"):
                                screen_x, _ = self.transform_point(evt["x"], evt["y"])
                                sum_x += screen_x
                                count += 1
            
            if count > 0:
                avg_x = sum_x / count
                if abs(pos.x() - avg_x) < HIT_THRESHOLD_PX:
                    return idx
        
        return None

    def mousePressEvent(self, event):
        """Handle mouse press - select stroke or edit letter"""
        if event.button() != Qt.LeftButton:
            return
        
        # Check if clicked on a letter label
        letter_idx = self.get_letter_at_position(event.pos())
        if letter_idx is not None:
            # Single click on letter - select its strokes
            letter = self.letters[letter_idx]
            self.selected_strokes = set(letter.stroke_ids)
            if self.selected_strokes and self.parent_player:
                first_stroke = min(self.selected_strokes)
                self.current_event_index = self.stroke_starts[first_stroke]
                self.parent_player.event_slider.blockSignals(True)
                self.parent_player.event_slider.setValue(self.current_event_index)
                self.parent_player.event_slider.blockSignals(False)
                self.parent_player.current_event_index = self.current_event_index
                self.parent_player.canvas.set_event_index(self.current_event_index)
                self.parent_player.update_info()
                self.parent_player._update_canvas_title()
            self.update()
            return
        
        # Check if clicked on a stroke
        stroke_idx = self.get_stroke_from_point(event.pos())
        if stroke_idx is not None:
            # Check modifiers for group selection
            add_to_selection = bool(event.modifiers() & Qt.ShiftModifier) or bool(
                self.parent_player and self.parent_player.group_select_mode
            )
            self.select_stroke(stroke_idx, add_to_selection)
                    
    def mouseDoubleClickEvent(self, event):
        """Handle double click - edit letter assignment"""
        if event.button() != Qt.LeftButton:
            return
        
        # Check if double-clicked on a letter label
        letter_idx = self.get_letter_at_position(event.pos())
        if letter_idx is not None and self.parent_player:
            self.parent_player.edit_letter(letter_idx)
            return
        
        # Double-click on stroke - no longer assigns letter (use button instead)

    def resizeEvent(self, event):
        """Handle resize - invalidate transform cache"""
        self._transform = None
        super().resizeEvent(event)

    def paintEvent(self, event):
        """Draw the pen strokes up to current event, with selected strokes highlighted"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), Qt.white)
        
        if not self.pen_events:
            painter.setPen(QPen(Qt.gray))
            painter.setFont(QFont("Arial", 16))
            painter.drawText(self.rect(), Qt.AlignCenter, "No pen data loaded")
            return
        
        # Ensure transform is calculated
        self._transform = None  # Recalculate on paint
        scale, offset_x, offset_y, min_x, min_y, data_width, data_height = self._ensure_transform()
        
        # Draw strokes with selection highlighting
        last_point = None
        current_stroke_idx = 0
        stroke_start_set = set(self.stroke_starts)
        
        for i, event_data in enumerate(self.pen_events):
            screen_x, screen_y = self.transform_point(event_data["x"], event_data["y"])
            point = QPointF(screen_x, screen_y)
            pen_width = max(1, int(event_data["pressure"] * 5))
            
            # Track current stroke, including virtual starts from slicing
            if i in stroke_start_set:
                current_stroke_idx = self.get_stroke_for_event(i)
                if i != 0:
                    last_point = None
            
            # Determine color based on selection and timeline
            is_selected = current_stroke_idx in self.selected_strokes
            is_past = i <= self.current_event_index
            
            if is_selected:
                color = STROKE_SELECTED_COLOR
                pen_width = max(2, pen_width + 1)  # Make selected strokes slightly thicker
            elif is_past:
                color = Qt.black
            else:
                color = STROKE_FUTURE_COLOR
            
            if event_data["type"] == "press":
                last_point = point
            elif event_data["type"] == "move":
                if last_point is not None:
                    painter.setPen(QPen(color, pen_width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                    painter.drawLine(last_point, point)
                last_point = point
            elif event_data["type"] == "release":
                if last_point is not None:
                    painter.setPen(QPen(color, pen_width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                    painter.drawLine(last_point, point)
                last_point = None
        
        # Draw current position indicator
        if self.current_event_index < len(self.pen_events):
            current = self.pen_events[self.current_event_index]
            screen_x, screen_y = self.transform_point(current["x"], current["y"])
            painter.setPen(QPen(Qt.red, 2))
            painter.setBrush(QBrush(Qt.red))
            painter.drawEllipse(QPointF(screen_x, screen_y), 5, 5)

        # Draw letter assignments
        if self.letters:
            drawing_bottom = offset_y + data_height * scale
            y_pos = min(int(drawing_bottom + LETTER_Y_OFFSET), self.height() - 10)
            
            painter.setFont(QFont("Arial", 24, QFont.Bold))
            
            # First pass: calculate average x positions for all letters
            letter_positions = []  # List of (avg_x, letter, is_selected)
            for letter in self.letters:
                if not letter.stroke_ids:
                    continue
                
                # Calculate average x position for this letter's strokes
                sum_x, count = 0.0, 0
                for stroke_id in letter.stroke_ids:
                    if stroke_id < len(self.stroke_starts):
                        start_evt = self.stroke_starts[stroke_id]
                        end_evt = self.stroke_ends[stroke_id] if stroke_id < len(self.stroke_ends) else len(self.pen_events) - 1
                        
                        for j in range(start_evt, end_evt + 1):
                            if j < len(self.pen_events):
                                evt = self.pen_events[j]
                                if evt["type"] in ("press", "move", "release"):
                                    screen_x, _ = self.transform_point(evt["x"], evt["y"])
                                    sum_x += screen_x
                                    count += 1
                
                if count > 0:
                    avg_x = sum_x / count
                    is_selected = bool(self.selected_strokes & set(letter.stroke_ids))
                    letter_positions.append((avg_x, letter, is_selected))
            
            # Second pass: adjust positions to avoid overlap
            min_spacing = 25  # Minimum pixels between letter centers
            adjusted_positions = []
            for i, (x, letter, is_selected) in enumerate(letter_positions):
                adjusted_x = x
                # Check against all previously placed letters
                for prev_x, _, _ in adjusted_positions:
                    if abs(adjusted_x - prev_x) < min_spacing:
                        # Push this letter to the right if too close
                        if adjusted_x >= prev_x:
                            adjusted_x = prev_x + min_spacing
                        else:
                            adjusted_x = prev_x - min_spacing
                adjusted_positions.append((adjusted_x, letter, is_selected))
            
            # Third pass: draw letters at adjusted positions
            for adjusted_x, letter, is_selected in adjusted_positions:
                if is_selected:
                    painter.setPen(QPen(STROKE_SELECTED_COLOR))
                else:
                    painter.setPen(QPen(LETTER_COLOR))
                
                display_char = letter.char if letter.char else '|'
                painter.drawText(int(adjusted_x) - 10, y_pos, display_char)

# =============================================================================
# MAIN WINDOW
# =============================================================================


def experiment_sidebar_heading(participants) -> str:
    """Return the experiment heading shown once above the Block tree."""
    names = []
    for participant in participants or []:
        name = str(getattr(participant, "experiment_name", "") or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return "Experiment: —"
    if len(names) == 1:
        return f"Experiment: {names[0]}"
    return "Experiments: " + ", ".join(names)


def block_sidebar_label(participant) -> str:
    """Keep each top-level tree item scoped to its Block name only."""
    return str(getattr(participant, "block_name", "") or "Unnamed Block").strip()

class PenDataPlayer(QMainWindow):
    """Pen data player with animation control"""
    
    def __init__(self):
        super().__init__()
        # Data
        self.participants: List[ParticipantData] = []
        self.pen_data: List[dict] = []  # Flattened word list
        self.word_to_participant: Dict[int, int] = {}
        
        # State
        self.current_word_index = -1
        self.current_event_index = 0
        self.total_events = 0
        self.is_playing = False
        self.ctrl_arrow_hold_start: Dict[int, float] = {}
        
        # Annotations (keyed by flattened word index)
        self.word_correctness: Dict[int, bool] = {}
        self.written_words: Dict[int, str] = {}
        self.train_mode: Dict[int, str] = {}
        
        # Selection mode
        self.group_select_mode = False
        self.analysis_context = None
        self.analysis_context_saved = False
        self._pending_analysis_states = []
        self._context_sources_by_path = {}
        self._last_cloud_state_sha = {}
        self._pending_drafts = {}
        self._workspace_id = uuid.uuid4().hex
        self._closing_analysis = False
        
        self._init_ui()
        self.analysis_save_timer = QTimer(self)
        self.analysis_save_timer.setInterval(15000)
        self.analysis_save_timer.timeout.connect(self._autosave_cloud_analysis_state)

    def set_analysis_context(self, context):
        self.analysis_save_timer.stop()
        self._last_cloud_state_sha.clear()
        self._pending_drafts.clear()
        self._workspace_id = uuid.uuid4().hex
        self.analysis_context = context if isinstance(context, dict) else None
        self.analysis_context_saved = False
        self._pending_analysis_states = []
        self._context_sources_by_path = {}
        for run in (self.analysis_context or {}).get('runs', []):
            for source in run.get('results', []):
                source_path = source.get('path')
                if source_path:
                    self._context_sources_by_path[os.path.normcase(os.path.abspath(source_path))] = {
                        **source,
                        'run_id': run.get('id'),
                    }
            state_path = run.get('analysis_state_path')
            if not state_path:
                continue
            try:
                with open(state_path, 'r', encoding='utf-8') as state_file:
                    self._pending_analysis_states.append(json.load(state_file))
            except (OSError, ValueError) as exc:
                print(f"Could not load saved analysis state {state_path}: {exc}")

    def _restore_pending_analysis_states(self, local_draft=False):
        restored = 0
        for state in self._pending_analysis_states:
            restored += apply_analysis_state(
                self.participants,
                state,
                self.written_words,
                self.word_correctness,
                self.train_mode,
            )
        self._pending_analysis_states = []
        # Opening a second window must not publish a new revision. Capture the
        # loaded state before any optional recovery is applied.
        for run in (self.analysis_context or {}).get("runs", []):
            key = str(run["id"])
            if key in self._last_cloud_state_sha or key in self._pending_drafts:
                continue
            indices = self._participant_indices_for_run(run)
            if indices and (run.get("analysis_etag") or not local_draft):
                self._last_cloud_state_sha[key] = _state_digest(self._state_for_run(run, indices))
        if restored:
            print(f"Restored Analyzer edit state for {restored} word(s).")

    def _offer_local_analysis_recovery(self):
        """Offer preserved edits only after matching every immutable raw source."""
        from analysis_recovery import find_latest_recoverable_analysis
        from datetime import datetime

        if not self.analysis_context:
            return 0
        offered = getattr(self, '_offered_recovery_paths', set())
        self._offered_recovery_paths = offered
        restored = 0
        for run in self.analysis_context.get('runs', []):
            indices = self._participant_indices_for_run(run)
            selected = [self.participants[index] for index in indices]
            candidate = find_latest_recoverable_analysis(run, selected)
            if candidate is None or str(candidate.metadata_path) in offered:
                continue
            offered.add(str(candidate.metadata_path))
            current = build_analysis_state(
                self.participants, indices, self.written_words,
                self.word_correctness, self.train_mode, run_id=run['id'],
            )
            if current['sources'] == candidate.state['sources']:
                continue
            saved_at = datetime.fromtimestamp(candidate.created_at).strftime('%Y-%m-%d %H:%M')
            answer = QMessageBox.question(
                self, "Recover Saved Analysis",
                f"A local analysis saved on {saved_at} was not uploaded.\n\n"
                "Restore its saved edits for this participant? This replaces the "
                "currently open edits. Save the analysis afterwards to upload it. "
                "The original local copy will be kept.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                restored += apply_analysis_state(
                    self.participants, candidate.state, self.written_words,
                    self.word_correctness, self.train_mode,
                )
                self.analysis_context_saved = False
        return restored

    def _participant_indices_for_run(self, run):
        """Resolve cloud sources by immutable Run ID, with legacy-only fallback."""
        run_id = str(run.get('id'))
        exact = [
            index for index, participant in enumerate(self.participants)
            if participant.server_run_id and str(participant.server_run_id) == run_id
        ]
        if exact:
            return exact
        # Never mix known cloud Runs merely because their legacy session labels
        # collide. Session matching exists only for old context files lacking IDs.
        if any(participant.server_run_id for participant in self.participants):
            return []
        return [
            index for index, participant in enumerate(self.participants)
            if participant.session_id == run.get('session_id')
        ]

    def _state_for_run(self, run, indices):
        return build_analysis_state(
            self.participants, indices, self.written_words, self.word_correctness,
            self.train_mode, run_id=run["id"],
        )

    def _save_cloud_analysis_state(self, api=None, *, automatic=False):
        if not self.analysis_context or not self.participants:
            return []
        from analysis_sync_queue import enqueue_analysis_state
        output_root = os.path.abspath(self.analysis_context['output_dir'])
        errors = []
        submitted = {}
        for run in self.analysis_context.get('runs', []):
            key = str(run["id"])
            participant_indices = self._participant_indices_for_run(run)
            if not participant_indices:
                if not automatic:
                    raise RuntimeError(f"No loaded result files match Run {key}.")
                continue
            state = self._state_for_run(run, participant_indices)
            digest = _state_digest(state)
            pending = self._pending_drafts.get(key)
            if not pending and self._last_cloud_state_sha.get(key) == digest:
                continue
            if pending and pending["digest"] == digest and pending.get("failure") and automatic:
                errors.append(pending["failure"])
                continue
            if not pending or pending["digest"] != digest:
                pending = {"digest": digest, "request_id": str(uuid.uuid4())}
            state_path = Path(output_root) / key / "analysis_state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            _write_analysis_state(state_path, state)
            enqueue_analysis_state(
                key, state_path, base_etag=run.get("analysis_etag"),
                request_id=pending["request_id"], workspace_id=self._workspace_id,
            )
            self._pending_drafts[key] = pending
            submitted[key] = (pending["request_id"], digest)
        if not submitted:
            return errors
        if api is None:
            from autoscript_api import AutoScriptAPI
            api = AutoScriptAPI(base_url=self.analysis_context.get('api_url'), timeout=60)
        _, upload_errors, _ = self._sync_workspace(api, submitted)
        return errors + upload_errors

    def _sync_workspace(self, api, submitted):
        """An older retry can advance the ETag without confirming today's edit."""
        from analysis_sync_queue import drain_analysis_queue
        count, errors, outcomes = drain_analysis_queue(api, workspace_id=self._workspace_id)
        for run in self.analysis_context.get('runs', []):
            key = str(run["id"])
            outcome = outcomes.get(key, {})
            if outcome.get("etag"):
                run["analysis_etag"] = outcome["etag"]
                run["analysis_revision"] = outcome.get("revision")
            if key not in submitted:
                continue
            request_id, digest = submitted[key]
            if outcome.get("_queue_request_id") == request_id and outcome.get("etag"):
                self._last_cloud_state_sha[key] = digest
                self._pending_drafts.pop(key, None)
            elif not errors:
                raise RuntimeError("Cloud save was not confirmed. The local copy was kept.")
            elif self._pending_drafts.get(key, {}).get("request_id") == request_id:
                self._pending_drafts[key]["failure"] = next((
                    error for error in errors
                    if error.request_id == request_id and error.category in {"conflict", "rejected"}
                ), None)
        return count, errors, outcomes

    def _autosave_cloud_analysis_state(self):
        if self._closing_analysis:
            return
        try:
            if self.analysis_context:
                errors = self._save_cloud_analysis_state(automatic=True)
                if errors:
                    self.statusBar().showMessage(f"Cloud save incomplete. {errors[0]}")
                    return
            else:
                self._save_local_analysis_state()
            self.statusBar().clearMessage()
        except Exception as exc:
            self.statusBar().showMessage(f"Autosave failed. {exc}")
            print(f"Analyzer edit-state autosave failed: {exc}")

    def _save_local_analysis_state(self):
        if self.analysis_context or not self.participants:
            return None
        from analysis_local_state import save_local_analysis_state
        state = build_analysis_state(
            self.participants,
            list(range(len(self.participants))),
            self.written_words,
            self.word_correctness,
            self.train_mode,
        )
        return save_local_analysis_state(
            [participant.file_path for participant in self.participants], state
        )

    def _restore_local_analysis_state(self):
        if self.analysis_context or not self.participants:
            return 0
        from analysis_local_state import load_local_analysis_state
        record = load_local_analysis_state(
            [participant.file_path for participant in self.participants]
        )
        if not record:
            return 0
        return apply_analysis_state(
            self.participants,
            record.get('state'),
            self.written_words,
            self.word_correctness,
            self.train_mode,
        )

    def _try_associate_manual_sources(self):
        """Associate manually opened files only when every exact hash resolves."""
        if self.analysis_context or not self.participants:
            return False
        try:
            from analysis_local_state import file_sha256
            from app_paths import ensure_dir, user_data_dir
            from autoscript_api import APIError, AutoScriptAPI

            hashes = [file_sha256(participant.file_path) for participant in self.participants]
            api = AutoScriptAPI(timeout=10)
            resolution = api.resolve_run_results_by_sha(hashes)
            matches = resolution.get('results', []) if isinstance(resolution, dict) else []
            by_run = {}
            for match in matches:
                run_id = match.get('run_id')
                if run_id and match.get('sha256') in hashes:
                    by_run.setdefault(str(run_id), {}).setdefault(
                        match.get('sha256'), []
                    ).append(match)
            candidates = {}
            for candidate_run_id, by_hash in by_run.items():
                if any(len(by_hash.get(digest, [])) != 1 for digest in hashes):
                    continue
                candidate = [by_hash[digest][0] for digest in hashes]
                if (
                    len({item.get('id') for item in candidate}) == len(candidate)
                    and len({item.get('block_index') for item in candidate}) == len(candidate)
                ):
                    candidates[candidate_run_id] = candidate
            if not candidates:
                return False
            runs = {
                candidate_run_id: api.get_experiment_run(candidate_run_id)
                for candidate_run_id in candidates
            }
            if len(candidates) == 1:
                run_id = next(iter(candidates))
            else:
                labels = {}
                for candidate_run_id, candidate_run in runs.items():
                    label = (
                        f"{candidate_run.get('source_experiment_name', 'Experiment')} — "
                        f"participant {candidate_run.get('participant_number', '?')} — "
                        f"{candidate_run.get('session_id', '')} — {candidate_run_id[:8]}"
                    )
                    labels[label] = candidate_run_id
                chosen, accepted = QInputDialog.getItem(
                    self,
                    "Associate Analysis",
                    "These exact files occur in more than one cloud Run. Choose one:",
                    sorted(labels),
                    0,
                    False,
                )
                if not accepted:
                    return False
                run_id = labels[chosen]
            selected = candidates[run_id]
            run = runs[run_id]
            context_run = {
                'id': run_id,
                'session_id': run.get('session_id'),
                'analysis_etag': None,
                'analysis_revision': 0,
                'results': [],
            }
            for participant, digest, match in zip(self.participants, hashes, selected):
                bind_cloud_result_identity(participant, run, match)
                context_run['results'].append({
                    **match,
                    'path': participant.file_path,
                })
            try:
                saved = api.get_run_analysis_state(run_id)
            except APIError as exc:
                if exc.status_code != 404:
                    raise
            else:
                context_run['analysis_etag'] = saved.get('etag')
                context_run['analysis_revision'] = saved.get('revision', 0)
                self._pending_analysis_states.append(saved['state'])
            output_dir = ensure_dir(
                user_data_dir() / 'analyzer_exports' / f'manual_{uuid.uuid4().hex[:10]}'
            )
            self.analysis_context = {
                'api_url': api.base_url,
                'experiment_id': str(run.get('experiment_id')),
                'experiment_name': run.get('source_experiment_name'),
                'runs': [context_run],
                'output_dir': str(output_dir),
            }
            print(f"Associated manual Analyzer inputs with cloud Run {run_id} by SHA-256.")
            return True
        except Exception as exc:
            print(f"Manual cloud association was unavailable: {exc}")
            return False

    def _finalize_cloud_analysis(self, completed=True, existing_policy="keep"):
        if not self.analysis_context:
            return
        from autoscript_api import AutoScriptAPI

        api = AutoScriptAPI(
            base_url=self.analysis_context.get('api_url'),
            timeout=60,
        )
        output_root = os.path.abspath(self.analysis_context['output_dir'])
        os.makedirs(output_root, exist_ok=True)
        from analysis_sync_queue import enqueue_analysis_finalize
        submitted = {}
        for run in self.analysis_context.get('runs', []):
            session_id = run.get('session_id')
            participant_indices = self._participant_indices_for_run(run)
            if not participant_indices:
                raise RuntimeError(
                    f"No loaded result files match session {session_id}."
                )
            run_dir = os.path.join(output_root, str(run['id']))
            os.makedirs(run_dir, exist_ok=True)
            csv_path = os.path.join(run_dir, 'analysis.csv')
            json_path = os.path.join(run_dir, 'trainable.json')
            state_path = os.path.join(run_dir, 'analysis_state.json')
            bundle_path = os.path.join(run_dir, 'analysis_finalize.zip')
            state = self._state_for_run(run, participant_indices)
            _write_analysis_state(state_path, state)
            write_analysis_csv(self.participants, participant_indices, csv_path)
            trainable = build_trainable_payload(
                self.participants,
                participant_indices,
                self.written_words,
                self.word_correctness,
                self.train_mode,
                run_id=run['id'],
            )
            with open(json_path, 'w', encoding='utf-8') as output_file:
                json.dump(trainable, output_file, ensure_ascii=False, indent=2)
            write_analysis_finalize_bundle(
                bundle_path,
                run_id=run['id'],
                session_id=session_id,
                completed=completed,
                source_fingerprint=state['source_fingerprint'],
                state_path=state_path,
                csv_path=csv_path,
                trainable_path=json_path,
            )
            request_id = str(uuid.uuid4())
            submitted[str(run["id"])] = (request_id, _state_digest(state))
            enqueue_analysis_finalize(
                run['id'],
                bundle_path,
                base_etag=run.get('analysis_etag'),
                request_id=request_id,
                existing_policy=existing_policy,
                workspace_id=self._workspace_id,
            )
        return self._sync_workspace(api, submitted)

    def _has_existing_analysis_copies(self):
        cached = any(
            int(run.get('analysis_copy_count', 0) or 0) > 0
            for run in (self.analysis_context or {}).get('runs', [])
        )
        if cached:
            return True
        try:
            from autoscript_api import AutoScriptAPI

            api = AutoScriptAPI(
                base_url=(self.analysis_context or {}).get('api_url'),
                timeout=15,
            )
            return any(
                bool(api.list_run_analysis_copies(run['id']))
                for run in (self.analysis_context or {}).get('runs', [])
            )
        except Exception as exc:
            # The durable sync queue still preserves a new export while offline.
            # With no known prior copy, keeping versions is the lossless fallback.
            print(f"Could not refresh existing analysis copies: {exc}")
            return False

    def _choose_existing_analysis_policy(self):
        if not (self.analysis_context or {}).get("allow_data_deletion", True):
            return "keep"
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Question)
        dialog.setWindowTitle("Existing analyzed files")
        dialog.setText(
            "Analyzed CSV and trainable JSON files already exist for one or "
            "more selected participants."
        )
        dialog.setInformativeText(
            "Replace the existing analyzed copies, or keep them together with "
            "this new version?"
        )
        replace_button = dialog.addButton(
            "Replace existing", QMessageBox.AcceptRole
        )
        keep_button = dialog.addButton(
            "Keep all versions", QMessageBox.ActionRole
        )
        dialog.addButton(QMessageBox.Cancel)
        dialog.setDefaultButton(keep_button)
        dialog.exec_()
        clicked = dialog.clickedButton()
        if clicked is replace_button:
            return "replace"
        if clicked is keep_button:
            return "keep"
        return None

    def closeEvent(self, event):
        # Qt continues firing timers while a modal save dialog is open.
        self._closing_analysis = True
        try:
            self._close_analysis(event)
        finally:
            self._closing_analysis = False

    def _close_analysis(self, event):
        if not self.analysis_context:
            try:
                self._save_local_analysis_state()
            except Exception as exc:
                QMessageBox.warning(self, "Local Save Failed", str(exc))
                event.ignore()
                return
            event.accept()
            return
        if self.analysis_context_saved:
            event.accept()
            return
        answer = QMessageBox.question(
            self,
            "Save Analysis Exports",
            "Save analyzed CSV and trainable JSON?\n\n"
            "Choose No to save only the current editable analysis state.",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if answer == QMessageBox.Cancel:
            event.ignore()
            return
        existing_policy = "keep"
        if answer == QMessageBox.Yes and self._has_existing_analysis_copies():
            existing_policy = self._choose_existing_analysis_policy()
            if existing_policy is None:
                event.ignore()
                return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            if answer == QMessageBox.Yes:
                _count, errors, _outcomes = self._finalize_cloud_analysis(
                    completed=True,
                    existing_policy=existing_policy,
                )
            else:
                errors = self._save_cloud_analysis_state() or []
            if errors:
                from analysis_sync_queue import analysis_sync_error_message

                title, message = analysis_sync_error_message(errors)
                answer = QMessageBox.warning(
                    self, title, message + "\n\nClose with a local copy only? "
                    "Choose Cancel to keep editing.",
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
                )
                if answer != QMessageBox.Yes:
                    event.ignore()
                    return
            self.analysis_context_saved = not errors
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Cloud Save Failed",
                "The analysis could not be saved to the cloud. The Analyzer will "
                f"remain open so you can retry.\n\n{exc}",
            )
            event.ignore()
            return
        finally:
            QApplication.restoreOverrideCursor()
        event.accept()
    
    def _init_ui(self):
        """Initialize UI"""
        self.setWindowTitle("Stroke Analyzer - Pen Data Player")
        self.setGeometry(100, 100, 1400, 800)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setStyleSheet("""
            QMainWindow {
                background-color: #e9eef4;
            }
            QWidget {
                font-size: 13px;
                color: #203245;
                font-family: "Trebuchet MS";
            }
            QWidget#leftPanel, QWidget#rightPanel {
                background-color: #f7fafc;
                border: 1px solid #d4deea;
                border-radius: 14px;
            }
            QLabel#panelTitle {
                font-size: 17px;
                font-weight: 700;
                color: #1f3148;
                padding: 2px 4px;
            }
            QLabel#subtleMeta {
                color: #5a6f86;
                font-size: 12px;
                padding-left: 4px;
            }
            QPushButton {
                background-color: #ffffff;
                border: 1px solid #c8d6e6;
                border-radius: 10px;
                padding: 7px 11px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #eaf3ff;
                border-color: #82a8d4;
            }
            QPushButton:disabled {
                background-color: #f1f1f1;
                color: #9ca3af;
                border-color: #dde1e7;
            }
            QPushButton#primaryAction {
                background-color: #2f5f97;
                color: #ffffff;
                border: 1px solid #274f7d;
            }
            QPushButton#primaryAction:hover {
                background-color: #3b73b3;
            }
            QTreeWidget, QComboBox {
                background-color: #ffffff;
                border: 1px solid #c8d6e6;
                border-radius: 10px;
                padding: 4px;
            }
            QWidget#stageShell {
                background-color: #f0f4f9;
                border: 1px solid #d3dce8;
                border-radius: 14px;
            }
            QWidget#controlCard {
                background-color: #f2f7fd;
                border: 1px solid #d0dced;
                border-radius: 12px;
            }
            QLabel#eventInfoLabel {
                background-color: #ffffff;
                border: 1px solid #cfdae8;
                border-radius: 10px;
                padding: 6px 8px;
                font-weight: 600;
            }
            QLabel#canvasTitleLabel {
                color: #1d3047;
                font-size: 14px;
                font-weight: 700;
                padding: 2px 4px;
            }
            QSlider::groove:horizontal {
                border: 1px solid #c7d2df;
                height: 8px;
                background: #e1e9f2;
                border-radius: 4px;
            }
            QSlider::handle:horizontal {
                background: #2f5f97;
                border: 1px solid #244a75;
                width: 16px;
                margin: -5px 0;
                border-radius: 8px;
            }
        """)
        
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QHBoxLayout(central_widget)
        main_layout.setContentsMargins(14, 14, 14, 14)
        main_layout.setSpacing(14)
        
        # Left panel
        left_panel = QWidget()
        left_panel.setObjectName("leftPanel")
        left_layout = QVBoxLayout(left_panel)
        left_panel.setMinimumWidth(320)
        left_panel.setMaximumWidth(420)
        left_layout.setContentsMargins(12, 12, 12, 12)
        left_layout.setSpacing(10)

        library_title = QLabel("Library")
        library_title.setObjectName("panelTitle")
        left_layout.addWidget(library_title)
        
        file_btn = QPushButton("📁 Load Participant Data")
        file_btn.setObjectName("primaryAction")
        file_btn.clicked.connect(self.load_data_files)
        left_layout.addWidget(file_btn)

        export_layout = QHBoxLayout()
        export_layout.setSpacing(8)
        self.loaded_files_label = QLabel("Loaded: 0 files")
        self.loaded_files_label.setObjectName("subtleMeta")
        left_layout.addWidget(self.loaded_files_label)
        
        self.export_btn = QPushButton("📊 Export CSV")
        self.export_btn.clicked.connect(self.export_to_csv)
        self.export_btn.setEnabled(False)
        export_layout.addWidget(self.export_btn)
        
        self.export_json_btn = QPushButton("📦 Export Trainable JSON")
        self.export_json_btn.clicked.connect(self.export_trainable_json)
        self.export_json_btn.setEnabled(False)
        export_layout.addWidget(self.export_json_btn)
        left_layout.addLayout(export_layout)

        tree_title = QLabel("Words By Group")
        tree_title.setObjectName("panelTitle")
        left_layout.addWidget(tree_title)

        self.experiment_name_label = QLabel("Experiment: —")
        self.experiment_name_label.setWordWrap(True)
        self.experiment_name_label.setStyleSheet(
            "color: #1d3047; font-size: 14px; font-weight: 700; "
            "padding: 7px 9px; background: #eef4fb; "
            "border: 1px solid #cfdae8; border-radius: 8px;"
        )
        left_layout.addWidget(self.experiment_name_label)
        
        self.word_tree = QTreeWidget()
        self.word_tree.setHeaderLabels(["Blocks and words"])
        self.word_tree.itemClicked.connect(self.word_selected)
        left_layout.addWidget(self.word_tree)
        
        # Right panel
        right_panel = QWidget()
        right_panel.setObjectName("rightPanel")
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(12, 12, 12, 12)
        right_layout.setSpacing(10)

        stage_title = QLabel("Stroke Stage")
        stage_title.setObjectName("panelTitle")
        right_layout.addWidget(stage_title)

        stage_shell = QWidget()
        stage_shell.setObjectName("stageShell")
        stage_shell_layout = QVBoxLayout(stage_shell)
        stage_shell_layout.setContentsMargins(12, 12, 12, 12)
        stage_shell_layout.setSpacing(8)

        self.canvas_title_label = QLabel("Word: '' (Cell 0)")
        self.canvas_title_label.setObjectName("canvasTitleLabel")
        self.canvas_title_label.setAlignment(Qt.AlignCenter)
        stage_shell_layout.addWidget(self.canvas_title_label)
        
        self.canvas = AnimationCanvas(self)
        self.canvas.setMinimumSize(460, 240)
        self.canvas.setMaximumSize(680, 340)
        self.canvas.setStyleSheet("background-color: #ffffff; border: 1px solid #c7d4e4; border-radius: 12px;")

        canvas_layout = QHBoxLayout()
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.addStretch()
        canvas_layout.addWidget(self.canvas)
        canvas_layout.addStretch()
        stage_shell_layout.addLayout(canvas_layout)
        
        self.event_info_label = QLabel("No data loaded")
        self.event_info_label.setObjectName("eventInfoLabel")
        self.event_info_label.setAlignment(Qt.AlignCenter)
        stage_shell_layout.addWidget(self.event_info_label)

        right_layout.addWidget(stage_shell)

        controls_title = QLabel("Control Deck")
        controls_title.setObjectName("panelTitle")
        right_layout.addWidget(controls_title)

        control_card = QWidget()
        control_card.setObjectName("controlCard")
        control_layout = QVBoxLayout(control_card)
        control_layout.setContentsMargins(10, 10, 10, 10)
        control_layout.setSpacing(8)
        
        # Slider
        slider_layout = QHBoxLayout()
        slider_layout.addWidget(QLabel("Event:"))
        self.event_slider = QSlider(Qt.Horizontal)
        self.event_slider.setMinimum(0)
        self.event_slider.setMaximum(0)
        self.event_slider.setInvertedAppearance(True)  # RTL - right is start, left is end
        self.event_slider.valueChanged.connect(self.slider_changed)
        slider_layout.addWidget(self.event_slider)
        control_layout.addLayout(slider_layout)
        
        # Playback controls
        playback_layout = QHBoxLayout()
        playback_layout.setSpacing(8)
        self.play_btn = QPushButton("▶ Play")
        self.play_btn.clicked.connect(self.toggle_play)
        self.play_btn.setEnabled(False)
        playback_layout.addWidget(self.play_btn)
        
        self.next_event_btn = QPushButton("◀ Event")
        self.next_event_btn.clicked.connect(self.next_event)
        self.next_event_btn.setEnabled(False)
        playback_layout.addWidget(self.next_event_btn)
        
        self.prev_event_btn = QPushButton("Event ▶")
        self.prev_event_btn.clicked.connect(self.previous_event)
        self.prev_event_btn.setEnabled(False)
        playback_layout.addWidget(self.prev_event_btn)

        self.slice_btn = QPushButton("✂ Slice Stroke Here")
        self.slice_btn.clicked.connect(self.slice_stroke_at_current)
        self.slice_btn.setEnabled(False)
        self.slice_btn.setToolTip("Slice the current stroke at this event (must be a 'move' event)")
        playback_layout.addWidget(self.slice_btn)
        control_layout.addLayout(playback_layout)
        
        # Selection controls row
        selection_layout = QHBoxLayout()
        
        self.group_select_btn = QPushButton("📦 Group Select")
        self.group_select_btn.setCheckable(True)
        self.group_select_btn.setChecked(False)
        self.group_select_btn.toggled.connect(self.toggle_group_select)
        self.group_select_btn.setToolTip("Toggle group selection mode (or hold Shift)")
        selection_layout.addWidget(self.group_select_btn)
        
        self.assign_letter_btn = QPushButton("🔤 Assign Letter")
        self.assign_letter_btn.clicked.connect(self.assign_letter_to_selection)
        self.assign_letter_btn.setEnabled(False)
        self.assign_letter_btn.setToolTip("Assign a letter to selected stroke(s)")
        selection_layout.addWidget(self.assign_letter_btn)
        
        self.clear_selection_btn = QPushButton("✖ Clear Selection")
        self.clear_selection_btn.clicked.connect(self.clear_stroke_selection)
        self.clear_selection_btn.setEnabled(False)
        selection_layout.addWidget(self.clear_selection_btn)
        
        control_layout.addLayout(selection_layout)
        
        # Navigation controls
        stroke_layout = QHBoxLayout()
        self.next_stroke_btn = QPushButton("⏮ Next Stroke")
        self.next_stroke_btn.clicked.connect(self.next_stroke)
        self.next_stroke_btn.setEnabled(False)
        stroke_layout.addWidget(self.next_stroke_btn)
        
        self.prev_stroke_btn = QPushButton("Previous Stroke ⏭")
        self.prev_stroke_btn.clicked.connect(self.previous_stroke)
        self.prev_stroke_btn.setEnabled(False)
        stroke_layout.addWidget(self.prev_stroke_btn)
        control_layout.addLayout(stroke_layout)

        word_layout = QHBoxLayout()
        self.next_word_btn = QPushButton("⏮⏮ Next Word")
        self.next_word_btn.clicked.connect(self.next_word)
        self.next_word_btn.setEnabled(False)
        word_layout.addWidget(self.next_word_btn)
        
        self.prev_word_btn = QPushButton("Previous Word ⏭⏭")
        self.prev_word_btn.clicked.connect(self.previous_word)
        self.prev_word_btn.setEnabled(False)
        word_layout.addWidget(self.prev_word_btn)
        control_layout.addLayout(word_layout)

        # Keyboard shortcuts hint (kept near navigation controls for discoverability)
        self.shortcuts_hint_label = QLabel(
            "<b>Shortcuts:</b> "
            "Left/Right: next/prev stroke | "
            "Shift+Left/Right: group-select next/prev stroke | "
            "Ctrl+Left/Right: next/prev event | "
            "Up/Down: prev/next word | "
            "Enter: assign letter | "
            "Ctrl+Space: slice | "
            "Shift+Backspace: clear selection"
        )
        self.shortcuts_hint_label.setWordWrap(True)
        self.shortcuts_hint_label.setStyleSheet("color: #4a5565; font-size: 13px; background: #e7eff9; border: 1px solid #cad7e7; border-radius: 10px; padding: 7px;")
        control_layout.addWidget(self.shortcuts_hint_label)
        
        # Train mode
        train_mode_layout = QHBoxLayout()
        train_mode_layout.addWidget(QLabel("Train Mode:"))
        self.train_mode_combo = QComboBox()
        self.train_mode_combo.addItems(list(TRAIN_MODE_MAP.keys()))
        self.train_mode_combo.currentTextChanged.connect(self.on_train_mode_changed)
        train_mode_layout.addWidget(self.train_mode_combo)
        control_layout.addLayout(train_mode_layout)

        right_layout.addWidget(control_card)
        
        # Splitter
        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(left_panel)
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([360, 1040])
        main_layout.addWidget(splitter)
        
        # Timer
        self.play_timer = QTimer()
        self.play_timer.timeout.connect(self.next_event)
    
    # -------------------------------------------------------------------------
    # Keyboard & Navigation
    # -------------------------------------------------------------------------
    
    def keyPressEvent(self, event):
        # Ctrl shortcuts: event-level navigation and slicing.
        if event.modifiers() & Qt.ControlModifier:
            if event.key() == Qt.Key_Left:
                # Left = next event (RTL)
                now = time.monotonic()
                if not event.isAutoRepeat() or Qt.Key_Left not in self.ctrl_arrow_hold_start:
                    self.ctrl_arrow_hold_start[Qt.Key_Left] = now
                hold_duration = now - self.ctrl_arrow_hold_start[Qt.Key_Left]
                step = 3 if hold_duration >= 1.0 else 1
                self.next_event(step)
                event.accept()
                return
            if event.key() == Qt.Key_Right:
                # Right = previous event (RTL)
                now = time.monotonic()
                if not event.isAutoRepeat() or Qt.Key_Right not in self.ctrl_arrow_hold_start:
                    self.ctrl_arrow_hold_start[Qt.Key_Right] = now
                hold_duration = now - self.ctrl_arrow_hold_start[Qt.Key_Right]
                step = 3 if hold_duration >= 1.0 else 1
                self.previous_event(step)
                event.accept()
                return
            if event.key() == Qt.Key_Space:
                if event.isAutoRepeat():
                    event.accept()
                    return
                self.slice_stroke_at_current()
                event.accept()
                return

        # Check if shift is held for group selection
        add_to_selection = bool(event.modifiers() & Qt.ShiftModifier) or self.group_select_mode

        if event.key() == Qt.Key_Backspace and (event.modifiers() & Qt.ShiftModifier):
            self.clear_stroke_selection()
            event.accept()
            return

        if event.key() in (Qt.Key_Left, Qt.Key_Right) and not self.canvas.selected_strokes and self.canvas.stroke_starts:
            # If nothing is selected, first arrow press initializes selection to the first stroke.
            self.canvas.select_stroke(0)
            self._update_selection_ui()
            event.accept()
            return
        
        if event.key() == Qt.Key_Left:
            # Left = next stroke (RTL)
            self.canvas.select_next_stroke(add_to_selection)
            self._update_selection_ui()
        elif event.key() == Qt.Key_Right:
            # Right = previous stroke (RTL)
            self.canvas.select_prev_stroke(add_to_selection)
            self._update_selection_ui()
        elif event.key() == Qt.Key_Space:
            self.toggle_play()
        elif event.key() == Qt.Key_Up:
            self.previous_word()
        elif event.key() == Qt.Key_Down:
            self.next_word()
        elif event.key() == Qt.Key_Return or event.key() == Qt.Key_Enter:
            # Assign letter to selected strokes
            if self.canvas.selected_strokes:
                self.assign_letter_to_selection()
        event.accept()

    def keyReleaseEvent(self, event):
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            self.ctrl_arrow_hold_start.pop(event.key(), None)
        elif event.key() == Qt.Key_Control:
            self.ctrl_arrow_hold_start.clear()
        event.accept()
    
    def toggle_group_select(self, checked: bool):
        """Toggle group selection mode"""
        self.group_select_mode = checked
        self.group_select_btn.setText("📦 Group Select ON" if checked else "📦 Group Select")
    
    def clear_stroke_selection(self):
        """Clear all stroke selections"""
        if self.canvas.stroke_starts:
            self.canvas.selected_strokes = {0}
        else:
            self.canvas.selected_strokes = set()
        self._update_selection_ui()
        self.canvas.update()
    
    def _update_selection_ui(self):
        """Update UI elements based on current selection state"""
        has_selection = bool(self.canvas.selected_strokes)
        self.assign_letter_btn.setEnabled(has_selection and self.current_word_index >= 0)
        self.clear_selection_btn.setEnabled(has_selection)
        self._update_canvas_title()

    def _update_canvas_title(self):
        if not hasattr(self, 'canvas_title_label'):
            return
        if self.current_word_index < 0 or self.current_word_index >= len(self.pen_data):
            self.canvas_title_label.setText("Word: '' (Cell 0)")
            return

        word_data = self.pen_data[self.current_word_index]
        title_text = f"Word: '{word_data.get('word', '')}' (Cell {word_data.get('cell', 0)})"

        audio_start = word_data.get('audio_start_time')
        audio_end = word_data.get('audio_end_time')
        if audio_start and audio_end:
            duration = audio_end - audio_start
            title_text += f" | Reading: 00:00 - {format_time(duration)}"

        if self.canvas.selected_strokes:
            title_text += f" | Selected: {sorted(self.canvas.selected_strokes)}"

        self.canvas_title_label.setText(title_text)
    
    def assign_letter_to_selection(self):
        """Assign a letter to the currently selected strokes"""
        if self.current_word_index < 0 or not self.canvas.selected_strokes:
            return
        
        text, ok = QInputDialog.getText(
            self, "Assign Letter", 
            f"Enter a single character for stroke(s) {sorted(self.canvas.selected_strokes)}:\n"
            "(leave empty to unassign)"
        )
        
        if ok:
            stroke_ids = sorted(self.canvas.selected_strokes)
            
            # Empty text = unassign (remove letters for these strokes)
            if not text:
                # Remove any existing letters that used these stroke IDs
                remaining_letters = [
                    l for l in self.canvas.letters 
                    if not (set(l.stroke_ids) & set(stroke_ids))
                ]
                self.canvas.letters = remaining_letters
                print(f"Unassigned strokes {stroke_ids}")
            else:
                # Convert to Hebrew
                hebrew_char = map_to_hebrew(text[0])
                
                # Create new letter object
                new_letter = LetterObject(char=hebrew_char, stroke_ids=stroke_ids)
                
                # Remove any existing letters that used these stroke IDs
                remaining_letters = [
                    l for l in self.canvas.letters 
                    if not (set(l.stroke_ids) & set(stroke_ids))
                ]
                remaining_letters.append(new_letter)
                
                # Sort by first stroke ID
                remaining_letters.sort(key=lambda l: min(l.stroke_ids) if l.stroke_ids else 999)
                
                self.canvas.letters = remaining_letters
                print(f"Assigned '{hebrew_char}' to strokes {stroke_ids}")
            
            self._save_letters_to_word_data()
            
            self.canvas.update()
        
        self.activateWindow()
        self.setFocus()
    
    def edit_letter(self, letter_idx: int):
        """Edit or delete a letter assignment"""
        if letter_idx < 0 or letter_idx >= len(self.canvas.letters):
            return
        
        letter = self.canvas.letters[letter_idx]
        current_char = letter.char if letter.char else "(blocker)"
        
        msg = QMessageBox(self)
        msg.setWindowTitle("Edit Letter Assignment")
        msg.setText(f"Current: '{current_char}' for strokes {letter.stroke_ids}")
        
        delete_btn = msg.addButton("Delete", QMessageBox.DestructiveRole)
        replace_btn = msg.addButton("Replace", QMessageBox.AcceptRole)
        msg.addButton(QMessageBox.Cancel)
        
        msg.exec_()
        
        if msg.clickedButton() == delete_btn:
            self.canvas.letters.pop(letter_idx)
            self._save_letters_to_word_data()
            self.canvas.update()
            print(f"Deleted letter '{current_char}'")
        elif msg.clickedButton() == replace_btn:
            # Select the strokes and re-assign
            self.canvas.selected_strokes = set(letter.stroke_ids)
            self._update_selection_ui()
            self.canvas.update()
            self.assign_letter_to_selection()
        
        self.activateWindow()
        self.setFocus()
    
    def _save_letters_to_word_data(self):
        """Save current letters to word data"""
        if self.current_word_index < 0:
            return
        
        word_data = self.pen_data[self.current_word_index]
        word_data["letters"] = [l.to_dict() for l in self.canvas.letters]
        
        # Also update legacy format
        word_data["assigned_letters"] = letters_to_assigned_letters(
            self.canvas.letters, self.canvas.stroke_starts
        )
        
        self._update_train_mode_for_letters()
        
        # Recompute correctness
        original_word = word_data.get("word", "")
        is_correct, written = compute_correctness_and_written(
            word_data["assigned_letters"], original_word
        )
        self.word_correctness[self.current_word_index] = is_correct
        self.written_words[self.current_word_index] = written
    
    def _get_all_word_items(self) -> List[QTreeWidgetItem]:
        """Get all word items from tree (flattened)"""
        items = []
        iterator = QTreeWidgetItemIterator(self.word_tree)
        while iterator.value():
            item = iterator.value()
            if item.data(0, Qt.UserRole) is not None:
                items.append(item)
            iterator += 1
        return items
    
    def _navigate_word(self, direction: int):
        """Navigate to previous (-1) or next (+1) word"""
        all_items = self._get_all_word_items()
        if not all_items:
            return
        
        current_item = self.word_tree.currentItem()
        current_idx = -1
        
        if current_item:
            current_word_idx = current_item.data(0, Qt.UserRole)
            if current_word_idx is not None:
                for i, item in enumerate(all_items):
                    if item.data(0, Qt.UserRole) == current_word_idx:
                        current_idx = i
                        break
        
        if direction < 0:  # Previous
            new_idx = current_idx - 1 if current_idx > 0 else (len(all_items) - 1 if current_idx == -1 else 0)
        else:  # Next
            new_idx = current_idx + 1 if current_idx != -1 and current_idx < len(all_items) - 1 else 0
        
        if 0 <= new_idx < len(all_items):
            new_item = all_items[new_idx]
            self.word_tree.setCurrentItem(new_item)
            self.word_selected(new_item, 0)
    
    def previous_word(self):
        self._navigate_word(-1)
    
    def next_word(self):
        self._navigate_word(1)
    
    def previous_stroke(self):
        """Navigate to previous stroke using selection system"""
        self.canvas.select_prev_stroke(self.group_select_mode)
        self._update_selection_ui()
    
    def next_stroke(self):
        """Navigate to next stroke using selection system"""
        self.canvas.select_next_stroke(self.group_select_mode)
        self._update_selection_ui()

    def _clear_selection_for_event_navigation(self):
        """Event navigation should clear stroke/letter selection."""
        self.canvas.selected_strokes = set()
        self._update_selection_ui()
        self.canvas.update()
    
    def previous_event(self, step: int = 1):
        self._clear_selection_for_event_navigation()
        current_idx = self.event_slider.value()
        jump = max(1, int(step))
        if current_idx > 0:
            self.event_slider.setValue(max(0, current_idx - jump))
    
    def next_event(self, step: int = 1):
        self._clear_selection_for_event_navigation()
        current_idx = self.event_slider.value()
        jump = max(1, int(step))
        if current_idx < self.total_events - 1:
            new_idx = min(self.total_events - 1, current_idx + jump)
            self.event_slider.setValue(new_idx)
            
            if self.is_playing and jump == 1 and new_idx < self.total_events - 1:
                word_data = self.pen_data[self.current_word_index]
                events = word_data["pen_events"]
                delay_ms = int((events[new_idx + 1]["absolute_time"] - 
                               events[new_idx]["absolute_time"]) * 1000)
                self.play_timer.start(max(1, min(delay_ms, 1000)))
        else:
            self.stop_playback()
    
    # -------------------------------------------------------------------------
    # Playback
    # -------------------------------------------------------------------------
    
    def toggle_play(self):
        if self.is_playing:
            self.stop_playback()
        else:
            self.start_playback()
    
    def start_playback(self):
        self.is_playing = True
        self.play_btn.setText("Pause")
        self.next_event()
    
    def stop_playback(self):
        self.is_playing = False
        self.play_btn.setText("Play")
        self.play_timer.stop()
    
    # -------------------------------------------------------------------------
    # Data Loading
    # -------------------------------------------------------------------------
    
    def load_data_files(self):
        """Load single or multiple data files"""
        file_paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Participant Data File(s)", "", "JSON Files (*.json)")
        
        if not file_paths:
            return

        self.load_data_paths(file_paths)

    def load_data_paths(self, file_paths, show_summary=True):
        """Load explicit paths, including result files supplied by the cloud UI."""
        existing_paths = {p.file_path for p in self.participants}
        newly_added = 0
        cloud_runs = {}
        
        for file_path in file_paths:
            if file_path in existing_paths:
                print(f"Skipped (already loaded): {file_path}")
                continue
            
            try:
                participant = ParticipantData.from_file(file_path)
                source = self._context_sources_by_path.get(
                    os.path.normcase(os.path.abspath(file_path)), {}
                )
                if source.get('run_id'):
                    # A nonempty legacy session/experiment ID is not necessarily
                    # the immutable cloud identity. Bind every cloud result.
                    digest = _file_sha256(file_path)
                    if not source.get('sha256') or digest != str(source['sha256']).lower():
                        raise ValueError("Raw result checksum does not match the cloud result.")
                    run_id = str(source['run_id'])
                    if run_id not in cloud_runs:
                        from autoscript_api import APIError, AutoScriptAPI
                        context = self.analysis_context or {}
                        context_run = next(
                            (item for item in context.get('runs', [])
                             if str(item.get('id')) == run_id),
                            {},
                        )
                        api = AutoScriptAPI(base_url=context.get('api_url'), timeout=30)
                        try:
                            run = api.get_experiment_run(run_id)
                        except APIError as exc:
                            if exc.status_code is not None and exc.status_code < 500:
                                raise
                            # Downloaded context remains authoritative while
                            # offline; keep local edits available for later sync.
                            run = {
                                'experiment_id': context.get('experiment_id'),
                                'source_experiment_name': context.get('experiment_name'),
                                **context_run,
                            }
                            if not run.get('id') or not run.get('session_id'):
                                raise
                            print(f"Using downloaded Run metadata while API is unavailable: {exc}")
                        cloud_runs[run_id] = run
                    run = cloud_runs[run_id]
                    results = run.get('results', [])
                    server_source = next(
                        (item for item in results if str(item.get('id')) == str(source.get('id'))),
                        None,
                    )
                    if results and server_source is None:
                        raise ValueError("Raw result is no longer present in the cloud Run.")
                    bind_cloud_result_identity(participant, run, {**source, **(server_source or {})})
                else:
                    participant.source_result_id = source.get('id')
                    participant.source_sha256 = _file_sha256(file_path)
                self.participants.append(participant)
                newly_added += 1
                print(f"Loaded: {file_path} (Participant {participant.participant_number})")
            except Exception as e:
                print(f"Failed to load {file_path}: {e}")
                QMessageBox.warning(self, "Load Error", f"Failed to load {file_path}:\n{str(e)}")
        
        if self.participants:
            self._rebuild_flattened_data()
            restored_local = self._restore_local_analysis_state()
            if restored_local:
                print(f"Restored local Analyzer edit state for {restored_local} word(s).")
            self._try_associate_manual_sources()
            # A matching cloud revision is authoritative when it exists. When
            # the API has no state yet, the locally restored draft remains.
            self._restore_pending_analysis_states(local_draft=bool(restored_local))
            self._offer_local_analysis_recovery()
            self._populate_tree()
            self._update_loaded_label()
            self.export_btn.setEnabled(True)
            self.export_json_btn.setEnabled(True)
            self.setFocus()
            if not self.analysis_save_timer.isActive():
                self.analysis_save_timer.start()
            
            if newly_added > 0 and show_summary:
                QMessageBox.information(self, "Files Loaded", 
                    f"Added {newly_added} file(s).\nTotal: {len(self.participants)} file(s) loaded.")

        return newly_added
    
    def _rebuild_flattened_data(self):
        """Rebuild flattened pen_data and mapping"""
        self.pen_data = []
        self.word_to_participant = {}
        
        for p_idx, participant in enumerate(self.participants):
            for word_data in participant.words:
                self.word_to_participant[len(self.pen_data)] = p_idx
                self.pen_data.append(word_data)
    
    def _populate_tree(self):
        """Populate tree widget"""
        self.word_tree.clear()
        self.experiment_name_label.setText(
            experiment_sidebar_heading(self.participants)
        )
        flat_idx = 0
        
        for participant in self.participants:
            p_item = QTreeWidgetItem(self.word_tree)
            p_item.setText(0, block_sidebar_label(participant))
            p_item.setToolTip(
                0,
                f"Participant {participant.participant_number} · "
                f"Block {participant.block_index}/{participant.block_count} · "
                f"{len(participant.words)} words",
            )
            p_item.setExpanded(True)
            
            # Build a mapping of word_data to their flat index
            word_to_flat_idx = {}
            for i, word_data in enumerate(participant.words):
                word_to_flat_idx[id(word_data)] = flat_idx + i
            
            # Group by group name
            groups: Dict[str, List[Tuple[dict, int]]] = {}
            for i, word_data in enumerate(participant.words):
                group = word_data.get("group", "unknown")
                groups.setdefault(group, []).append((word_data, flat_idx + i))
            
            for group_name in sorted(groups.keys()):
                g_item = QTreeWidgetItem(p_item)
                g_item.setText(0, f"  {group_name} ({len(groups[group_name])} words)")
                
                for word_data, word_flat_idx in groups[group_name]:
                    w_item = QTreeWidgetItem(g_item)
                    w_item.setText(0, f"    Cell {word_data.get('cell', 0)}: '{word_data.get('word', '')}' ({len(word_data.get('pen_events', []))} events)")
                    w_item.setData(0, Qt.UserRole, word_flat_idx)
            
            flat_idx += len(participant.words)
    
    def _update_loaded_label(self):
        n = len(self.participants)
        self.loaded_files_label.setText(f"Loaded: {n} files")
        style = "color: green; font-weight: bold; font-size: 10px;" if n else "color: gray; font-size: 10px;"
        self.loaded_files_label.setStyleSheet(style)
    
    # -------------------------------------------------------------------------
    # Word Loading & Display
    # -------------------------------------------------------------------------
    
    def word_selected(self, item, column):
        if item.parent() is not None:
            index = item.data(0, Qt.UserRole)
            if index is not None and 0 <= index < len(self.pen_data):
                self.load_word(index)
    
    def load_word(self, index: int):
        self.stop_playback()
        self.current_word_index = index
        word_data = self.pen_data[index]
        
        self.canvas.load_word_data(word_data)
        
        self.total_events = len(word_data.get("pen_events", []))
        self.current_event_index = 0
        self.event_slider.setMaximum(max(0, self.total_events - 1))
        self.event_slider.setValue(0)
        
        # Enable controls
        for btn in [self.play_btn, self.prev_event_btn, self.next_event_btn, 
                    self.prev_stroke_btn, self.next_stroke_btn, self.slice_btn]:
            btn.setEnabled(True)
        self.prev_word_btn.setEnabled(index > 0)
        self.next_word_btn.setEnabled(index < len(self.pen_data) - 1)
        
        # Navigation displays annotations without changing the editable state.
        mode = self.train_mode.get(index, "trainable")
        blocked = self.train_mode_combo.blockSignals(True)
        self.train_mode_combo.setCurrentText(TRAIN_MODE_DISPLAY.get(mode, "Trainable"))
        self.train_mode_combo.blockSignals(blocked)
        
        # Update selection UI
        self._update_selection_ui()
        self._update_canvas_title()
        
        self.update_info()
        self.activateWindow()
        self.setFocus()
        print(f"Loaded word {index + 1}/{len(self.pen_data)}: '{word_data.get('word', '')}'")
        print(f"  → Strokes: {len(self.canvas.stroke_starts)}, Letters: {len(self.canvas.letters)}")
    
    def _get_current_stroke_starts(self) -> List[int]:
        if self.current_word_index < 0 or self.current_word_index >= len(self.pen_data):
            return []
        word_data = self.pen_data[self.current_word_index]
        pen_events = word_data.get("pen_events", [])
        slice_points = get_stroke_slice_points(word_data)
        return find_stroke_indices(pen_events, slice_points)[0]
    
    def slider_changed(self, value: int):
        self.current_event_index = value
        self.canvas.set_event_index(value)
        self.update_info()
        self._update_canvas_title()
    
    def update_info(self):
        if self.total_events == 0 or self.current_event_index >= self.total_events:
            self.event_info_label.setText("No events")
            return
        
        word_data = self.pen_data[self.current_word_index]
        event = word_data["pen_events"][self.current_event_index]
        
        audio_start = word_data.get("audio_start_time") or event["absolute_time"]
        event_time = event["absolute_time"] - audio_start
        
        info = (f"Event: {self.current_event_index + 1}/{self.total_events} | "
                f"Time: {format_time(event_time)} | Type: {event['type']} | "
                f"Pos: ({event['x']:.1f}, {event['y']:.1f}) | "
                f"Pressure: {event['pressure']:.2f} | Speed: {event['speed']:.1f} px/s")
        
        if audio_end := word_data.get("audio_end_time"):
            info += f" | Reading: {format_time(audio_end - audio_start)}"
        
        self.event_info_label.setText(info)
    
    def on_train_mode_changed(self, text: str):
        if self.current_word_index >= 0:
            self.train_mode[self.current_word_index] = TRAIN_MODE_MAP.get(text, "trainable")
    
    # -------------------------------------------------------------------------
    # Letter Assignment (Legacy methods kept for backward compatibility)
    # -------------------------------------------------------------------------
    
    def assign_letter_to_stroke(self, stroke_start_idx: int):
        """Legacy method - redirects to new selection-based system"""
        if self.current_word_index < 0:
            return
        
        # Find which stroke this event belongs to
        stroke_idx = self.canvas.get_stroke_for_event(stroke_start_idx)
        self.canvas.selected_strokes = {stroke_idx}
        self._update_selection_ui()
        self.canvas.update()
        self.assign_letter_to_selection()
    
    def _update_train_mode_for_letters(self):
        """Auto-update train mode to low-quality if conditions are met"""
        if self.current_word_index < 0:
            return
        
        word_data = self.pen_data[self.current_word_index]
        assigned = word_data.get("assigned_letters", {})
        pen_events = word_data.get("pen_events", [])
        
        if should_be_low_quality(assigned, pen_events):
            self.train_mode[self.current_word_index] = "low-quality"
            self.train_mode_combo.blockSignals(True)
            self.train_mode_combo.setCurrentText("Low-Quality Trainable")
            self.train_mode_combo.blockSignals(False)
    
    def slice_stroke_at_current(self):
        """Slice the current stroke at the current event position"""
        if self.current_word_index < 0:
            return
        
        word_data = self.pen_data[self.current_word_index]
        pen_events = word_data.get("pen_events", [])
        
        if not pen_events or self.current_event_index <= 0:
            QMessageBox.warning(self, "Cannot Slice", "No valid event selected.")
            return
        
        current_event = pen_events[self.current_event_index]
        
        # Can only slice on "move" events (not press/release)
        if current_event["type"] != "move":
            QMessageBox.warning(self, "Cannot Slice", 
                              "Can only slice at 'move' events (not press/release).")
            return
        
        # Check we're not at first or last event of stroke
        slice_points = get_stroke_slice_points(word_data)
        stroke_starts, stroke_ends = find_stroke_indices(pen_events, slice_points)
        
        # Find which stroke we're in
        current_stroke_idx = None
        for i, start in enumerate(stroke_starts):
            end = stroke_ends[i] if i < len(stroke_ends) else len(pen_events) - 1
            if start <= self.current_event_index <= end:
                current_stroke_idx = i
                break
        
        if current_stroke_idx is None:
            QMessageBox.warning(self, "Cannot Slice", "Could not find current stroke.")
            return
        
        stroke_start = stroke_starts[current_stroke_idx]
        stroke_end = stroke_ends[current_stroke_idx] if current_stroke_idx < len(stroke_ends) else len(pen_events) - 1
        
        # Cannot slice at first or last event of stroke
        if self.current_event_index == stroke_start or self.current_event_index == stroke_end:
            QMessageBox.warning(self, "Cannot Slice", 
                              "Cannot slice at the first or last event of a stroke.")
            return

        # Non-destructive split: keep original event types and store split metadata
        slice_event = self.current_event_index
        if "stroke_slices" not in word_data or not isinstance(word_data["stroke_slices"], list):
            word_data["stroke_slices"] = []
        if slice_event in word_data["stroke_slices"]:
            QMessageBox.information(self, "Already Sliced", f"Stroke already sliced at event {slice_event}.")
            return
        word_data["stroke_slices"].append(slice_event)
        word_data["stroke_slices"] = sorted(set(int(x) for x in word_data["stroke_slices"]))
        
        # No need to shift assigned_letters indices since we're not inserting events
        # But we do need to update letters' stroke_ids
        letters = word_data.get("letters", [])
        if letters:
            new_letters = []
            for letter_dict in letters:
                letter = LetterObject.from_dict(letter_dict) if isinstance(letter_dict, dict) else letter_dict
                new_stroke_ids = []
                for stroke_id in letter.stroke_ids:
                    if stroke_id > current_stroke_idx:
                        new_stroke_ids.append(stroke_id + 1)  # Shift by 1 (one stroke became two)
                    else:
                        new_stroke_ids.append(stroke_id)
                new_letters.append(LetterObject(char=letter.char, stroke_ids=new_stroke_ids).to_dict())
            word_data["letters"] = new_letters
        
        # Reload the word to refresh everything
        self.load_word(self.current_word_index)
        self.event_slider.setValue(slice_event + 1)  # Move to start of newly split stroke
        
        QMessageBox.information(self, "Stroke Sliced", 
                               f"Stroke sliced at event {slice_event}. You can now assign letters to each part.")

    # -------------------------------------------------------------------------
    # Export
    # -------------------------------------------------------------------------
    
    def _get_data_source(self) -> List[ParticipantData]:
        """Get participants for export"""
        return self.participants

    def _sanitize_filename(self, text: str, max_len: int = 40) -> str:
        """Create a filesystem-safe file name fragment."""
        if text is None:
            return "word"
        safe = ''.join(ch if ch.isalnum() or ch in (' ', '_', '-') else '_' for ch in str(text))
        safe = '_'.join(safe.split())
        safe = safe.strip('._-')
        if not safe:
            safe = "word"
        return safe[:max_len]

    def _render_clean_word_image(self, pen_events: List[dict], width: int = 1400, height: int = 1000, padding: int = 80) -> QImage:
        """Render a clean white canvas with only the written strokes (no overlays/UI)."""
        image = QImage(width, height, QImage.Format_ARGB32)
        image.fill(Qt.white)

        if not pen_events:
            return image

        min_x, min_y, max_x, max_y = calculate_bounds(pen_events)
        data_width = max_x - min_x
        data_height = max_y - min_y

        avail_w = max(1, width - 2 * padding)
        avail_h = max(1, height - 2 * padding)

        if data_width > 0 and data_height > 0:
            scale = min(avail_w / data_width, avail_h / data_height)
        elif data_width > 0:
            scale = avail_w / data_width
        elif data_height > 0:
            scale = avail_h / data_height
        else:
            scale = 1.0

        painter = QPainter(image)
        painter.setRenderHint(QPainter.Antialiasing)

        last_point = None
        for event_data in pen_events:
            x = (event_data.get("x", 0) - min_x) * scale + padding
            y = (event_data.get("y", 0) - min_y) * scale + padding
            point = QPointF(x, y)

            pressure = float(event_data.get("pressure", 0.5) or 0.5)
            pen_width = max(1, int(pressure * 5))
            painter.setPen(QPen(Qt.black, pen_width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))

            event_type = event_data.get("type")
            if event_type == "press":
                last_point = point
            elif event_type == "move":
                if last_point is not None:
                    painter.drawLine(last_point, point)
                last_point = point
            elif event_type == "release":
                if last_point is not None:
                    painter.drawLine(last_point, point)
                last_point = None

        painter.end()
        return image
    
    def export_to_csv(self):
        if not self.participants and not self.pen_data:
            QMessageBox.warning(self, "No Data", "No data loaded to export.")
            return

        save_screenshots = QMessageBox.question(
            self,
            "Save Screenshots",
            "Save clean screenshots for each word canvas?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        ) == QMessageBox.Yes
        
        default_name = "combined_analysis.csv" if len(self.participants) > 1 else f"participant_analysis.csv"
        file_path, _ = QFileDialog.getSaveFileName(self, "Save Analysis Data", default_name, "CSV Files (*.csv)")
        
        if not file_path:
            return

        first_participant = self.participants[0] if self.participants else None
        date_part = "unknown_date"
        participant_part = "unknown"
        if first_participant:
            participant_part = str(first_participant.participant_number)
            ts = str(first_participant.timestamp or "")
            date_part = ts.split('_')[0] if ts else "unknown_date"

        export_folder_name = f"{participant_part}_{date_part}"
        export_root_dir = os.path.join(os.path.dirname(file_path), export_folder_name)
        os.makedirs(export_root_dir, exist_ok=True)

        csv_output_path = os.path.join(export_root_dir, os.path.basename(file_path))
        screenshots_dir = os.path.join(export_root_dir, "screenshots")
        if save_screenshots:
            os.makedirs(screenshots_dir, exist_ok=True)
        
        try:
            screenshot_count = 0
            max_word_letters = 0

            for participant in self.participants:
                for word_data in participant.words:
                    word_text = str(word_data.get("word", "") or "")
                    max_word_letters = max(max_word_letters, len(word_text))

            with open(csv_output_path, 'w', newline='', encoding='utf-8-sig') as csvfile:
                writer = csv.writer(csvfile)
                
                header = [
                    'Exp Step', 'Experiment', 'Experiment ID', 'Block', 'Block ID', 'Block Index', 'Block Count', 'Session ID',
                    'Participant', 'Age', 'Gender', 'Word', 'Group', 'Cell', 'Correct', 'Written Word',
                    'Reading End', 'Writing Start', 'Writing End', 'Strokes', 'Avg Interval',
                    'Total writing time', 'Total air time', 'Total Stroke time'
                ]

                for i in range(1, max_word_letters + 1):
                    header.extend([f"Written Letter {i}", f"Letter {i} Start", f"Letter {i} End"])

                header.append('Screenshot File')
                writer.writerow(header)
                
                flat_idx = 0
                total_words = 0
                
                for participant in self.participants:
                    for word_idx, word_data in enumerate(participant.words):
                        pen_events = word_data.get("pen_events", [])
                        if not pen_events:
                            flat_idx += 1
                            continue

                        screenshot_name = ""

                        if save_screenshots:
                            word_text = self._sanitize_filename(word_data.get("word", "word"))
                            block_text = self._sanitize_filename(participant.block_name or "block")
                            screenshot_name = (
                                f"p{participant.participant_number}_"
                                f"b{participant.block_index:02d}_{block_text}_"
                                f"{word_idx + 1:03d}_{word_text}.png"
                            )
                            screenshot_path = os.path.join(screenshots_dir, screenshot_name)
                            image = self._render_clean_word_image(pen_events)
                            image.save(screenshot_path, "PNG")
                            screenshot_count += 1
                        
                        total_words += 1
                        audio_start = word_data.get("audio_start_time") or pen_events[0]["absolute_time"]
                        audio_end = word_data.get("audio_end_time")

                        slice_points = get_stroke_slice_points(word_data)
                        stroke_starts, stroke_ends = find_stroke_indices(pen_events, slice_points)
                        
                        # First stroke time as reference for Letters column
                        first_stroke_time = pen_events[stroke_starts[0]]["absolute_time"] if stroke_starts else audio_start
                        
                        writing_start = first_stroke_time - audio_start if stroke_starts else 0
                        writing_end = pen_events[stroke_ends[-1]]["absolute_time"] - audio_start if stroke_ends else writing_start
                        reading_end = (audio_end - audio_start) if audio_end else 0
                        
                        # Avg interval
                        if len(stroke_starts) > 1:
                            intervals = [pen_events[stroke_starts[i]]["absolute_time"] - pen_events[stroke_starts[i-1]]["absolute_time"]
                                        for i in range(1, len(stroke_starts))]
                            avg_interval = sum(intervals) / len(intervals) * 1000
                        else:
                            avg_interval = 0
                        
                        # Build per-letter columns: written char + start/end timing in ms.
                        assigned_letters = word_data.get("assigned_letters", {})
                        letter_triplets: List[Tuple[str, str, str]] = []
                        if assigned_letters:
                            sorted_indices = get_sorted_letter_indices(assigned_letters)
                            # Last letter ends at last release event (same as Writing End)
                            last_event_idx = stroke_ends[-1] if stroke_ends else len(pen_events) - 1
                            for i, start_idx in enumerate(sorted_indices):
                                char = assigned_letters[str(start_idx)]
                                # End index: next letter's start - 1, or last release event
                                end_idx = sorted_indices[i + 1] - 1 if i < len(sorted_indices) - 1 else last_event_idx
                                
                                # Times in ms relative to audio_start (Reading Start)
                                start_time_ms = int((pen_events[start_idx]["absolute_time"] - audio_start) * 1000)
                                end_time_ms = int((pen_events[end_idx]["absolute_time"] - audio_start) * 1000)
                                
                                letter_triplets.append((char, str(start_time_ms), str(end_time_ms)))

                        letter_columns: List[str] = []
                        for i in range(max_word_letters):
                            if i < len(letter_triplets):
                                letter_char, letter_start, letter_end = letter_triplets[i]
                                letter_columns.extend([letter_char, letter_start, letter_end])
                            else:
                                letter_columns.extend(["", "", ""])
                        
                        # Correctness is exact-match only; empty written letters are unknown.
                        original_word = word_data.get("word", "")
                        written_word = ''.join(char for char, _start, _end in letter_triplets if char)

                        if not written_word:
                            correct_value = "unknown"
                        elif written_word == original_word:
                            correct_value = "True"
                        else:
                            correct_value = "False"
                        
                        row = [
                            word_idx + 1,
                            participant.experiment_name,
                            participant.experiment_id if participant.experiment_id is not None else '',
                            participant.block_name,
                            participant.block_id if participant.block_id is not None else '',
                            participant.block_index,
                            participant.block_count,
                            participant.session_id or '',
                            participant.participant_number,
                            participant.age if participant.age else '',
                            participant.gender if participant.gender else '',
                            original_word,
                            word_data.get("group", ""),
                            word_data.get("cell", ""),
                            correct_value,
                            written_word,
                            format_time(reading_end),
                            format_time(writing_start),
                            format_time(writing_end),
                            len(stroke_starts),
                            f"{avg_interval:.1f}"
                        ]

                        writer.writerow(row + [f'{value:.3f}' for value in raw_writing_times_ms(pen_events)] + letter_columns + [screenshot_name])
                        flat_idx += 1
            
            if save_screenshots:
                QMessageBox.information(
                    self,
                    "Export Complete",
                    f"Exported {total_words} words to:\n{csv_output_path}\n\n"
                    f"Saved {screenshot_count} screenshots to:\n{screenshots_dir}"
                )
                print(f"✓ Exported CSV: {csv_output_path}")
                print(f"✓ Saved screenshots: {screenshots_dir} ({screenshot_count})")
            else:
                QMessageBox.information(self, "Export Complete", f"Exported {total_words} words to:\n{csv_output_path}")
                print(f"✓ Exported CSV: {csv_output_path}")
            
        except Exception as e:
            QMessageBox.critical(self, "Export Error", f"Failed to export:\n{str(e)}")
    
    def export_trainable_json(self):
        if not self.participants and not self.pen_data:
            QMessageBox.warning(self, "No Data", "No data loaded to export.")
            return
        
        default_name = "combined_trainable_data.json" if len(self.participants) > 1 else "trainable_data.json"
        file_path, _ = QFileDialog.getSaveFileName(self, "Save Trainable JSON", default_name, "JSON Files (*.json)")
        
        if not file_path:
            return
        
        try:
            flat_idx = 0
            output = []
            
            for participant in self.participants:
                p_output = {
                    'experiment_name': participant.experiment_name,
                    'experiment_id': participant.experiment_id,
                    'block_name': participant.block_name,
                    'block_id': participant.block_id,
                    'block_index': participant.block_index,
                    'block_count': participant.block_count,
                    'session_id': participant.session_id,
                    'participant_number': participant.participant_number,
                    'participant_age': participant.age,
                    'participant_gender': participant.gender,
                    'timestamp': participant.timestamp,
                    'calibration': participant.calibration,
                    'group': participant.group,
                    'words': []
                }
                
                for word_data in participant.words:
                    # Calculate written_word based on the new logic
                    assigned_letters = word_data.get("assigned_letters", {})
                    original_word = word_data.get("word", "")
                    
                    # Check if we have cached values
                    written = self.written_words.get(flat_idx)
                    is_correct = self.word_correctness.get(flat_idx)
                    
                    # If not cached, calculate based on logic
                    if written is None or is_correct is None:
                        if not assigned_letters:
                            is_correct = True
                            written = original_word
                        elif check_partial_or_full_match(assigned_letters, original_word):
                            is_correct = True
                            written = original_word
                        else:
                            is_correct = False
                            if has_blocker(assigned_letters):
                                written = ""
                            else:
                                written = build_written_word(assigned_letters)
                    
                    trainability = self.train_mode.get(flat_idx, "trainable")
                    assigned = word_data.get("assigned_letters", {})
                    pen_events = word_data.get('pen_events', [])
                    
                    # Reorganize pen_events into strokes with downsampling
                    slice_points = get_stroke_slice_points(word_data)
                    stroke_starts, stroke_ends = find_stroke_indices(pen_events, slice_points)
                    strokes = []
                    total_original = 0
                    total_downsampled = 0
                    
                    for stroke_id, (start_idx, end_idx) in enumerate(zip(stroke_starts, stroke_ends)):
                        stroke_events = []
                        for i in range(start_idx, end_idx + 1):
                            if i < len(pen_events):
                                event = pen_events[i].copy()
                                # Remove event_id if it exists (will be implicit by position in stroke)
                                event.pop('event_id', None)
                                stroke_events.append(event)
                        
                        total_original += len(stroke_events)
                        
                        # Apply downsampling for ML efficiency (25ms = 40Hz, 3px min distance)
                        downsampled_events = downsample_stroke_events(stroke_events, target_interval_ms=25, min_distance_px=3)
                        total_downsampled += len(downsampled_events)
                        
                        strokes.append({
                            'stroke_id': stroke_id,
                            'events': downsampled_events
                        })
                    
                    # Print compression stats for this word
                    if total_original > 0:
                        compression = (1 - total_downsampled / total_original) * 100
                        print(f"  Word '{original_word}': {total_original} → {total_downsampled} events ({compression:.1f}% reduction)")
                    
                    word_entry = {
                        'written_word': written,
                        'trainability': trainability,
                        'audio_start_time': word_data.get('audio_start_time'),
                        'audio_end_time': word_data.get('audio_end_time'),
                        'strokes': strokes,
                        'letters': word_data.get('letters', [])
                    }
                    
                    p_output['words'].append(word_entry)
                    flat_idx += 1
                
                output.append(p_output)
            
            # Single participant: unwrap array
            final_output = output[0] if len(output) == 1 else output
            
            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(final_output, f, ensure_ascii=False, indent=2)
            
            total_words = sum(len(p.words) for p in self.participants)
            QMessageBox.information(self, "Export Complete", f"Exported {total_words} words to:\n{file_path}")
            print(f"✓ Exported trainable JSON: {file_path}")
            
        except Exception as e:
            QMessageBox.critical(self, "Export Error", f"Failed to export:\n{str(e)}")


# =============================================================================
# MAIN
# =============================================================================

def main():
    from qt_bootstrap import ensure_qt_platform_plugin_path
    ensure_qt_platform_plugin_path()
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--autoscript-context")
    args, remaining = parser.parse_known_args(sys.argv[1:])
    app = QApplication([sys.argv[0]])
    app.setStyle("Fusion")
    player = PenDataPlayer()
    if args.autoscript_context:
        with open(args.autoscript_context, 'r', encoding='utf-8') as context_file:
            player.set_analysis_context(json.load(context_file))
    player.show()
    initial_files = [path for path in remaining if os.path.isfile(path)]
    if initial_files:
        QTimer.singleShot(
            0,
            lambda: player.load_data_paths(initial_files, show_summary=False),
        )
    print("Stroke Analyzer - Pen Data Player (Refactored)")
    print("Left/Right: Word Nav | Up/Down: Word | Space: Play/Pause")
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
