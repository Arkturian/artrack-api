"""Leserouten duerfen private Tracks nicht zeigen (#6479), ueber HTTP mit SQLite."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import main
from artrack.database import get_db
from artrack.models import Base, Track, User, Waypoint


@pytest.fixture
def get():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    for uid, key, trust in ((1, "eigner", "user"), (2, "fremd", "user"), (3, "chef", "admin")):
        s.add(User(id=uid, email=f"{key}@test", display_name=key, password_hash="", api_key=key,
                   trust_level=trust, device_ids=[]))
    for tid, vis in ((30, "public"), (59, "private")):
        s.add(Track(id=tid, name=f"T{tid}", created_by=1, visibility=vis, client_track_id=f"c{tid}",
                    metadata_json={"dimensions": []}))
        s.add(Waypoint(id=tid * 10, track_id=tid, created_by=1, latitude=46.5, longitude=14.3, accuracy=5.0,
                       recorded_at=datetime(2026, 1, 1), waypoint_type="manual", client_waypoint_id=f"w{tid}",
                       metadata_json={"knowledge_id": 7}))
    s.commit()
    s.close()

    def _db():
        d = Session()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    http = TestClient(main.app, raise_server_exceptions=False)
    yield lambda who, path: http.get(path, headers={"X-API-KEY": who})
    main.app.dependency_overrides.clear()


PRIVAT = ["/tracks/waypoints/by-knowledge/7?track_id=59", "/tracks/waypoints/by-knowledge?ids=7&track_id=59",
          "/tracks/59/dimensions", "/tracks/59/knowledge/generate-status?job_id=x"]


@pytest.mark.parametrize("path", PRIVAT)
def test_fremder_sieht_privaten_track_nicht(get, path):
    assert get("fremd", path).status_code == 403


@pytest.mark.parametrize("who", ["eigner", "chef"])
@pytest.mark.parametrize("path", PRIVAT[:3])
def test_berechtigte_lesen_weiter(get, who, path):
    assert get(who, path).status_code == 200


@pytest.mark.parametrize("path", [p.replace("59", "30") for p in PRIVAT[:3]])
def test_oeffentlicher_track_bleibt_lesbar(get, path):
    assert get("fremd", path).status_code == 200


@pytest.mark.parametrize("who,tracks", [("fremd", {30}), ("eigner", {30, 59}), ("chef", {30, 59})])
def test_ohne_track_nur_lesbare_treffer(get, who, tracks):
    einzeln = get(who, "/tracks/waypoints/by-knowledge/7").json()
    assert {w["track_id"] for w in einzeln["waypoints"]} == tracks and einzeln["count"] == len(tracks)
    viele = get(who, "/tracks/waypoints/by-knowledge?ids=7,8").json()["results"]
    assert {w["track_id"] for w in viele["7"]["waypoints"]} == tracks and viele["8"]["count"] == 0


def test_unbekannter_track(get):
    assert get("fremd", "/tracks/waypoints/by-knowledge/7?track_id=1").status_code == 404
