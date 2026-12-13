from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from typing import Dict, List, Optional, Tuple
from datetime import datetime
import logging
import math
import numpy as np
import time

from ..database import get_db
from ..auth import get_current_user
from ..auth_oauth import (
    is_service_user,
    knowledge_links_write_permission,
    require_service_permission,
    waypoints_read_permission,
)
from ..config import settings
from ..models import Track, TrackRoute as TrackRouteModel, Waypoint
from ..asset_urls import enrich_asset, resolve_audio_url, resolve_hls_url
from pydantic import BaseModel, model_validator
from .track_report_generator import generate_track_report

# ── has_3d lookup (Knowledge bulk endpoint, shared across pretty + context-at) ──
# A Knowledgepoint whose linked knowledge item has a GLB 3D-model gets a `3d=yes`
# marker (pretty) / `has_3d: true` field (context-at) so the guide bot can favour
# 3D-capable POIs without N extra knowledge_get calls. Single bulk call per
# cache-miss, in-process TTL cache keyed by knowledge_id, best-effort: any error
# → empty result → no marker, never fails the response (hot-path-safe).
import os as _os
from artrack.collaboration_models import can_read_track
_HAS3D_CACHE: dict = {}            # knowledge_id(int) -> (expiry_epoch, bool)
_HAS3D_TTL = 900.0                  # 15 min
_KNOWLEDGE_API_BASE = _os.getenv("ARTRACK_KNOWLEDGE_API_BASE", "https://knowledge-api.arkturian.com")


async def _get_has_3d(knowledge_ids) -> dict:
    """Return {knowledge_id:int -> has_3d:bool} for the given ids. TTL-cached,
    one bulk POST per cache-miss set, best-effort (returns partial/empty on error)."""
    ids = {int(k) for k in (knowledge_ids or []) if k is not None}
    if not ids:
        return {}
    now = time.time()
    out, miss = {}, []
    for kid in ids:
        ent = _HAS3D_CACHE.get(kid)
        if ent and ent[0] > now:
            out[kid] = ent[1]
        else:
            miss.append(kid)
    if miss:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=2.5) as client:
                r = await client.post(
                    f"{_KNOWLEDGE_API_BASE}/api/v1/knowledge/has_3d", json={"ids": miss}
                )
                r.raise_for_status()
                data = r.json() or {}
            for kid in miss:
                val = bool(data.get(str(kid), data.get(kid, False)))
                _HAS3D_CACHE[kid] = (now + _HAS3D_TTL, val)
                out[kid] = val
        except Exception:
            pass  # graceful: misses simply absent → no marker, response never fails
    return out

from ..services.route_status import guide_routes, route_art, route_status
from ..services.track_cache import MISS, TrackCache, track_rev
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response

# Encoded route views (pretty, waypoint-ids) per track revision. Both load
# every waypoint of the track and project it onto the route geometry.
_ROUTE_VIEW_CACHE = TrackCache("route_views", max_entries=128)


def _cache_view(rev, key, payload) -> Response:
    body = JSONResponse(content=jsonable_encoder(payload)).body
    _ROUTE_VIEW_CACHE.put(rev, key, body)
    return Response(content=body, media_type="application/json")
router = APIRouter()
logger = logging.getLogger(__name__)

# Helper function to calculate distance
def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two GPS coordinates in meters"""
    R = 6371000  # Earth radius in meters
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = math.sin(delta_phi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

    return R * c


def _closest_point_on_polyline(poly: List[Tuple[float, float]], lat: float, lon: float) -> Tuple[float, float, float, float]:
    """
    Calculate closest point on polyline to given coordinate.
    Returns (distance_meters, along_meters, snap_lat, snap_lon).

    KORREKTE IMPLEMENTIERUNG - Single Source of Truth:

    1. Sammle alle orthogonalen Projektionen auf Segmente (NUR wo 0 ≤ t ≤ 1)
    2. Sammle alle direkten Distanzen zu GPS-Punkten (Vektoren)
    3. Minimum von allen = Ergebnis

    Vectorised with numpy (audit 2026-11-24): the per-vertex Python loop was
    2.8 s of a 4.7 s route/pretty call. Same arithmetic in the same order, so
    results match the loop version; ties still prefer the first projection,
    then the first vertex. The metric arrays are prepared once per polyline
    object (polylines come from the per-track caches and are reused).
    """
    if len(poly) < 2:
        return (float('inf'), 0.0, lat, lon)

    lat0, lon0, mlat, mlon, xs, ys, abx, aby, ab_len_sq, seg_len, cum = _prepared_polyline(poly)
    ax, ay = xs[:-1], ys[:-1]

    # Point P in meters (equirectangular approximation relative to poly[0])
    px = (lat - lat0) * mlat
    py = (lon - lon0) * mlon

    best = None
    # 1. Orthogonal projections, only for segments >= 10 cm and 0 <= t <= 1
    valid = ab_len_sq >= 0.01
    if valid.any():
        with np.errstate(divide="ignore", invalid="ignore"):
            t = ((px - ax) * abx + (py - ay) * aby) / ab_len_sq
        ok = valid & (t >= 0) & (t <= 1)
        if ok.any():
            qx = ax + t * abx
            qy = ay + t * aby
            dx = px - qx
            dy = py - qy
            dist = np.sqrt(dx * dx + dy * dy)
            dist = np.where(ok, dist, np.inf)
            i = int(np.argmin(dist))  # first minimum, like min() over the list
            along = cum[i] + t[i] * seg_len[i]
            best = (float(dist[i]), float(along),
                    lat0 + float(qx[i]) / mlat, lon0 + float(qy[i]) / mlon)

    # 2. Direct distances to every vertex
    dvx = px - xs
    dvy = py - ys
    vdist = np.sqrt(dvx * dvx + dvy * dvy)
    j = int(np.argmin(vdist))
    if best is None or vdist[j] < best[0]:
        best = (float(vdist[j]), float(cum[j]), poly[j][0], poly[j][1])
    return best


_PREPARED_POLYLINES: dict = {}


def _prepared_polyline(poly):
    """Metric arrays for a polyline, cached by object identity.

    The entry keeps a reference to the list, so its id cannot be reused while
    cached; a list that was mutated in place is detected by its length.
    """
    ent = _PREPARED_POLYLINES.get(id(poly))
    if ent is not None and ent[0] is poly and ent[1] == len(poly):
        return ent[2]
    arr = np.asarray(poly, dtype=float)[:, :2]
    lat0, lon0 = float(arr[0, 0]), float(arr[0, 1])
    mlat = 111320.0
    mlon = 111320.0 * math.cos(math.radians(lat0))
    xs = (arr[:, 0] - lat0) * mlat
    ys = (arr[:, 1] - lon0) * mlon
    ax, ay = xs[:-1], ys[:-1]
    abx = xs[1:] - ax
    aby = ys[1:] - ay
    ab_len_sq = abx * abx + aby * aby
    seg_len = np.sqrt(ab_len_sq)
    # cum[i] = along at vertex i, summed left to right like the loop did
    cum = np.concatenate(([0.0], np.cumsum(seg_len)))
    prepared = (lat0, lon0, mlat, mlon, xs, ys, abx, aby, ab_len_sq, seg_len, cum)
    if len(_PREPARED_POLYLINES) > 256:
        _PREPARED_POLYLINES.clear()
    _PREPARED_POLYLINES[id(poly)] = (poly, len(poly), prepared)
    return prepared


# Lateral distance (m) within which the user is considered "on" the route path.
ON_TRACK_THRESHOLD_M = 25.0

# In-process cache for per-route polylines, keyed by track_id.
# Route geometry (gps_track waypoints) changes rarely, but a guide client polls
# this every few meters — rebuilding the polyline from hundreds of rows on every
# request is the one real hot path. TTL keeps it fresh enough for live editing.
_POLYLINE_CACHE: dict = {}
_POLYLINE_CACHE_TTL = 300.0  # seconds, only when track revisions are unavailable
_POLYLINE_CACHE_TTL_REV = 3600.0  # with revisions the entry is exact; TTL just bounds memory


def _geom_cache_valid(entry, rev, now) -> bool:
    """entry = (expires, rev, ...). Exact on the track revision across all
    workers; before revisions existed a route edit in one gunicorn worker left
    the other three on old geometry for up to five minutes."""
    if not entry or entry[0] <= now:
        return False
    return rev is None or entry[1] == rev


def _geom_cache_expiry(rev, now) -> float:
    return now + (_POLYLINE_CACHE_TTL if rev is None else _POLYLINE_CACHE_TTL_REV)

# Plausibility cap for elevation deltas when summing ascent/descent: 100% = 45°.
# Steeper single steps are recording artefacts (GPS altitude noise, gaps), not
# terrain — even the steepest gorge stairs stay below this over a GPS interval.
_MAX_SLOPE = 1.0


def _get_track_polylines(db: Session, track_id: int) -> dict:
    """
    Return {route_id: [(lat, lon), ...]} built from gps_track waypoints
    (ordered by recorded_at), cached in-process per track for _POLYLINE_CACHE_TTL.

    Single grouped query instead of one-per-route. Only routes with >= 2 points
    are included (a polyline needs at least one segment).
    """
    now = time.monotonic()
    rev = track_rev(db, track_id)
    cached = _POLYLINE_CACHE.get(track_id)
    if _geom_cache_valid(cached, rev, now):
        return cached[2]

    gps_points = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type == "gps_track",
        Waypoint.route_id.isnot(None),
    ).order_by(Waypoint.route_id.asc(), Waypoint.recorded_at.asc()).all()

    grouped: dict = {}
    for p in gps_points:
        grouped.setdefault(p.route_id, []).append((p.latitude, p.longitude))
    polylines = {rid: pts for rid, pts in grouped.items() if len(pts) >= 2}

    _POLYLINE_CACHE[track_id] = (_geom_cache_expiry(rev, now), rev, polylines)
    return polylines


def _invalidate_polyline_cache(track_id: int) -> None:
    """Drop the cached polylines for a track (call after route geometry edits)."""
    _POLYLINE_CACHE.pop(track_id, None)
    _MEMBERSHIP_GEOM_CACHE.pop(track_id, None)
    _WP_ROUTE_DIST_CACHE.pop(track_id, None)


# Route-membership evaluation was the dominant cost of /overview, /pretty and
# friends: the per-waypoint runtime snap re-queried ALL routes + ALL gps_track
# rows and re-projected against every polyline FOR EVERY WAYPOINT (~600 full
# scans per request, ~25s on track 30). Both layers below are per-track
# memoized with the polyline TTL; geometry edits invalidate via
# _invalidate_polyline_cache.
_MEMBERSHIP_GEOM_CACHE: dict = {}
_WP_ROUTE_DIST_CACHE: dict = {}


def _get_membership_geometry(db: Session, track_id: int, track: Track):
    """Return (route_ids, {route_id: polyline}) with the exact selection
    semantics of the runtime-snap path (created_by filter, timestamp order,
    column route_id with metadata_json.route_id fallback)."""
    now = time.monotonic()
    rev = track_rev(db, track_id)
    cached = _MEMBERSHIP_GEOM_CACHE.get(track_id)
    if _geom_cache_valid(cached, rev, now):
        return cached[2], cached[3]

    all_routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).all())
    all_gps = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type == "gps_track",
        Waypoint.created_by == track.created_by
    ).order_by(Waypoint.timestamp.asc()).all()

    polylines: dict = {}
    for r in all_routes:
        pts = []
        for p in all_gps:
            if getattr(p, 'route_id', None) == r.id:
                pts.append((p.latitude, p.longitude))
            elif p.metadata_json and p.metadata_json.get('route_id') == r.id:
                pts.append((p.latitude, p.longitude))
        if len(pts) >= 2:
            polylines[r.id] = pts

    route_ids = [r.id for r in all_routes]
    _MEMBERSHIP_GEOM_CACHE[track_id] = (_geom_cache_expiry(rev, now), rev, route_ids, polylines)
    return route_ids, polylines


def _get_wp_route_distances(wp: Waypoint, track_id: int, db: Session, track: Track) -> list:
    """Unfiltered snap distances of one waypoint to every route polyline,
    memoized per (waypoint, position) so the 4-routes-in-a-row app startup pays
    the projection cost only once."""
    now = time.monotonic()
    rev = track_rev(db, track_id)
    per_track = _WP_ROUTE_DIST_CACHE.get(track_id)
    if not _geom_cache_valid(per_track, rev, now):
        per_track = (_geom_cache_expiry(rev, now), rev, {})
        _WP_ROUTE_DIST_CACHE[track_id] = per_track
    key = (wp.id, wp.latitude, wp.longitude)
    hit = per_track[2].get(key)
    if hit is not None:
        return hit

    route_ids, polylines = _get_membership_geometry(db, track_id, track)
    dists = []
    for rid in route_ids:
        polyline = polylines.get(rid)
        if not polyline:
            continue
        dist_meters, along_meters, snap_lat, snap_lon = _closest_point_on_polyline(polyline, wp.latitude, wp.longitude)
        dists.append({
            'route_id': rid,
            'distance': dist_meters,
            'along_meters': along_meters,
            'snap_lat': snap_lat,
            'snap_lon': snap_lon,
        })
    per_track[2][key] = dists
    return dists


def _waypoint_belongs_to_route(wp: Waypoint, route_id: int, track_id: int, db: Session, track: Track, max_snap_distance: float = 50.0) -> bool:
    """
    RUNTIME evaluation: Does this waypoint belong to this route?

    Priority:
    1. Manual override: Check segment.routeId (for segment markers)
    2. Manual override: Check fixedRoutes (for POIs)
    3. Auto-snap: Calculate distance to route polyline using SNAP algorithm

    Single Source of Truth: Uses same snap algorithm as snap_routes.py
    """
    meta = wp.metadata_json or {}

    # Priority 1: segment.routeId (old manual assignment for segment markers)
    if meta.get("segment"):
        seg_route_id = meta.get("segment", {}).get("routeId")
        if seg_route_id == route_id:
            return True

    # Priority 2: Manual override via fixedRoutes
    fixed_routes = meta.get("fixedRoutes", [])
    if fixed_routes:
        return f"route_{route_id}" in fixed_routes

    # Priority 3: Runtime SNAP calculation
    # Check distance to ALL routes and assign to CLOSEST one only
    # (Multi-route only if snap positions are very close together, like shared paths)
    # Distances are memoized per (waypoint, position); the threshold is applied
    # here so one cache entry serves every max_snap_distance.
    route_distances = [rd for rd in _get_wp_route_distances(wp, track_id, db, track)
                       if rd['distance'] <= max_snap_distance]

    if not route_distances:
        # No route within threshold
        return False

    # Sort by distance (closest first)
    route_distances.sort(key=lambda x: x['distance'])

    # Check if this is the closest route
    closest_route_id = route_distances[0]['route_id']
    closest_snap_lat = route_distances[0]['snap_lat']
    closest_snap_lon = route_distances[0]['snap_lon']

    # Multi-route detection: Only if distances from POI to routes are equal
    # If POI is 0.5m from Route 1 and 0.5m from Route 2 → routes overlap → POI on both
    if len(route_distances) > 1:
        # Check if other routes have similar distance from POI (< 2m difference)
        closest_distance = route_distances[0]['distance']

        for rd in route_distances[1:]:
            dist_diff = abs(rd['distance'] - closest_distance)

            if dist_diff < 2.0:
                # POI is equally close to both routes → shared path
                # Return true if our route_id is one of them
                if rd['route_id'] == route_id or closest_route_id == route_id:
                    return True

    # Otherwise: waypoint only belongs to the single closest route
    return closest_route_id == route_id

class RouteCreate(BaseModel):
    name: str
    color: Optional[str] = None
    description: Optional[str] = None
    storage_object_ids: Optional[list[int]] = None
    storage_collection: Optional[dict] = None  # { name: string, owner_email: string }

class RouteUpdate(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    description: Optional[str] = None
    storage_object_ids: Optional[list[int]] = None
    storage_collection: Optional[dict] = None

class RouteItem(BaseModel):
    id: int
    track_id: int
    name: str
    color: Optional[str]
    description: Optional[str] = None
    storage_object_ids: Optional[list[int]] = None
    storage_collection: Optional[dict] = None
    created_at: datetime
    # status/art/quelle of OSM routes and water sections (route_status.py)
    metadata_json: Optional[dict] = None

# Detailed route data response
class WaypointPoint(BaseModel):
    latitude: float
    longitude: float
    altitude: Optional[float] = None
    recorded_at: datetime
    along_meters: float  # Cumulative distance along route

class SegmentDetail(BaseModel):
    id: int
    name: Optional[str]
    started_at: datetime
    ended_at: Optional[datetime]
    waypoints: List[WaypointPoint]
    distance_meters: float
    metadata_json: Optional[dict] = None

class RouteDetail(BaseModel):
    id: int
    track_id: int
    name: str
    color: Optional[str]
    description: Optional[str]
    storage_object_ids: Optional[list[int]]
    storage_collection: Optional[dict]
    created_at: datetime
    segments: List[SegmentDetail]
    total_distance_meters: float
    total_waypoints: int

# Simplified route overview response
class WaypointOverview(BaseModel):
    id: int
    waypoint_type: str
    latitude: float
    longitude: float
    user_description: Optional[str]
    metadata_json: Optional[dict]

class SegmentOverview(BaseModel):
    name: str
    start_waypoint: WaypointOverview
    end_waypoint: WaypointOverview

class RouteOverview(BaseModel):
    id: int
    track_id: int
    name: str
    color: Optional[str]
    description: Optional[str]
    segments: List[SegmentOverview]
    waypoints: List[WaypointOverview]  # All waypoints (POIs) for this route
    total_segments: int
    total_waypoints: int

@router.get("/{track_id}/routes", response_model=List[RouteItem])
async def list_routes(
    track_id: int,
    art: str = Query("weg", description="weg (Wanderrouten) | gewaesser (Gewaesser-Abschnitte)"),
    alle: bool = Query(False, description="Auch Entwuerfe und abgeloeste Routen (Editor)"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """Routes of a track. Default: active walking routes only - the app view.
    `art=gewaesser`: released water sections. `alle=true`: every route of the
    requested art incl. drafts and replaced ones, for the editor."""
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")
    if art not in ("weg", "gewaesser"):
        raise HTTPException(status_code=400, detail="art: weg oder gewaesser")
    routes = db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).order_by(TrackRouteModel.id.asc()).all()
    routes = [r for r in routes if route_art(r) == art and (alle or route_status(r) == "aktiv")]
    return [RouteItem(id=r.id, track_id=r.track_id, name=r.name, color=r.color, description=r.description, storage_object_ids=getattr(r, 'storage_object_ids', None), storage_collection=getattr(r, 'storage_collection', None), created_at=r.created_at, metadata_json=r.metadata_json or {}) for r in routes]

@router.get("/{track_id}/routes/{route_id}/overview", response_model=RouteOverview)
async def get_route_overview(
    track_id: int,
    route_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Get route overview with all waypoints (POIs) and segments.

    Returns:
    - Route metadata
    - All segments (start/end waypoint pairs)
    - All POIs/waypoints assigned to this route
    """
    # Verify track access
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Get route
    route = db.query(TrackRouteModel).filter(
        TrackRouteModel.id == route_id,
        TrackRouteModel.track_id == track_id
    ).first()
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")

    # Load all waypoints (we'll filter GPS track points later)
    # Note: Can't use waypoint_type != "gps_track" because NULL != 'gps_track' returns NULL in SQL
    all_waypoints = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.archived.isnot(True),
    ).all()

    # Filter out GPS track points in Python
    all_waypoints = [wp for wp in all_waypoints if wp.waypoint_type != "gps_track"]

    # Filter segment markers for this route
    # Priority: 1) segment.routeId (manual), 2) fixedRoutes (manual), 3) RUNTIME SNAP
    segment_waypoints = []
    for wp in all_waypoints:
        if not (wp.metadata_json and wp.metadata_json.get("segment")):
            continue

        # Check if segment belongs to route (same logic as POIs)
        if _waypoint_belongs_to_route(wp, route_id, track_id, db, track):
            segment_waypoints.append(wp)

    # Group segments by name
    segments_by_name = {}
    for wp in segment_waypoints:
        segment_meta = wp.metadata_json.get("segment", {})
        seg_name = segment_meta.get("name")
        role = segment_meta.get("role")

        if not seg_name or not role:
            continue

        if seg_name not in segments_by_name:
            segments_by_name[seg_name] = {}

        segments_by_name[seg_name][role] = wp

    # Build segment overview
    segments_overview = []
    for seg_name, wps in sorted(segments_by_name.items()):
        if "start" not in wps or "end" not in wps:
            continue

        start_wp = wps["start"]
        end_wp = wps["end"]

        segments_overview.append(SegmentOverview(
            name=seg_name,
            start_waypoint=WaypointOverview(
                id=start_wp.id,
                waypoint_type=start_wp.waypoint_type,
                latitude=start_wp.latitude,
                longitude=start_wp.longitude,
                user_description=start_wp.user_description,
                metadata_json=start_wp.metadata_json
            ),
            end_waypoint=WaypointOverview(
                id=end_wp.id,
                waypoint_type=end_wp.waypoint_type,
                latitude=end_wp.latitude,
                longitude=end_wp.longitude,
                user_description=end_wp.user_description,
                metadata_json=end_wp.metadata_json
            )
        ))

    # Filter POIs/waypoints for this route
    # Priority: 1) fixedRoutes (manual override), 2) RUNTIME SNAP calculation
    route_waypoints = []
    for wp in all_waypoints:
        # Skip segment markers
        if wp.metadata_json and wp.metadata_json.get("segment"):
            continue

        # Check if belongs to route (runtime evaluation)
        if _waypoint_belongs_to_route(wp, route_id, track_id, db, track):
            route_waypoints.append(WaypointOverview(
                id=wp.id,
                waypoint_type=wp.waypoint_type,
                latitude=wp.latitude,
                longitude=wp.longitude,
                user_description=wp.user_description,
                metadata_json=wp.metadata_json
            ))

    return RouteOverview(
        id=route.id,
        track_id=route.track_id,
        name=route.name,
        color=route.color,
        description=route.description,
        segments=segments_overview,
        waypoints=route_waypoints,
        total_segments=len(segments_overview),
        total_waypoints=len(route_waypoints)
    )

