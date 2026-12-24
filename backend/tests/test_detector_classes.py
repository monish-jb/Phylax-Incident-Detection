import os
import sys
from unittest.mock import MagicMock, patch
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.app.services import config
from backend.app.services.detector import VehicleDetector
from backend.app.services.tracker import VehicleTracker
from backend.app.services.accident_detector import AccidentDetector
from detectors.accident import AccidentPluginDetector
from detectors.fight import FightDetector
from detectors.loitering import LoiteringDetector
from detectors.crowd_density import CrowdDensityDetector


def _make_mock_box(cls_id: int, xyxy, conf: float = 0.9):
    box = MagicMock()
    box.cls = [cls_id]
    box.xyxy = [np.array(xyxy, dtype=float)]
    box.conf = [conf]
    return box


def test_person_and_item_detections_reach_tracker():
    names = {
        0: "person",
        2: "car",
        16: "dog",
        24: "backpack",
        26: "handbag",
        28: "suitcase",
        63: "laptop",
        67: "cell phone",
    }
    mock_result = MagicMock()
    mock_result.boxes = [
        _make_mock_box(0, [100, 100, 160, 260], 0.92),   # person
        _make_mock_box(24, [110, 140, 150, 200], 0.85),  # backpack
        _make_mock_box(26, [200, 140, 230, 190], 0.80),  # handbag
        _make_mock_box(28, [250, 180, 310, 260], 0.88),  # suitcase
        _make_mock_box(67, [120, 150, 135, 175], 0.78),  # cell phone
        _make_mock_box(63, [320, 200, 380, 250], 0.83),  # laptop
        _make_mock_box(2, [400, 220, 520, 300], 0.91),   # car
        _make_mock_box(16, [10, 10, 50, 50], 0.95),      # dog (filtered out)
    ]

    mock_model = MagicMock()
    mock_model.names = names
    mock_model.return_value = [mock_result]

    with patch("backend.app.services.detector.YOLO", return_value=mock_model):
        detector = VehicleDetector()

    dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    detections = detector.detect(dummy_frame)

    detected_classes = [d[2] for d in detections]
    for cls_name in ["person", "backpack", "handbag", "suitcase", "cell phone", "laptop", "car"]:
        assert cls_name in detected_classes
    assert "dog" not in detected_classes
    assert set(detected_classes).issubset(set(config.DETECT_CLASSES))

    # Feed mocked person detections into VehicleTracker across 3 frames to confirm track
    person_dets = [d for d in detections if d[2] == "person"]
    tracker = VehicleTracker()
    tracks = []
    for _ in range(3):
        tracks = tracker.update(person_dets, dummy_frame)

    assert any(t["class_name"] == "person" for t in tracks)


def test_fight_loitering_and_crowd_density_detectors_fire():
    dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)

    # 1. Fight detector: two fast-moving people within proximity_dist_px (100px)
    fight_detector = FightDetector()
    fight_tracks = [
        {
            "id": 1,
            "bbox": [100.0, 100.0, 160.0, 250.0],
            "class_name": "person",
            "centroid": (130.0, 175.0),
            "speed": 10.0,
        },
        {
            "id": 2,
            "bbox": [140.0, 105.0, 200.0, 255.0],
            "class_name": "person",
            "centroid": (170.0, 180.0),
            "speed": 9.5,
        },
    ]
    fight_incidents = fight_detector.process_frame(
        frame=dummy_frame, frame_idx=10, timestamp_sec=0.5, tracks=fight_tracks, detections=[]
    )
    assert len(fight_incidents) == 1
    assert fight_incidents[0].type == "FIGHT"

    # 2. Loitering detector: person stays within 50px for >= 10.0s
    loitering_detector = LoiteringDetector()
    loiter_track_t0 = [
        {
            "id": 7,
            "bbox": [200.0, 120.0, 250.0, 260.0],
            "class_name": "person",
            "centroid": (225.0, 190.0),
            "speed": 0.5,
        }
    ]
    assert (
        loitering_detector.process_frame(
            frame=dummy_frame, frame_idx=1, timestamp_sec=0.0, tracks=loiter_track_t0, detections=[]
        )
        == []
    )
    loiter_track_t11 = [
        {
            "id": 7,
            "bbox": [205.0, 122.0, 255.0, 262.0],
            "class_name": "person",
            "centroid": (230.0, 192.0),
            "speed": 0.5,
        }
    ]
    loiter_incidents = loitering_detector.process_frame(
        frame=dummy_frame, frame_idx=330, timestamp_sec=11.0, tracks=loiter_track_t11, detections=[]
    )
    assert len(loiter_incidents) == 1
    assert loiter_incidents[0].type == "LOITERING"

    # 3. Crowd density detector: >= max_capacity (5) person tracks
    crowd_detector = CrowdDensityDetector()
    crowd_tracks = [
        {
            "id": i,
            "bbox": [float(i * 60), 100.0, float(i * 60 + 40), 220.0],
            "class_name": "person",
            "centroid": (float(i * 60 + 20), 160.0),
            "speed": 1.0,
        }
        for i in range(5)
    ]
    crowd_incidents = crowd_detector.process_frame(
        frame=dummy_frame, frame_idx=20, timestamp_sec=1.0, tracks=crowd_tracks, detections=[]
    )
    assert len(crowd_incidents) == 1
    assert crowd_incidents[0].type == "CROWD_DENSITY"


def test_accident_detector_fires_and_ignores_slow_separate_vehicles():
    # Fires on colliding vehicles
    plugin = AccidentPluginDetector()
    colliding_tracks = [
        {
            "id": 1,
            "bbox": [100.0, 100.0, 220.0, 180.0],
            "class_name": "car",
            "centroid": (160.0, 140.0),
            "history": [(130.0, 140.0), (145.0, 140.0), (160.0, 140.0)],
        },
        {
            "id": 2,
            "bbox": [120.0, 110.0, 240.0, 190.0],
            "class_name": "truck",
            "centroid": (180.0, 150.0),
            "history": [(210.0, 150.0), (195.0, 150.0), (180.0, 150.0)],
        },
    ]
    incidents = plugin.process_frame(
        frame=None, frame_idx=15, timestamp_sec=0.5, tracks=colliding_tracks, detections=[]
    )
    assert len(incidents) == 1
    assert incidents[0].type == "ACCIDENT"

    # Does not fire on slow, separate vehicles
    raw_detector = AccidentDetector()
    slow_separate_tracks = [
        {
            "id": 1,
            "bbox": [20.0, 100.0, 100.0, 160.0],
            "class_name": "car",
            "centroid": (60.0, 130.0),
            "history": [(56.0, 130.0), (58.0, 130.0), (60.0, 130.0)],
        },
        {
            "id": 2,
            "bbox": [400.0, 250.0, 500.0, 320.0],
            "class_name": "car",
            "centroid": (450.0, 285.0),
            "history": [(446.0, 285.0), (448.0, 285.0), (450.0, 285.0)],
        },
    ]
    is_accident, details = raw_detector.analyze(slow_separate_tracks)
    assert is_accident is False
    assert details["total_score"] == 0

    plugin_slow = AccidentPluginDetector()
    assert (
        plugin_slow.process_frame(
            frame=None, frame_idx=16, timestamp_sec=0.53, tracks=slow_separate_tracks, detections=[]
        )
        == []
    )
