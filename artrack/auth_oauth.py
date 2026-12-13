"""Anmeldung von Menschen ueber auth-api (OAuth 2.1 + PKCE).

Der Browser macht PKCE und den Redirect zu auth-api, artrack-api tauscht den
Code und den Refresh-Token gegen auth-api /oauth/token (Backend-to-Backend,
keine CORS-Aenderung in auth-api). Eingehende Bearer-Tokens werden per JWKS
geprueft: RS256, iss = AUTH_ISSUER, aud = AUTH_CLIENT_ID. Damit gelten nur
Tokens, die auth-api fuer genau diesen Client ausgestellt hat.

Rechte: Admin ist, wer in AUTH_ADMIN_SUBS steht oder die Rolle AUTH_ADMIN_ROLE
im System "artrack" hat. Admins arbeiten als system@api, damit sie dieselben
Tracks sehen wie bisher mit dem Master-Schluessel. Alle anderen werden
abgewiesen, solange es keine eigenen Rollen gibt.
"""
import logging
from datetime import datetime
from typing import Optional

import httpx
import jwt
from fastapi import APIRouter, Depends, Form, HTTPException
from sqlalchemy.orm import Session

from .config import settings
from .models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/oauth", tags=["auth"])


def _get_db():
    # Imported lazily: auth.py imports this module, database imports config
    from .database import get_db
    yield from get_db()

_jwks_client: Optional[jwt.PyJWKClient] = None


def oauth_enabled() -> bool:
    return bool(settings.AUTH_CLIENT_ID)


def _jwks() -> jwt.PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        # PyJWKClient caches the keys and refetches on an unknown kid
        _jwks_client = jwt.PyJWKClient(
            f"{settings.AUTH_API_BASE}/api/v1/auth/.well-known/jwks.json",
            cache_keys=True,
            lifespan=3600,
        )
    return _jwks_client


def verify_bearer(token: str) -> dict:
    """Return the verified claims or raise HTTPException(401)."""
    if not oauth_enabled():
        raise HTTPException(status_code=401, detail="Bearer login is not configured")
    try:
        key = _jwks().get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=settings.AUTH_ISSUER,
            audience=settings.AUTH_CLIENT_ID,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except jwt.PyJWKClientError as e:
        logger.warning("JWKS lookup failed: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token", headers={"WWW-Authenticate": "Bearer"})
    except jwt.InvalidTokenError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}", headers={"WWW-Authenticate": "Bearer"})


# ── Service tokens (auth-api ServicePrincipal, type=service) ─────────────
# A Federation service calls ArTrack with its OWN short-lived JWT from
# auth-api's client-credentials grant: sub="service:<name>", type="service",
# tenant, an exact `permissions` list and no `aud` (#4255). ArTrack checks the
# permission it needs LITERALLY (no wildcards, no expansion), so auth-api
# decides how narrow a service is, e.g. "artrack:narration:write:track:30".
# A service user may only call the routes listed in auth.SERVICE_ROUTES.

SERVICE_TENANT = "arkturian"
_REVOKED_URL_PATH = "/api/v1/auth/.well-known/revoked-agent-jtis"
_REVOKED_REFRESH_S = 60
_REVOKED_MAX_AGE_S = 900  # without a fresh list for 15 min: refuse service tokens
_revoked: set = set()
_revoked_as_of: Optional[str] = None
_revoked_last_ok: float = 0.0
_revoked_last_try: float = 0.0


def _refresh_revoked() -> None:
    """Fail-closed revocation list: a jti once revoked stays revoked."""
    import time as _time
    global _revoked_as_of, _revoked_last_ok, _revoked_last_try
    now = _time.time()
    if now - _revoked_last_try < _REVOKED_REFRESH_S:
        return
    _revoked_last_try = now
    try:
        params = {"since": _revoked_as_of} if _revoked_as_of else None
        r = httpx.get(f"{settings.AUTH_API_BASE}{_REVOKED_URL_PATH}", params=params, timeout=5)
        r.raise_for_status()
        data = r.json()
        for item in data.get("revoked_jtis") or []:
            jti = item.get("jti") if isinstance(item, dict) else item
            if jti:
                _revoked.add(str(jti))
        _revoked_as_of = data.get("as_of") or _revoked_as_of
        _revoked_last_ok = now
    except Exception as e:  # keep the old list; staleness is checked by the caller
        logger.warning("revoked-agent-jtis fetch failed: %s", e)


