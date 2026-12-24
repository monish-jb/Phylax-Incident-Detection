import os
import re
import uuid
import mimetypes
from typing import Optional
from fastapi import (
    APIRouter, Depends, HTTPException, UploadFile, File, Form,
    BackgroundTasks, Query, status, Header
)
from fastapi.responses import StreamingResponse, FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import desc

from backend.app.core.config import settings
from backend.app.core.database import get_db
from backend.app.core.security import create_media_token, decode_media_token
from backend.app.models.all_models import User, Video, Camera, AnalysisJob
from backend.app.schemas.all_schemas import VideoOut, VideoListOut
from backend.app.api.auth import get_current_user, oauth2_scheme
from backend.app.services.detection_wrapper import run_video_analysis_job
from profiles import LOCATION_PROFILES

router = APIRouter(prefix="/api/videos", tags=["Videos"])


def _resolve_safe_storage_path(rel_or_abs_path: str) -> str:
    candidate = rel_or_abs_path if os.path.isabs(rel_or_abs_path) else os.path.join(settings.BASE_DIR, rel_or_abs_path)
    abs_path = os.path.abspath(candidate)
    storage_root = os.path.abspath(settings.STORAGE_DIR)
    if os.path.commonpath([abs_path, storage_root]) != storage_root:
        raise HTTPException(status_code=403, detail="Access denied outside storage directory")
    return abs_path


def _authorize_video_media(
    video_id: int,
    db: Session,
    bearer_token: Optional[str],
    media_token: Optional[str],
) -> Video:
    if bearer_token:
        current_user = get_current_user(token=bearer_token, db=db)
        user_id = current_user.id
    elif media_token:
        payload = decode_media_token(media_token)
        if not payload or int(payload["vid"]) != video_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired media token")
        user_id = int(payload["sub"])
        user = db.query(User).filter(User.id == user_id, User.is_active == True).first()
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication credentials were not provided")

    video = db.query(Video).filter(Video.id == video_id, Video.user_id == user_id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return video


def range_stream_file(file_path: str, range_header: Optional[str] = None, download_name: Optional[str] = None):
    """
    Helper providing HTTP 206 Partial Content range requests for HTML5 video playback.
    """
    abs_path = _resolve_safe_storage_path(file_path)
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Video file not found")

    file_size = os.path.getsize(abs_path)
    guessed_type, _ = mimetypes.guess_type(abs_path)
    media_type = guessed_type or "video/mp4"

    extra_headers = {}
    if download_name:
        safe_dl = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", os.path.basename(download_name))
        extra_headers["Content-Disposition"] = f'attachment; filename="{safe_dl}"'

    if range_header:
        # Format: bytes=start-end
        try:
            unit, ranges = range_header.split("=")
            if unit.strip().lower() != "bytes":
                return FileResponse(abs_path, media_type=media_type, headers=extra_headers)

            start_str, end_str = ranges.split("-")
            start = int(start_str) if start_str else 0
            end = int(end_str) if end_str else file_size - 1
            if end >= file_size:
                end = file_size - 1
            if start < 0 or start > end:
                raise ValueError("Invalid byte range")
            length = (end - start) + 1
        except Exception:
            return FileResponse(abs_path, media_type=media_type, headers=extra_headers)

        def iter_file():
            with open(abs_path, "rb") as f:
                f.seek(start)
                bytes_left = length
                chunk_size = 64 * 1024
                while bytes_left > 0:
                    read_len = min(chunk_size, bytes_left)
                    data = f.read(read_len)
                    if not data:
                        break
                    bytes_left -= len(data)
                    yield data

        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Content-Type": media_type,
            **extra_headers,
        }
        return StreamingResponse(iter_file(), status_code=206, headers=headers)

    return FileResponse(abs_path, media_type=media_type, headers=extra_headers)