def _point_at_along(poly: List[Tuple[float, float]], s: float) -> Tuple[float, float]:
    """Interpolate the point at along-meters s on a polyline (clamped to ends)."""
    if s <= 0:
        return poly[0]
    total = 0.0
    for i in range(len(poly) - 1):
        seg = _haversine(poly[i][0], poly[i][1], poly[i + 1][0], poly[i + 1][1])
        if total + seg >= s and seg > 0:
            t = (s - total) / seg
            return (
                poly[i][0] + t * (poly[i + 1][0] - poly[i][0]),
                poly[i][1] + t * (poly[i + 1][1] - poly[i][1]),
            )
        total += seg
    return poly[-1]


@router.get("/{track_id}/segments/positions")
async def get_segment_positions(
    track_id: int,
    segment: str,
    count: int = Query(..., ge=1, le=500),
    route_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """
    Compute COUNT evenly spaced GPS positions along a segment's stretch of its
    route polyline — exactly on the line (snap distance 0), ordered in walking
    direction (start marker → end marker). Built for efficient bulk placement
    of POIs/stations along a segment (e.g. art path sculptures, species): the
    caller creates waypoints at the returned positions instead of hand-placing.

    Params:
    - segment: the segment name (metadata_json.segment.name of the marker pair)
    - count: number of positions (distributed over count+1 equal intervals)
    - route_id: optional override; default is the segment markers' routeId

    Returns segment geometry info + positions[{index, latitude, longitude,
    along_meters}]. Pure computation — nothing is created.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Find the segment marker pair by name
    markers = [
        wp for wp in db.query(Waypoint).filter(Waypoint.track_id == track_id).all()
        if wp.metadata_json and (wp.metadata_json.get("segment") or {}).get("name") == segment
    ]
    start_wp = next((w for w in markers if (w.metadata_json.get("segment") or {}).get("role") == "start"), None)
    end_wp = next((w for w in markers if (w.metadata_json.get("segment") or {}).get("role") == "end"), None)
    if not start_wp or not end_wp:
        raise HTTPException(status_code=404, detail=f"Segment '{segment}' has no complete start/end marker pair")

    effective_route_id = route_id or (start_wp.metadata_json.get("segment") or {}).get("routeId")
    _, polylines = _get_membership_geometry(db, track_id, track)

    # If no routeId is tagged (or it has no polyline), fall back to the route
    # whose polyline is closest to the start marker — segment tags can lag the
    # geographic truth (lesson from issue #359).
    poly = polylines.get(effective_route_id)
    if not poly:
        best = None
        for rid, p in polylines.items():
            d, _, _, _ = _closest_point_on_polyline(p, start_wp.latitude, start_wp.longitude)
            if best is None or d < best[0]:
                best = (d, rid, p)
        if not best:
            raise HTTPException(status_code=404, detail="Track has no route polylines")
        effective_route_id, poly = best[1], best[2]

    d0, s0, _, _ = _closest_point_on_polyline(poly, start_wp.latitude, start_wp.longitude)
    d1, s1, _, _ = _closest_point_on_polyline(poly, end_wp.latitude, end_wp.longitude)

    positions = []
    for i in range(1, count + 1):
        s = s0 + i * (s1 - s0) / (count + 1)
        lat, lon = _point_at_along(poly, s)
        positions.append({"index": i, "latitude": round(lat, 8), "longitude": round(lon, 8), "along_meters": round(s, 1)})

    return {
        "track_id": track_id,
        "segment": segment,
        "route_id": effective_route_id,
        "start_waypoint_id": start_wp.id,
        "end_waypoint_id": end_wp.id,
        "segment_start_along_m": round(s0, 1),
        "segment_end_along_m": round(s1, 1),
        "length_m": round(abs(s1 - s0), 1),
        "spacing_m": round(abs(s1 - s0) / (count + 1), 1),
        "marker_snap_distances_m": [round(d0, 1), round(d1, 1)],
        "count": count,
        "positions": positions,
    }


@router.get("/{track_id}/routes/{route_id}/waypoint-ids")
async def get_route_waypoint_ids(
    track_id: int,
    route_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Lightweight route membership: ONLY the waypoint ids belonging to this route
    (same membership semantics as /overview, without resolving any metadata).
    Built for app startup route-isolation maps (Unity RouteWaypointIds & co.).
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    route = db.query(TrackRouteModel).filter(
        TrackRouteModel.id == route_id,
        TrackRouteModel.track_id == track_id
    ).first()
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")

    rev = track_rev(db, track_id)
    cache_key = ("waypoint-ids", track_id, route_id)
    hit = _ROUTE_VIEW_CACHE.get(rev, cache_key)
    if hit is not MISS:
        return Response(content=hit, media_type="application/json")

    all_waypoints = db.query(Waypoint).filter(Waypoint.track_id == track_id, Waypoint.archived.isnot(True)).all()
    waypoint_ids = []
    segment_waypoint_ids = []
    for wp in all_waypoints:
        if wp.waypoint_type == "gps_track":
            continue
        is_segment_marker = bool(wp.metadata_json and wp.metadata_json.get("segment"))
        if _waypoint_belongs_to_route(wp, route_id, track_id, db, track):
            (segment_waypoint_ids if is_segment_marker else waypoint_ids).append(wp.id)

    return _cache_view(rev, cache_key, {
        "track_id": track_id,
        "route_id": route_id,
        "count": len(waypoint_ids),
        "waypoint_ids": waypoint_ids,
        "segment_waypoint_ids": segment_waypoint_ids,
    })


@router.get("/{track_id}/routes/{route_id}/polyline")
async def get_route_polyline(
    track_id: int,
    route_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    The route's polyline as a plain coordinate list — the geometry every
    consumer previously had to dig out of the ios-guide-export payload
    (Tschepp-clone request, 2026-08-05). Served from the memoized membership
    geometry (same source as snap/membership), so it is cheap to poll.

    Returns {track_id, route_id, count, polyline: [[lat, lon], ...]}.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")
    _, polylines = _get_membership_geometry(db, track_id, track)
    poly = polylines.get(route_id)
    if not poly:
        raise HTTPException(status_code=404, detail=f"Route {route_id} has no polyline (needs >=2 gps_track points)")
    return {"track_id": track_id, "route_id": route_id, "count": len(poly),
            "polyline": [[lat, lon] for lat, lon in poly]}


@router.get("/{track_id}/routes/{route_id}/profile")
async def get_route_profile(
    track_id: int,
    route_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Canonical aggregated RouteProfile — one call for elevation graph + curated POIs
    (XCodeCodex-Map contract, 2026-08-07).

    {track_id, route_id, name, total_distance_meters,
     elevation: [{along_meters, altitude}],           # polyline order, cumulative
     curated_pois: [{waypoint_id, segment_id, title?, knowledge_id?,
                     along_meters, latitude, longitude}]}

    Kilometrage is SERVER semantics: along_meters is the cumulative haversine
    distance along this route's gps_track polyline; POIs are projected onto that
    same polyline, so client and server never disagree. Archived waypoints are
    excluded. altitude may be null where the recording had no elevation.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")
    route = db.query(TrackRouteModel).filter(
        TrackRouteModel.id == route_id, TrackRouteModel.track_id == track_id
    ).first()
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")

    gps = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.route_id == route_id,
        Waypoint.waypoint_type == "gps_track",
    ).order_by(Waypoint.recorded_at.asc()).all()

    elevation = []
    poly = []
    cum = 0.0
    for i, p in enumerate(gps):
        if i > 0:
            prev = gps[i - 1]
            cum += _haversine(prev.latitude, prev.longitude, p.latitude, p.longitude)
        poly.append((p.latitude, p.longitude))
        elevation.append({"along_meters": round(cum, 1), "altitude": p.altitude})

    # Curated POIs = non-gps, non-archived waypoints belonging to this route
    curated = []
    if len(poly) >= 2:
        candidates = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.waypoint_type != "gps_track",
            Waypoint.archived.isnot(True),
        ).all()
        for wp in candidates:
            if not _waypoint_belongs_to_route(wp, route_id, track_id, db, track):
                continue
            _, along, _, _ = _closest_point_on_polyline(poly, wp.latitude, wp.longitude)
            md = wp.metadata_json or {}
            kids = md.get("knowledge_ids") or ([md["knowledge_id"]] if md.get("knowledge_id") is not None else [])
            curated.append({
                "waypoint_id": wp.id,
                "segment_id": wp.segment_id,
                "title": md.get("title"),
                "knowledge_id": kids[0] if kids else None,
                "waypoint_type": wp.waypoint_type,
                "along_meters": round(along, 1),
                "latitude": wp.latitude,
                "longitude": wp.longitude,
            })
        curated.sort(key=lambda c: c["along_meters"])

    # Canonical ascent/descent — ONE number for every consumer, so frontends
    # don't each roll their own sum (Tschepp: raw 515 m vs his 374 m).
    # Raw summation is not trustworthy here: 173 m of the raw 515 m sit in
    # steps steeper than 60% (one is 48 m over 17 m = 282%), i.e. recording
    # artefacts, not terrain. Steps are therefore capped at _MAX_SLOPE before
    # summing; the uncapped value ships alongside for transparency.
    gain = loss = raw_gain = raw_loss = 0.0
    for i in range(1, len(elevation)):
        a0, a1 = elevation[i - 1]["altitude"], elevation[i]["altitude"]
        if a0 is None or a1 is None:
            continue
        dh = a1 - a0
        dist = elevation[i]["along_meters"] - elevation[i - 1]["along_meters"]
        if dh > 0:
            raw_gain += dh
        else:
            raw_loss -= dh
        if dist > 0 and abs(dh) / dist > _MAX_SLOPE:
            dh = _MAX_SLOPE * dist * (1 if dh > 0 else -1)
        if dh > 0:
            gain += dh
        else:
            loss -= dh

    return {
        "track_id": track_id,
        "route_id": route_id,
        "name": route.name,
        "total_distance_meters": round(cum, 1),
        "elevation_gain_meters": round(gain),
        "elevation_loss_meters": round(loss),
        "elevation_gain_raw_meters": round(raw_gain),
        "elevation_loss_raw_meters": round(raw_loss),
        "elevation_min_meters": min((p["altitude"] for p in elevation if p["altitude"] is not None), default=None),
        "elevation_max_meters": max((p["altitude"] for p in elevation if p["altitude"] is not None), default=None),
        "elevation": elevation,
        "curated_pois": curated,
    }


@router.get("/{track_id}/routes/{route_id}/detail", response_model=RouteDetail)
async def get_route_detail(
    track_id: int,
    route_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Get complete route data including all segments and waypoints.

    Returns:
    - Route metadata (name, color, description, storage objects)
    - All segments belonging to this route
    - All GPS waypoints for each segment (ordered by timestamp)
    - Distance calculations
    """
    # Verify track access
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Get route
    route = db.query(TrackRouteModel).filter(
        TrackRouteModel.id == route_id,
        TrackRouteModel.track_id == track_id
    ).first()
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")

    # NEW SEGMENT SYSTEM: Load segments from waypoint pairs
    # Segments are defined by two waypoints (start/end) with metadata_json.segment = {name, role, routeId}

    segment_details = []
    total_distance = 0.0
    total_waypoints = 0
    cumulative_distance = 0.0

    # Load all non-GPS waypoints to find segment markers
    all_waypoints = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type != "gps_track",
        Waypoint.archived.isnot(True),
    ).all()

    # Filter segment markers (waypoints with metadata_json.segment)
    segment_waypoints = [
        wp for wp in all_waypoints
        if wp.metadata_json and wp.metadata_json.get("segment")
    ]

    # Filter segment waypoints for this route
    # Priority: 1) segment.routeId (manual assignment), 2) fixedRoutes (auto-snap)
    route_segment_wps = [
        wp for wp in segment_waypoints
        if (wp.metadata_json.get("segment", {}).get("routeId") == route_id
            or f"route_{route_id}" in wp.metadata_json.get("fixedRoutes", []))
    ]

    # Group by segment name
    segments_by_name = {}
    for wp in route_segment_wps:
        segment_meta = wp.metadata_json.get("segment", {})
        seg_name = segment_meta.get("name")
        role = segment_meta.get("role")

        if not seg_name or not role:
            continue

        if seg_name not in segments_by_name:
            segments_by_name[seg_name] = {}

        segments_by_name[seg_name][role] = wp

    # Check if route has segments defined
    if segments_by_name:
        # Route has segments - load GPS waypoints for the route
        all_route_waypoints = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.route_id == route_id,
            Waypoint.waypoint_type == "gps_track"
        ).order_by(Waypoint.recorded_at.asc()).all()

        # Build segments from waypoint pairs
        for seg_name, wps in sorted(segments_by_name.items()):
            if "start" not in wps or "end" not in wps:
                continue

            start_wp = wps["start"]
            end_wp = wps["end"]

            # Select the GPS points BETWEEN the markers geometrically, by their
            # along-distance on the route polyline. The previous timestamp
            # window never matched in practice: segment markers are placed in
            # the editor (Dec 2025) while the track was recorded earlier
            # (Oct 2025) — every segment came back with 0 points / 0 m
            # (XCodeCodex-Map RouteProfile report, 2026-08-07).
            _poly = [(p.latitude, p.longitude) for p in all_route_waypoints]
            if len(_poly) >= 2:
                _, s_start, _, _ = _closest_point_on_polyline(_poly, start_wp.latitude, start_wp.longitude)
                _, s_end, _, _ = _closest_point_on_polyline(_poly, end_wp.latitude, end_wp.longitude)
                lo_m, hi_m = (s_start, s_end) if s_start <= s_end else (s_end, s_start)
                _cum = 0.0
                segment_waypoints = []
                for _i, _p in enumerate(all_route_waypoints):
                    if _i > 0:
                        _prev = all_route_waypoints[_i - 1]
                        _cum += _haversine(_prev.latitude, _prev.longitude, _p.latitude, _p.longitude)
                    if lo_m <= _cum <= hi_m:
                        segment_waypoints.append(_p)
            else:
                segment_waypoints = []

            waypoint_points = []
            segment_distance = 0.0

            for i, wp in enumerate(segment_waypoints):
                if i > 0:
                    prev = segment_waypoints[i - 1]
                    dist = _haversine(prev.latitude, prev.longitude, wp.latitude, wp.longitude)
                    segment_distance += dist
                    cumulative_distance += dist

                waypoint_points.append(WaypointPoint(
                    latitude=wp.latitude,
                    longitude=wp.longitude,
                    altitude=wp.altitude,
                    recorded_at=wp.recorded_at,
                    along_meters=cumulative_distance
                ))

            total_distance += segment_distance
            total_waypoints += len(segment_waypoints)

            segment_details.append(SegmentDetail(
                id=hash(seg_name) % 10000,  # Virtual ID based on name
                name=seg_name,
                started_at=start_wp.recorded_at,
                ended_at=end_wp.recorded_at,
                waypoints=waypoint_points,
                distance_meters=segment_distance,
                metadata_json={"start_waypoint_id": start_wp.id, "end_waypoint_id": end_wp.id}
            ))
    else:
        # No segments - load all waypoints directly assigned to this route
        waypoints = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.route_id == route_id,
            Waypoint.waypoint_type == "gps_track"
        ).order_by(Waypoint.recorded_at.asc()).all()

        if waypoints:
            # Create a virtual segment containing all route waypoints
            waypoint_points = []
            route_distance = 0.0

            for i, wp in enumerate(waypoints):
                if i > 0:
                    prev = waypoints[i - 1]
                    dist = _haversine(prev.latitude, prev.longitude, wp.latitude, wp.longitude)
                    route_distance += dist
                    cumulative_distance += dist

                waypoint_points.append(WaypointPoint(
                    latitude=wp.latitude,
                    longitude=wp.longitude,
                    altitude=wp.altitude,
                    recorded_at=wp.recorded_at,
                    along_meters=cumulative_distance
                ))

            total_distance = route_distance
            total_waypoints = len(waypoints)

            # Create virtual segment with all route waypoints
            segment_details.append(SegmentDetail(
                id=0,  # Virtual segment ID
                name=f"{route.name} (full route)",
                started_at=waypoints[0].recorded_at,
                ended_at=waypoints[-1].recorded_at,
                waypoints=waypoint_points,
                distance_meters=route_distance,
                metadata_json={"virtual": True, "note": "Route has no segments, all waypoints grouped together"}
            ))

    return RouteDetail(
        id=route.id,
        track_id=route.track_id,
        name=route.name,
        color=route.color,
        description=route.description,
        storage_object_ids=getattr(route, 'storage_object_ids', None),
        storage_collection=getattr(route, 'storage_collection', None),
        created_at=route.created_at,
        segments=segment_details,
        total_distance_meters=total_distance,
        total_waypoints=total_waypoints
    )

