"""Copy a track for experiments, and delete such a copy again (#4888).

A track is more than its rows: waypoints, routes and the narration posts in
content-api point at each other by id - in columns, inside metadata_json and
as keys of the narration documents. A copy must rewrite every one of those
references, otherwise the copy silently points at the original (and an edit
in the copy would land in the original's narration).

What is copied:
- the track row (private, owner = caller), its collaborators, plus readers
  given by the caller as view-only collaborators
- active routes (status "aktiv"); drafts and replaced geometries stay behind
- all waypoints except archived ones (unless `mit_archiv`), except the points
  of routes that are not copied; media_files rows of copied waypoints
- every exact narration cell (persona x language post) of the track, with a
  new slug and rewritten ids
Assets are references (storage ids) and are not duplicated.

The copy records `metadata_json.kopie_von` = {track_id, routen, wegpunkte,
ansage_beitraege, kopiert_am}. Only a track carrying it can be deleted with
`delete_copy`, so the original can never be hit.

References that point at something not copied: route references are dropped
(the copy has no such route), waypoint references are kept as they are
(provenance, e.g. mirrored_from_waypoint_id of an archived source).
"""
import copy as _copy
import json
import logging
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Protocol

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..collaboration_models import TrackCollaborator
from ..models import MediaFile, Track, TrackRoute, TrackSegment, User, Waypoint
from .route_status import DRAFT_POINT_TYPE, route_status

logger = logging.getLogger(__name__)

ROUTE_POINT_TYPES = ("gps_track", DRAFT_POINT_TYPE)
CANONICAL_SLUG = "artrack-narration-{}"


class NarrationStore(Protocol):
    """The content-api operations the copier needs (injected, see content_client)."""

    def list_narration_cells(self, track_id: int) -> List[Dict[str, Any]]: ...
    def get_post(self, post_id: int) -> Dict[str, Any]: ...
    def create_post(self, post_data: Dict[str, Any]) -> int: ...
    def delete_post(self, post_id: int) -> None: ...


class CopyError(RuntimeError):
    """The copy could not be made; nothing was left behind."""


# ── id rewriting (pure functions) ────────────────────────────────────────────

def _as_int(v) -> Optional[int]:
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def remap_waypoint_meta(meta: Optional[dict], routes: Dict[int, int], waypoints: Dict[int, int]) -> dict:
    """Rewrite the route and waypoint ids a waypoint's metadata_json carries.

    Known places (measured on Track 30, 03.12.2026): route_id, fixedRoutes[],
    snap.primary_route_id, snap.routes[].route_id, snap_primary_route_id,
    segment.routeId, mirrored_from_waypoint_id, segment_id (a waypoint id).
    """
    m = _copy.deepcopy(meta) if isinstance(meta, dict) else {}

    def route(v):
        i = _as_int(v)
        return routes.get(i) if i is not None else None

    if "route_id" in m and m["route_id"] is not None:
        m["route_id"] = route(m["route_id"])
    if "snap_primary_route_id" in m and m["snap_primary_route_id"] is not None:
        m["snap_primary_route_id"] = route(m["snap_primary_route_id"])
    if isinstance(m.get("fixedRoutes"), list):
        m["fixedRoutes"] = [r for r in (route(x) for x in m["fixedRoutes"]) if r is not None]
    snap = m.get("snap")
    if isinstance(snap, dict):
        if snap.get("primary_route_id") is not None:
            snap["primary_route_id"] = route(snap["primary_route_id"])
        if isinstance(snap.get("routes"), list):
            kept = []
            for e in snap["routes"]:
                if isinstance(e, dict) and e.get("route_id") is not None:
                    new = route(e["route_id"])
                    if new is None:
                        continue
                    e = {**e, "route_id": new}
                kept.append(e)
            snap["routes"] = kept
    seg = m.get("segment")
    if isinstance(seg, dict) and seg.get("routeId") is not None:
        seg["routeId"] = route(seg["routeId"])
    for key in ("mirrored_from_waypoint_id", "segment_id"):
        i = _as_int(m.get(key))
        if i is not None and i in waypoints:
            m[key] = waypoints[i]
    return m


def remap_narration_doc(doc: dict, routes: Dict[int, int], waypoints: Dict[int, int]) -> dict:
    """Rewrite a narration document: keys of `routes` and `pois` are ids, as
    are routes.*.id, pois.*.waypoint_id and segments.*.{start,end}_waypoint_id.
    Items of routes or POIs that were not copied are dropped."""
    d = _copy.deepcopy(doc)
    new_routes = {}
    for key, item in (d.get("routes") or {}).items():
        new = routes.get(_as_int(key))
        if new is None:
            continue
        if isinstance(item, dict) and "id" in item:
            item["id"] = new
        new_routes[str(new)] = item
    if "routes" in d:
        d["routes"] = new_routes
    new_pois = {}
    for key, item in (d.get("pois") or {}).items():
        new = waypoints.get(_as_int(key))
        if new is None:
            continue
        if isinstance(item, dict) and "waypoint_id" in item:
            item["waypoint_id"] = new
        new_pois[str(new)] = item
    if "pois" in d:
        d["pois"] = new_pois
    for item in (d.get("segments") or {}).values():
        if not isinstance(item, dict):
            continue
        for key in ("start_waypoint_id", "end_waypoint_id"):
            i = _as_int(item.get(key))
            if i is not None:
                item[key] = waypoints.get(i)
    return d


