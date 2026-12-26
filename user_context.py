from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

OWNER_USER_ID = "owner"
OWNER_EMAIL = "jdey1097@gmail.com"
OWNER_DISPLAY_NAME = "Jeet"

BASE_DIR = Path(__file__).resolve().parent
MEMORY_ROOT = (BASE_DIR / "alita_memory").resolve()
USERS_ROOT = (MEMORY_ROOT / "users").resolve()


@dataclass(frozen=True)
class UserContext:
    user_id: str          # Folder slug: "owner" or sanitized guest slug
    email: str            # Normalized email from Tailscale header
    display_name: str     # Tailscale-User-Name or fallback
    is_owner: bool
    memory_dir: Path
    chat_db_path: Path
    is_new: bool = False


def _safe_slug(email: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "_", email.lower()).strip("_") or "user"
    digest = hashlib.sha256(email.lower().encode("utf-8")).hexdigest()[:8]
    return f"{clean[:40]}_{digest}"


def _ensure_profile(path: Path, payload: dict) -> bool:
    """Create profile.json atomically; return True only on first creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        return True
    except FileExistsError:
        return False


def resolve_user_from_headers(headers) -> UserContext:
    raw_login = (headers.get("tailscale-user-login") or "").strip().lower()
    raw_name = (headers.get("tailscale-user-name") or "").strip()

    USERS_ROOT.mkdir(parents=True, exist_ok=True)

    # No header = local desktop Pill/HUD connecting directly to 127.0.0.1:8000
    if not raw_login or raw_login == OWNER_EMAIL:
        owner_dir = (USERS_ROOT / OWNER_USER_ID).resolve()
        _ensure_profile(
            owner_dir / "profile.json",
            {
                "user_id": OWNER_USER_ID,
                "email": OWNER_EMAIL,
                "display_name": OWNER_DISPLAY_NAME,
                "is_owner": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return UserContext(
            user_id=OWNER_USER_ID,
            email=OWNER_EMAIL,
            display_name=OWNER_DISPLAY_NAME,
            is_owner=True,
            memory_dir=owner_dir,
            chat_db_path=owner_dir / "alita_chat.db",
            is_new=False,
        )

    slug = _safe_slug(raw_login)
    user_dir = (USERS_ROOT / slug).resolve()
    if not user_dir.is_relative_to(USERS_ROOT):
        raise ValueError("Invalid user memory directory")

    display_name = raw_name or raw_login.split("@")[0]
    is_new = _ensure_profile(
        user_dir / "profile.json",
        {
            "user_id": slug,
            "email": raw_login,
            "display_name": display_name,
            "is_owner": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    if is_new:
        print(f"[TAILNET] New user folder created: {display_name} ({raw_login}) -> {slug}")

    return UserContext(
        user_id=slug,
        email=raw_login,
        display_name=display_name,
        is_owner=False,
        memory_dir=user_dir,
        chat_db_path=user_dir / "alita_chat.db",
        is_new=is_new,
    )