@router.post("/{track_id}/routes", response_model=RouteItem)
async def create_route(track_id: int, body: RouteCreate, db: Session = Depends(get_db), current_user = Depends(get_current_user)):
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if track.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    r = TrackRouteModel(track_id=track_id, created_by=current_user.id, name=body.name, color=body.color, description=body.description, storage_object_ids=body.storage_object_ids or [], storage_collection=body.storage_collection or {})
    db.add(r)
    db.commit()
    db.refresh(r)
    return RouteItem(id=r.id, track_id=r.track_id, name=r.name, color=r.color, description=r.description, storage_object_ids=getattr(r, 'storage_object_ids', None), storage_collection=getattr(r, 'storage_collection', None), created_at=r.created_at)

@router.patch("/{track_id}/routes/{route_id}", response_model=RouteItem)
async def update_route(track_id: int, route_id: int, body: RouteUpdate, db: Session = Depends(get_db), current_user = Depends(get_current_user)):
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if track.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    r = db.query(TrackRouteModel).filter(TrackRouteModel.id == route_id, TrackRouteModel.track_id == track_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Route not found")
    if body.name is not None:
        r.name = body.name
    if body.color is not None:
        r.color = body.color
    if body.description is not None:
        r.description = body.description
    if body.storage_object_ids is not None:
        r.storage_object_ids = body.storage_object_ids
    if body.storage_collection is not None:
        # minimal validation
        try:
            sc = body.storage_collection or {}
            name = (sc.get('name') or '').strip()
            owner = (sc.get('owner_email') or '').strip()
            r.storage_collection = {'name': name, 'owner_email': owner}
        except Exception:
            r.storage_collection = body.storage_collection
    db.commit()
    db.refresh(r)
    return RouteItem(id=r.id, track_id=r.track_id, name=r.name, color=r.color, description=r.description, storage_object_ids=getattr(r, 'storage_object_ids', None), storage_collection=getattr(r, 'storage_collection', None), created_at=r.created_at)

@router.delete("/{track_id}/routes/{route_id}", response_model=dict)
async def delete_route(track_id: int, route_id: int, db: Session = Depends(get_db), current_user = Depends(get_current_user)):
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if track.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    r = db.query(TrackRouteModel).filter(TrackRouteModel.id == route_id, TrackRouteModel.track_id == track_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Route not found")
    # Also delete GPS points belonging to this route to avoid orphan gps_track dots
    deleted_count = 0
    try:
        points = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.waypoint_type == "gps_track",
            Waypoint.created_by == track.created_by
        ).all()
        for p in points:
            meta = p.metadata_json or {}
            pr = getattr(p, 'route_id', None)
            mr = meta.get('route_id') if isinstance(meta, dict) else None
            if pr == route_id or mr == route_id:
                db.delete(p)
                deleted_count += 1
        # Finally delete the route record
        db.delete(r)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"deleted": True, "gps_points_deleted": deleted_count}


