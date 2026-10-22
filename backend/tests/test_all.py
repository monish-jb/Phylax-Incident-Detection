import os
import sys
import datetime
import pytest
import numpy as np
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.app.core.database import Base, get_db
from backend.app.core.config import settings
from backend.app.core.rate_limit import RateLimiter
from backend.app.models.all_models import (
    User, Video, Incident, Camera, EmergencyContact, AlertLog, ContactVerification
)
from backend.app.main import app
from alert_engine.engine import AlertEngine, clear_cooldowns, generate_ack_token
from detectors.registry import DetectorRegistry
from detectors.base import IncidentData
from detectors.fire_smoke import FireSmokeDetector
from detectors.accident import AccidentPluginDetector
from detectors.intrusion import IntrusionDetector

TEST_DB_URL = "sqlite:///./test_traffic.db"
engine = create_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_get_db():
    try:
        db = TestingSessionLocal()
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_test_db():
    RateLimiter.clear_all()
    clear_cooldowns()
    settings.PHYLAX_DEV_MODE = False

    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)
    if os.path.exists("test_traffic.db"):
        try:
            os.remove("test_traffic.db")
        except Exception:
            pass


def _register_and_login(username: str, email: str, password: str = "password123"):
    client.post("/api/auth/register", json={
        "email": email,
        "username": username,
        "password": password,
        "full_name": f"User {username}"
    })
    login_resp = client.post("/api/auth/login", json={
        "username_or_email": username,
        "password": password
    })
    token = login_resp.json()["access_token"]
    user_id = login_resp.json()["user"]["id"]
    return token, user_id


# -------------------------------------------------------------
# 1. User Registration, Login & Profile
# -------------------------------------------------------------
def test_user_registration_and_login():
    reg_resp = client.post("/api/auth/register", json={
        "email": "officer1@control.gov",
        "username": "officer1",
        "password": "password123",
        "full_name": "Officer One"
    })
    assert reg_resp.status_code == 201
    assert reg_resp.json()["email"] == "officer1@control.gov"

    login_resp = client.post("/api/auth/login", json={
        "username_or_email": "officer1",
        "password": "password123"
    })
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]
    assert token is not None

    me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_resp.status_code == 200
    assert me_resp.json()["username"] == "officer1"


# -------------------------------------------------------------
# 2. Upload Validation and Path Traversal Protection
# -------------------------------------------------------------
def test_upload_validation_and_path_traversal():
    token, _ = _register_and_login("validator", "v@test.com")

    # Reject unsupported extension (.txt)
    txt_file = {"file": ("malicious.txt", b"plain text content", "text/plain")}
    resp_txt = client.post("/api/videos/upload", files=txt_file, headers={"Authorization": f"Bearer {token}"})
    assert resp_txt.status_code == 400
    assert "Unsupported file format" in resp_txt.json()["detail"]

    # Reject relative directory traversal filename (../hack.mp4)
    traversal_file1 = {"file": ("../../hack.mp4", b"dummy mp4 content", "video/mp4")}
    resp_trav1 = client.post("/api/videos/upload", files=traversal_file1, headers={"Authorization": f"Bearer {token}"})
    assert resp_trav1.status_code == 400
    assert "Path traversal detected" in resp_trav1.json()["detail"]

    # Reject Windows-style traversal filename (..\..\hack.mp4)
    traversal_file2 = {"file": ("..\\hack.mp4", b"dummy mp4 content", "video/mp4")}
    resp_trav2 = client.post("/api/videos/upload", files=traversal_file2, headers={"Authorization": f"Bearer {token}"})
    assert resp_trav2.status_code == 400
    assert "Path traversal detected" in resp_trav2.json()["detail"]


