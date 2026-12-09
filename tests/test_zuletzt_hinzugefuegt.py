#!/usr/bin/env python3
"""Gezielter Test der Überkategorie „Zuletzt hinzugefügt“ (Filme und Serien).

Läuft ohne Anbieter, ohne Netz und ohne Bildschirm: Attrappen statt API,
eine Wegwerf-Datenbank statt ~/SMarTrPlay, Qt im offscreen-Modus.

    QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_zuletzt_hinzugefuegt.py

Geprüft wird:
- Sortierung: neueste zuerst, fehlende Werte hinten, Rückfall „erstmals gesehen“
- Migration einer alten Datenbank ohne die neuen Spalten (keine Daten verloren)
- „erstmals gesehen“ bleibt über Neuladungen erhalten
- Kategorie steht in beiden Reitern ganz oben und lässt sich auswählen,
  Abspielen nutzt den normalen Playerweg, Suche und Serienöffnen laufen
"""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PyQt5.QtCore import Qt, QCoreApplication  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

import config as config_modul  # noqa: E402
import zuletzt_hinzugefuegt as zh  # noqa: E402

APP = QApplication.instance() or QApplication(sys.argv)

# Schema der channels-Tabelle vor dieser Änderung (Stand 5.0.0)
ALTES_SCHEMA = """
CREATE TABLE providers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    type TEXT NOT NULL, url TEXT, username TEXT, password TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE channels (id INTEGER PRIMARY KEY AUTOINCREMENT, provider_id INTEGER NOT NULL,
    name TEXT NOT NULL, url TEXT NOT NULL, logo TEXT, category TEXT, tvg_id TEXT,
    tvg_name TEXT, type TEXT DEFAULT 'live', FOREIGN KEY (provider_id) REFERENCES providers(id));
CREATE TABLE cache_meta (provider_id INTEGER NOT NULL, content_type TEXT NOT NULL,
    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, channel_count INTEGER DEFAULT 0,
    PRIMARY KEY (provider_id, content_type));
"""


def wegwerf_config(verzeichnis):
    """Config, die nur im Testverzeichnis arbeitet."""
    basis = Path(verzeichnis)

    class TestConfig(config_modul.Config):
        CONFIG_DIR = basis
        DB_PATH = basis / "smartrplay.db"
        CACHE_DIR = basis / "cache"
        LOG_DIR = basis / "logs"

    return TestConfig()


def warte_bis(bedingung, sekunden=5.0):
    ende = time.monotonic() + sekunden
    while time.monotonic() < ende:
        QCoreApplication.processEvents()
        if bedingung():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return bedingung()


class AttrappenPlayer:
    """Steht für den einen Playerweg; merkt sich nur die URL."""

    def __init__(self):
        self.gespielt = []

    def play(self, url, *args, **kwargs):
        self.gespielt.append(url)


class FilmAPI:
    server_url = "http://attrappe.invalid"
    username = "u"
    password = "p"

    def __init__(self):
        self.gesamtabrufe = 0

    def get_vod_categories(self):
        return [{"category_id": "1", "category_name": "Action"},
                {"category_id": "2", "category_name": "Drama"}]

    def get_vod_streams(self, category_id=None):
        if category_id is None:
            self.gesamtabrufe += 1
        return [
            {"stream_id": 1, "name": "Alt", "added": "1600000000", "stream_icon": "",
             "rating": "5", "container_extension": "mkv"},
            {"stream_id": 2, "name": "Ohne Datum", "added": "", "stream_icon": "", "rating": "6"},
            {"stream_id": 3, "name": "Neu", "added": 1700000000, "stream_icon": "",
             "rating": "7", "container_extension": "mp4"},
            {"stream_id": 4, "name": "Mittel", "added": "1650000000", "stream_icon": "", "rating": "8"},
        ]

    def get_vod_info(self, vod_id):
        return {"info": {}}

    def get_stream_url(self, stream_id, stream_type="live", container_ext=None):
        return f"{self.server_url}/movie/{stream_id}.{container_ext or 'mp4'}"


class SerienAPI:
    server_url = "http://attrappe.invalid"
    username = "u"
    password = "p"

    def __init__(self):
        self.gesamtabrufe = 0
        self.info_abrufe = []

    def get_series_categories(self):
        return [{"category_id": "1", "category_name": "Krimi"}]

    def get_series(self, category_id=None):
        if category_id is None:
            self.gesamtabrufe += 1
        return [
            {"series_id": 10, "name": "Serie Alt", "last_modified": "1500000000", "cover": ""},
            {"series_id": 11, "name": "Serie Ohne", "cover": ""},
            {"series_id": 12, "name": "Serie Nur Added", "added": "1600000000", "cover": ""},
            {"series_id": 13, "name": "Serie Neu", "last_modified": "1700000000", "cover": ""},
        ]

    def get_series_info(self, series_id):
        self.info_abrufe.append(str(series_id))
        return {"info": {"name": "x"}, "seasons": [],
                "episodes": {"1": [{"id": "500", "episode_num": 1, "title": "E1",
                                    "container_extension": "mkv", "info": {}}]}}


