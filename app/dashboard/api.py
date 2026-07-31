"""Dashboard API routes.

Phase 1 scope: just enough to unblock Kite login (manual request_token
fallback) and confirm the process is healthy. Live P&L, positions, and
strategy/instrument controls are added in the dashboard build-out step.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.broker import auth, kite_client

router = APIRouter()


@router.get("/health")
def health() -> dict:
    return {"status": "ok", "kite_authenticated": kite_client.is_authenticated()}


@router.get("/auth/login-url")
def login_url() -> dict:
    try:
        return {"login_url": auth.get_login_url()}
    except auth.AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ExchangeRequest(BaseModel):
    request_token: str


@router.post("/auth/exchange")
def exchange(body: ExchangeRequest) -> dict:
    try:
        auth.exchange_request_token(body.request_token)
    except auth.AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    kite_client.reset_client()
    return {"status": "authenticated"}