# -------------------------------------------------------------
# 3. Onboarding Guard: Blocks Protected Routes until Verified Contact
# -------------------------------------------------------------
def test_onboarding_guard_blocks_protected_routes():
    token, user_id = _register_and_login("onboard_user", "onboard@test.com")

    # Accessing protected camera route before onboarding must return 403 Forbidden
    cam_resp = client.get("/api/cameras", headers={"Authorization": f"Bearer {token}"})
    assert cam_resp.status_code == 403
    assert "ONBOARDING_REQUIRED" in cam_resp.json()["detail"]

    # Check onboarding status reports incomplete
    status_resp = client.get("/api/onboarding/status", headers={"Authorization": f"Bearer {token}"})
    assert status_resp.status_code == 200
    assert status_resp.json()["onboarding_completed"] is False
    assert status_resp.json()["verified_contacts_count"] == 0

    # Add an emergency contact
    contact_resp = client.post("/api/contacts", json={
        "full_name": "Emergency Guard",
        "relationship": "Security Guard",
        "phone": "+15551234567",
        "channels": ["SMS", "Email"],
        "priority": 1
    }, headers={"Authorization": f"Bearer {token}"})
    assert contact_resp.status_code == 201
    contact_id = contact_resp.json()["id"]

    # Route still blocked because contact is not yet verified
    cam_resp2 = client.get("/api/cameras", headers={"Authorization": f"Bearer {token}"})
    assert cam_resp2.status_code == 403

    # Mark contact verified directly in DB to simulate completed OTP
    db = TestingSessionLocal()
    c = db.query(EmergencyContact).filter(EmergencyContact.id == contact_id).first()
    c.verified = True
    c.verified_at = datetime.datetime.utcnow()
    db.commit()
    db.close()

    # Now accessing protected camera route succeeds
    cam_resp3 = client.get("/api/cameras", headers={"Authorization": f"Bearer {token}"})
    assert cam_resp3.status_code == 200
    assert cam_resp3.json() == []


# -------------------------------------------------------------
# 4. OTP Security: Dev-mode Gating, Universal Code, and Attempt Lockout
# -------------------------------------------------------------
def test_otp_security_dev_mode_and_attempt_lockout():
    token, user_id = _register_and_login("otp_user", "otp@test.com")

    c_resp = client.post("/api/contacts", json={
        "full_name": "Security Desk",
        "relationship": "Manager",
        "phone": "+15559990001",
        "channels": ["SMS"],
        "priority": 1
    }, headers={"Authorization": f"Bearer {token}"})
    contact_id = c_resp.json()["id"]

    # Clean previous auto-generated verification so send-otp is not throttled
    db = TestingSessionLocal()
    db.query(ContactVerification).filter(ContactVerification.contact_id == contact_id).delete()
    db.commit()
    db.close()

    # --- Test in PRODUCTION mode (PHYLAX_DEV_MODE = False) ---
    settings.PHYLAX_DEV_MODE = False

    send_resp = client.post("/api/contacts/send-otp", json={
        "contact_id": contact_id,
        "channel": "SMS"
    }, headers={"Authorization": f"Bearer {token}"})
    assert send_resp.status_code == 200
    # dev_code must NOT be exposed in production mode
    assert "dev_code" not in send_resp.json()

    # Universal dev code 123456 must be REJECTED in production mode
    verify_universal = client.post("/api/contacts/verify-otp", json={
        "contact_id": contact_id,
        "code": "123456"
    }, headers={"Authorization": f"Bearer {token}"})
    assert verify_universal.status_code == 400
    assert "Invalid verification code" in verify_universal.json()["detail"]

    # Attempt lockout: enter wrong code 4 more times (total 5 attempts)
    for _ in range(4):
        client.post("/api/contacts/verify-otp", json={
            "contact_id": contact_id,
            "code": "000000"
        }, headers={"Authorization": f"Bearer {token}"})

    # 6th attempt must be strictly locked out
    lockout_resp = client.post("/api/contacts/verify-otp", json={
        "contact_id": contact_id,
        "code": "000000"
    }, headers={"Authorization": f"Bearer {token}"})
    assert lockout_resp.status_code == 400
    assert "Maximum OTP verification attempts exceeded" in lockout_resp.json()["detail"]

    # --- Test in DEV mode (PHYLAX_DEV_MODE = True) ---
    settings.PHYLAX_DEV_MODE = True
    db = TestingSessionLocal()
    db.query(ContactVerification).filter(ContactVerification.contact_id == contact_id).delete()
    db.commit()
    db.close()

    send_dev = client.post("/api/contacts/send-otp", json={
        "contact_id": contact_id,
        "channel": "SMS"
    }, headers={"Authorization": f"Bearer {token}"})
    assert send_dev.status_code == 200
    # dev_code is exposed in dev mode
    assert "dev_code" in send_dev.json()

    # Universal code 123456 is accepted in dev mode
    verify_dev = client.post("/api/contacts/verify-otp", json={
        "contact_id": contact_id,
        "code": "123456"
    }, headers={"Authorization": f"Bearer {token}"})
    assert verify_dev.status_code == 200
    assert verify_dev.json()["contact"]["verified"] is True