@router.post("/upload", response_model=VideoOut, status_code=status.HTTP_201_CREATED)
async def upload_video(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    profile: Optional[str] = Form(None),
    camera_id: Optional[int] = Form(None),
    camera_name: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    raw_filename = file.filename or "video.mp4"

    # Strict Path Traversal Protection: reject any relative traversal patterns
    if ".." in raw_filename or "/" in raw_filename or "\\" in raw_filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path traversal detected in filename: Directory traversal sequences are forbidden"
        )

    # Sanitize basename to remove dangerous or unexpected characters
    clean_basename = os.path.basename(raw_filename.replace("\\", "/"))
    safe_filename = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", clean_basename)
    if not safe_filename or safe_filename.startswith("."):
        safe_filename = f"video_{uuid.uuid4().hex[:8]}.mp4"

    ext = safe_filename.split(".")[-1].lower() if "." in safe_filename else ""
    if ext not in settings.ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file format '.{ext}'. Allowed formats: {', '.join(settings.ALLOWED_EXTENSIONS)}"
        )

    # Read and check file size
    contents = await file.read()
    file_size = len(contents)
    if file_size > settings.MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File exceeds max allowed limit of {settings.MAX_UPLOAD_SIZE_BYTES // (1024 * 1024)}MB"
        )

    # Validate optional camera_id and surveillance profile
    resolved_camera_id = None
    resolved_profile = None

    if camera_id is not None:
        cam = db.query(Camera).filter(Camera.id == camera_id, Camera.user_id == current_user.id).first()
        if not cam:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Camera not found or access denied")
        resolved_camera_id = cam.id
        resolved_profile = (cam.location_profile or "ROAD_PARKING").upper()
    elif camera_name and camera_name.strip():
        cam = db.query(Camera).filter(
            Camera.user_id == current_user.id,
            Camera.name == camera_name.strip()
        ).first()
        if cam:
            resolved_camera_id = cam.id

    if profile is not None and profile.strip():
        candidate_profile = profile.strip().upper()
        if candidate_profile not in LOCATION_PROFILES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported surveillance profile '{profile}'. Allowed: {', '.join(LOCATION_PROFILES.keys())}"
            )
        resolved_profile = candidate_profile

    if not resolved_profile:
        resolved_profile = "ROAD_PARKING"

    # Save to storage with unique filename
    unique_name = f"{uuid.uuid4().hex}_{safe_filename}"
    stored_path = os.path.abspath(os.path.join(settings.UPLOADS_DIR, unique_name))

    # Canonical path boundary check to guarantee target is strictly inside UPLOADS_DIR
    canonical_uploads = os.path.abspath(settings.UPLOADS_DIR)
    if os.path.commonpath([stored_path, canonical_uploads]) != canonical_uploads:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path traversal violation: Target file path outside storage root"
        )

    with open(stored_path, "wb") as f:
        f.write(contents)

    # Create Video record
    video = Video(
        user_id=current_user.id,
        camera_id=resolved_camera_id,
        original_filename=safe_filename,
        stored_filename=unique_name,
        file_path=stored_path,
        file_size=file_size,
        mime_type=file.content_type or "video/mp4",
        profile=resolved_profile,
        source_type="upload",
    )
    db.add(video)
    db.commit()
    db.refresh(video)

    # Create AnalysisJob record
    job = AnalysisJob(
        video_id=video.id,
        status="queued",
        progress=0
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    # Dispatch background job
    background_tasks.add_task(run_video_analysis_job, video.id)

    return video


@router.get("", response_model=VideoListOut)
def list_videos(
    search: Optional[str] = None,
    has_accident: Optional[bool] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    query = db.query(Video).filter(Video.user_id == current_user.id)

    if search:
        query = query.filter(Video.original_filename.ilike(f"%{search}%"))

    if has_accident is not None:
        query = query.filter(Video.has_accident == has_accident)

    total = query.count()
    videos = query.order_by(desc(Video.created_at)).offset((page - 1) * page_size).limit(page_size).all()

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": videos
    }


@router.get("/{video_id}", response_model=VideoOut)
def get_video_detail(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    video = db.query(Video).filter(Video.id == video_id, Video.user_id == current_user.id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video record not found or access denied")
    return video


@router.delete("/{video_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_video(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    video = db.query(Video).filter(Video.id == video_id, Video.user_id == current_user.id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video record not found or access denied")

    # Clean up physical files
    for p in [video.file_path, video.poster_path]:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass

    if video.analysis_job and video.analysis_job.annotated_video_path:
        ann_path = os.path.join(settings.BASE_DIR, video.analysis_job.annotated_video_path)
        if os.path.exists(ann_path):
            try:
                os.remove(ann_path)
            except Exception:
                pass

    for inc in video.incidents:
        if inc.keyframe_thumbnail_path:
            tpath = os.path.join(settings.BASE_DIR, inc.keyframe_thumbnail_path)
            if os.path.exists(tpath):
                try:
                    os.remove(tpath)
                except Exception:
                    pass

    db.delete(video)
    db.commit()
    return None


@router.get("/{video_id}/media-token")
def issue_video_media_token(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    video = db.query(Video).filter(Video.id == video_id, Video.user_id == current_user.id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return {
        "token": create_media_token(current_user.id, video.id),
        "expires_in": settings.MEDIA_TOKEN_EXPIRE_SECONDS,
    }


@router.get("/{video_id}/poster")
def get_video_poster(
    video_id: int,
    media_token: Optional[str] = Query(None),
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    video = _authorize_video_media(video_id, db, bearer_token, media_token)
    if not video.poster_path:
        raise HTTPException(status_code=404, detail="Poster not available")
    abs_path = _resolve_safe_storage_path(video.poster_path)
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Poster file not found")
    return FileResponse(abs_path)


@router.get("/{video_id}/stream")
def stream_original_video(
    video_id: int,
    range: Optional[str] = Header(None),
    media_token: Optional[str] = Query(None),
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    video = _authorize_video_media(video_id, db, bearer_token, media_token)
    return range_stream_file(video.file_path, range)


@router.get("/{video_id}/stream-annotated")
def stream_annotated_video(
    video_id: int,
    download: bool = Query(False),
    range: Optional[str] = Header(None),
    media_token: Optional[str] = Query(None),
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    video = _authorize_video_media(video_id, db, bearer_token, media_token)
    if not video.analysis_job or not video.analysis_job.annotated_video_path:
        raise HTTPException(status_code=404, detail="Annotated video not available yet")

    dl_name = f"annotated_{video.original_filename}" if download else None
    return range_stream_file(video.analysis_job.annotated_video_path, range, download_name=dl_name)