class SortierungTest(unittest.TestCase):

    def test_neueste_zuerst_fehlende_hinten(self):
        liste = FilmAPI().get_vod_streams(None)
        ergebnis = zh.neueste_zuerst(liste, zh.datum_film)
        self.assertEqual([e["name"] for e in ergebnis], ["Neu", "Mittel", "Alt", "Ohne Datum"])

    def test_obergrenze(self):
        liste = [{"stream_id": i, "added": str(1600000000 + i)} for i in range(1000)]
        ergebnis = zh.neueste_zuerst(liste, zh.datum_film, grenze=zh.MAX_ZULETZT)
        self.assertEqual(len(ergebnis), zh.MAX_ZULETZT)
        self.assertEqual(ergebnis[0]["stream_id"], 999)

    def test_rueckfall_erstmals_gesehen(self):
        # Anbieter ohne Datum: Reihenfolge nach „erstmals gesehen“
        liste = [{"stream_id": 1}, {"stream_id": 2}, {"stream_id": 3}]
        erstmals = {"1": 100, "3": 300}
        ergebnis = zh.neueste_zuerst(liste, zh.datum_film, erstmals, lambda e: e["stream_id"])
        self.assertEqual([e["stream_id"] for e in ergebnis], [3, 1, 2])

    def test_serie_last_modified_vor_added(self):
        self.assertEqual(zh.datum_serie({"last_modified": "5", "added": "9"}), 5)
        self.assertEqual(zh.datum_serie({"added": "9"}), 9)
        self.assertIsNone(zh.datum_serie({"last_modified": "", "added": None}))
        self.assertIsNone(zh.zeitstempel("0"))
        self.assertIsNone(zh.zeitstempel("abc"))


class DatenbankTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_migration_alte_datenbank(self):
        pfad = Path(self.tmp.name) / "smartrplay.db"
        conn = sqlite3.connect(str(pfad))
        conn.executescript(ALTES_SCHEMA)
        conn.execute("INSERT INTO providers (name, type) VALUES ('p', 'xtream')")
        conn.executemany(
            "INSERT INTO channels (provider_id, name, url, category, tvg_id, type) VALUES (1, ?, ?, 'K', ?, 'vod')",
            [(f"Film {i}", f"http://x/movie/{i}.mp4", str(i)) for i in range(50)])
        conn.commit()
        conn.close()

        cfg = wegwerf_config(self.tmp.name)   # migriert beim Start
        wegwerf_config(self.tmp.name)         # zweiter Start: nichts doppelt

        conn = sqlite3.connect(str(pfad))
        spalten = [z[1] for z in conn.execute("PRAGMA table_info(channels)")]
        self.assertIn("added", spalten)
        self.assertIn("erstmals_gesehen", spalten)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 50)
        conn.close()
        # Alte Zeilen ohne Werte: Abfrage läuft, liefert Einträge
        self.assertEqual(len(cfg.get_zuletzt_hinzugefuegt(1, "vod", 10)), 10)
        # Bestehende Abfragen unverändert
        self.assertEqual(len(cfg.get_channels(1, type="vod")), 50)

    def test_lazy_load_speichert_datum_und_erstmals(self):
        cfg = wegwerf_config(self.tmp.name)
        pid = cfg.add_provider("p", "xtream")
        kanaele = [
            {"name": "Alt", "url": "http://x/movie/1.mkv", "tvg_id": "1", "type": "vod", "added": "1600000000"},
            {"name": "Ohne", "url": "http://x/movie/2.mp4", "tvg_id": "2", "type": "vod", "added": None},
            {"name": "Neu", "url": "http://x/movie/3.mp4", "tvg_id": "3", "type": "vod", "added": "1700000000"},
        ]
        cfg.add_channels_for_type(pid, kanaele, "vod")
        zeilen = cfg.get_zuletzt_hinzugefuegt(pid, "vod")
        self.assertEqual([z["name"] for z in zeilen], ["Neu", "Alt", "Ohne"])
        erstmals_vorher = cfg.erstmals_gesehen_karte(pid, "vod")
        self.assertEqual(set(erstmals_vorher), {"1", "2", "3"})

        # Neuladung mit einem neuen Eintrag ohne Datum: die alten behalten
        # ihren Zeitpunkt, der neue bekommt einen späteren.
        conn = sqlite3.connect(str(cfg.DB_PATH))
        conn.execute("UPDATE channels SET erstmals_gesehen = 1000")
        conn.commit()
        conn.close()
        kanaele.append({"name": "Neu ohne Datum", "url": "http://x/movie/4.mp4", "tvg_id": "4", "type": "vod"})
        cfg.add_channels_for_type(pid, kanaele, "vod")
        erstmals = cfg.erstmals_gesehen_karte(pid, "vod")
        self.assertEqual(erstmals["1"], 1000)
        self.assertEqual(erstmals["2"], 1000)
        self.assertGreater(erstmals["4"], 1000)
        zeilen = cfg.get_zuletzt_hinzugefuegt(pid, "vod")
        # Datierte vorne, dann undatiert nach „erstmals gesehen“
        self.assertEqual([z["name"] for z in zeilen], ["Neu", "Alt", "Neu ohne Datum", "Ohne"])

        # Cachezeile ergibt einen abspielbaren Filmeintrag
        film = zh.film_aus_cache(zeilen[1])
        self.assertEqual(film["stream_id"], "1")
        self.assertEqual(film["container_extension"], "mkv")


