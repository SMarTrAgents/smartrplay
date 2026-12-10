# Abnahmen / Acceptance runs

Diese Läufe messen am **laufenden Fenster**, nicht am Quelltext. Sie starten die Anwendung,
bedienen sie und prüfen, was dabei wirklich passiert.

These runs measure the **running window**, not the source. They start the application,
operate it and check what actually happens.

```bash
DISPLAY=:0 .venv/bin/python tests/abnahme.py               # 20 Prüfsätze
DISPLAY=:0 .venv/bin/python tests/abnahme-vollbild.py      # 19 Prüfsätze
DISPLAY=:0 .venv/bin/python tests/abnahme-suche.py         # 14 Prüfsätze
DISPLAY=:0 .venv/bin/python tests/abnahme-serienzappen.py  # 17 Prüfsätze
```

**Hinweis:** Die Läufe brauchen einen eingerichteten Anbieter in der Anwendung, weil sie
echte Wiedergabe messen. Ohne Anbieter melden sie das und brechen ab.

**Note:** The runs need a provider configured in the application because they measure real
playback. Without one they say so and stop.

## Gezielte Tests ohne Anbieter / Targeted tests without a provider

Attrappen statt API, Wegwerf-Datenbank, kein Bildschirm, kein Netz.
Mocks instead of the API, a throwaway database, no display, no network.

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_zuletzt_hinzugefuegt.py  # „Zuletzt hinzugefügt“
```

## Blockadeprüfung ohne Bildschirm / Offscreen blocking check

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/blockade_offscreen.py   # 17 Prüfsätze
```

Braucht keinen Anbieter und kein Netz: toter Server als lokaler Socket, Wegwerf-Datenbank,
libVLC-Attrappe, die in `video_set_spu` hängt. Misst per Herzschlag, dass der Bedienfaden
nie länger als 200 ms steht.