# -------------------------------------------------------------
# 5. OTP Expiry and Resend Cooldown
# -------------------------------------------------------------
def test_otp_expiry_and_resend_cooldown():
    token, user_id = _register_and_login("exp_user", "exp@test.com")
    c_resp = client.post("/api/contacts", json={
        "full_name": "Test Contact",
        "relationship": "Family",
        "phone": "+15558880002",
        "channels": ["SMS"],
        "priority": 1
    }, headers={"Authorization": f"Bearer {token}"})
    contact_id = c_resp.json()["id"]

    # Clear initial auto-verification
    db = TestingSessionLocal()
    db.query(ContactVerification).filter(ContactVerification.contact_id == contact_id).delete()
    db.commit()
    db.close()

    # Send initial OTP
    s1 = client.post("/api/contacts/send-otp", json={"contact_id": contact_id, "channel": "SMS"}, headers={"Authorization": f"Bearer {token}"})
    assert s1.status_code == 200

    # Immediate second OTP request (< 5 seconds) must be rate limited
    s2 = client.post("/api/contacts/send-otp", json={"contact_id": contact_id, "channel": "SMS"}, headers={"Authorization": f"Bearer {token}"})
    assert s2.status_code == 429
    assert "Resend limit" in s2.json()["detail"]

    # Manually expire the active verification record
    db = TestingSessionLocal()
    ver = db.query(ContactVerification).filter(ContactVerification.contact_id == contact_id).first()
    ver.expires_at = datetime.datetime.utcnow() - datetime.timedelta(seconds=60)
    db.commit()
    db.close()

    # Attempting to verify expired OTP must fail with 400
    v_resp = client.post("/api/contacts/verify-otp", json={"contact_id": contact_id, "code": "999999"}, headers={"Authorization": f"Bearer {token}"})
    assert v_resp.status_code == 400
    assert "expired" in v_resp.json()["detail"]


