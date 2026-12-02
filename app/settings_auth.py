"""
Пароль для входа в меню настроек панели.

Пароль задаётся установщиком и хранится в backend.env в виде хеша:

    SETTINGS_PASSWORD_HASH=sha256:<соль hex>:<sha256(соль + пароль) hex>

Для разработки можно задать открытым текстом: SETTINGS_PASSWORD=...
Если не задано ни то, ни другое — пароль «admin».
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os

from fastapi import APIRouter
from pydantic import BaseModel

logger = logging.getLogger("settings_auth")

DEFAULT_PASSWORD = "admin"


def make_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt if salt is not None else os.urandom(16)
    digest = hashlib.sha256(salt + password.encode("utf-8")).hexdigest()
    return f"sha256:{salt.hex()}:{digest}"


def check_password(password: str) -> bool:
    stored = os.environ.get("SETTINGS_PASSWORD_HASH", "").strip()
    if stored:
        try:
            algo, salt_hex, digest = stored.split(":", 2)
            if algo != "sha256":
                raise ValueError(algo)
            expected = make_hash(password, bytes.fromhex(salt_hex)).split(":", 2)[2]
            return hmac.compare_digest(expected, digest.lower())
        except ValueError:
            logger.error("Некорректный SETTINGS_PASSWORD_HASH в backend.env")
            return False

    plain = os.environ.get("SETTINGS_PASSWORD", DEFAULT_PASSWORD)
    return hmac.compare_digest(password.encode("utf-8"), plain.encode("utf-8"))


class SettingsAuthRequest(BaseModel):
    password: str


router = APIRouter(prefix="/api", tags=["auth"])


@router.post("/settings-auth")
async def settings_auth(body: SettingsAuthRequest):
    return {"accepted": check_password(body.password)}
