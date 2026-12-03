"""Track-Kopie (#4888): jede ID-Referenz wird umgeschrieben, nichts zeigt aufs Original."""
from artrack.services.track_copy import remap_narration_doc, remap_waypoint_meta

R = {56: 156, 60: 160}          # route 83 (draft) is not copied
W = {24050: 124050, 24039: 124039, 31300: 131300}


def test_wegpunkt_metadaten():
    meta = {
        "route_id": 56,
        "fixedRoutes": [56, 83],
        "snap": {"primary_route_id": 60, "routes": [{"route_id": 56, "along": 10}, {"route_id": 83, "along": 3}]},
        "snap_primary_route_id": 60,
        "segment": {"name": "Treppe 01", "role": "start", "routeId": 56},
        "mirrored_from_waypoint_id": 31300,
        "segment_id": 24039,
        "title": "Rotbuche",
        "along_meters": 60,       # a number that happens to equal a route id: untouched
    }
    out = remap_waypoint_meta(meta, R, W)
    assert out["route_id"] == 156
    assert out["fixedRoutes"] == [156]
    assert out["snap"]["primary_route_id"] == 160
    assert out["snap"]["routes"] == [{"route_id": 156, "along": 10}]
    assert out["snap_primary_route_id"] == 160
    assert out["segment"]["routeId"] == 156
    assert out["mirrored_from_waypoint_id"] == 131300
    assert out["segment_id"] == 124039
    assert out["along_meters"] == 60 and out["title"] == "Rotbuche"
    assert meta["route_id"] == 56, "input must not be mutated"


def test_unbekannte_wegpunkt_referenz_bleibt_als_herkunft():
    out = remap_waypoint_meta({"mirrored_from_waypoint_id": 999}, R, W)
    assert out["mirrored_from_waypoint_id"] == 999


def test_unbekannte_route_wird_entfernt():
    out = remap_waypoint_meta({"route_id": 83, "snap": {"primary_route_id": 83}}, R, W)
    assert out["route_id"] is None and out["snap"]["primary_route_id"] is None


def test_ansage_dokument():
    doc = {
        "version": 4,
        "routes": {"56": {"id": 56, "intro": {"text": "Willkommen", "cues": [{"audio_storage_id": 56}]}},
                   "83": {"id": 83}},
        "pois": {"24050": {"waypoint_id": 24050, "at_poi": {"text": "x"}}, "777": {"waypoint_id": 777}},
        "segments": {"Treppe 01": {"start_waypoint_id": 24039, "end_waypoint_id": 24050}},
    }
    out = remap_narration_doc(doc, R, W)
    assert list(out["routes"]) == ["156"] and out["routes"]["156"]["id"] == 156
    assert out["routes"]["156"]["intro"]["cues"][0]["audio_storage_id"] == 56  # storage id, not a route
    assert list(out["pois"]) == ["124050"] and out["pois"]["124050"]["waypoint_id"] == 124050
    assert out["segments"]["Treppe 01"] == {"start_waypoint_id": 124039, "end_waypoint_id": 124050}
    assert "56" in doc["routes"], "input must not be mutated"