@router.get("/{track_id}/structure-report")
async def get_track_structure_report(
    track_id: int,
    full: bool = False,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Get a text-based structure report for a track showing routes, segments, POIs, and overlaps.

    Query parameters:
    - full: If true, includes descriptions for track, routes, segments, and POIs
    """
    # Check track permissions
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Generate report using shared logic
    try:
        report_text = generate_track_report(
            track_id=track_id,
            show_descriptions=full,
            # The report reads this API over loopback (AI_BASE_URL defaults to
            # localhost:8001), so it needs artrack-api's own key. It used to send
            # AI_API_KEY, which artrack never accepted: every report was a 502.
            api_key=settings.API_KEY,
            base_url=settings.AI_BASE_URL.rstrip("/"),
        )
    except Exception as exc:
        logger.exception("Failed to generate structure report for track %s", track_id)
        raise HTTPException(
            status_code=502,
            detail="Track structure report could not be generated.",
        ) from exc

    return PlainTextResponse(report_text)


@router.get("/{track_id}/routes-overview")
async def get_track_routes_overview(
    track_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Get complete routes overview with POI assignments for a track.

    Returns JSON with all routes and their assigned POIs based on runtime snap algorithm.
    This is the single source of truth for POI-to-route assignments.
    """
    # Check track permissions
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Get all routes for this track
    routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).all())

    routes_data = []

    for route in routes:
        route_id = route.id

        # Get GPS points count
        gps_count = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.route_id == route_id,
            Waypoint.waypoint_type == "gps_track"
        ).count()

        # Get route overview (internally uses the same logic as /overview endpoint)
        all_waypoints = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.archived.isnot(True),
        ).all()

        # Filter out GPS track points
        all_waypoints = [wp for wp in all_waypoints if wp.waypoint_type != "gps_track"]

        # Get POIs for this route (using _waypoint_belongs_to_route logic)
        route_pois = []
        for wp in all_waypoints:
            if wp.metadata_json and wp.metadata_json.get("segment"):
                continue  # Skip segment markers
            if _waypoint_belongs_to_route(wp, route_id, track_id, db, track):
                # Get GPS points for distance calculation
                gps_points = db.query(Waypoint).filter(
                    Waypoint.track_id == track_id,
                    Waypoint.route_id == route_id,
                    Waypoint.waypoint_type == "gps_track"
                ).order_by(Waypoint.timestamp.asc()).all()

                polyline = [(p.latitude, p.longitude) for p in gps_points]
                along_meters = 0

                if len(polyline) >= 2:
                    dist, along_meters, _, _ = _closest_point_on_polyline(
                        polyline, wp.latitude, wp.longitude
                    )

                meta = wp.metadata_json or {}
                route_pois.append({
                    "id": wp.id,
                    "title": meta.get("title", "N/A"),
                    "latitude": wp.latitude,
                    "longitude": wp.longitude,
                    "distance_along_route_m": round(along_meters, 1),
                    "user_description": wp.user_description,
                    "metadata": meta
                })

        # Sort POIs by distance along route
        route_pois.sort(key=lambda x: x["distance_along_route_m"])

        # Get segments count
        segment_waypoints = [wp for wp in all_waypoints
                           if wp.metadata_json and wp.metadata_json.get("segment")
                           and _waypoint_belongs_to_route(wp, route_id, track_id, db, track)]

        segments_by_name = {}
        for wp in segment_waypoints:
            segment_meta = wp.metadata_json.get("segment", {})
            seg_name = segment_meta.get("name")
            role = segment_meta.get("role")
            if seg_name and role:
                if seg_name not in segments_by_name:
                    segments_by_name[seg_name] = {}
                segments_by_name[seg_name][role] = wp

        complete_segments = sum(1 for wps in segments_by_name.values()
                              if "start" in wps and "end" in wps)

        routes_data.append({
            "route_id": route_id,
            "route_name": route.name,
            "route_description": route.description,
            "route_color": route.color,
            "gps_points_count": gps_count,
            "segments_count": complete_segments,
            "pois_count": len(route_pois),
            "pois": route_pois
        })

    return {
        "track_id": track_id,
        "track_name": track.name,
        "track_description": track.description,
        "routes_count": len(routes),
        "routes": routes_data
    }


class GenerateIntroRequest(BaseModel):
    dry_run: bool = False
    custom_text: Optional[str] = None