class ReiterTest(unittest.TestCase):

    def test_filme_kategorie_oben_auswahl_abspielen_suche(self):
        import vod_browser
        api = FilmAPI()
        player = AttrappenPlayer()
        vb = vod_browser.VodBrowser(api, player)
        try:
            erstes = vb.cat_list.item(0)
            self.assertEqual(erstes.data(Qt.UserRole), zh.KATEGORIE_ZULETZT)
            self.assertIn("Zuletzt hinzugefügt", erstes.text())
            self.assertEqual(vb.cat_list.count(), 3)   # eigene + 2 Anbieterkategorien

            vb.cat_list.setCurrentItem(erstes)
            vb._on_category_clicked(erstes)
            self.assertTrue(warte_bis(lambda: vb.movie_list.count() == 4))
            namen = [vb.movie_list.item(i).data(Qt.UserRole)["name"] for i in range(4)]
            self.assertEqual(namen, ["Neu", "Mittel", "Alt", "Ohne Datum"])
            self.assertIn("Zuletzt hinzugefügt", vb.status_label.text())

            # Infos öffnen und Abspielen über den normalen Playerweg
            stream = vb.movie_list.item(0).data(Qt.UserRole)
            dialog = vod_browser.VodInfoDialog(stream, api, player, vb)
            dialog._on_play()
            self.assertEqual(player.gespielt, ["http://attrappe.invalid/movie/3.mp4"])
            dialog.close()

            # Suche nutzt den schon geholten Bestand, kein zweiter Gesamtabruf
            vb.search_field.setText("Mit")
            self.assertTrue(warte_bis(lambda: vb.movie_list.count() == 1, 3))
            self.assertEqual(api.gesamtabrufe, 1)
            vb.search_field.setText("")
            self.assertTrue(warte_bis(lambda: vb.movie_list.count() == 4))
        finally:
            vb.close()

    def test_filme_aus_zwischenspeicher(self):
        import vod_browser
        with tempfile.TemporaryDirectory() as tmp:
            cfg = wegwerf_config(tmp)
            pid = cfg.add_provider("p", "xtream")
            cfg.add_channels_for_type(pid, [
                {"name": "Aus Cache", "url": "http://x/movie/9.mkv", "tvg_id": "9",
                 "type": "vod", "added": "1700000000"}], "vod")
            api = FilmAPI()
            vb = vod_browser.VodBrowser(api, AttrappenPlayer(), config=cfg, provider_id=pid)
            try:
                vb._on_category_clicked(vb.cat_list.item(0))
                self.assertTrue(warte_bis(lambda: vb.movie_list.count() == 1))
                self.assertEqual(vb.movie_list.item(0).data(Qt.UserRole)["name"], "Aus Cache")
                self.assertEqual(api.gesamtabrufe, 0)   # kein Netzabruf
            finally:
                vb.close()

    def test_serien_kategorie_oben_auswahl_oeffnen(self):
        import series_browser
        api = SerienAPI()
        player = AttrappenPlayer()
        sb = series_browser.SeriesBrowser(api, player)
        try:
            self.assertTrue(warte_bis(lambda: sb.category_list.count() == 3))
            erstes = sb.category_list.item(0)
            self.assertEqual(erstes.data(Qt.UserRole), zh.KATEGORIE_ZULETZT)
            self.assertIn("Zuletzt hinzugefügt", erstes.text())
            self.assertEqual(sb.category_list.item(1).text(), "Alle Kategorien")
            self.assertTrue(warte_bis(lambda: sb.series_list.count() == 4))

            sb._on_category_clicked(erstes)
            self.assertTrue(warte_bis(
                lambda: sb.series_list.count() == 4
                and sb.series_list.item(0).text() == "Serie Neu"))
            namen = [sb.series_list.item(i).text() for i in range(4)]
            self.assertEqual(namen, ["Serie Neu", "Serie Nur Added", "Serie Alt", "Serie Ohne"])
            # Der volle Bestand vom Start wurde wiederverwendet
            self.assertEqual(api.gesamtabrufe, 1)

            # Serie öffnen lädt Staffeln und Folgen wie in jeder Kategorie
            sb._on_series_clicked(sb.series_list.item(0))
            self.assertTrue(warte_bis(lambda: api.info_abrufe == ["13"]))
            self.assertTrue(warte_bis(lambda: sb.episodes_list.count() >= 1 or sb.seasons_list.count() >= 1))

            # Suche innerhalb des Reiters nutzt den Bestand, kein Neuabruf
            sb.search_field.setText("Alt")
            self.assertTrue(warte_bis(lambda: sb.series_list.count() == 1, 3))
            self.assertEqual(api.gesamtabrufe, 1)
        finally:
            sb.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
