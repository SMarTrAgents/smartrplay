#!/usr/bin/env python3
"""SMarTrPlay - Überkategorie „Zuletzt hinzugefügt“ für Filme und Serien.

Diese Kategorie gibt es nur in SMarTrPlay, nicht beim Anbieter. Sie zeigt die
neuesten Einträge über ALLE Anbieterkategorien hinweg, neueste zuerst.

Quelle der Reihenfolge:
- Filme: Feld ``added`` aus get_vod_streams (Unixzeit als Zahl oder Text)
- Serien: Feld ``last_modified`` aus get_series, ersatzweise ``added``
- Rückfall: „erstmals gesehen“, also der Zeitpunkt, zu dem SMarTrPlay den
  Eintrag zum ersten Mal im Zwischenspeicher hatte. Er greift nur für
  Einträge ohne Anbieterdatum.

Einträge ganz ohne Zeitangabe landen hinten.
"""

# Kennung der Überkategorie in den Kategorielisten (Qt.UserRole). Anbieter
# nutzen Zahlen als category_id, ein Zusammenstoß ist deshalb ausgeschlossen.
KATEGORIE_ZULETZT = "__smartrplay_zuletzt_hinzugefuegt__"
TITEL_ZULETZT = "★  Zuletzt hinzugefügt"

# Obergrenze der angezeigten Einträge. Jeder Filmeintrag ist ein eigenes
# Listenwidget mit Cover; mehr als einige hundert machen die Liste träge.
MAX_ZULETZT = 300


def zeitstempel(wert):
    """Wandelt eine Zeitangabe des Anbieters in eine Unixzeit (int) um.

    Xtream liefert Zahlen, Ziffernfolgen als Text oder leere Werte. Alles,
    was keine positive Zahl ergibt, gilt als fehlend und liefert None.
    """
    if wert is None or isinstance(wert, bool):
        return None
    try:
        zahl = int(float(str(wert).strip()))
    except (ValueError, TypeError):
        return None
    return zahl if zahl > 0 else None


def datum_film(eintrag):
    """Anbieterdatum eines Films aus get_vod_streams."""
    return zeitstempel((eintrag or {}).get("added"))


def datum_serie(eintrag):
    """Anbieterdatum einer Serie aus get_series (last_modified vor added)."""
    eintrag = eintrag or {}
    return zeitstempel(eintrag.get("last_modified")) or zeitstempel(eintrag.get("added"))


def neueste_zuerst(eintraege, datum_fn, erstmals=None, id_fn=None, grenze=MAX_ZULETZT):
    """Sortiert Einträge neueste zuerst und kürzt auf die Obergrenze.

    Reihenfolge:
    1. Einträge mit Anbieterdatum, neuestes zuerst
    2. Einträge ohne Anbieterdatum, aber mit „erstmals gesehen“, neuestes zuerst
    3. Einträge ganz ohne Zeitangabe, in der gelieferten Reihenfolge

    erstmals ist eine Zuordnung Kennung -> Unixzeit, id_fn liefert die
    Kennung eines Eintrags. Die Sortierung ist stabil.
    """
    erstmals = erstmals or {}

    def schluessel(eintrag):
        datum = datum_fn(eintrag)
        if datum:
            return (2, datum)
        if erstmals and id_fn is not None:
            gesehen = zeitstempel(erstmals.get(str(id_fn(eintrag))))
            if gesehen:
                return (1, gesehen)
        return (0, 0)

    liste = [e for e in (eintraege or []) if isinstance(e, dict)]
    liste.sort(key=schluessel, reverse=True)
    if grenze:
        liste = liste[:grenze]
    return liste


def film_aus_cache(zeile):
    """Baut aus einer Cachezeile (get_zuletzt_hinzugefuegt) einen Filmeintrag.

    Der Eintrag hat dieselben Schlüssel, die der Filmreiter von
    get_vod_streams kennt, damit Infos und Abspielen unverändert laufen.
    Die Bewertung speichert der Cache nicht, sie bleibt leer.
    """
    url = zeile.get("url", "") or ""
    endung = url.rsplit(".", 1)[-1] if "." in url.rsplit("/", 1)[-1] else "mp4"
    return {
        "stream_id": zeile.get("tvg_id", ""),
        "name": zeile.get("name", ""),
        "stream_icon": zeile.get("logo", ""),
        "container_extension": endung or "mp4",
        "added": zeile.get("added") or "",
        "rating": "",
        "category_name": zeile.get("category", ""),
    }


def serie_aus_cache(zeile):
    """Baut aus einer Cachezeile einen Serieneintrag wie aus get_series."""
    return {
        "series_id": zeile.get("tvg_id", ""),
        "name": zeile.get("name", ""),
        "cover": zeile.get("logo", ""),
        "last_modified": zeile.get("added") or "",
        "category_name": zeile.get("category", ""),
    }


def lade_zuletzt(art, api, vorrat=None, config=None, provider_id=None, grenze=MAX_ZULETZT):
    """Liefert (zuletzt, gesamtbestand) für art 'vod' oder 'series'.

    Nur aus Hintergrundfäden rufen, der Netzabruf kann dauern.

    Reihenfolge der Quellen, damit es flott bleibt und den Anbieter schont:
    1. vorrat: der schon geholte Gesamtbestand (z. B. von der Suche)
    2. Zwischenspeicher (SQLite), wenn er Zeitangaben für diesen Anbieter hat
    3. ein Gesamtabruf beim Anbieter

    gesamtbestand ist nur dann nicht None, wenn er vollständig vom Anbieter
    kommt; die Oberfläche kann ihn dann für die Suche behalten.
    """
    datum_fn = datum_film if art == "vod" else datum_serie
    id_schluessel = "stream_id" if art == "vod" else "series_id"

    def id_fn(eintrag):
        return eintrag.get(id_schluessel, "")

    def erstmals_karte():
        if config is None or not provider_id:
            return {}
        try:
            return config.erstmals_gesehen_karte(provider_id, art)
        except Exception:
            return {}

    if vorrat:
        return neueste_zuerst(vorrat, datum_fn, erstmals_karte(), id_fn, grenze), None

    if config is not None and provider_id:
        try:
            zeilen = config.get_zuletzt_hinzugefuegt(provider_id, art, grenze)
        except Exception:
            zeilen = []
        if zeilen and (zeilen[0].get("added") or zeilen[0].get("erstmals_gesehen")):
            bauen = film_aus_cache if art == "vod" else serie_aus_cache
            return [bauen(z) for z in zeilen], None

    if art == "vod":
        bestand = api.get_vod_streams(None) or []
    else:
        bestand = api.get_series(None) or []
    return neueste_zuerst(bestand, datum_fn, erstmals_karte(), id_fn, grenze), bestand