@router.post("/{track_id}/routes/{route_id}/generate-intro")
async def generate_route_intro(
    track_id: int,
    route_id: int,
    body: GenerateIntroRequest = GenerateIntroRequest(),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Generate intro audio for a route.
    
    Uses the track's guide config to generate a welcome/intro audio that plays when
    the user selects this route in the app.
    """
    # Imports inside function to avoid module-level crashes
    try:
        import httpx
        from datetime import datetime
        import os
        import traceback
        import json
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"Configuration Error: Missing required module. {str(e)}")

    # Wrap entire logic in try-except
    try:
        # Check track permissions
        track = db.query(Track).filter(Track.id == track_id).first()
        if not track:
            raise HTTPException(status_code=404, detail="Track not found")
        if track.created_by != current_user.id:
            raise HTTPException(status_code=403, detail="Access denied")

        # Get route
        route = db.query(TrackRouteModel).filter(
            TrackRouteModel.id == route_id,
            TrackRouteModel.track_id == track_id
        ).first()
        if not route:
            raise HTTPException(status_code=404, detail="Route not found")

        # Get guide config from metadata_json
        metadata = track.metadata_json or {}
        guide_config = metadata.get('guide', metadata.get('guide_config', {}))

        # AI Service Configuration
        AI_SERVICE_URL = "https://api-ai.arkturian.com"
        HEADERS = {
            **settings.ai_api_auth(),
            "Content-Type": "application/json"
        }

        # Generate intro text
        if body.custom_text:
            intro_text = body.custom_text
        else:
            # Generate intro text using AI Service (ChatGPT)
            prompt = f"""Du bist ein Wanderführer. Generiere eine kurze, freundliche Begrüßung (max 30 Sekunden Sprechzeit) für die Route "{route.name}".

Track: {track.name}
Route: {route.name}
{f'Beschreibung: {route.description}' if route.description else ''}

Die Begrüßung soll:
- Den Wanderer willkommen heißen
- Die Route kurz vorstellen
- Motivation geben
- Freundlich und einladend sein

Sprich direkt den Wanderer an. Keine Metainformationen, nur den gesprochenen Text."""

            async with httpx.AsyncClient(timeout=60.0) as client:
                # Use prompt field as required by api-ai Prompt model
                chat_payload = {
                    "prompt": prompt,
                    "system": "Du bist ein erfahrener, freundlicher Wanderführer. Antworte immer auf Deutsch."
                }
                
                response = await client.post(
                    f"{AI_SERVICE_URL}/ai/chatgpt?model=gpt-4",
                    json=chat_payload,
                    headers=HEADERS
                )
                
                if response.status_code != 200:
                    raise Exception(f"AI Text Generation failed: {response.text}")
                
                ai_data = response.json()
                # Handle flexible response formats from AI service
                if 'response' in ai_data:
                    intro_text = ai_data['response']
                elif 'message' in ai_data:
                    intro_text = ai_data['message']
                elif 'choices' in ai_data and len(ai_data['choices']) > 0:
                    intro_text = ai_data['choices'][0]['message']['content']
                else:
                    intro_text = str(ai_data) # Fallback

        if body.dry_run:
            return {
                "route_id": route_id,
                "route_name": route.name,
                "intro_text": intro_text,
                "audio_url": None
            }

        # Generate audio using AI Service (Generate Speech)
        voice = guide_config.get('voice', {}).get('style', 'nova')
        if voice == 'warm_guide':
            voice = 'nova'
            
        speed = guide_config.get('voice', {}).get('speed', 0.9)
        
        user_email = getattr(current_user, 'email', 'system@arkturian.com')

        speech_payload = {
            "id": f"route-intro-{route_id}-{int(datetime.now().timestamp())}",
            "timestamp": datetime.now().isoformat(), # Required field
            "collection_id": "route_intros",         # Required at root level
            "content": {
                "text": intro_text,
                "language": guide_config.get('language', 'de-DE'),
                "voice": voice,
                "speed": speed
            },
            "config": {
                "provider": "openai", 
                "output_format": "mp3"
            },
            "save_options": {
                "is_public": True,
                "owner_email": user_email
            }
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                f"{AI_SERVICE_URL}/ai/generate_speech",
                json=speech_payload,
                headers=HEADERS
            )
            
            if response.status_code != 200:
                error_detail = response.text
                # Try to parse detail from JSON
                try:
                    error_json = response.json()
                    if 'detail' in error_json:
                        error_detail = error_json['detail']
                except:
                    pass
                raise Exception(f"AI Audio Generation failed: {error_detail}")
            
            result = response.json()
            
            if not result.get('file_url'):
                raise Exception("AI Service did not return a file URL")
                
            audio_url = result['file_url']

        # Store intro_audio_url in route metadata
        route.intro_audio_url = audio_url
        db.commit()

        return {
            "route_id": route_id,
            "route_name": route.name,
            "intro_text": intro_text,
            "audio_url": audio_url
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Audio Generation Error: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Process Error: {str(e)}")


# ============================================================================
# PRETTY ENDPOINTS - Human-readable overview without technical details
# ============================================================================

class PrettyPOI(BaseModel):
    id: int
    name: Optional[str]
    description: Optional[str]
    type: Optional[str]
    km: float  # Position along route in kilometers

class PrettySegment(BaseModel):
    id: int
    name: Optional[str]
    description: Optional[str]
    start_km: float
    end_km: float
    length_km: float

class PrettyRoute(BaseModel):
    id: int
    name: str
    description: Optional[str]
    color: Optional[str]
    total_km: float
    poi_count: int
    segment_count: int

class PrettyTrackOverview(BaseModel):
    track_id: int
    track_name: str
    track_description: Optional[str]
    routes: List[PrettyRoute]

class PrettyRouteDetail(BaseModel):
    route_id: int
    route_name: str
    route_description: Optional[str]
    total_km: float
    pois: List[PrettyPOI]
    segments: List[PrettySegment]


@router.get("/{track_id}/pois-pretty")
async def get_all_pois_pretty(
    track_id: int,
    route_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Human-readable list of all POIs for a track.

    Optional filter by route_id.
    Returns: id, name, description, type, km position, route assignment.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Get all routes for distance calculations
    routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).all())

    # Build polylines per route
    route_polylines = {}
    route_names = {}
    for route in routes:
        gps_points = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.route_id == route.id,
            Waypoint.waypoint_type == "gps_track"
        ).order_by(Waypoint.recorded_at.asc()).all()
        route_polylines[route.id] = [(p.latitude, p.longitude) for p in gps_points]
        route_names[route.id] = route.name

    # Get all non-GPS, non-segment waypoints
    all_waypoints = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type != "gps_track",
        Waypoint.archived.isnot(True),
    ).all()

    pois = []
    for wp in all_waypoints:
        meta = wp.metadata_json or {}

        # Skip segment markers
        if meta.get("segment"):
            continue

        # Find which route this POI belongs to
        assigned_route_id = None
        assigned_route_name = None
        km_position = 0.0

        for r_id, polyline in route_polylines.items():
            if len(polyline) >= 2 and _waypoint_belongs_to_route(wp, r_id, track_id, db, track):
                assigned_route_id = r_id
                assigned_route_name = route_names.get(r_id)
                _, along_meters, _, _ = _closest_point_on_polyline(polyline, wp.latitude, wp.longitude)
                km_position = along_meters / 1000
                break

        # Filter by route if specified
        if route_id is not None and assigned_route_id != route_id:
            continue

        poi_name = meta.get("title") or wp.user_description or f"POI {wp.id}"
        pois.append({
            "id": wp.id,
            "name": poi_name[:100] if poi_name else None,
            "description": wp.user_description[:300] if wp.user_description else None,
            "type": wp.waypoint_type,
            "km": round(km_position, 2),
            "route_id": assigned_route_id,
            "route_name": assigned_route_name
        })

    # Sort by route, then by km
    pois.sort(key=lambda x: (x["route_id"] or 0, x["km"]))

    return {
        "track_id": track_id,
        "track_name": track.name,
        "total_pois": len(pois),
        "pois": pois
    }


@router.get("/{track_id}/pois-near")
async def get_pois_near(
    track_id: int,
    lat: float,
    lng: float,
    radius_m: int = 200,
    limit: int = 10,
    route_id: Optional[int] = None,
    direction: Optional[str] = None,
    ahead_only: bool = False,
    include_text: bool = True,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    GPS-based POI lookup with optional route-snapping.

    Returns POIs near the given GPS position, sorted by distance.
    Includes route snapping (snapped position + along_meters) and rich
    metadata (knowledge text, audio_id, illustration_id).

    Designed for AI audio guides that need fast, low-cost POI lookups
    without burning tokens on filtering.

    Parameters:
    - lat, lng: User's current GPS position
    - radius_m: Max distance in meters (default 200)
    - limit: Max number of POIs to return (default 10)
    - route_id: Optional - constrain to a specific route
    - direction: Optional - "ahead" (only POIs ahead on route) | "behind" |
      None (all directions). Requires route_id to work.
    - include_text: Include knowledge text (approaching/at_poi) in response
                    (default true; set false for smaller payload)

    Returns:
    {
      track_id, query: {lat, lng, radius_m},
      snap: {snapped_lat, snapped_lng, along_meters, route_id, lateral_offset_m} | null,
      pois: [{id, name, type, lat, lng, distance_m, along_meters, ahead,
              category, route_id, knowledge: {approaching, at_poi}, audio_id,
              illustration_id}]
    }
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # 1. Build polylines per route (for snapping) — cached in-process per track.
    routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).all())
    route_polylines = _get_track_polylines(db, track_id)

    # 2. Snap user position to closest route (or constrained route)
    user_snap = None
    user_along = None
    user_route_id = route_id
    snap_candidates = []
    for r_id, polyline in route_polylines.items():
        if route_id is not None and r_id != route_id:
            continue
        dist, along, snap_lat, snap_lon = _closest_point_on_polyline(polyline, lat, lng)
        snap_candidates.append((r_id, dist, along, snap_lat, snap_lon))

    if snap_candidates:
        # Pick closest snap
        snap_candidates.sort(key=lambda x: x[1])
        best = snap_candidates[0]
        # Cutoff: if user is more than 400m off any route, don't snap (user is not on the track)
        if best[1] <= 400:
            user_route_id = best[0]
            user_snap = {
                "snapped_lat": best[3],
                "snapped_lng": best[4],
                "along_meters": round(best[2], 1),
                "route_id": best[0],
                "lateral_offset_m": round(best[1], 1),
                "on_track": best[1] <= ON_TRACK_THRESHOLD_M,
            }
            user_along = best[2]
        else:
            # User is too far from any route — return null snap
            user_route_id = None
            user_along = None

    # 3. Get all POIs (manual waypoints + story_points etc., not gps_track).
    # narration_point excluded too: it's auto-generated guide corpus (Output),
    # serving it back here would create an Output->Input loop. The corpus is
    # read via /waypoints/detail (which keeps all types), not the guide path.
    all_waypoints = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type != "gps_track",
        Waypoint.waypoint_type != "narration_point",
        Waypoint.waypoint_type != "gps_telemetry",
        Waypoint.archived.isnot(True),
    ).all()

    # 4. For each POI: calculate distance, snap to route, filter
    pois_with_distance = []
    for wp in all_waypoints:
        meta = wp.metadata_json or {}

        # Skip segment markers
        if meta.get("segment"):
            continue

        # Direct GPS distance from user to POI
        dist_to_user = _haversine(lat, lng, wp.latitude, wp.longitude)
        if dist_to_user > radius_m:
            continue

        # Find POI's along_meters on the user's route (for direction filter)
        poi_along = None
        if user_route_id and user_route_id in route_polylines:
            polyline = route_polylines[user_route_id]
            _, poi_along_calc, _, _ = _closest_point_on_polyline(polyline, wp.latitude, wp.longitude)
            poi_along = poi_along_calc

        # Direction filter (requires user_along + poi_along)
        ahead = None
        if poi_along is not None and user_along is not None:
            ahead = poi_along >= user_along
            if direction == "ahead" and not ahead:
                continue
            if direction == "behind" and ahead:
                continue
        # ahead_only: drop POIs known to be behind the user (keep undetermined)
        if ahead_only and ahead is False:
            continue

        # Build POI dict
        poi_name = meta.get("title") or wp.user_description or f"POI {wp.id}"
        category = meta.get("category")
        knowledge = meta.get("knowledge") or {}

        poi_data = {
            "id": wp.id,
            "name": poi_name[:100] if poi_name else None,
            "type": wp.waypoint_type,
            "lat": wp.latitude,
            "lng": wp.longitude,
            "distance_m": round(dist_to_user, 1),
            "along_meters": round(poi_along, 1) if poi_along is not None else None,
            "ahead": ahead,
            "category": category,
            "subcategory": meta.get("subcategory"),
            "route_id": user_route_id,
            "dimension": meta.get("dimension_slug"),
            # Curated link(s) to rich Knowledge items (flora/fauna steckbriefe etc.).
            # Normalized to a list: canonical knowledge_ids[] preferred, scalar
            # knowledge_id as fallback. A screen_point with this set is a
            # "Knowledgepoint" (rendered in its own pretty section).
            "knowledge_ids": (
                meta["knowledge_ids"]
                if isinstance(meta.get("knowledge_ids"), list) and meta.get("knowledge_ids")
                else ([meta["knowledge_id"]] if meta.get("knowledge_id") is not None else [])
            ),
        }

        # Generic per-POI display/behaviour settings for consuming apps (tschepp-ar
        # etc.). Pass through 1:1 only when set — no null-spam. Written via
        # waypoint_update (recursive partial-merge on metadata_json.settings).
        if isinstance(meta.get("settings"), dict) and meta.get("settings"):
            poi_data["settings"] = meta["settings"]

        if include_text:
            # Knowledge texts (approaching + at_poi)
            approaching = knowledge.get("approaching", {})
            at_poi = knowledge.get("at_poi", {})
            poi_data["knowledge"] = {
                "approaching": approaching.get("text") if isinstance(approaching, dict) else None,
                "at_poi": at_poi.get("text") if isinstance(at_poi, dict) else None,
            }
            poi_data["radius_m"] = meta.get("radiusMeters")
            # Host-resolved audio URL from the first cue carrying an audio_storage_id
            # (TTS narration). Per-cue audio_storage_host marks a migrated audio.
            for _blk in (approaching, at_poi):
                if not isinstance(_blk, dict):
                    continue
                for _cue in (_blk.get("cues") or []):
                    if isinstance(_cue, dict) and _cue.get("audio_storage_id"):
                        poi_data["audio_url"] = resolve_audio_url(
                            _cue["audio_storage_id"], _cue.get("audio_storage_host")
                        )
                        break
                if poi_data.get("audio_url"):
                    break

            # Stories at this POI (knowledge.story.{story_id} from POIs,
            # OR direct fields on story_point waypoints)
            stories = []
            story_dict = knowledge.get("story") if isinstance(knowledge, dict) else None
            if isinstance(story_dict, dict):
                for story_id, scene_data in story_dict.items():
                    if isinstance(scene_data, dict):
                        stories.append({
                            "story_id": story_id,
                            "scene": scene_data.get("scene"),
                            "role": scene_data.get("role"),
                            "trigger": scene_data.get("trigger"),
                            "trigger_radius": scene_data.get("trigger_radius"),
                            "character": scene_data.get("character"),
                            "text": scene_data.get("text"),
                        })
            # story_point waypoints have story info as direct metadata fields
            if wp.waypoint_type == "story_point" and meta.get("story_id"):
                stories.append({
                    "story_id": meta.get("story_id"),
                    "scene": meta.get("scene_order"),
                    "role": "story_point",
                    "character": meta.get("character"),
                    "along_meters_planned": meta.get("along_meters"),
                    "text": (knowledge.get("at_poi") or {}).get("text") if isinstance(knowledge, dict) else None,
                })
            poi_data["stories"] = stories if stories else None

            # Long-form description from waypoint
            if wp.user_description:
                poi_data["description"] = wp.user_description[:2000]

            # Audio + illustration IDs (from assets array if available)
            assets = meta.get("assets") or []
            audio_id = None
            illustration_id = None
            icon_id = None
            for a in assets:
                if isinstance(a, dict):
                    role = a.get("role")
                    aid = a.get("id")
                    if role == "audio" and not audio_id:
                        audio_id = aid
                    elif role == "illustration" and not illustration_id:
                        illustration_id = aid
                    elif role == "icon" and not icon_id:
                        icon_id = aid
            poi_data["audio_id"] = audio_id
            poi_data["illustration_id"] = illustration_id
            poi_data["icon_id"] = icon_id
            # Host-correct resolved URLs per asset (file_url/thumbnail_url) so
            # clients consume them 1:1 instead of building a storage host.
            poi_data["assets"] = [enrich_asset(a) for a in assets if isinstance(a, dict)]
            # Convenience: host-resolved video URL for the map balloon (image stays
            # the marker, video plays on zoom-in). Canonical = an asset with
            # role="video"; fall back to any asset whose mime_type is video/*.
            _vid = next((a for a in poi_data["assets"] if a.get("role") == "video"), None) \
                or next((a for a in poi_data["assets"] if str(a.get("mime_type") or "").startswith("video")), None)
            if _vid and _vid.get("file_url"):
                poi_data["video_url"] = _vid["file_url"]
                if _vid.get("thumbnail_url"):
                    poi_data["video_poster_url"] = _vid["thumbnail_url"]
                # Transcoded HLS manifest (X-HLS-URL), if available — consumer
                # prefers HLS over mp4. Also set on the asset for direct readers.
                _hls = await resolve_hls_url(_vid.get("id"), _vid.get("storage_host"))
                if _hls:
                    poi_data["video_hls_url"] = _hls
                    _vid["hls_url"] = _hls

        pois_with_distance.append(poi_data)

    # 5. Sort by distance, limit
    pois_with_distance.sort(key=lambda p: p["distance_m"])

    # Split into 3 intelligence layers
    pois_layer = []          # POI Intelligence: manual waypoints
    stories_layer = []       # Story Intelligence: story_point waypoints + POIs with stories
    screen_points_layer = [] # Screen Points: media/video/photo markers

    for p in pois_with_distance:
        wp_type = p.get("type")
        if wp_type == "story_point":
            stories_layer.append(p)
        elif wp_type == "screen_point":
            screen_points_layer.append(p)
        else:
            pois_layer.append(p)
            # POIs with story knowledge also count as story intelligence
            if p.get("stories"):
                stories_layer.append(p)

    # Apply limit per layer
    pois_layer = pois_layer[:limit]
    stories_layer = stories_layer[:limit]
    screen_points_layer = screen_points_layer[:limit]

    # Build Route Intelligence
    route_intel = None
    if user_along is not None and user_route_id is not None:
        # Compute total length of user's route
        polyline = route_polylines.get(user_route_id, [])
        total_length = 0.0
        for i in range(len(polyline) - 1):
            total_length += _haversine(polyline[i][0], polyline[i][1],
                                       polyline[i+1][0], polyline[i+1][1])
        # Get route name
        route_obj = next((r for r in routes if r.id == user_route_id), None)
        # Find next POI ahead on route
        next_poi = None
        for p in sorted(pois_with_distance, key=lambda x: x.get("along_meters") or 0):
            if p.get("along_meters") is not None and p["along_meters"] > user_along:
                next_poi = {
                    "id": p["id"],
                    "name": p["name"],
                    "distance_m": round(p["along_meters"] - user_along, 1),
                    "type": p["type"],
                }
                break
        route_intel = {
            "route_id": user_route_id,
            "route_name": route_obj.name if route_obj else None,
            "along_meters": round(user_along, 1),
            "total_meters": round(total_length, 1),
            "remaining_meters": round(total_length - user_along, 1),
            "progress_percent": round((user_along / total_length * 100), 1) if total_length > 0 else None,
            "lateral_offset_m": user_snap.get("lateral_offset_m") if user_snap else None,
            "next_poi_ahead": next_poi,
        }

    # Track-level curated dimensions (metadata_json.dimensions), sorted by priority.
    # Each is annotated with the in-range POIs tagged to it (waypoint.metadata_json.dimension_slug)
    # so an AI guide can do round-robin coverage without ever drifting off-track.
    track_meta = track.metadata_json or {}
    _dims_def = track_meta.get("dimensions") or []
    _dims_sorted = sorted(
        [d for d in _dims_def if isinstance(d, dict)],
        key=lambda d: d.get("priority") if isinstance(d.get("priority"), (int, float)) else 999,
    )
    _dim_pois = {}
    for _p in pois_with_distance:
        _slug = _p.get("dimension")
        if _slug:
            _dim_pois.setdefault(_slug, []).append({
                "id": _p["id"],
                "name": _p["name"],
                "distance_m": _p["distance_m"],
            })
    track_dimensions = [
        {**d, "pois_in_range": _dim_pois.get(d.get("slug"), [])}
        for d in _dims_sorted
    ]

    # POIs ahead of the user on the route (manual POIs only — not story/screen points),
    # sorted by position along the route ascending (next-up first). Direction is derived
    # from the route polyline order, not from user movement history.
    pois_ahead = sorted(
        [p for p in pois_with_distance
         if p.get("ahead") and p.get("type") not in ("story_point", "screen_point")],
        key=lambda p: p.get("along_meters") if p.get("along_meters") is not None else float("inf"),
    )[:limit]

    # Single story scene that triggers at this exact position: the closest story element
    # whose trigger_radius (default 30m) contains the user. None if nothing triggers here.
    story_scene_at_position = None
    _best_scene = None
    for p in pois_with_distance:
        dist = p.get("distance_m")
        if dist is None:
            continue
        for s in (p.get("stories") or []):
            trigger_radius = s.get("trigger_radius") or 30
            if dist <= trigger_radius and (_best_scene is None or dist < _best_scene[0]):
                _best_scene = (dist, s)
    if _best_scene:
        s = _best_scene[1]
        story_scene_at_position = {
            "story": s.get("story_id"),
            "scene": s.get("scene"),
            "character": s.get("character"),
            "text": s.get("text"),
        }

    return {
        "track_id": track_id,
        "track_name": track.name,
        "track_dimensions": track_dimensions,
        "pois_ahead": pois_ahead,
        "story_scene_at_position": story_scene_at_position,
        "query": {
            "lat": lat,
            "lng": lng,
            "radius_m": radius_m,
            "limit": limit,
            "route_id": route_id,
            "direction": direction,
        },
        "snap": user_snap,
        "route_intelligence": route_intel,
        "poi_intelligence": {
            "count": len(pois_layer),
            "pois": pois_layer,
        },
        "story_intelligence": {
            "count": len(stories_layer),
            "story_points": stories_layer,
        },
        "screen_points": {
            "count": len(screen_points_layer),
            "points": screen_points_layer,
        },
        # Backward compatibility
        "total_found": len(pois_with_distance),
        "pois": pois_with_distance[:limit],
    }


@router.get("/{track_id}/pois-near-pretty", response_class=PlainTextResponse)
async def get_pois_near_pretty(
    track_id: int,
    lat: float,
    lng: float,
    radius_m: int = 200,
    limit: int = 5,
    route_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Pretty-formatted GPS-based POI lookup for AI consumption.

    Returns a compact, structured plain-text format optimized for LLM context.
    Includes all 3 intelligence layers (Route, POI, Story) and screen points
    in a token-efficient format that an AI can directly use for inference.

    Use this when you want to pass the result directly into an LLM prompt
    instead of parsing JSON yourself.
    """
    # Reuse the JSON endpoint logic by calling it
    data = await get_pois_near(
        track_id=track_id, lat=lat, lng=lng,
        radius_m=radius_m, limit=limit, route_id=route_id,
        direction=None, include_text=True,
        db=db, current_user=current_user
    )

    lines = []

    def _gps(p):
        """`, gps=<lat>,<lon>` suffix for a POI/point dict, or '' if missing."""
        la, lo = p.get("lat"), p.get("lng")
        return f", gps={la:.6f},{lo:.6f}" if la is not None and lo is not None else ""

    lines.append(f"# {data['track_name']} (track {track_id})")
    lines.append(f"User position: {lat:.5f}, {lng:.5f} (radius {radius_m}m)")
    lines.append("")

    # ── Track Dimensions (curated by track operator) ──
    track_dims = data.get("track_dimensions") or []
    if track_dims:
        lines.append("## Track Dimensions (sortiert nach priority, kuratiert vom Track-Betreiber)")
        for d in track_dims:
            emoji = d.get("emoji") or ""
            slug = d.get("slug") or "?"
            desc = d.get("description") or d.get("label") or ""
            header = f"{emoji} {slug} — {desc}".strip()
            lines.append(f"\n{header}")
            pr = d.get("pois_in_range") or []
            if pr:
                poi_str = ", ".join(f"#{x['id']} {x['name']} ({x['distance_m']}m)" for x in pr)
                lines.append(f"   POIs in Range: {poi_str}")
            else:
                lines.append("   POIs in Range: (keine in Range)")
        lines.append("")

    # ── Route Intelligence ──
    ri = data.get("route_intelligence")
    if ri:
        lines.append("## Route Intelligence")
        lines.append(f"- Route: {ri['route_name']} (id {ri['route_id']})")
        lines.append(f"- Position: {ri['along_meters']/1000:.2f} km / {ri['total_meters']/1000:.2f} km ({ri['progress_percent']}%)")
        lines.append(f"- Remaining: {ri['remaining_meters']/1000:.2f} km")
        if ri['lateral_offset_m'] is not None:
            lines.append(f"- Lateral offset from path: {ri['lateral_offset_m']}m")
        next_poi = ri.get("next_poi_ahead")
        if next_poi:
            lines.append(f"- Next POI ahead: {next_poi['name']} ({next_poi['distance_m']}m)")
        lines.append("")
    else:
        lines.append("## Route Intelligence")
        lines.append("- User is NOT on any route (off-track)")
        lines.append("")

    # ── POI Intelligence ──
    poi_intel = data.get("poi_intelligence", {})
    pois = poi_intel.get("pois", [])
    lines.append(f"## POI Intelligence ({poi_intel.get('count', 0)} nearby)")
    if not pois:
        lines.append("- No POIs in range")
    for p in pois:
        ahead = "→" if p.get("ahead") else ("←" if p.get("ahead") == False else "·")
        cat = f"{p.get('category')}/{p.get('subcategory')}" if p.get('subcategory') else p.get('category', '')
        dim_tag = f" [dimension={p['dimension']}]" if p.get("dimension") else ""
        lines.append(f"\n### {ahead} {p['name']} (#{p['id']}, {p['distance_m']}m, {cat}{_gps(p)}){dim_tag}")
        k = p.get("knowledge", {})
        if k.get("approaching"):
            lines.append(f"  approaching: {k['approaching']}")
        if k.get("at_poi"):
            lines.append(f"  at_poi: {k['at_poi']}")
        # Host-correct image URL (main/icon asset) — consumed directly by the
        # realtime guide bot via pois_near_pretty. Resolved by AP1, so it follows
        # the asset's storage_host (arkserver after migration).
        _assets = p.get("assets") or []
        _img = next((a for a in _assets if a.get("role") == "main"), None) \
            or next((a for a in _assets if a.get("role") == "icon"), None) \
            or (_assets[0] if _assets else None)
        if _img and _img.get("file_url"):
            lines.append(f"  image: {_img['file_url']}")
        if p.get("video_url"):
            lines.append(f"  video: {p['video_url']}")
        # Audio narration URL for this POI (host-resolved) — see audio cues below
        if p.get("audio_url"):
            lines.append(f"  audio: {p['audio_url']}")
        elif p.get("audio_id"):
            lines.append(f"  audio: storage_id={p['audio_id']}")
        if p.get("illustration_id"):
            lines.append(f"  illustration: storage_id={p['illustration_id']}")
    lines.append("")

    # ── Story Intelligence ──
    story_intel = data.get("story_intelligence", {})
    story_pts = story_intel.get("story_points", [])
    lines.append(f"## Story Intelligence ({story_intel.get('count', 0)} story elements)")
    if not story_pts:
        lines.append("- No story points in range")
    for sp in story_pts:
        ahead = "→" if sp.get("ahead") else ("←" if sp.get("ahead") == False else "·")
        lines.append(f"\n### {ahead} {sp['name']} (#{sp['id']}, {sp['distance_m']}m{_gps(sp)})")
        stories = sp.get("stories") or []
        for s in stories:
            char = s.get("character", "?")
            scene = s.get("scene", "?")
            sid = s.get("story_id", "?")
            lines.append(f"  story={sid} scene={scene} character={char}")
            if s.get("text"):
                # Replace dialog separator | with newlines for readability
                txt = s["text"].replace(" | ", "\n    ")
                lines.append(f"    {txt}")
    lines.append("")

    # ── Screen Points ──
    # Split into two sections: a screen_point with a curated knowledge_id link is
    # semantically a "Knowledgepoint" (rich Knowledge item: description, facts,
    # 2D-pin annotations) and deserves its own section so the guide bot can
    # surface knowledge_id and trigger the frontend KnowledgeView. A plain
    # screen_point (no link) stays a media marker.
    screen_pts = data.get("screen_points", {})
    sp_list = screen_pts.get("points", [])
    if sp_list:
        knowledge_pts = [sp for sp in sp_list if sp.get("knowledge_ids")]
        plain_pts = [sp for sp in sp_list if not sp.get("knowledge_ids")]

        def _ahead_glyph(sp):
            return "→" if sp.get("ahead") else ("←" if sp.get("ahead") == False else "·")

        if knowledge_pts:
            _hd = await _get_has_3d(
                [k for sp in knowledge_pts for k in (sp.get("knowledge_ids") or [])]
            )
            lines.append(f"## Knowledgepoints ({len(knowledge_pts)})")
            for sp in knowledge_pts:
                kids = sp.get("knowledge_ids") or []
                kid_str = (
                    f"knowledge_id={kids[0]}" if len(kids) == 1
                    else "knowledge_ids=" + ",".join(str(k) for k in kids)
                )
                td = ", 3d=yes" if any(_hd.get(int(k)) for k in kids if k is not None) else ""
                lines.append(
                    f"- {_ahead_glyph(sp)} {sp['name']} (#{sp['id']}, {sp['distance_m']}m, {kid_str}{_gps(sp)}{td})"
                )
            lines.append("")

        if plain_pts:
            lines.append(f"## Screen Points / Media ({len(plain_pts)})")
            for sp in plain_pts:
                lines.append(
                    f"- {_ahead_glyph(sp)} {sp['name']} (#{sp['id']}, {sp['distance_m']}m, type={sp.get('type')}{_gps(sp)})"
                )
            lines.append("")

    return "\n".join(lines)


class ContextAtRequest(BaseModel):
    lat: float
    lon: float
    route_id: Optional[int] = None
    radius_ahead_m: int = 200
    radius_screen_m: int = 100


@router.post("/{track_id}/context-at")
async def get_context_at(
    track_id: int,
    body: ContextAtRequest,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """
    Pre-digested track context at a GPS position, for server-side prompt injection.

    The guide backend calls this before each GPS update and embeds the result as a
    TRACK_CONTEXT block in the bot prompt, so the model only narrates and never has
    to call a tool itself. Thin adapter over get_pois_near (reuses its snap + route
    + POI + dimension + story logic) reshaped into a stable contract:

    {
      track_id, track_name, route_id, route_name,
      snap: {lat, lon, distance_to_path_m, progress_km, remaining_km, on_track} | null,
      dimensions: [...],
      pois_ahead: [{id, name, lat, lon, dimension, knowledge_ids, has_3d_model,
                    distance_along_route_m, distance_euclidean_m, approaching, at_poi}],  # nearest-first
      screen_points_in_view: [ ...same shape... ],  # visual markers within radius_screen_m
      story_scene_at_position: {story, scene, character, text} | null
    }

    Direction is derived from the route polyline order (start -> end), not from
    user movement history.
    """
    radius = max(body.radius_ahead_m, body.radius_screen_m)
    data = await get_pois_near(
        track_id=track_id, lat=body.lat, lng=body.lon,
        radius_m=radius, limit=25, route_id=body.route_id,
        direction=None, ahead_only=False, include_text=True,
        db=db, current_user=current_user,
    )

    snap = data.get("snap")
    ri = data.get("route_intelligence")
    user_along = snap.get("along_meters") if snap else None

    snap_out = None
    if snap:
        snap_out = {
            "lat": snap.get("snapped_lat"),
            "lon": snap.get("snapped_lng"),
            "distance_to_path_m": snap.get("lateral_offset_m"),
            "progress_km": round((user_along or 0) / 1000, 3),
            "remaining_km": round(ri["remaining_meters"] / 1000, 3) if ri and ri.get("remaining_meters") is not None else None,
            "on_track": snap.get("on_track", False),
        }

    def _shape(p):
        along = p.get("along_meters")
        knowledge = p.get("knowledge") or {}
        # main asset resolved url (host-correct), else first asset
        assets = p.get("assets") or []
        main = next((a for a in assets if a.get("role") == "main"), assets[0] if assets else None)
        shaped = {
            "id": p["id"],
            "name": p["name"],
            # Verified GPS position of the POI/screen_point. Without this the guide
            # bot has no authoritative topic coordinates and may hallucinate them —
            # it must use these (or null), never approximate from the user position.
            "lat": p.get("lat"),
            "lon": p.get("lng"),
            "dimension": p.get("dimension"),
            "knowledge_ids": p.get("knowledge_ids") or [],
            "distance_along_route_m": round(along - user_along, 1) if (along is not None and user_along is not None) else None,
            "distance_euclidean_m": p.get("distance_m"),
            "approaching": knowledge.get("approaching"),
            "at_poi": knowledge.get("at_poi"),
            "description": p.get("description"),
            "assets": assets,
            "file_url": main.get("file_url") if main else None,
            "thumbnail_url": main.get("thumbnail_url") if main else None,
            "audio_url": p.get("audio_url"),
        }
        if p.get("settings"):
            shaped["settings"] = p["settings"]
        if p.get("video_url"):
            shaped["video_url"] = p["video_url"]
            if p.get("video_poster_url"):
                shaped["video_poster_url"] = p["video_poster_url"]
            if p.get("video_hls_url"):
                shaped["video_hls_url"] = p["video_hls_url"]
        return shaped

    pois_ahead = [
        _shape(p) for p in data.get("pois_ahead", [])
        if p.get("distance_m") is None or p["distance_m"] <= body.radius_ahead_m
    ]
    screen_points_in_view = [
        _shape(p) for p in data.get("screen_points", {}).get("points", [])
        if p.get("distance_m") is None or p["distance_m"] <= body.radius_screen_m
    ]

    # has_3d per entry (true if a linked knowledge item carries a GLB) — one bulk
    # lookup, shared TTL cache. Lets the bot favour 3D-capable POIs without N calls.
    _hd = await _get_has_3d(
        [k for e in (pois_ahead + screen_points_in_view) for k in (e.get("knowledge_ids") or [])]
    )
    for e in (pois_ahead + screen_points_in_view):
        e["has_3d_model"] = any(_hd.get(int(k)) for k in (e.get("knowledge_ids") or []) if k is not None)

    return {
        "track_id": track_id,
        "track_name": data.get("track_name"),
        "route_id": (ri.get("route_id") if ri else body.route_id),
        "route_name": ri.get("route_name") if ri else None,
        "snap": snap_out,
        "dimensions": data.get("track_dimensions", []),
        "pois_ahead": pois_ahead,
        "screen_points_in_view": screen_points_in_view,
        "story_scene_at_position": data.get("story_scene_at_position"),
    }


@router.get("/{track_id}/segments-pretty")
async def get_all_segments_pretty(
    track_id: int,
    route_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Human-readable list of all segments for a track.

    Optional filter by route_id.
    Returns: id, name, description, start_km, end_km, length_km, route assignment.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Get all routes for distance calculations
    routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).all())

    # Build polylines per route
    route_polylines = {}
    route_names = {}
    for route in routes:
        gps_points = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.route_id == route.id,
            Waypoint.waypoint_type == "gps_track"
        ).order_by(Waypoint.recorded_at.asc()).all()
        route_polylines[route.id] = [(p.latitude, p.longitude) for p in gps_points]
        route_names[route.id] = route.name

    # Get all segment marker waypoints
    all_waypoints = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type != "gps_track",
        Waypoint.archived.isnot(True),
    ).all()

    # Group segment markers by name and route
    segments_data = {}  # key: (route_id, segment_name)

    for wp in all_waypoints:
        meta = wp.metadata_json or {}
        seg_info = meta.get("segment")

        if not seg_info:
            continue

        seg_name = seg_info.get("name", "Unnamed")
        role = seg_info.get("role")

        if not role:
            continue

        # Find which route this segment belongs to
        assigned_route_id = None
        for r_id, polyline in route_polylines.items():
            if len(polyline) >= 2 and _waypoint_belongs_to_route(wp, r_id, track_id, db, track):
                assigned_route_id = r_id
                break

        # Filter by route if specified
        if route_id is not None and assigned_route_id != route_id:
            continue

        key = (assigned_route_id, seg_name)
        if key not in segments_data:
            segments_data[key] = {
                "route_id": assigned_route_id,
                "route_name": route_names.get(assigned_route_id),
                "name": seg_name,
                "description": seg_info.get("description"),
                "start_id": None,
                "end_id": None,
                "start_km": None,
                "end_km": None
            }

        # Calculate km position
        km_position = 0.0
        if assigned_route_id and assigned_route_id in route_polylines:
            polyline = route_polylines[assigned_route_id]
            if len(polyline) >= 2:
                _, along_meters, _, _ = _closest_point_on_polyline(polyline, wp.latitude, wp.longitude)
                km_position = along_meters / 1000

        if role == "start":
            segments_data[key]["start_id"] = wp.id
            segments_data[key]["start_km"] = round(km_position, 2)
        elif role == "end":
            segments_data[key]["end_id"] = wp.id
            segments_data[key]["end_km"] = round(km_position, 2)

    # Build final segments list
    segments = []
    for key, data in segments_data.items():
        start_km = data["start_km"] or 0
        end_km = data["end_km"] or 0
        segments.append({
            "id": data["start_id"] or data["end_id"],
            "name": data["name"],
            "description": data["description"],
            "start_km": start_km,
            "end_km": end_km,
            "length_km": round(abs(end_km - start_km), 2),
            "route_id": data["route_id"],
            "route_name": data["route_name"],
            "complete": data["start_id"] is not None and data["end_id"] is not None
        })

    # Sort by route, then by start_km
    segments.sort(key=lambda x: (x["route_id"] or 0, x["start_km"]))

    return {
        "track_id": track_id,
        "track_name": track.name,
        "total_segments": len(segments),
        "segments": segments
    }


