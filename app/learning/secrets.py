"""AI provider API keys, encrypted at rest in the DB (LearningCredentials,
app/persistence/models.py) rather than read from .env -- so they can be set
and rotated from the dashboard's Strategy & Config tab on a live deployment,
without ever needing shell/SSH access to edit a gitignored .env file.

Same Fernet-keyed-by-SECRET_ENCRYPTION_KEY approach as
app/broker/auth.py::_fernet() for the Kite access_token -- that key itself
still has to live outside the DB it protects (true of any encryption-at-rest
scheme), but it's the one you already provision for Kite login today, so
this adds no new deployment step.
"""

from __future__ import annotations

from typing import Optional

from cryptography.fernet import Fernet
from sqlmodel import Session

from app.persistence.models import LearningCredentials

PROVIDER_FIELDS = {
    "openrouter": "openrouter_api_key_encrypted",
    "groq": "groq_api_key_encrypted",
    "gemini": "gemini_api_key_encrypted",
}


class SecretsError(RuntimeError):
    pass


def _fernet() -> Fernet:
    from app.config import settings  # local import: always the current (possibly test-reloaded) instance

    if not settings.secret_encryption_key:
        raise SecretsError(
            "SECRET_ENCRYPTION_KEY is not set. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\" "
            "and put it in .env before saving AI provider keys."
        )
    return Fernet(settings.secret_encryption_key.encode())


def encrypt(raw: str) -> str:
    return _fernet().encrypt(raw.encode()).decode()


def decrypt(ciphertext: str) -> Optional[str]:
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except Exception:
        return None


def get_learning_credentials(session: Session) -> LearningCredentials:
    row = session.get(LearningCredentials, 1)
    if row is None:
        raise SecretsError("LearningCredentials row missing — call init_db() before using the DB")
    return row


def set_provider_key(session: Session, provider: str, raw_key: str) -> None:
    """raw_key="" clears the stored key; any other string replaces it
    (encrypted). "Leave this provider's key untouched" is expressed by the
    CALLER simply not calling this at all for that provider -- see
    app/dashboard/api.py's update_learning_credentials, which only calls
    this for fields it actually received in the request body."""
    field = PROVIDER_FIELDS.get(provider)
    if field is None:
        raise ValueError(f"Unknown AI provider '{provider}'")
    row = get_learning_credentials(session)
    setattr(row, field, encrypt(raw_key) if raw_key else None)
    session.add(row)
    session.commit()


def get_decrypted_key(session: Session, provider: str) -> Optional[str]:
    field = PROVIDER_FIELDS.get(provider)
    if field is None:
        raise ValueError(f"Unknown AI provider '{provider}'")
    ciphertext = getattr(get_learning_credentials(session), field)
    return decrypt(ciphertext) if ciphertext else None


def configured_status(session: Session) -> dict:
    row = get_learning_credentials(session)
    return {name: {"configured": bool(getattr(row, field))} for name, field in PROVIDER_FIELDS.items()}
