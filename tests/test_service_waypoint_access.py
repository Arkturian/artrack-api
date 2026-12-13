"""Dienst-JWT auf Wegpunkten und Wissens-Verknuepfungen (#6478), ueber HTTP.

Ersetzt wird nur die Signaturpruefung (`service_claims`). Routentor
(SERVICE_ROUTES), Dienst-Nutzer, Rechtepruefung und Handler laufen echt, gegen
eine SQLite im Speicher. Nicht abgedeckt: Signatur und Widerrufsliste von
auth-api.
"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import main
from artrack import auth_oauth
from artrack.database import get_db
from artrack.models import Base, Track, User, Waypoint

READ = "artrack:waypoints:read:track:30"
LINK = "artrack:knowledge-links:write:track:30"
HDR = {"Authorization": "Bearer x.y.z"}


@pytest.fixture
def api(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    s.add(User(id=1, email="eigner@test", display_name="E", password_hash="", api_key="k", device_ids=[]))
    for tid in (30, 59):
        s.add(Track(id=tid, name=f"T{tid}", created_by=1, visibility="public", client_track_id=f"c{tid}"))
    for wid, tid, meta in (
        (100, 30, {"title": "Alt", "knowledge_ids": [7, 8], "knowledge_id": 7, "category": "plant"}),
        (101, 30, {"title": "Leer"}),
        (200, 59, {"title": "Fremd", "knowledge_id": 7}),
    ):
        s.add(Waypoint(id=wid, track_id=tid, created_by=1, latitude=46.5, longitude=14.3,
                       waypoint_type="manual", recorded_at=datetime(2026, 1, 1), accuracy=5.0, client_waypoint_id=f"w{wid}", metadata_json=meta))
    s.commit()
    s.close()

    def _db():
        d = Session()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db

    class Api:
        http = TestClient(main.app, raise_server_exceptions=False)

        def rights(self, *perms):
            monkeypatch.setattr(auth_oauth, "service_claims",
                                lambda token: {"sub": "service:knowledge-api", "permissions": list(perms)})
            return self

        def call(self, method, path, **kw):
            return self.http.request(method, path, headers=HDR, **kw)

        def meta(self, wid):
            d = Session()
            try:
                return dict(d.get(Waypoint, wid).metadata_json)
            finally:
                d.close()

    yield Api()
    main.app.dependency_overrides.clear()


READS = ["/tracks/30/waypoints/detail", "/waypoints/100",
         "/tracks/waypoints/by-knowledge/7?track_id=30", "/tracks/waypoints/by-knowledge?ids=7&track_id=30"]


@pytest.mark.parametrize("path", READS)
def test_lesen_mit_recht(api, path):
    assert api.rights(READ).call("GET", path).status_code == 200


@pytest.mark.parametrize("path", READS)
@pytest.mark.parametrize("perms", [(), (LINK,), ("artrack:waypoints:read:track:59",), ("artrack:waypoints:read:*",)])
def test_lesen_ohne_passendes_recht(api, path, perms):
    r = api.rights(*perms).call("GET", path)
    assert r.status_code == 403
    assert READ in r.json()["detail"]


def test_lesen_nur_im_freigegebenen_track(api):
    api.rights(READ)
    assert api.call("GET", "/tracks/59/waypoints/detail").status_code == 403
    assert api.call("GET", "/waypoints/200").status_code == 403
    assert api.call("GET", "/tracks/waypoints/by-knowledge/7").status_code == 403  # alle Tracks


def test_verknuepfung_loesen_behaelt_den_rest(api):
    r = api.rights(LINK).call("PUT", "/tracks/30/waypoints/knowledge-links", json={"links": {"100": [8]}})
    assert r.status_code == 200 and r.json()["updated"] == [100]
    assert api.meta(100) == {"title": "Alt", "knowledge_ids": [8], "knowledge_id": 8, "category": "plant"}
    api.call("PUT", "/tracks/30/waypoints/knowledge-links", json={"links": {"100": None}})
    assert api.meta(100) == {"title": "Alt", "category": "plant"}


def test_verknuepfen_mit_titel(api):
    r = api.rights(LINK).call("PUT", "/tracks/30/waypoints/knowledge-links",
                              json={"links": {"101": 9}, "titles": {"101": "Enzian"}})
    assert r.status_code == 200
    assert api.meta(101) == {"title": "Enzian", "knowledge_ids": [9], "knowledge_id": 9}


def test_titel_ohne_verknuepfung_abgewiesen(api):
    r = api.rights(LINK).call("PUT", "/tracks/30/waypoints/knowledge-links",
                              json={"links": {"101": 9}, "titles": {"100": "X"}})
    assert r.status_code == 422
    assert api.meta(100)["title"] == "Alt"


def test_schreiben_bleibt_eng(api):
    body = {"links": {"100": None, "200": None}}
    assert api.rights(READ).call("PUT", "/tracks/30/waypoints/knowledge-links", json=body).status_code == 403
    api.rights(READ, LINK)
    assert api.call("PUT", "/tracks/59/waypoints/knowledge-links", json=body).status_code == 403
    r = api.call("PUT", "/tracks/30/waypoints/knowledge-links", json=body)
    assert r.json()["skipped"] == [{"id": "200", "reason": "not_found"}]
    assert api.meta(200)["knowledge_id"] == 7
    # Alles andere am Wegpunkt bleibt fuer Dienste zu
    assert api.call("PUT", "/waypoints/100", json={"title": "X"}).status_code == 403
    assert api.call("DELETE", "/waypoints/100").status_code == 403
    assert api.call("GET", "/tracks/").status_code == 403