def service_claims(token: str) -> Optional[dict]:
    """Verified claims if `token` is an auth-api SERVICE token, else None.

    None means "not a service token" (the person path handles it). A token
    that claims type=service but fails any check raises 401/403 here.
    """
    import time as _time
    try:
        unverified = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError:
        return None
    if unverified.get("type") != "service":
        return None
    unauth = {"WWW-Authenticate": "Bearer"}
    try:
        key = _jwks().get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=settings.AUTH_ISSUER,
            options={"verify_aud": False, "require": ["exp", "iss", "sub", "jti"]},
        )
    except jwt.PyJWKClientError as e:
        logger.warning("JWKS lookup failed (service token): %s", e)
        raise HTTPException(status_code=401, detail="Invalid token", headers=unauth)
    except jwt.InvalidTokenError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}", headers=unauth)
    # Audience tokens (#3721) carry no rights and belong to another receiver.
    if "aud" in claims:
        raise HTTPException(status_code=401, detail="Service token with aud is not accepted here", headers=unauth)
    sub = str(claims.get("sub") or "")
    if not sub.startswith("service:") or len(sub) <= len("service:"):
        raise HTTPException(status_code=401, detail="Service token without service:<name> subject", headers=unauth)
    if claims.get("tenant") != SERVICE_TENANT:
        raise HTTPException(status_code=403, detail="Service token of another tenant")
    _refresh_revoked()
    if _time.time() - _revoked_last_ok > _REVOKED_MAX_AGE_S:
        raise HTTPException(status_code=503, detail="Revocation list of auth-api unavailable, service tokens refused")
    if str(claims.get("jti")) in _revoked:
        raise HTTPException(status_code=401, detail="Service token revoked", headers=unauth)
    if not isinstance(claims.get("permissions"), list):
        claims["permissions"] = []
    return claims


def service_user(claims: dict, db: Session) -> User:
    """The ArTrack user a service acts as: `<name>@service`, trust "service".

    Its own row keeps authorship attributable (created_by, logs). The trust
    level grants nothing by itself; routes check the token's permissions.
    """
    from .auth import generate_api_key
    name = str(claims["sub"])[len("service:"):]
    email = f"{name}@service"
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        user = User(
            email=email,
            display_name=f"Dienst {name}",
            password_hash="",
            api_key=generate_api_key(),  # unused; the column is unique and not null-safe everywhere
            trust_level="service",
            device_ids=[],
        )
        db.add(user)
    user.last_active_at = datetime.utcnow()
    db.commit()
    db.refresh(user)
    user._service_sub = claims["sub"]
    user._service_permissions = frozenset(str(p) for p in claims.get("permissions") or [])
    return user


def has_service_permission(user, permission: str) -> bool:
    """True if `user` is a service caller whose token lists `permission` literally."""
    return permission in (getattr(user, "_service_permissions", None) or ())


def is_service_user(user) -> bool:
    return bool(getattr(user, "_service_sub", None))


def require_service_permission(user, permission: str) -> None:
    """403 unless the service token lists `permission` literally."""
    if not has_service_permission(user, permission):
        raise HTTPException(status_code=403, detail=f"Service token lacks permission {permission}")


def waypoints_read_permission(track_id: int) -> str:
    return f"artrack:waypoints:read:track:{track_id}"


def knowledge_links_write_permission(track_id: int) -> str:
    return f"artrack:knowledge-links:write:track:{track_id}"


def is_admin(claims: dict) -> bool:
    if claims.get("sub") in settings.AUTH_ADMIN_SUBS:
        return True
    for r in claims.get("roles") or []:
        if isinstance(r, dict) and r.get("sys") == "artrack" and r.get("role") == settings.AUTH_ADMIN_ROLE:
            return True
    return False


