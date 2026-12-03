"""
Content API Client for ARTrack Knowledge Storage.

Handles CRUD operations for artrack_narration posts in the Content API.
Each track's knowledge (narratives) is stored as a single JSON post.
"""

import httpx
import json
import logging
from typing import Optional, Dict, Any, List

from .config import settings

logger = logging.getLogger(__name__)


class NarrationVersionConflict(Exception):
    """The narration post moved between our read and our write.

    Raised instead of letting the write win. The cue endpoints turn this
    into a 409 so the caller re-reads and retries — a silent overwrite
    would drop the other writer's cue while returning 200, i.e. paid
    audio lost without a trace (Tschepp/Knowledge issue #1584).
    """

    def __init__(self, post_id: int, expected: int, current: int):
        self.post_id = post_id
        self.expected = expected
        self.current = current
        super().__init__(
            f"narration post {post_id} moved: read version {expected}, "
            f"store is at {current}"
        )

CONTENT_API_BASE = settings.CONTENT_API_BASE
DOC_TYPE = "audio_guide"
AUTHOR_ID = "artrack-system"
AUTHOR_NAME = "ARTrack Knowledge System"
PARTNER_ID = "artrack"

# content-api requires auth on writes (Bearer JWT or X-API-KEY). We send the shared
# internal API key (same one used for ai-api). Set on the httpx.Client so it rides on
# every request (list/detail GETs + create/update/delete). Without this, all narration
# saves 401 silently → "Failed to persist".
_AUTH_HEADERS = {"X-API-KEY": settings.CONTENT_API_KEY}

# Read vs write timeouts, deliberately different.
#
# READ: a healthy resolve takes ~14 ms. The old blanket 15 s meant that when
# content-api was unreachable, EVERY guide request hung for 15 s before failing
# — in the field that is an audio guide "loading" for a quarter minute instead
# of saying it cannot. 3 s is still ~200x the normal call and fails fast enough
# to be honest with the user. (Tscheppaschlucht incident 2026-08-11: DNS moved
# content-api.arkturian.com onto arkserver, which cannot reach its own public IP
# via NAT hairpin → every read ran into the full timeout.)
#
# WRITE: unchanged at 15 s. Aborting a half-sent narration save is worse than
# waiting for it — the read path is what users wait on, not the save.
_READ_TIMEOUT = 3.0
_WRITE_TIMEOUT = 15.0


def _slug_for_track(track_id: int) -> str:
    """Deterministic slug for a track's narration post."""
    return f"artrack-narration-{track_id}"


