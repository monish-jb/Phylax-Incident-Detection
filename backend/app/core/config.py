import logging
import os
import secrets
from typing import List

logger = logging.getLogger(__name__)

_INSECURE_SECRET_PLACEHOLDERS = {
    "",
    "your_secure_jwt_secret_key_here",
    "phylax_guardian_jwt_secret_key_2026_secure",
    "changeme",
    "secret",
}


def _parse_allowed_origins(raw: str) -> List[str]:
    origins = [o.strip() for o in raw.split(",") if o.strip() and o.strip() != "*"]
    return origins or ["http://localhost:3000", "http://127.0.0.1:3000"]


class Settings:
    PROJECT_NAME: str = "Phylax — AI Camera Surveillance Platform"
    TAGLINE: str = "Detect. Alert. Protect."
    VERSION: str = "3.0.0"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    MEDIA_TOKEN_EXPIRE_SECONDS: int = 300  # 5 minutes for scoped browser media access

    # Environment mode (universal OTP & dev_code gating)
    PHYLAX_DEV_MODE: bool = False
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    ALLOWED_ORIGINS: List[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # Database
    DATABASE_URL: str = "sqlite:///./traffic_control.db"

    # Storage paths
    BASE_DIR: str = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    STORAGE_DIR: str = os.path.join(BASE_DIR, "storage")
    UPLOADS_DIR: str = os.path.join(STORAGE_DIR, "uploads")
    ANNOTATED_DIR: str = os.path.join(STORAGE_DIR, "annotated")
    THUMBNAILS_DIR: str = os.path.join(STORAGE_DIR, "thumbnails")
    POSTERS_DIR: str = os.path.join(STORAGE_DIR, "posters")

    # Upload validation
    MAX_UPLOAD_SIZE_BYTES: int = 200 * 1024 * 1024  # 200 MB
    ALLOWED_EXTENSIONS: set = {"mp4", "avi", "mov", "mkv"}

    def __init__(self):
        self.PHYLAX_DEV_MODE = os.getenv("PHYLAX_DEV_MODE", "false").lower() in ("true", "1", "yes")
        self.PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
        self.ALLOWED_ORIGINS = _parse_allowed_origins(
            os.getenv("ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")
        )
        self.DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./traffic_control.db")

        raw_secret = os.getenv("SECRET_KEY", "").strip()
        if raw_secret.lower() in _INSECURE_SECRET_PLACEHOLDERS:
            if self.PHYLAX_DEV_MODE:
                self.SECRET_KEY = secrets.token_urlsafe(32)
                logger.warning(
                    "SECRET_KEY is not configured; generated an ephemeral development key because PHYLAX_DEV_MODE=true."
                )
            else:
                raise RuntimeError(
                    "SECRET_KEY environment variable must be set to a strong non-placeholder value "
                    "when PHYLAX_DEV_MODE is disabled."
                )
        else:
            self.SECRET_KEY = raw_secret

        for path in [self.STORAGE_DIR, self.UPLOADS_DIR, self.ANNOTATED_DIR, self.THUMBNAILS_DIR, self.POSTERS_DIR]:
            os.makedirs(path, exist_ok=True)

settings = Settings()