@router.get("/{track_id}/routes-ids")
async def get_route_ids(
    track_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Get list of route IDs for a track.

    Simple endpoint that returns just the route IDs - useful for iteration.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).order_by(TrackRouteModel.id.asc()).all())

    return {
        "track_id": track_id,
        "route_ids": [r.id for r in routes]
    }


@router.get("/{track_id}/pretty")
async def get_track_pretty(
    track_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Human-readable track overview.

    Returns a clean summary of all routes with their total length,
    POI count, and segment count - without coordinates or technical IDs.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    routes = guide_routes(db.query(TrackRouteModel).filter(TrackRouteModel.track_id == track_id).order_by(TrackRouteModel.id.asc()).all())

    pretty_routes = []

    for route in routes:
        # Calculate total distance
        gps_points = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.route_id == route.id,
            Waypoint.waypoint_type == "gps_track"
        ).order_by(Waypoint.recorded_at.asc()).all()

        total_distance = 0.0
        for i in range(1, len(gps_points)):
            total_distance += _haversine(
                gps_points[i-1].latitude, gps_points[i-1].longitude,
                gps_points[i].latitude, gps_points[i].longitude
            )

        # Count POIs (non-GPS, non-segment waypoints)
        all_waypoints = db.query(Waypoint).filter(
            Waypoint.track_id == track_id,
            Waypoint.waypoint_type != "gps_track"
        ).all()

        poi_count = 0
        segment_names = set()

        for wp in all_waypoints:
            if _waypoint_belongs_to_route(wp, route.id, track_id, db, track):
                meta = wp.metadata_json or {}
                if meta.get("segment"):
                    seg_name = meta.get("segment", {}).get("name")
                    if seg_name:
                        segment_names.add(seg_name)
                else:
                    poi_count += 1

        pretty_routes.append(PrettyRoute(
            id=route.id,
            name=route.name,
            description=route.description,
            color=route.color,
            total_km=round(total_distance / 1000, 2),
            poi_count=poi_count,
            segment_count=len(segment_names)
        ))

    return PrettyTrackOverview(
        track_id=track.id,
        track_name=track.name,
        track_description=track.description,
        routes=pretty_routes
    )