# -------------------------------------------------------------
# 6. Alert Engine: Severity, Cooldown, Escalation, and Acknowledgment
# -------------------------------------------------------------
def test_alert_engine_lifecycle():
    db = TestingSessionLocal()
    user = User(email="ae@test.com", username="ae_user", hashed_password="pw", onboarding_completed=True)
    db.add(user)
    db.commit()
    db.refresh(user)

    video = Video(
        user_id=user.id, original_filename="cam.mp4", stored_filename="fake_cam.mp4",
        file_path="/fake/cam.mp4", file_size=1024, mime_type="video/mp4"
    )
    db.add(video)
    db.commit()
    db.refresh(video)

    # Add Contact 1 (Priority 1) and Contact 2 (Priority 2, backup)
    c1 = EmergencyContact(
        user_id=user.id, full_name="Primary Responder", relationship="Guard",
        phone="+15551110001", channels=["SMS"], priority=1, verified=True, opted_out=False
    )
    c2 = EmergencyContact(
        user_id=user.id, full_name="Secondary Responder", relationship="Manager",
        phone="+15551110002", channels=["SMS"], priority=2, verified=True, opted_out=False
    )
    db.add_all([c1, c2])
    db.commit()
    db.refresh(c1)
    db.refresh(c2)

    incident = Incident(
        video_id=video.id, type="FIRE", timestamp_sec=4.2, frame_number=100,
        confidence=0.95, severity="CRITICAL", reviewed_status="FLAGGED_FOR_REVIEW"
    )
    db.add(incident)
    db.commit()
    db.refresh(incident)

    alert_engine = AlertEngine(db)

    # 1. Initial Dispatch: targets Contact 1
    logs1 = alert_engine.dispatch_incident_alert(incident, video, user)
    assert len(logs1) == 1
    assert logs1[0].contact_id == c1.id
    assert logs1[0].status == "SENT"

    # 2. Cooldown Guard: Immediate second dispatch for same video/incident is suppressed
    logs_cooldown = alert_engine.dispatch_incident_alert(incident, video, user)
    assert len(logs_cooldown) == 0

    # 3. Escalation: Contact 1 hasn't acknowledged, escalate to Contact 2
    logs_escalate = alert_engine.escalate_incident_alert(incident, video, user)
    assert len(logs_escalate) == 1
    assert logs_escalate[0].contact_id == c2.id

    # 4. Acknowledgment: Contact 1 acknowledges via signed token
    token = logs1[0].ack_token
    ack_result = alert_engine.acknowledge_alert(token)
    assert ack_result is not None
    assert ack_result.status == "ACKNOWLEDGED"

    # 5. Acknowledgment Halts Escalation: Calling escalate again must return empty list
    logs_after_ack = alert_engine.escalate_incident_alert(incident, video, user)
    assert len(logs_after_ack) == 0

    # 6. Opted-out contacts are skipped
    c1.opted_out = True
    c2.opted_out = True
    db.commit()
    clear_cooldowns()

    inc2 = Incident(
        video_id=video.id, type="INTRUSION", timestamp_sec=10.0, frame_number=200,
        confidence=0.90, severity="HIGH", reviewed_status="FLAGGED_FOR_REVIEW"
    )
    db.add(inc2)
    db.commit()
    db.refresh(inc2)

    logs_opted_out = alert_engine.dispatch_incident_alert(inc2, video, user)
    assert len(logs_opted_out) == 0

    db.close()


# -------------------------------------------------------------
# 7. Detector Registry and Interface Compliance (All 9 Plugins)
# -------------------------------------------------------------
def test_detector_registry_and_all_9_plugins():
    all_detectors = DetectorRegistry.get_all()
    assert len(all_detectors) == 9

    expected_ids = {
        "accident", "theft", "intrusion", "loitering", "fire_smoke",
        "crowd_density", "fall", "fight", "abandoned_object"
    }
    assert set(all_detectors.keys()) == expected_ids

    instances = DetectorRegistry.create_instances()
    assert len(instances) == 9

    dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    dummy_tracks = [{
        "id": 1,
        "bbox": [100.0, 100.0, 200.0, 300.0],
        "class_name": "person",
        "centroid": (150.0, 200.0),
        "history": [(150.0, 200.0), (150.0, 200.0)],
        "speed": 0.0,
        "velocity": (0.0, 0.0)
    }]

    for detector in instances:
        assert hasattr(detector, "detector_id")
        assert hasattr(detector, "name")
        assert hasattr(detector, "process_frame")

        results = detector.process_frame(
            frame=dummy_frame,
            frame_idx=1,
            timestamp_sec=0.033,
            tracks=dummy_tracks,
            detections=[([100.0, 100.0, 100.0, 200.0], 0.9, "person")],
            zones=[]
        )
        assert isinstance(results, list)
        for inc in results:
            assert isinstance(inc, IncidentData)
            assert isinstance(inc.type, str)
            assert isinstance(inc.severity, str)
            assert isinstance(inc.confidence, float)