def _columns(model) -> List[str]:
    return [c.key for c in sa_inspect(model).mapper.column_attrs]


def _clone(obj, model, skip: tuple, **overrides):
    data = {k: _copy.deepcopy(getattr(obj, k)) for k in _columns(model) if k not in skip}
    data.update(overrides)
    return model(**data)


# ── service ──────────────────────────────────────────────────────────────────

class TrackCopier:
    """Copies a track with all its references, or deletes such a copy."""

    def __init__(self, db: Session, narrations: NarrationStore, now: Callable[[], datetime] = datetime.utcnow):
        self.db = db
        self.narrations = narrations
        self.now = now

    # copy ---------------------------------------------------------------
    def copy(self, src: Track, owner: User, name: Optional[str] = None,
             readers: Optional[List[User]] = None, mit_archiv: bool = False) -> Track:
        db = self.db
        now = self.now()
        # Read the narration cells before writing anything: an outage aborts early.
        cells = self.narrations.list_narration_cells(src.id)

        new = _clone(src, Track, skip=("id", "invite_code", "client_track_id", "created_at", "updated_at"),
                     client_track_id=f"kopie-{src.id}-{uuid.uuid4().hex[:12]}",
                     name=name or f"{src.name} (Kopie)", visibility="private", created_by=owner.id,
                     created_at=now, updated_at=now)
        db.add(new)
        db.flush()

        # collaborators: same people, same rights; readers view-only
        present = {owner.id}
        for c in db.query(TrackCollaborator).filter(TrackCollaborator.track_id == src.id,
                                                     TrackCollaborator.is_active.is_(True)).all():
            if c.user_id in present:
                continue
            db.add(_clone(c, TrackCollaborator, skip=("id",), track_id=new.id, joined_at=now, last_activity=now))
            present.add(c.user_id)
        for u in readers or []:
            if u.id in present:
                continue
            db.add(TrackCollaborator(track_id=new.id, user_id=u.id, role="viewer", can_add_waypoints=False,
                                     can_edit_waypoints=False, can_delete_waypoints=False,
                                     can_invite_others=False, can_edit_track=False, invited_by=owner.id,
                                     joined_at=now, last_activity=now, is_active=True))
            present.add(u.id)

        # routes: active only
        route_map: Dict[int, int] = {}
        for r in db.query(TrackRoute).filter(TrackRoute.track_id == src.id).order_by(TrackRoute.id).all():
            if route_status(r) != "aktiv":
                continue
            nr = _clone(r, TrackRoute, skip=("id", "created_at"), track_id=new.id, created_by=owner.id, created_at=now)
            db.add(nr)
            db.flush()
            route_map[r.id] = nr.id

        seg_map: Dict[int, int] = {}
        for s in db.query(TrackSegment).filter(TrackSegment.track_id == src.id).all():
            if s.route_id is not None and s.route_id not in route_map:
                continue
            ns = _clone(s, TrackSegment, skip=("id",), track_id=new.id,
                        route_id=route_map.get(s.route_id) if s.route_id is not None else None)
            db.add(ns)
            db.flush()
            seg_map[s.id] = ns.id

        # waypoints: first insert, then rewrite references (they need all new ids)
        q = db.query(Waypoint).filter(Waypoint.track_id == src.id)
        if not mit_archiv:
            q = q.filter(Waypoint.archived.isnot(True))
        pairs = []
        for w in q.order_by(Waypoint.id).all():
            if w.waypoint_type in ROUTE_POINT_TYPES and w.route_id not in route_map:
                continue  # points of a draft or a replaced geometry
            nw = _clone(w, Waypoint, skip=("id", "updated_at"), track_id=new.id, updated_at=now,
                        route_id=route_map.get(w.route_id) if w.route_id is not None else None,
                        segment_id=seg_map.get(w.segment_id) if w.segment_id is not None else None,
                        # route points must belong to the owner (gps-points reads only those)
                        created_by=owner.id if w.waypoint_type in ROUTE_POINT_TYPES else w.created_by)
            pairs.append((w, nw))
        db.add_all([nw for _, nw in pairs])
        db.flush()
        wp_map = {w.id: nw.id for w, nw in pairs}
        for w, nw in pairs:
            nw.metadata_json = remap_waypoint_meta(w.metadata_json, route_map, wp_map)

        for mf in db.query(MediaFile).filter(MediaFile.waypoint_id.in_(list(wp_map))).all() if wp_map else []:
            db.add(_clone(mf, MediaFile, skip=("id",), waypoint_id=wp_map[mf.waypoint_id]))

        # narration posts: created last; undone by hand if anything fails
        created: List[int] = []
        post_map: Dict[int, int] = {}
        try:
            groups: Dict[str, str] = {}
            for cell in cells:
                post = self.narrations.get_post(cell["post_id"])
                post_map[cell["post_id"]] = self.narrations.create_post(
                    self._narration_post(post, src, new, route_map, wp_map, groups))
                created.append(post_map[cell["post_id"]])
            meta = dict(new.metadata_json or {})
            meta["kopie_von"] = {
                "track_id": src.id,
                "kopiert_am": now.isoformat(timespec="seconds") + "Z",
                "mit_archiv": bool(mit_archiv),
                "routen": {str(k): v for k, v in route_map.items()},
                "wegpunkte": {str(k): v for k, v in wp_map.items()},
                "ansage_beitraege": {str(k): v for k, v in post_map.items()},
            }
            new.metadata_json = meta
            db.commit()
        except Exception as e:
            db.rollback()
            left = self._delete_posts(created)
            logger.exception("track copy %s failed", src.id)
            raise CopyError(f"Kopie fehlgeschlagen, nichts angelegt ({e})"
                            + (f"; nicht geloeschte Beitraege: {left}" if left else "")) from e
        db.refresh(new)
        return new

    def _narration_post(self, post: dict, src: Track, new: Track, routes: dict, wps: dict, groups: dict) -> dict:
        content = post.get("content")
        doc = content if isinstance(content, dict) else json.loads(content)
        doc = remap_narration_doc(doc, routes, wps)
        slug = post.get("slug") or f"post-{post['id']}"
        new_slug = CANONICAL_SLUG.format(new.id) if slug == CANONICAL_SLUG.format(src.id) else f"{slug}-kopie-{new.id}"
        group = post.get("language_group")
        if group:
            groups.setdefault(group, str(uuid.uuid4()))
        meta = dict(post.get("metadata_json") or {})
        meta.update(track_id=new.id, kopie_von_post_id=post["id"])
        if "track_name" in meta:
            meta["track_name"] = new.name
        data = {
            "title": f"{post.get('title') or 'Audio Guide'} (Kopie Track {new.id})",
            "slug": new_slug,
            "doc_type": post.get("doc_type"),
            "content_type": post.get("content_type") or "json",
            "content": json.dumps(doc, ensure_ascii=False),
            "status": post.get("status") or "published",
            "partner_id": post.get("partner_id"),
            "language": post.get("language"),
            "source_language": post.get("source_language"),
            "author_id": post.get("author_id") or "artrack-system",
            "author_name": post.get("author_name") or "ARTrack Knowledge System",
            "metadata_json": meta,
        }
        if group:
            data["language_group"] = groups[group]
        if post.get("visibility"):
            data["visibility"] = post["visibility"]
        return data

    def _delete_posts(self, post_ids: List[int]) -> List[int]:
        left = []
        for pid in post_ids:
            try:
                self.narrations.delete_post(pid)
            except Exception:
                logger.exception("could not delete copied narration post %s", pid)
                left.append(pid)
        return left

    # delete -------------------------------------------------------------
    def delete_copy(self, track: Track) -> dict:
        """Delete a copy made by `copy`, with its narration posts.

        Refuses any track without metadata_json.kopie_von. Posts go first; if
        one cannot be deleted nothing in the database is touched, and a retry
        is safe (an already deleted post counts as deleted).
        """
        info = (track.metadata_json or {}).get("kopie_von")
        if not isinstance(info, dict) or not info.get("track_id"):
            raise CopyError("Kein kopierter Track (metadata_json.kopie_von fehlt)")
        posts = [int(v) for v in (info.get("ansage_beitraege") or {}).values()]
        left = self._delete_posts(posts)
        if left:
            raise CopyError(f"Ansage-Beitraege nicht geloescht: {left}; Track bleibt bestehen, bitte erneut versuchen")
        db = self.db
        wp_ids = [i for (i,) in db.query(Waypoint.id).filter(Waypoint.track_id == track.id).all()]
        counts = {"wegpunkte": len(wp_ids), "ansage_beitraege": len(posts)}
        if wp_ids:
            db.query(MediaFile).filter(MediaFile.waypoint_id.in_(wp_ids)).delete(synchronize_session=False)
            db.execute(text("DELETE FROM analysis_results WHERE waypoint_id = ANY(:ids)"), {"ids": wp_ids})
        db.query(Waypoint).filter(Waypoint.track_id == track.id).delete(synchronize_session=False)
        db.query(TrackSegment).filter(TrackSegment.track_id == track.id).delete(synchronize_session=False)
        counts["routen"] = db.query(TrackRoute).filter(TrackRoute.track_id == track.id).delete(synchronize_session=False)
        db.query(TrackCollaborator).filter(TrackCollaborator.track_id == track.id).delete(synchronize_session=False)
        for table in ("track_invitations", "track_activities", "gps_pings", "track_revisions"):
            db.execute(text(f"DELETE FROM {table} WHERE track_id = :t"), {"t": track.id})
        db.delete(track)
        db.commit()
        return counts
