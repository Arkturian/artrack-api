# Zugang für Dienste (Dienst-JWT von auth-api)

Ein Dienst ruft ArTrack mit seinem eigenen kurzlebigen JWT auf:
`Authorization: Bearer <token>`, `type=service`, `sub=service:<name>`, Mandant
`arkturian`, **ohne** `aud`. Kein `X-API-KEY` dazu senden: ist er gesetzt, wird
der Bearer nicht ausgewertet.

ArTrack prüft Rechte **wörtlich** (keine Platzhalter) und je Track. Auch auf
einem öffentlichen Track braucht ein Dienst sein Recht. Rechte vergibt AuthAPI.
Jede Route, die hier nicht steht, antwortet einem Dienst mit 403.

| Recht | Routen |
|---|---|
| `artrack:narration:write:track:<id>` | GET/PUT Ansage-Slots und Erzählpunkte (#4255) |
| `artrack:waypoints:read:track:<id>` | `GET /tracks/<id>/waypoints/detail` · `GET /waypoints/<wid>` · `GET /tracks/waypoints/by-knowledge/<kid>?track_id=<id>` · `GET /tracks/waypoints/by-knowledge?ids=…&track_id=<id>` |
| `artrack:knowledge-links:write:track:<id>` | `PUT /tracks/<id>/waypoints/knowledge-links` |

## Wissens-Verknüpfung schreiben

```json
{"links": {"24977": 285, "24988": [83, 267], "24990": null}, "titles": {"24977": "Enzian"}}
```

- `links` setzt je Wegpunkt den **ganzen** Stand: Zahl, Liste, oder `null`/`[]`
  zum Lösen. `knowledge_ids[]` und `knowledge_id` werden gemeinsam geschrieben.
  Soll von mehreren Verknüpfungen eine weg, die übrigen als Liste mitschicken.
- `titles` (optional) setzt den Titel, nur für Wegpunkte aus `links` (sonst 422).
- Die Antwort nennt `updated` und `skipped`. Unbekannte oder fremde Wegpunkte
  stehen in `skipped`, der Status bleibt 200.

`PUT /waypoints/<wid>` ist für Dienste bewusst zu: die Route kann auch Lage, Typ
und Archiv ändern, und weggelassene Schlüssel in `metadata_json` bleiben stehen.

Tests: `tests/test_service_waypoint_access.py`.