@router.get("/{track_id}/routes/{route_id}/pretty")
async def get_route_pretty(
    track_id: int,
    route_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Human-readable route detail.

    Returns:
    - Route info with total length in km
    - POIs with name, description, type, and position (km)
    - Segments with name, description, start/end km, and length

    No coordinates, no technical metadata - just the essentials.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    route = db.query(TrackRouteModel).filter(
        TrackRouteModel.id == route_id,
        TrackRouteModel.track_id == track_id
    ).first()
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")

    rev = track_rev(db, track_id)
    cache_key = ("pretty", track_id, route_id)
    hit = _ROUTE_VIEW_CACHE.get(rev, cache_key)
    if hit is not MISS:
        return Response(content=hit, media_type="application/json")

    # Get GPS points for distance calculations
    gps_points = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.route_id == route_id,
        Waypoint.waypoint_type == "gps_track"
    ).order_by(Waypoint.recorded_at.asc()).all()

    # Build polyline for snap calculations
    polyline = [(p.latitude, p.longitude) for p in gps_points]

    # Calculate total distance
    total_distance = 0.0
    for i in range(1, len(gps_points)):
        total_distance += _haversine(
            gps_points[i-1].latitude, gps_points[i-1].longitude,
            gps_points[i].latitude, gps_points[i].longitude
        )

    # Get all non-GPS waypoints
    all_waypoints = db.query(Waypoint).filter(
        Waypoint.track_id == track_id,
        Waypoint.waypoint_type != "gps_track",
        Waypoint.archived.isnot(True),
    ).all()

    pretty_pois = []
    segments_by_name = {}

    for wp in all_waypoints:
        if not _waypoint_belongs_to_route(wp, route_id, track_id, db, track):
            continue

        meta = wp.metadata_json or {}

        # Calculate position along route
        along_meters = 0.0
        if len(polyline) >= 2:
            _, along_meters, _, _ = _closest_point_on_polyline(polyline, wp.latitude, wp.longitude)

        if meta.get("segment"):
            # Segment marker
            seg_info = meta.get("segment", {})
            seg_name = seg_info.get("name", "Unnamed")
            role = seg_info.get("role")

            if seg_name not in segments_by_name:
                segments_by_name[seg_name] = {"id": wp.id, "name": seg_name, "description": seg_info.get("description")}

            if role == "start":
                segments_by_name[seg_name]["start_km"] = along_meters / 1000
                segments_by_name[seg_name]["start_id"] = wp.id
            elif role == "end":
                segments_by_name[seg_name]["end_km"] = along_meters / 1000
                segments_by_name[seg_name]["end_id"] = wp.id
        else:
            # Regular POI
            poi_name = meta.get("title") or wp.user_description or f"POI {wp.id}"
            pretty_pois.append(PrettyPOI(
                id=wp.id,
                name=poi_name[:50] if poi_name else None,
                description=wp.user_description[:200] if wp.user_description else None,
                type=wp.waypoint_type,
                km=round(along_meters / 1000, 2)
            ))

    # Sort POIs by km
    pretty_pois.sort(key=lambda x: x.km)

    # Build segments list
    pretty_segments = []
    for seg_name, seg_data in segments_by_name.items():
        start_km = seg_data.get("start_km", 0)
        end_km = seg_data.get("end_km", 0)
        pretty_segments.append(PrettySegment(
            id=seg_data.get("start_id", 0),
            name=seg_name,
            description=seg_data.get("description"),
            start_km=round(start_km, 2),
            end_km=round(end_km, 2),
            length_km=round(abs(end_km - start_km), 2)
        ))

    # Sort segments by start_km
    pretty_segments.sort(key=lambda x: x.start_km)

    return _cache_view(rev, cache_key, PrettyRouteDetail(
        route_id=route.id,
        route_name=route.name,
        route_description=route.description,
        total_km=round(total_distance / 1000, 2),
        pois=pretty_pois,
        segments=pretty_segments
    ))


class NarrativeCaptureRequest(BaseModel):
    element_id: str  # Expects "wp_123" or just "123"
    text: str
    overwrite: bool = True