# -------------------------------------------------------------
# 8. Incident Typing Regression: FIRE vs ACCIDENT vs INTRUSION
# -------------------------------------------------------------
def test_incident_typing_regression():
    # 1. Fire detector emits "FIRE", not hardcoded "ACCIDENT"
    fire_detector = FireSmokeDetector()
    fire_detector.reset()

    fire_frame = np.zeros((400, 400, 3), dtype=np.uint8)
    fire_frame[:, :] = (0, 140, 255)  # BGR orange flame

    fire_incidents = fire_detector.process_frame(
        frame=fire_frame, frame_idx=1, timestamp_sec=0.1,
        tracks=[], detections=[]
    )
    assert len(fire_incidents) >= 1
    assert fire_incidents[0].type == "FIRE"
    assert fire_incidents[0].type != "ACCIDENT"

    # 2. Accident detector emits "ACCIDENT"
    accident_detector = AccidentPluginDetector()
    accident_detector.reset()
    colliding_tracks = [
        {"id": 10, "bbox": [50.0, 50.0, 150.0, 150.0], "class_name": "car", "centroid": (100.0, 100.0), "history": [(100.0, 100.0), (100.0, 100.0)]},
        {"id": 11, "bbox": [55.0, 55.0, 155.0, 155.0], "class_name": "car", "centroid": (105.0, 105.0), "history": [(105.0, 105.0), (105.0, 105.0)]}
    ]
    acc_incidents = accident_detector.process_frame(
        frame=None, frame_idx=10, timestamp_sec=0.5,
        tracks=colliding_tracks, detections=[]
    )
    assert len(acc_incidents) >= 1
    assert acc_incidents[0].type == "ACCIDENT"

    # 3. Intrusion detector emits "INTRUSION"
    intrusion_detector = IntrusionDetector()
    intrusion_detector.reset()
    zone = {
        "name": "Restricted Vault",
        "polygon_coords": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
    }
    int_incidents = intrusion_detector.process_frame(
        frame=np.zeros((100, 100, 3), dtype=np.uint8),
        frame_idx=5, timestamp_sec=0.2,
        tracks=[{"id": 99, "bbox": [10.0, 10.0, 40.0, 80.0], "class_name": "person", "centroid": (25.0, 45.0)}],
        detections=[],
        zones=[zone]
    )
    assert len(int_incidents) >= 1
    assert int_incidents[0].type == "INTRUSION"


# -------------------------------------------------------------
# 9. Review Workflow: FLAGGED_FOR_REVIEW to CONFIRMED / FALSE_ALARM
# -------------------------------------------------------------
def test_review_workflow_status_transitions():
    token, user_id = _register_and_login("review_officer", "review@test.com")

    db = TestingSessionLocal()
    video = Video(
        user_id=user_id, original_filename="test.mp4", stored_filename="fake_test.mp4",
        file_path="/fake/test.mp4", file_size=1024, mime_type="video/mp4"
    )
    db.add(video)
    db.commit()
    db.refresh(video)

    incident = Incident(
        video_id=video.id, type="THEFT", timestamp_sec=2.5, frame_number=75,
        confidence=0.88, severity="HIGH", reviewed_status="FLAGGED_FOR_REVIEW"
    )
    db.add(incident)
    db.commit()
    db.refresh(incident)
    inc_id = incident.id
    db.close()

    # 1. Update status to CONFIRMED
    conf_resp = client.post(f"/api/incidents/{inc_id}/review", json={"status": "CONFIRMED"}, headers={"Authorization": f"Bearer {token}"})
    assert conf_resp.status_code == 200
    assert conf_resp.json()["reviewed_status"] == "CONFIRMED"

    # 2. Update status to FALSE_ALARM
    fa_resp = client.post(f"/api/incidents/{inc_id}/review", json={"status": "FALSE_ALARM"}, headers={"Authorization": f"Bearer {token}"})
    assert fa_resp.status_code == 200
    assert fa_resp.json()["reviewed_status"] == "FALSE_ALARM"

    # 3. Reject invalid review status
    bad_resp = client.post(f"/api/incidents/{inc_id}/review", json={"status": "INVALID_STATE"}, headers={"Authorization": f"Bearer {token}"})
    assert bad_resp.status_code == 400
    assert "Invalid review status" in bad_resp.json()["detail"]


