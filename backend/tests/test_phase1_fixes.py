import os
import sys
import uuid
from unittest.mock import MagicMock, patch
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.tests.test_all import client, TestingSessionLocal, _register_and_login, setup_test_db
from backend.app.core.config import Settings, settings
from backend.app.core.security import create_access_token, create_media_token, decode_access_token
from backend.app.models.all_models import User, Video, AnalysisJob, Incident, Camera
from backend.app.services.accident_detector import AccidentDetector
from backend.app.services.detection_wrapper import run_video_analysis_job
from detectors.accident import AccidentPluginDetector
from detectors.fight import FightDetector


# -------------------------------------------------------------
# Task 1: Security Regression Tests
# -------------------------------------------------------------
def test_missing_secret_key_fails_when_not_dev_mode():
    with patch.dict(os.environ, {"PHYLAX_DEV_MODE": "false"}, clear=True):
        try:
            Settings()
            assert False, "Expected RuntimeError when SECRET_KEY is missing in non-dev mode"
        except RuntimeError as exc:
            assert "SECRET_KEY" in str(exc)

    with patch.dict(os.environ, {"PHYLAX_DEV_MODE": "true"}, clear=True):
        dev_settings = Settings()
        assert dev_settings.PHYLAX_DEV_MODE is True
        assert len(dev_settings.SECRET_KEY) >= 32