@router.post("/{track_id}/narratives/capture")
async def capture_narrative(
    track_id: int,
    body: NarrativeCaptureRequest,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """
    Capture generated narrative from App Simulation and save to Waypoint.
    
    This enables 'Recorder Mode': App generates text -> Server saves it -> Dashboard shows it.
    """
    # Check track permissions
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if track.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Access denied")

    # Parse ID (strip "wp_" prefix if present)
    # Also handle pure segment IDs if possible, but for now rely on Waypoint IDs
    wp_id_str = body.element_id.replace("wp_", "")
    
    # Safety check: ensure it's a number
    if not wp_id_str.isdigit():
        raise HTTPException(status_code=400, detail=f"Invalid element_id format: {body.element_id}. Expected numeric ID or 'wp_ID'.")
    
    waypoint_id = int(wp_id_str)

    # Find Waypoint (POI or Segment Marker)
    waypoint = db.query(Waypoint).filter(
        Waypoint.id == waypoint_id,
        Waypoint.track_id == track_id
    ).first()

    if not waypoint:
        raise HTTPException(status_code=404, detail=f"Waypoint {waypoint_id} not found in track {track_id}")

    # Update description
    if body.overwrite or not waypoint.user_description:
        waypoint.user_description = body.text
        db.commit()
        return {"success": True, "id": waypoint.id, "updated": True, "text_preview": body.text[:50]}
    
    return {"success": True, "id": waypoint.id, "updated": False, "reason": "overwrite_disabled"}


# ── Knowledge linkage (waypoint ↔ knowledge object) ───────────────────────────
# A waypoint (typically a screen_point photo/video) can be linked to a Knowledge
# object (e.g. a Flora/Fauna species steckbrief) via its knowledge_id, stored in
# waypoint.metadata_json["knowledge_id"]. This is the REVERSE direction of the
# geo-lookup Knowledge offers (pos+radius → species): here we answer
# "give me all screen_points that show knowledge object X". Independent of and
# complementary to Knowledge's own /knowledge/near endpoint.

class KnowledgeLinkBatch(BaseModel):
    # { "<waypoint_id>": <value>, ... } where value is:
    #   - an int           → single knowledge link
    #   - a list of ints   → multiple knowledge links (1:n, e.g. an info board)
    #   - null / []        → clear all links
    links: dict
    # Optional new titles, { "<waypoint_id>": "<title>" }. Only for waypoints
    # that are also in `links` (linking a species names its pin, #6478).
    titles: Dict[str, str] = {}

    @model_validator(mode="after")
    def _titles_only_for_links(self):
        extra = sorted(set(self.titles) - {str(k) for k in self.links})
        if extra:
            raise ValueError(f"titles without links entry: {extra}")
        return self


def _normalize_kids(value) -> list:
    """Coerce a link value (int | list | null) into a clean list of int ids."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
    else:
        seq = [value]
    out = []
    for v in seq:
        if v is None:
            continue
        try:
            iv = int(v)
        except (ValueError, TypeError):
            continue
        if iv not in out:
            out.append(iv)
    return out


def _apply_knowledge_ids(meta: dict, kids: list) -> None:
    """Write canonical knowledge_ids[] plus mirrored scalar knowledge_id (first,
    backward-compatible for readers that only know the scalar). Empty clears both."""
    if kids:
        meta["knowledge_ids"] = kids
        meta["knowledge_id"] = kids[0]
    else:
        meta.pop("knowledge_ids", None)
        meta.pop("knowledge_id", None)


@router.put("/{track_id}/waypoints/knowledge-links")
async def set_waypoint_knowledge_links(
    track_id: int,
    body: KnowledgeLinkBatch,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """
    Batch-set knowledge links on waypoints of a track.

    A waypoint may link to one OR several knowledge objects (1:n — e.g. an info
    board showing 3 animals). Canonical storage: metadata_json.knowledge_ids[]
    (list); metadata_json.knowledge_id mirrors the first entry for backward compat.

    Body: {"links": {"24977": 285, "24988": [83, 267], "24990": null}}
      int → single link · list → multiple links · null/[] → clear.
    Optional `titles` sets metadata_json.title of waypoints named in `links`.
    Only the track creator may modify, or a service with
    `artrack:knowledge-links:write:track:<id>` (#6478).
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if is_service_user(current_user):
        require_service_permission(current_user, knowledge_links_write_permission(track_id))
    elif track.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Only track creator can set knowledge links")

    from sqlalchemy.orm.attributes import flag_modified
    updated, skipped = [], []
    for wp_id_str, value in body.links.items():
        try:
            wp = db.query(Waypoint).filter(
                Waypoint.id == int(wp_id_str), Waypoint.track_id == track_id
            ).first()
        except (ValueError, TypeError):
            wp = None
        if not wp:
            skipped.append({"id": wp_id_str, "reason": "not_found"})
            continue
        meta = dict(wp.metadata_json or {})
        _apply_knowledge_ids(meta, _normalize_kids(value))
        if str(wp_id_str) in body.titles:
            meta["title"] = body.titles[str(wp_id_str)]
        wp.metadata_json = meta
        flag_modified(wp, "metadata_json")
        updated.append(int(wp_id_str))
    if updated:
        db.commit()
    return {"track_id": track_id, "updated": updated, "skipped": skipped}


def _knowledge_ids_of(meta: dict) -> list:
    kids = meta.get("knowledge_ids")
    if isinstance(kids, list):
        return kids
    return [meta["knowledge_id"]] if meta.get("knowledge_id") is not None else []


def _by_knowledge_item(w, meta: dict, knowledge_id: int, primary_only: bool):
    """One waypoint row for the by-knowledge index, or None when filtered out."""
    # Sighting cluster role for this species (set by the recluster pass).
    # Unclustered (no entry) defaults to primary so existing data is never hidden.
    _kc = (meta.get("knowledge_clusters") or {}).get(str(knowledge_id)) or {}
    is_primary = bool(_kc.get("is_primary", True))
    if primary_only and not is_primary:
        return None
    return {
        "id": w.id,
        "track_id": w.track_id,
        "lat": w.latitude,
        "lng": w.longitude,
        "waypoint_type": w.waypoint_type,
        "title": meta.get("title"),
        "knowledge_ids": _knowledge_ids_of(meta),
        "is_primary": is_primary,
        "cluster_id": _kc.get("cluster_id"),
        "assets": [enrich_asset(a) for a in (meta.get("assets") or []) if isinstance(a, dict)],
        "source_collection": meta.get("source_collection"),
        # Explicit, so a consumer that opts into archived rows can still tell
        # the two apart instead of inferring it from their absence.
        "archived": bool(getattr(w, "archived", False)),
    }


def _linked_knowledge_keys(meta: dict) -> set:
    """String ids a waypoint is linked to: knowledge_ids[] plus the legacy scalar."""
    ids = meta.get("knowledge_ids")
    keys = {str(x) for x in ids} if isinstance(ids, list) else set()
    if meta.get("knowledge_id") is not None:
        keys.add(str(meta["knowledge_id"]))
    return keys


def _by_knowledge_query(db: Session, track_id: Optional[int], include_archived: bool):
    q = db.query(Waypoint)
    if track_id is not None:
        q = q.filter(Waypoint.track_id == track_id)
    if not include_archived:
        q = q.filter(Waypoint.archived == False)  # noqa: E712
    return q


# knowledge key -> [(waypoint, meta)] per (track, include_archived), valid for
# one track revision. The app resolves every species pin separately (~27k
# calls in the audit window, each scanning ~2,500 waypoints with JSON, 270 ms);
# with the index a call is a dict lookup.
_BY_KNOWLEDGE_INDEX = TrackCache("by_knowledge_index", max_entries=64)


def _by_knowledge_index(db: Session, track_id: int, include_archived: bool) -> dict:
    def build():
        index: dict = {}
        for w in _by_knowledge_query(db, track_id, include_archived).order_by(Waypoint.id).all():
            meta = w.metadata_json or {}
            keys = _linked_knowledge_keys(meta)
            if not keys:
                continue
            # Detach a plain snapshot: ORM rows must not outlive their session.
            row = _WpRow(w.id, w.track_id, w.latitude, w.longitude, w.waypoint_type,
                         bool(getattr(w, "archived", False)))
            for k in keys:
                index.setdefault(k, []).append((row, meta))
        return index
    return _BY_KNOWLEDGE_INDEX.get_or_build(track_rev(db, track_id), (track_id, include_archived), build)


class _WpRow:
    __slots__ = ("id", "track_id", "latitude", "longitude", "waypoint_type", "archived")

    def __init__(self, id, track_id, latitude, longitude, waypoint_type, archived):
        self.id, self.track_id, self.latitude, self.longitude = id, track_id, latitude, longitude
        self.waypoint_type, self.archived = waypoint_type, archived


def _by_knowledge_candidates(db: Session, track_id: Optional[int], include_archived: bool, keys) -> dict:
    """{key: [(waypoint, meta)]} for the wanted keys, in waypoint-id order."""
    if track_id is not None:
        index = _by_knowledge_index(db, track_id, include_archived)
        return {k: index.get(k, []) for k in keys}
    # All tracks: rare, not cached.
    out = {k: [] for k in keys}
    for w in _by_knowledge_query(db, None, include_archived).order_by(Waypoint.id).all():
        meta = w.metadata_json or {}
        for k in _linked_knowledge_keys(meta) & set(keys):
            out[k].append((w, meta))
    return out


@router.get("/waypoints/by-knowledge")
def get_waypoints_by_knowledge_batch(
    ids: str,
    track_id: Optional[int] = None,
    primary_only: bool = False,
    include_archived: bool = False,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """
    Batch form of /waypoints/by-knowledge/{knowledge_id}: `ids=12,34,56`
    (max 500). One scan of the track instead of one per id — clients that
    resolved each species separately fired ~20 parallel full-track scans and
    exhausted the DB pool (2026-10-22).

    Returns: {primary_only, include_archived, results: {"<id>": {knowledge_id,
              count, waypoints: [...]}}} — every requested id is present,
              unknown ids with count 0.
    """
    wanted = []
    for part in ids.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise HTTPException(status_code=400, detail=f"ids: '{part}' ist keine Zahl")
        if part not in wanted:
            wanted.append(part)
    if not wanted:
        raise HTTPException(status_code=400, detail="ids fehlt")
    if len(wanted) > 500:
        raise HTTPException(status_code=400, detail="ids: hoechstens 500")
    results = {k: [] for k in wanted}
    for k, rows in _readable_by_knowledge(db, current_user, track_id, include_archived, wanted).items():
        for w, meta in rows:
            item = _by_knowledge_item(w, meta, int(k), primary_only)
            if item is not None:
                results[k].append(item)
    return {
        "primary_only": primary_only,
        "include_archived": include_archived,
        "results": {k: {"knowledge_id": int(k), "count": len(v), "waypoints": v} for k, v in results.items()},
    }


def _require_by_knowledge_access(db: Session, user, track_id: Optional[int]) -> None:
    """Read access to the named track (#6479). A service must name one (#6478)."""
    if is_service_user(user):
        if track_id is None:
            raise HTTPException(status_code=403, detail="Service token needs track_id here")
        require_service_permission(user, waypoints_read_permission(track_id))
        return
    if track_id is None:
        return  # all tracks: _readable_rows drops what the caller may not read
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    if not can_read_track(track, user):
        raise HTTPException(status_code=403, detail="Access denied")


def _readable_by_knowledge(db: Session, user, track_id: Optional[int], include_archived: bool, keys) -> dict:
    """{key: [(waypoint, meta)]}, limited to tracks the caller may read."""
    _require_by_knowledge_access(db, user, track_id)
    found = _by_knowledge_candidates(db, track_id, include_archived, keys)
    if track_id is not None:
        return found
    ids = {w.track_id for rows in found.values() for w, _ in rows}
    readable = {t.id for t in db.query(Track).filter(Track.id.in_(ids)).all() if can_read_track(t, user)}
    return {k: [(w, m) for w, m in rows if w.track_id in readable] for k, rows in found.items()}


@router.get("/waypoints/by-knowledge/{knowledge_id}")
def get_waypoints_by_knowledge(
    knowledge_id: int,
    track_id: Optional[int] = None,
    primary_only: bool = False,
    include_archived: bool = False,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """
    Return all waypoints (screen_points/POIs) linked to a given knowledge_id —
    i.e. every place where this knowledge object (e.g. a species) is shown.
    Reverse of Knowledge's geo-lookup. Optionally constrain to one track.
    For several ids use GET /waypoints/by-knowledge?ids=… (one scan).

    Archived waypoints are hidden by default (`include_archived=true` to see
    them), consistent with every other read path. Without this the index kept
    handing out pins the map had already dropped — species markers reappeared
    as ghosts after their waypoint was archived (Tschepp field report,
    2026-08-10). A reverse index that outlives its source is worse than no
    index: consumers cannot tell a stale hit from a live one.

    Returns: {knowledge_id, count, waypoints: [{id, track_id, lat, lng,
              waypoint_type, title, assets, source_collection, archived}]}
    """
    # Match against the canonical knowledge_ids[] list AND the legacy scalar
    # knowledge_id (1:1 records). Done in Python for robustness across backends
    # and JSON shapes (list-contains is awkward/non-portable in json_extract).
    key = str(knowledge_id)
    out = []
    for w, meta in _readable_by_knowledge(db, current_user, track_id, include_archived, [key])[key]:
        item = _by_knowledge_item(w, meta, knowledge_id, primary_only)
        if item is not None:
            out.append(item)
    return {
        "knowledge_id": knowledge_id,
        "count": len(out),
        "primary_only": primary_only,
        "include_archived": include_archived,
        "waypoints": out,
    }
