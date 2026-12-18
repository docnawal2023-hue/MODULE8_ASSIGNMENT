"""Exchange an API key for a short-lived token (the idea behind JWT sign-in)."""
from fastapi import APIRouter, Depends

from ..config import Settings
from ..schemas import MeOut, TokenOut
from ..security import Caller, make_token, require_caller
from .deps import get_settings

router = APIRouter(tags=["auth"])


@router.post("/auth/token", response_model=TokenOut)
def token(caller: Caller = Depends(require_caller), settings: Settings = Depends(get_settings)):
    """Return a signed JWT for the caller. In production an identity provider does this."""
    return TokenOut(access_token=make_token(settings, caller), expires_in_minutes=settings.jwt_minutes)


@router.get("/me", response_model=MeOut)
def me(caller: Caller = Depends(require_caller)):
    """Who am I? Returns the caller name and role (handy for checking a key or token)."""
    return MeOut(name=caller.name, role=caller.role)  # no secrets, just identity
