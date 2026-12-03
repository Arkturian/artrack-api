"""Abrunden von OSM-Linien (#4888): Kreisbogen je Knick, Abweichung begrenzt."""
import math

from artrack.services.osm_network import _haversine, deviation_stats, round_corners

LAT, LON = 46.487, 14.264
KX = 111320.0 * math.cos(math.radians(LAT))


def _pt(x_m, y_m):
    return [LAT + y_m / 111320.0, LON + x_m / KX]


def _max_turn_deg(coords):
    """Largest direction change between consecutive segments."""
    worst = 0.0
    for a, b, c in zip(coords, coords[1:], coords[2:]):
        h1 = math.atan2(b[0] - a[0], (b[1] - a[1]) * KX / 111320.0)
        h2 = math.atan2(c[0] - b[0], (c[1] - b[1]) * KX / 111320.0)
        d = abs((h2 - h1 + math.pi) % (2 * math.pi) - math.pi)
        worst = max(worst, math.degrees(d))
    return worst


def test_rechter_winkel_wird_rund_und_bleibt_im_weg():
    line = [_pt(0, 0), _pt(100, 0), _pt(100, 100)]
    res = round_corners(line, radius_m=20, max_abweichung_m=2.5, schritt_m=3)
    assert res["ecken"] == 1
    assert res["max_abweichung_m"] <= 2.6
    # the kink of 90 degrees is gone: no step turns more than ~15 degrees
    assert _max_turn_deg(res["coords"]) < 15
    # no gap longer than the step, arcs denser
    steps = [_haversine(a[0], a[1], b[0], b[1]) for a, b in zip(res["coords"], res["coords"][1:])]
    assert max(steps) <= 3.05
    # start and end stay where they were
    assert res["coords"][0] == line[0] and res["coords"][-1] == line[-1]


def test_gerade_bleibt_gerade():
    line = [_pt(0, 0), _pt(50, 0), _pt(100, 0)]
    res = round_corners(line, radius_m=20)
    assert res["ecken"] == 0
    assert res["max_abweichung_m"] < 0.05


def test_radius_durch_kurze_nachbarstrecken_begrenzt():
    # zigzag with 4 m legs: arcs may use at most 2 m of each leg
    line = [_pt(4 * i, 4 * (i % 2)) for i in range(10)]
    res = round_corners(line, radius_m=50, max_abweichung_m=10, schritt_m=1)
    assert res["ecken"] == 8
    dev = deviation_stats(line, res["coords"])
    assert dev["max"] <= 2.0


def test_abweichung_ist_harte_grenze():
    line = [_pt(0, 0), _pt(200, 0), _pt(200, 200), _pt(0, 200)]
    for limit in (0.5, 1.0, 2.5):
        res = round_corners(line, radius_m=100, max_abweichung_m=limit, schritt_m=2)
        assert res["max_abweichung_m"] <= limit + 0.15, (limit, res["max_abweichung_m"])