def get_narration_post(track_id: int) -> Optional[Dict[str, Any]]:
    """
    Fetch the narration post for a track from content-api.

    Returns the full post dict, or None if not found.
    """
    slug = _slug_for_track(track_id)
    try:
        with httpx.Client(timeout=_READ_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
            # Try to find by slug via posts list endpoint
            resp = client.get(
                f"{CONTENT_API_BASE}/api/v1/posts/",
                params={"doc_type": DOC_TYPE, "partner_id": PARTNER_ID, "limit": 100}
            )
            if resp.status_code != 200:
                logger.warning(f"Content API list failed: {resp.status_code}")
                return None

            data = resp.json()
            posts = data.get("posts", [])

            # Find this track's CANONICAL narration post by slug ONLY.
            # The old metadata_json.track_id fallback caused a collision once per-language
            # sibling posts (translations, other personas) were introduced: those carry the
            # SAME metadata_json.track_id but a DIFFERENT slug, so a track_id-match would
            # return an arbitrary translation instead of the canonical source. Slug-exact is
            # the stable identity — only the canonical source has slug artrack-narration-{id};
            # the per-(persona,lang) variants are resolved via the Content resolver, not here.
            for post in posts:
                if post.get("slug") == slug:
                    # Fetch full details
                    detail_resp = client.get(f"{CONTENT_API_BASE}/api/v1/posts/{post['id']}/")
                    if detail_resp.status_code == 200:
                        return detail_resp.json()
                    return post

    except httpx.RequestError as e:
        logger.error(f"Content API request failed: {e}")

    return None


def get_narration_knowledge(track_id: int) -> Optional[Dict[str, Any]]:
    """
    Fetch and parse the knowledge JSON for a track.

    Returns the parsed knowledge dict, or None if not found.
    """
    post = get_narration_post(track_id)
    if not post:
        return None

    content = post.get("content")
    if not content:
        return None

    try:
        return json.loads(content) if isinstance(content, str) else content
    except (json.JSONDecodeError, TypeError):
        logger.warning(f"Failed to parse narration content for track {track_id}")
        return None


def get_post_content_and_version(post_id: int):
    """Read one post's knowledge JSON together with its version.

    Both in a single GET on purpose: a version fetched separately from the
    content is already stale by the time it is used, which would defeat the
    optimistic guard it exists for.

    Returns (knowledge_dict, version) or (None, None).
    """
    try:
        with httpx.Client(timeout=_READ_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
            resp = client.get(f"{CONTENT_API_BASE}/api/v1/posts/{post_id}/")
            if resp.status_code != 200:
                logger.error(f"Content API post {post_id} read failed: {resp.status_code}")
                return None, None
            post = resp.json()
            content = post.get("content")
            if isinstance(content, str):
                content = json.loads(content)
            if not isinstance(content, dict):
                return None, None
            return content, post.get("version")
    except (httpx.RequestError, json.JSONDecodeError, TypeError) as e:
        logger.error(f"Content API post {post_id} read failed: {e}")
        return None, None


def save_narration_knowledge(
    track_id: int,
    track_name: str,
    knowledge: Dict[str, Any],
    expected_version: Optional[int] = None,
) -> Optional[int]:
    """
    Create or update the narration post for a track.

    Returns the post ID on success, None on failure.
    """
    slug = _slug_for_track(track_id)
    config = knowledge.get("config", {})
    language = config.get("language", "de")

    # Count filled texts for metadata
    routes_count = len(knowledge.get("routes", {}))
    segments_count = len(knowledge.get("segments", {}))
    pois_count = len(knowledge.get("pois", {}))

    post_data = {
        "title": f"Audio Guide: {track_name}",
        "slug": slug,
        "doc_type": DOC_TYPE,
        "content_type": "json",
        "content": json.dumps(knowledge, ensure_ascii=False),
        "status": "published",
        "author_id": AUTHOR_ID,
        "author_name": AUTHOR_NAME,
        "partner_id": PARTNER_ID,
        "metadata_json": {
            "type": DOC_TYPE,
            "track_id": track_id,
            "track_name": track_name,
            "language": language,
            "routes_count": routes_count,
            "segments_count": segments_count,
            "pois_count": pois_count,
        }
    }

    try:
        existing = get_narration_post(track_id)
        if existing:
            # Merge over the existing metadata instead of replacing it — the post
            # may carry fields owned by others (e.g. persona_id set by the doc
            # author; the resolver's exact-match and honesty semantics depend on
            # it). Clobbering it silently degrades those posts to fallback-only.
            merged_meta = dict(existing.get("metadata_json") or {})
            merged_meta.update(post_data["metadata_json"])
            post_data["metadata_json"] = merged_meta

        with httpx.Client(timeout=_WRITE_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
            if existing:
                # Update existing post
                post_id = existing["id"]
                if expected_version is not None:
                    post_data["expected_version"] = expected_version
                resp = client.put(
                    f"{CONTENT_API_BASE}/api/v1/posts/{post_id}/",
                    json=post_data
                )
                if resp.status_code == 409:
                    try:
                        det = (resp.json() or {}).get("detail") or {}
                        current = det.get("current_version")
                    except Exception:
                        current = None
                    raise NarrationVersionConflict(post_id, expected_version, current)
                if resp.status_code == 200:
                    logger.info(f"Updated narration post {post_id} for track {track_id}")
                    return post_id
                else:
                    logger.error(f"Content API update failed: {resp.status_code} {resp.text}")
                    return None
            else:
                # Create new post
                resp = client.post(
                    f"{CONTENT_API_BASE}/api/v1/posts/",
                    json=post_data
                )
                if resp.status_code in (200, 201):
                    result = resp.json()
                    post_id = result.get("id")
                    logger.info(f"Created narration post {post_id} for track {track_id}")
                    return post_id
                else:
                    logger.error(f"Content API create failed: {resp.status_code} {resp.text}")
                    return None

    except httpx.RequestError as e:
        logger.error(f"Content API request failed: {e}")
        return None


def save_knowledge_to_post(post_id: int, knowledge: Dict[str, Any],
                           expected_version: Optional[int] = None) -> Optional[int]:
    """Write a knowledge doc back into ONE specific narration post.

    Companion to ``save_narration_knowledge``, which can only ever address the
    canonical German post (it resolves by slug ``artrack-narration-{track_id}``).
    The persona×language variants have their own posts, so writing a translated
    cue set needs the post id — resolved beforehand via ``resolve_narration``.

    Only ``content`` is sent. metadata_json is deliberately NOT touched here:
    the variant posts carry ``persona_id``/``language`` that the content-api
    resolver keys its exact-match on, and those belong to the doc author, not
    to us. Writing cues must not be able to degrade a cell to fallback-only.

    Returns post_id on success, None on failure.
    """
    try:
        with httpx.Client(timeout=_WRITE_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
            payload: Dict[str, Any] = {"content": json.dumps(knowledge, ensure_ascii=False)}
            if expected_version is not None:
                payload["expected_version"] = expected_version
            resp = client.patch(
                f"{CONTENT_API_BASE}/api/v1/posts/{post_id}/",
                json=payload,
            )
            if resp.status_code == 409:
                # content-api answers a stale write with version_conflict and
                # hands back the current version — surface it, never retry blind.
                try:
                    det = (resp.json() or {}).get("detail") or {}
                    current = det.get("current_version")
                except Exception:
                    current = None
                raise NarrationVersionConflict(post_id, expected_version, current)
            if resp.status_code in (200, 204):
                logger.info(f"Updated narration variant post {post_id}")
                return post_id
            logger.error(
                f"Content API variant update failed: {resp.status_code} {resp.text[:300]}"
            )
            return None
    except httpx.RequestError as e:
        logger.error(f"Content API variant request failed: {e}")
        return None


def resolve_narration(
    track_id: int,
    persona: Optional[str] = None,
    lang: Optional[str] = None,
    include_content: bool = True,
) -> Optional[Dict[str, Any]]:
    """Resolve the (persona, lang) narration cell via the content-api resolver.

    Content owns the persona×language post matrix AND the fallback cascade
    ((p,l)→(p,de)→(dr_tschauko,l)→(dr_tschauko,de), flagged via
    ``fallback_applied``) — we deliberately do NOT reimplement that here so the
    semantics can't drift between consumers. With include_content=True the
    resolver returns the post's JSON content in the same call (no second fetch).

    Returns the resolver response dict, ``{"error": 404, "detail": ...}`` when
    the cell (incl. all fallbacks) doesn't exist, or None if the resolver is
    unreachable.
    """
    params: Dict[str, Any] = {"track_id": track_id}
    if persona:
        params["persona"] = persona
    if lang:
        params["lang"] = lang
    if include_content:
        params["include_content"] = "true"
    try:
        with httpx.Client(timeout=_READ_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
            resp = client.get(f"{CONTENT_API_BASE}/api/v1/narrations", params=params)
            if resp.status_code == 404:
                try:
                    detail = resp.json().get("detail")
                except Exception:
                    detail = None
                return {"error": 404, "detail": detail}
            if resp.status_code != 200:
                logger.error(f"Narration resolver failed: {resp.status_code} {resp.text[:200]}")
                return None
            return resp.json()
    except httpx.RequestError as e:
        logger.error(f"Narration resolver request failed: {e}")
        return None


def delete_narration_post(track_id: int) -> bool:
    """
    Delete the narration post for a track.

    Returns True on success, False on failure.
    """
    existing = get_narration_post(track_id)
    if not existing:
        return True  # Nothing to delete

    post_id = existing["id"]
    try:
        with httpx.Client(timeout=_WRITE_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
            resp = client.delete(f"{CONTENT_API_BASE}/api/v1/posts/{post_id}/")
            if resp.status_code in (200, 204):
                logger.info(f"Deleted narration post {post_id} for track {track_id}")
                return True
            else:
                logger.error(f"Content API delete failed: {resp.status_code}")
                return False
    except httpx.RequestError as e:
        logger.error(f"Content API request failed: {e}")
        return False


# ── Narration cells of a track: list, read, create, delete (#4888) ─────────
# Used by the track copy service. Each cell is one post addressed by
# (track_id, persona, lang) through the content resolver.

class ContentError(RuntimeError):
    """content-api answered with an error; the message names the call."""


def list_narration_cells(track_id: int) -> List[Dict[str, Any]]:
    """Every exact (persona, lang) cell of a track: [{persona, lang, post_id}].

    [] when the track has no narration at all. Raises ContentError when the
    resolver cannot be asked, so a caller never mistakes an outage for "none".
    """
    with httpx.Client(timeout=_READ_TIMEOUT * 3, follow_redirects=True, headers=_AUTH_HEADERS) as client:
        resp = client.get(f"{CONTENT_API_BASE}/api/v1/narrations/languages", params={"track_id": track_id})
        if resp.status_code == 404:
            return []
        if resp.status_code != 200:
            raise ContentError(f"narrations/languages track {track_id}: HTTP {resp.status_code}")
        cells = []
        for persona, langs in (resp.json().get("per_persona") or {}).items():
            for lang in langs:
                r = client.get(f"{CONTENT_API_BASE}/api/v1/narrations",
                               params={"track_id": track_id, "persona": persona, "lang": lang, "fallback": "false"})
                if r.status_code != 200:
                    raise ContentError(f"narrations {persona}/{lang} track {track_id}: HTTP {r.status_code}")
                data = r.json()
                if data.get("fallback_applied") or not data.get("post_id"):
                    raise ContentError(f"narrations {persona}/{lang} track {track_id}: no exact cell")
                cells.append({"persona": persona, "lang": lang, "post_id": int(data["post_id"])})
        return cells


def get_post(post_id: int) -> Dict[str, Any]:
    """Full post (all fields, content as stored). Raises ContentError."""
    with httpx.Client(timeout=_READ_TIMEOUT * 3, follow_redirects=True, headers=_AUTH_HEADERS) as client:
        resp = client.get(f"{CONTENT_API_BASE}/api/v1/posts/{post_id}/")
    if resp.status_code != 200:
        raise ContentError(f"post {post_id}: HTTP {resp.status_code}")
    return resp.json()


def create_post(post_data: Dict[str, Any]) -> int:
    """Create a post, return its id. Raises ContentError."""
    with httpx.Client(timeout=_WRITE_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
        resp = client.post(f"{CONTENT_API_BASE}/api/v1/posts/", json=post_data)
    if resp.status_code not in (200, 201):
        raise ContentError(f"create post {post_data.get('slug')}: HTTP {resp.status_code} {resp.text[:200]}")
    return int(resp.json()["id"])


def delete_post(post_id: int) -> None:
    """Delete a post. Already gone (404) counts as deleted. Raises ContentError."""
    with httpx.Client(timeout=_WRITE_TIMEOUT, follow_redirects=True, headers=_AUTH_HEADERS) as client:
        resp = client.delete(f"{CONTENT_API_BASE}/api/v1/posts/{post_id}/")
    if resp.status_code not in (200, 204, 404):
        raise ContentError(f"delete post {post_id}: HTTP {resp.status_code}")
