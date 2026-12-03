"""Copy a track for experiments and delete such a copy (#4888).

The work is done by services.track_copy.TrackCopier; this module only checks
rights and translates errors.
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import content_client
from ..auth import get_current_user
from ..collaboration_models import can_read_track, get_user_permissions
from ..database import get_db
from ..models import Track, User
from ..services.track_copy import CopyError, TrackCopier

router = APIRouter()


class ContentNarrations:
    """NarrationStore backed by content-api."""

    list_narration_cells = staticmethod(content_client.list_narration_cells)
    get_post = staticmethod(content_client.get_post)
    create_post = staticmethod(content_client.create_post)
    delete_post = staticmethod(content_client.delete_post)


def _copier(db: Session = Depends(get_db)) -> TrackCopier:
    return TrackCopier(db, ContentNarrations())


def _may_write(track: Track, user) -> bool:
    if track.created_by == user.id or getattr(user, "trust_level", None) in ("admin", "moderator"):
        return True
    return bool(get_user_permissions(track, user.id).can_edit_track)


class CopyBody(BaseModel):
    name: Optional[str] = Field(None, max_length=200, description="Name der Kopie (Vorgabe: '<Name> (Kopie)')")
    leser: List[str] = Field(default_factory=list, description="E-Mails von Nutzern, die die Kopie nur lesen duerfen")
    mit_archiv: bool = Field(False, description="auch archivierte Wegpunkte kopieren")


@router.post("/{track_id}/kopie", status_code=201)
def copy_track(track_id: int, body: CopyBody, copier: TrackCopier = Depends(_copier),
               current_user=Depends(get_current_user)):
    """Copy a track with routes, waypoints and narration posts, ids rewritten.

    The copy is private; the caller owns it. `leser` become view-only
    collaborators. Needs write rights on the source (the narration posts are
    duplicated). Returns the new track with `kopie_von` (old -> new ids).
    """
    db = copier.db
    src = db.query(Track).filter(Track.id == track_id).first()
    if not src:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(src, current_user) or not _may_write(src, current_user):
        raise HTTPException(status_code=403, detail="Kopieren braucht Schreibrechte am Track")
    readers = []
    for email in body.leser:
        u = db.query(User).filter(User.email == email.strip()).first()
        if not u:
            raise HTTPException(status_code=422, detail=f"Leser unbekannt: {email}")
        readers.append(u)
    try:
        new = copier.copy(src, current_user, name=body.name, readers=readers, mit_archiv=body.mit_archiv)
    except (CopyError, content_client.ContentError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    info = new.metadata_json["kopie_von"]
    return {
        "id": new.id,
        "name": new.name,
        "visibility": new.visibility,
        "kopie_von": info,
        "anzahl": {k: len(info[k]) for k in ("routen", "wegpunkte", "ansage_beitraege")},
    }


@router.delete("/{track_id}/kopie")
def delete_copy(track_id: int, copier: TrackCopier = Depends(_copier), current_user=Depends(get_current_user)):
    """Delete a track made by POST /kopie, with its narration posts.

    Only tracks with metadata_json.kopie_von; any other track answers 409.
    """
    db = copier.db
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not _may_write(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")
    if not isinstance((track.metadata_json or {}).get("kopie_von"), dict):
        raise HTTPException(status_code=409, detail="Kein kopierter Track, wird nicht geloescht")
    try:
        counts = copier.delete_copy(track)
    except (CopyError, content_client.ContentError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"id": track_id, "geloescht": True, **counts}
