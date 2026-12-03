# Track-Kopie und gerundete OSM-Linien (#4888)

## Track kopieren

```
POST /tracks/{id}/kopie
{ "name": "…", "leser": ["tscheppa-public@api"], "mit_archiv": false }
```

- Braucht Schreibrechte am Quell-Track (Eigentümer, admin/moderator oder `can_edit_track`).
- Die Kopie ist privat, der Aufrufer ist ihr Eigentümer. Mitarbeiter des Originals werden mit ihren Rechten übernommen, `leser` als reine Lese-Mitarbeiter.
- Kopiert werden:
  - aktive Routen samt Punkten (Entwürfe und abgelöste Routen nicht)
  - alle nicht archivierten Wegpunkte und ihre `media_files`
  - alle Ansage-Beiträge (Figur × Sprache) in content-api, mit neuem Slug und neuer `language_group`
- Assets bleiben Verweise.
- Alle IDs werden umgeschrieben (`services/track_copy.py`, `remap_waypoint_meta`, `remap_narration_doc`). Verweise auf nicht kopierte Routen fallen weg. Verweise auf nicht kopierte Wegpunkte bleiben als Herkunft stehen.
- Antwort und `tracks.metadata_json.kopie_von`: `{track_id, kopiert_am, routen, wegpunkte, ansage_beitraege}` (alt → neu).
- Schlägt etwas fehl, wird nichts angelegt. Schon erzeugte Beiträge werden wieder gelöscht.

## Kopie löschen (Rückweg)

```
DELETE /tracks/{id}/kopie
```

- Nur Tracks mit `kopie_von`, sonst 409. Das Original kann so nie getroffen werden.
- Zuerst werden die Ansage-Beiträge gelöscht. Klappt das nicht, bleibt die Datenbank unberührt, und ein erneuter Aufruf ist sicher.

## Ecken abrunden beim Einrasten

`POST /tracks/{id}/routes/{rid}/osm-snap` mit optional:

| Feld | Vorgabe | Wirkung |
|---|---|---|
| `runden_m` | aus | Größter Radius der Kreisbögen, die die Knicke der OSM-Linie ersetzen |
| `runden_max_abweichung_m` | 2,5 | Harte Grenze für die seitliche Abweichung von der OSM-Linie |
| `schritt_m` | 3 | Größter Punktabstand auf geraden Stücken; Bögen sind dichter (1 m) |

- Der Radius ist je Ecke begrenzt durch `runden_m`, durch die halbe Länge der Nachbarstrecken und durch die Abweichungsgrenze (r·(1/cos(θ/2)−1)).
- Die Antwort und das `metadata_json` des Entwurfs tragen `rundung: {ecken, max_abweichung_m, …}`. Gemessen wird in beiden Richtungen gegen die eingerastete OSM-Linie.
- Gleichmäßig neu abgetastet wird bewusst nicht: Das schneidet kleine Bögen mit einer Sehne ab und bricht die Abweichungsgrenze.
- Echte Kehren und Spiralen (z. B. Wendeltreppe) bleiben eng. Eine Rundung innerhalb der Wegbreite kann sie nicht glätten.
