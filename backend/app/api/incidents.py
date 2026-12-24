import os
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import desc

from backend.app.core.config import settings
from backend.app.core.database import get_db
from backend.app.core.security import decode_media_token
from backend.app.models.all_models import User, Incident, Video
from backend.app.schemas.all_schemas import IncidentOut, IncidentReviewUpdate
from backend.app.api.auth import get_current_user, oauth2_scheme

router = APIRouter(prefix="/api/incidents", tags=["Incidents"])


@router.get("", response_model=List[IncidentOut])
def list_incidents(
    incident_type: Optional[str] = Query(None, alias="type"),
    severity: Optional[str] = None,
    reviewed_status: Optional[str] = None,
    camera_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    query = db.query(Incident).join(Video).filter(Video.user_id == current_user.id)

    if incident_type:
        query = query.filter(Incident.type.ilike(f"%{incident_type}%"))
    if severity:
        query = query.filter(Incident.severity == severity.upper())
    if reviewed_status:
        query = query.filter(Incident.reviewed_status == reviewed_status.upper())
    if camera_id:
        query = query.filter(Video.camera_id == camera_id)

    incidents = query.order_by(desc(Incident.created_at)).limit(100).all()
    return incidents


@router.post("/{incident_id}/review", response_model=IncidentOut)
def review_incident(
    incident_id: int,
    review_in: IncidentReviewUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    incident = db.query(Incident).join(Video).filter(
        Incident.id == incident_id,
        Video.user_id == current_user.id
    ).first()

    if not incident:
        raise HTTPException(status_code=404, detail="Incident not found or access denied")

    target_status = review_in.status.upper()
    if target_status not in ["CONFIRMED", "FALSE_ALARM", "FLAGGED_FOR_REVIEW"]:
        raise HTTPException(status_code=400, detail="Invalid review status. Allowed values: CONFIRMED, FALSE_ALARM, FLAGGED_FOR_REVIEW")

    incident.reviewed_status = target_status
    db.commit()
    db.refresh(incident)
    return incident


@router.get("/{incident_id}/thumbnail")
def get_incident_thumbnail(
    incident_id: int,
    media_token: Optional[str] = Query(None),
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    if bearer_token:
        user_id = get_current_user(token=bearer_token, db=db).id
        allowed_video_id = None
    elif media_token:
        payload = decode_media_token(media_token)
        if not payload:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired media token")
        user_id = int(payload["sub"])
        allowed_video_id = int(payload["vid"])
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication credentials were not provided")

    incident = db.query(Incident).join(Video).filter(
        Incident.id == incident_id,
        Video.user_id == user_id
    ).first()
    if not incident or (allowed_video_id is not None and incident.video_id != allowed_video_id):
        raise HTTPException(status_code=404, detail="Incident thumbnail not found")
    if not incident.keyframe_thumbnail_path:
        raise HTTPException(status_code=404, detail="Thumbnail not available")

    candidate = (
        incident.keyframe_thumbnail_path
        if os.path.isabs(incident.keyframe_thumbnail_path)
        else os.path.join(settings.BASE_DIR, incident.keyframe_thumbnail_path)
    )
    abs_path = os.path.abspath(candidate)
    storage_root = os.path.abspath(settings.STORAGE_DIR)
    if os.path.commonpath([abs_path, storage_root]) != storage_root or not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Thumbnail file not found")
    return FileResponse(abs_path)