# -------------------------------------------------------------
# 10. Multi-Tenant Cross-User Isolation (Videos, Incidents, Cameras, Contacts, Alert Logs)
# -------------------------------------------------------------
def test_multi_tenant_cross_user_isolation():
    u1_token, u1_id = _register_and_login("tenant1", "t1@test.com")
    u2_token, u2_id = _register_and_login("tenant2", "t2@test.com")

    db = TestingSessionLocal()
    # Tenant 1 resources
    v1 = Video(
        user_id=u1_id, original_filename="u1_footage.mp4", stored_filename="fake_u1.mp4",
        file_path="/fake/u1.mp4", file_size=1024, mime_type="video/mp4"
    )
    cam1 = Camera(user_id=u1_id, name="Tenant 1 Front Door", source_type="webcam", stream_url="0", location_profile="HOME")
    c1 = EmergencyContact(user_id=u1_id, full_name="Tenant 1 Guard", relationship="Guard", phone="+15550001111", channels=["SMS"], priority=1, verified=True)
    db.add_all([v1, cam1, c1])
    db.commit()
    db.refresh(v1)
    db.refresh(cam1)
    db.refresh(c1)

    inc1 = Incident(video_id=v1.id, type="INTRUSION", timestamp_sec=1.0, frame_number=30, confidence=0.9, severity="HIGH")
    log1 = AlertLog(incident_id=inc1.id, contact_id=c1.id, channel="SMS", status="SENT")
    db.add_all([inc1, log1])
    db.commit()
    db.refresh(inc1)
    db.refresh(log1)
    v1_id = v1.id
    cam1_id = cam1.id
    c1_id = c1.id
    inc1_id = inc1.id
    db.close()

    # 1. Video Isolation: Tenant 2 cannot access Tenant 1 video
    v_resp = client.get(f"/api/videos/{v1_id}", headers={"Authorization": f"Bearer {u2_token}"})
    assert v_resp.status_code == 404

    # 2. Incident Review Isolation: Tenant 2 cannot review Tenant 1 incident
    inc_resp = client.post(f"/api/incidents/{inc1_id}/review", json={"status": "CONFIRMED"}, headers={"Authorization": f"Bearer {u2_token}"})
    assert inc_resp.status_code == 404

    # 3. Incident List Isolation: Tenant 2 query returns 0 incidents
    inc_list = client.get("/api/incidents", headers={"Authorization": f"Bearer {u2_token}"})
    assert inc_list.status_code == 200
    assert len(inc_list.json()) == 0

    # 4. Camera Isolation: Tenant 2 cannot get Tenant 1 camera
    db2 = TestingSessionLocal()
    u2 = db2.query(User).filter(User.id == u2_id).first()
    u2.onboarding_completed = True
    db2.commit()
    db2.close()

    cam_get = client.get(f"/api/cameras/{cam1_id}", headers={"Authorization": f"Bearer {u2_token}"})
    assert cam_get.status_code == 404

    # 5. Emergency Contact Isolation: Tenant 2 cannot send OTP to Tenant 1 contact
    otp_resp = client.post("/api/contacts/send-otp", json={"contact_id": c1_id, "channel": "SMS"}, headers={"Authorization": f"Bearer {u2_token}"})
    assert otp_resp.status_code == 404

    # 6. Alert Log Isolation: Tenant 2 alert log query does not expose Tenant 1 logs
    logs_resp = client.get("/api/alerts/log", headers={"Authorization": f"Bearer {u2_token}"})
    assert logs_resp.status_code == 200
    assert len(logs_resp.json()) == 0


# -------------------------------------------------------------
# 11. Rate Limiting Enforcement
# -------------------------------------------------------------
def test_rate_limiting_enforcement():
    RateLimiter.clear_all()
    # Test register rate limiting: register limit is 10/min
    for i in range(10):
        client.post("/api/auth/register", json={
            "email": f"rl_{i}@test.com", "username": f"rl_user_{i}", "password": "password123"
        })

    # 11th request must trigger HTTP 429 Too Many Requests
    over_resp = client.post("/api/auth/register", json={
        "email": "rl_over@test.com", "username": "rl_user_over", "password": "password123"
    })
    assert over_resp.status_code == 429
    assert "Rate limit exceeded" in over_resp.json()["detail"]
    assert "Retry-After" in over_resp.headers