def test_0000_phone_no_otp_bypass_on_create():
    token, _ = _register_and_login("otp_0000_user", "otp0000@test.com")
    settings.PHYLAX_DEV_MODE = False

    with patch("backend.app.api.contacts.secrets.randbelow", return_value=111111):
        c_resp = client.post(
            "/api/contacts",
            json={
                "full_name": "Zero Suffix Guard",
                "relationship": "Security Guard",
                "phone": "+15551230000",
                "channels": ["SMS"],
                "priority": 1,
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert c_resp.status_code == 201
    contact_id = c_resp.json()["id"]

    # Must reject "123456" even though phone ends in 0000
    bad_verify = client.post(
        "/api/contacts/verify-otp",
        json={"contact_id": contact_id, "code": "123456"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert bad_verify.status_code == 400
    assert "Invalid verification code" in bad_verify.json()["detail"]

    # Real OTP (100000 + 111111 = 211111) succeeds
    ok_verify = client.post(
        "/api/contacts/verify-otp",
        json={"contact_id": contact_id, "code": "211111"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert ok_verify.status_code == 200
    assert ok_verify.json()["contact"]["verified"] is True


def test_cors_restricts_untrusted_origins():
    assert "*" not in settings.ALLOWED_ORIGINS

    untrusted_preflight = client.options(
        "/api/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert untrusted_preflight.headers.get("access-control-allow-origin") is None

    trusted_preflight = client.options(
        "/api/health",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert trusted_preflight.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_html_report_escapes_xss_payloads():
    token, user_id = _register_and_login("xss_user", "xss@test.com")
    db = TestingSessionLocal()
    video = Video(
        user_id=user_id,
        original_filename="<script>alert(1)</script>.mp4",
        stored_filename="xss_test.mp4",
        file_path="/fake/xss.mp4",
        file_size=1024,
        mime_type="video/mp4",
        profile="<img src=x onerror=alert(2)>",
    )
    db.add(video)
    db.commit()
    db.refresh(video)

    inc = Incident(
        video_id=video.id,
        type="FIRE<script>",
        timestamp_sec=1.5,
        frame_number=45,
        confidence=0.9,
        severity="HIGH<script>",
        description="<script>fetch('https://evil.example')</script>",
        reviewed_status="FLAGGED_FOR_REVIEW",
    )
    db.add(inc)
    db.commit()
    vid_id = video.id
    db.close()

    resp = client.get(f"/api/reports/video/{vid_id}/pdf", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    body = resp.text
    assert "<script>alert(1)</script>" not in body
    assert "<img src=x onerror=alert(2)>" not in body
    assert "<script>fetch(" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "&lt;img src=x onerror=alert(2)&gt;" in body


# -------------------------------------------------------------
# Task 3: Dashboard API Contract Tests
# -------------------------------------------------------------
def test_dashboard_stats_empty_and_scoped_incidents_by_type():
    u1_token, u1_id = _register_and_login("dash_u1", "dash1@test.com")
    u2_token, u2_id = _register_and_login("dash_u2", "dash2@test.com")

    # Empty DB state
    empty_resp = client.get("/api/dashboard/stats", headers={"Authorization": f"Bearer {u1_token}"})
    assert empty_resp.status_code == 200
    empty_data = empty_resp.json()
    assert empty_data["total_videos"] == 0
    assert empty_data["total_incidents"] == 0
    assert empty_data["avg_confidence"] == 0.0
    assert empty_data["incidents_by_type"]["ACCIDENT"] == 0
    assert empty_data["incidents_by_type"]["THEFT"] == 0
    assert empty_data["incidents_by_type"]["INTRUSION"] == 0
    assert empty_data["incidents_by_type"]["FIRE"] == 0
    assert len(empty_data["activity_grid"]) == 7

    # Seed user 1 and user 2 incidents
    db = TestingSessionLocal()
    v1 = Video(
        user_id=u1_id, original_filename="u1.mp4", stored_filename="u1.mp4",
        file_path="/fake/u1.mp4", file_size=500, mime_type="video/mp4", has_accident=True
    )
    v2 = Video(
        user_id=u2_id, original_filename="u2.mp4", stored_filename="u2.mp4",
        file_path="/fake/u2.mp4", file_size=500, mime_type="video/mp4", has_accident=True
    )
    db.add_all([v1, v2])
    db.commit()
    db.refresh(v1)
    db.refresh(v2)

    db.add_all([
        Incident(video_id=v1.id, type="ACCIDENT", timestamp_sec=1.0, frame_number=30, confidence=0.9, severity="HIGH"),
        Incident(video_id=v1.id, type="ACCIDENT", timestamp_sec=2.0, frame_number=60, confidence=0.8, severity="MEDIUM"),
        Incident(video_id=v1.id, type="FIRE", timestamp_sec=3.0, frame_number=90, confidence=0.95, severity="CRITICAL"),
        Incident(video_id=v1.id, type="THEFT", timestamp_sec=4.0, frame_number=120, confidence=0.85, severity="HIGH"),
        Incident(video_id=v2.id, type="INTRUSION", timestamp_sec=1.0, frame_number=30, confidence=0.92, severity="HIGH"),
    ])
    db.commit()
    db.close()

    u1_resp = client.get("/api/dashboard/stats", headers={"Authorization": f"Bearer {u1_token}"})
    assert u1_resp.status_code == 200
    u1_data = u1_resp.json()
    assert u1_data["total_videos"] == 1
    assert u1_data["total_accidents"] == 1
    assert u1_data["total_incidents"] == 4
    assert u1_data["incidents_by_type"]["ACCIDENT"] == 2
    assert u1_data["incidents_by_type"]["FIRE"] == 1
    assert u1_data["incidents_by_type"]["THEFT"] == 1
    assert u1_data["incidents_by_type"]["INTRUSION"] == 0


# -------------------------------------------------------------
# Task 4: Video Upload Configuration & Mocked AI Inference
# -------------------------------------------------------------
def test_upload_profile_persisted_and_used_in_analysis_job():
    token, user_id = _register_and_login("upload_prof_user", "upprof@test.com")

    # Reject invalid profile
    bad_resp = client.post(
        "/api/videos/upload",
        data={"profile": "INVALID_PROFILE"},
        files={"file": ("clip.mp4", b"fake-mp4-bytes", "video/mp4")},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert bad_resp.status_code == 400
    assert "Unsupported surveillance profile" in bad_resp.json()["detail"]

    # Mock background task during upload HTTP check, then run wrapper directly with mocked AI
    with patch("backend.app.api.videos.BackgroundTasks.add_task") as mock_bg:
        ok_resp = client.post(
            "/api/videos/upload",
            data={"profile": "SHOP_RETAIL", "camera_name": "Counter Cam"},
            files={"file": ("retail.mp4", b"fake-mp4-bytes", "video/mp4")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ok_resp.status_code == 201
        vid_json = ok_resp.json()
        assert vid_json["profile"] == "SHOP_RETAIL"
        mock_bg.assert_called_once()

        # Default profile compatibility when omitted
        compat_resp = client.post(
            "/api/videos/upload",
            files={"file": ("road.mp4", b"fake-mp4-bytes", "video/mp4")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert compat_resp.status_code == 201
        assert compat_resp.json()["profile"] == "ROAD_PARKING"

    # Verify detection_wrapper selects SHOP_RETAIL detectors via mocked cv2/YOLO/DeepSORT
    vid_id = vid_json["id"]
    stored_path = os.path.join(settings.UPLOADS_DIR, vid_json["stored_filename"])
    compat_path = os.path.join(settings.UPLOADS_DIR, compat_resp.json()["stored_filename"])

    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = True
    mock_cap.get.side_effect = lambda prop: 30.0 if prop == 5 else (2 if prop == 7 else 640)
    dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    mock_cap.read.side_effect = [(True, dummy_frame), (False, None)]

    mock_det_instance = MagicMock()
    mock_det_instance.detect.return_value = []
    mock_trk_instance = MagicMock()
    mock_trk_instance.update.return_value = []

    try:
        with (
            patch("backend.app.services.detection_wrapper.SessionLocal", TestingSessionLocal),
            patch("backend.app.services.detection_wrapper.cv2.VideoCapture", return_value=mock_cap),
            patch("backend.app.services.detection_wrapper.cv2.VideoWriter", return_value=MagicMock()),
            patch("backend.app.services.detection_wrapper.cv2.imwrite", return_value=True),
            patch("backend.app.services.detection_wrapper.VehicleDetector", return_value=mock_det_instance),
            patch("backend.app.services.detection_wrapper.VehicleTracker", return_value=mock_trk_instance),
            patch("backend.app.services.detection_wrapper.DetectorRegistry.create_instances", wraps=__import__("detectors").DetectorRegistry.create_instances) as spy_reg,
        ):
            run_video_analysis_job(vid_id)
            spy_reg.assert_called_once()
            _, kwargs = spy_reg.call_args
            assert kwargs["enabled_ids"] == ["theft", "loitering", "intrusion", "crowd_density", "fire_smoke"]
            assert kwargs["configs"]["theft"]["lingering_threshold_sec"] == 8.0
    finally:
        for p in [stored_path, compat_path]:
            if os.path.exists(p):
                os.remove(p)
        ann = os.path.join(settings.ANNOTATED_DIR, f"annotated_{vid_id}.mp4")
        poster = os.path.join(settings.POSTERS_DIR, f"poster_{vid_id}.jpg")
        for p in [ann, poster]:
            if os.path.exists(p):
                os.remove(p)


# -------------------------------------------------------------
# Task 5: Protected Media & Report Access Tests
# -------------------------------------------------------------
def test_protected_media_and_scoped_media_tokens():
    u1_token, u1_id = _register_and_login("media_u1", "m1@test.com")
    u2_token, _ = _register_and_login("media_u2", "m2@test.com")

    uid_tag = uuid.uuid4().hex[:8]
    raw_path = os.path.join(settings.UPLOADS_DIR, f"test_{uid_tag}.mp4")
    ann_rel = f"storage/annotated/test_ann_{uid_tag}.mp4"
    ann_abs = os.path.join(settings.BASE_DIR, ann_rel)
    poster_rel = f"storage/posters/test_poster_{uid_tag}.jpg"
    poster_abs = os.path.join(settings.BASE_DIR, poster_rel)
    thumb_rel = f"storage/thumbnails/test_thumb_{uid_tag}.jpg"
    thumb_abs = os.path.join(settings.BASE_DIR, thumb_rel)

    for p, content in [
        (raw_path, b"0123456789abcdef"),
        (ann_abs, b"annotated-bytes"),
        (poster_abs, b"jpeg-poster"),
        (thumb_abs, b"jpeg-thumb"),
    ]:
        with open(p, "wb") as f:
            f.write(content)

    try:
        db = TestingSessionLocal()
        v1 = Video(
            user_id=u1_id, original_filename="priv.mp4", stored_filename=os.path.basename(raw_path),
            file_path=raw_path, file_size=16, mime_type="video/mp4", poster_path=poster_rel
        )
        v2 = Video(
            user_id=u1_id, original_filename="other.mp4", stored_filename="other.mp4",
            file_path=raw_path, file_size=16, mime_type="video/mp4"
        )
        db.add_all([v1, v2])
        db.commit()
        db.refresh(v1)
        db.refresh(v2)

        job1 = AnalysisJob(video_id=v1.id, status="completed", progress=100, annotated_video_path=ann_rel)
        inc1 = Incident(
            video_id=v1.id, type="ACCIDENT", timestamp_sec=1.0, frame_number=30,
            confidence=0.9, severity="HIGH", keyframe_thumbnail_path=thumb_rel
        )
        db.add_all([job1, inc1])
        db.commit()
        db.refresh(inc1)
        v1_id, v2_id, inc1_id = v1.id, v2.id, inc1.id
        db.close()

        # Unrestricted /storage mount must not exist
        static_resp = client.get(f"/{poster_rel}")
        assert static_resp.status_code == 404

        # Unauthenticated media/report requests must return 401
        for url in [
            f"/api/videos/{v1_id}/stream",
            f"/api/videos/{v1_id}/stream-annotated",
            f"/api/videos/{v1_id}/poster",
            f"/api/incidents/{inc1_id}/thumbnail",
            f"/api/reports/video/{v1_id}/json",
            f"/api/reports/video/{v1_id}/pdf",
        ]:
            assert client.get(url).status_code == 401

        # Issue short-lived scoped media token for video 1
        tok_resp = client.get(
            f"/api/videos/{v1_id}/media-token",
            headers={"Authorization": f"Bearer {u1_token}"},
        )
        assert tok_resp.status_code == 200
        media_token = tok_resp.json()["token"]
        assert tok_resp.json()["expires_in"] == 300

        # Media token cannot be used as a general API bearer token
        assert decode_access_token(media_token) is None
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {media_token}"}).status_code == 401

        # Media token scoped to v1 works for v1 stream (Range 206), annotated, poster, and thumbnail
        range_resp = client.get(
            f"/api/videos/{v1_id}/stream?media_token={media_token}",
            headers={"Range": "bytes=0-3"},
        )
        assert range_resp.status_code == 206
        assert range_resp.content == b"0123"
        assert client.get(f"/api/videos/{v1_id}/stream-annotated?media_token={media_token}").status_code == 200
        assert client.get(f"/api/videos/{v1_id}/poster?media_token={media_token}").status_code == 200
        assert client.get(f"/api/incidents/{inc1_id}/thumbnail?media_token={media_token}").status_code == 200

        # Media token for v1 is rejected on v2
        assert client.get(f"/api/videos/{v2_id}/stream?media_token={media_token}").status_code == 401

        # Cross-tenant user 2 is denied (404)
        assert client.get(f"/api/videos/{v1_id}/media-token", headers={"Authorization": f"Bearer {u2_token}"}).status_code == 404
        assert client.get(f"/api/videos/{v1_id}/stream", headers={"Authorization": f"Bearer {u2_token}"}).status_code == 404
        assert client.get(f"/api/incidents/{inc1_id}/thumbnail", headers={"Authorization": f"Bearer {u2_token}"}).status_code == 404
    finally:
        for p in [raw_path, ann_abs, poster_abs, thumb_abs]:
            if os.path.exists(p):
                os.remove(p)


# -------------------------------------------------------------
# Task 6: Detector Correctness Tests
# -------------------------------------------------------------
def test_person_overlapping_motorcycle_does_not_trigger_accident():
    plugin = AccidentPluginDetector()
    raw = AccidentDetector()

    person_moto_tracks = [
        {
            "id": 1,
            "bbox": [100.0, 100.0, 170.0, 240.0],
            "class_name": "person",
            "centroid": (135.0, 170.0),
            "history": [(95.0, 170.0), (135.0, 170.0), (135.0, 170.0)],
        },
        {
            "id": 2,
            "bbox": [105.0, 120.0, 190.0, 250.0],
            "class_name": "motorcycle",
            "centroid": (147.5, 185.0),
            "history": [(107.5, 185.0), (147.5, 185.0), (147.5, 185.0)],
        },
    ]

    assert plugin.process_frame(frame=None, frame_idx=6, timestamp_sec=0.2, tracks=person_moto_tracks, detections=[]) == []
    is_acc, details = raw.analyze(person_moto_tracks, timestamp_sec=0.2)
    assert is_acc is False
    assert details["collisions"] == []


def test_two_colliding_cars_still_trigger_accident():
    plugin = AccidentPluginDetector()
    colliding_cars = [
        {
            "id": 10,
            "bbox": [50.0, 50.0, 150.0, 150.0],
            "class_name": "car",
            "centroid": (100.0, 100.0),
            "history": [(80.0, 100.0), (90.0, 100.0), (100.0, 100.0)],
        },
        {
            "id": 11,
            "bbox": [60.0, 60.0, 160.0, 160.0],
            "class_name": "car",
            "centroid": (110.0, 110.0),
            "history": [(130.0, 110.0), (120.0, 110.0), (110.0, 110.0)],
        },
    ]
    incidents = plugin.process_frame(frame=None, frame_idx=10, timestamp_sec=0.33, tracks=colliding_cars, detections=[])
    assert len(incidents) == 1
    assert incidents[0].type == "ACCIDENT"


def test_video_time_cooldown_suppresses_at_5s_and_allows_at_31s():
    # AccidentPluginDetector uses ALERT_COOLDOWN_SECONDS = 30
    acc = AccidentPluginDetector()
    colliding_cars = [
        {"id": 1, "bbox": [50.0, 50.0, 150.0, 150.0], "class_name": "car", "centroid": (100.0, 100.0), "history": []},
        {"id": 2, "bbox": [60.0, 60.0, 160.0, 160.0], "class_name": "car", "centroid": (110.0, 110.0), "history": []},
    ]

    assert len(acc.process_frame(None, frame_idx=1, timestamp_sec=0.0, tracks=colliding_cars, detections=[])) == 1
    assert acc.process_frame(None, frame_idx=150, timestamp_sec=5.0, tracks=colliding_cars, detections=[]) == []
    assert len(acc.process_frame(None, frame_idx=930, timestamp_sec=31.0, tracks=colliding_cars, detections=[])) == 1

    # FightDetector (default cooldown_sec = 20) also respects video timestamps
    fight = FightDetector()
    fight_tracks = [
        {"id": 1, "bbox": [100.0, 100.0, 160.0, 250.0], "class_name": "person", "centroid": (130.0, 175.0), "speed": 10.0},
        {"id": 2, "bbox": [140.0, 105.0, 200.0, 255.0], "class_name": "person", "centroid": (170.0, 180.0), "speed": 9.5},
    ]
    assert len(fight.process_frame(None, frame_idx=1, timestamp_sec=0.0, tracks=fight_tracks, detections=[])) == 1
    assert fight.process_frame(None, frame_idx=150, timestamp_sec=5.0, tracks=fight_tracks, detections=[]) == []
    assert len(fight.process_frame(None, frame_idx=930, timestamp_sec=31.0, tracks=fight_tracks, detections=[])) == 1