def _collaborator_user(claims: dict, db: Session) -> Optional[User]:
    """The person's own ArTrack user, if it collaborates on at least one track.

    Matched by e-mail (claim `email` plus `aliases`, case-insensitive). Access
    is granted per track through track_collaborators, never globally.
    """
    from .collaboration_models import TrackCollaborator
    emails = {str(e).strip().lower() for e in [claims.get("email"), *(claims.get("aliases") or [])] if e}
    if not emails:
        return None
    for user in db.query(User).filter(User.email.in_(list(emails))).all():
        active = db.query(TrackCollaborator).filter(
            TrackCollaborator.user_id == user.id, TrackCollaborator.is_active == True  # noqa: E712
        ).first()
        if active:
            return user
    return None


def user_for_claims(claims: dict, db: Session) -> User:
    """Map a verified person to the ArTrack user they act as.

    Admins act as system@api (all tracks). Everyone else acts as their own
    ArTrack user and only gets what track_collaborators grants them.
    """
    if not is_admin(claims):
        user = _collaborator_user(claims, db)
        if user is None:
            raise HTTPException(status_code=403, detail="Kein Zugang zu ARTrack fuer dieses Konto")
        user.last_active_at = datetime.utcnow()
        db.commit()
        user._oauth_sub = claims.get("sub")
        user._oauth_email = claims.get("email")
        return user
    user = db.query(User).filter(User.email == "system@api").first()
    if not user:
        raise HTTPException(status_code=500, detail="system@api fehlt")
    user.last_active_at = datetime.utcnow()
    db.commit()
    user._oauth_sub = claims.get("sub")
    user._oauth_email = claims.get("email")
    return user


async def _token_request(data: dict) -> dict:
    data = {**data, "client_id": settings.AUTH_CLIENT_ID}
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(f"{settings.AUTH_API_BASE}/api/v1/auth/oauth/token", data=data)
    try:
        body = r.json()
    except ValueError:
        body = {"error": "invalid_response"}
    if r.status_code != 200:
        # Pass the OAuth error through (invalid_grant etc.), never the request
        raise HTTPException(status_code=400 if r.status_code < 500 else 502, detail=body)
    return body


@router.get("/config")
def oauth_config():
    """What the dashboard needs to start the PKCE redirect. All values are public."""
    return {
        "enabled": oauth_enabled(),
        "client_id": settings.AUTH_CLIENT_ID or None,
        "authorize_url": f"{settings.AUTH_API_BASE}/api/v1/auth/oauth/authorize",
    }


@router.post("/token")
async def oauth_token(
    grant_type: str = Form(...),
    code: Optional[str] = Form(None),
    redirect_uri: Optional[str] = Form(None),
    code_verifier: Optional[str] = Form(None),
    refresh_token: Optional[str] = Form(None),
    db: Session = Depends(_get_db),
):
    """Exchange an authorization code or refresh token at auth-api.

    Only the two grants a browser login needs are relayed. The access token is
    checked here as well, so a person without ArTrack access gets 403 right at
    login instead of an empty dashboard.
    """
    if not oauth_enabled():
        raise HTTPException(status_code=503, detail="Bearer login is not configured")
    if grant_type == "authorization_code":
        if not (code and redirect_uri and code_verifier):
            raise HTTPException(status_code=400, detail="code, redirect_uri und code_verifier sind noetig")
        body = await _token_request({"grant_type": grant_type, "code": code, "redirect_uri": redirect_uri, "code_verifier": code_verifier})
    elif grant_type == "refresh_token":
        if not refresh_token:
            raise HTTPException(status_code=400, detail="refresh_token fehlt")
        body = await _token_request({"grant_type": grant_type, "refresh_token": refresh_token})
    else:
        raise HTTPException(status_code=400, detail="grant_type nicht unterstuetzt")
    claims = verify_bearer(body.get("access_token", ""))
    if not is_admin(claims) and _collaborator_user(claims, db) is None:
        raise HTTPException(status_code=403, detail="Kein Zugang zu ARTrack fuer dieses Konto")
    return {
        "access_token": body.get("access_token"),
        "refresh_token": body.get("refresh_token"),
        "expires_in": body.get("expires_in"),
        "token_type": body.get("token_type", "Bearer"),
        "user": {"sub": claims.get("sub"), "email": claims.get("email"), "name": claims.get("name"), "picture": claims.get("picture")},
    }
