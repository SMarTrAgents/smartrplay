#!/usr/bin/env python3
"""Abnahme: Treffer der globalen Suche laufen ueber den normalen Abspielweg.

Ein Treffer aus dem Reiter "Suche" muss im Reiter seines Typs landen und
dort ueber dessen eigenen Weg spielen (Film -> Filme, Serie -> Serien,
Live -> Live TV). Nur dieser Weg schaltet Spulleiste, Ton- und
Untertitelspuren und die Vollbildleiste frei. Die Suche selbst darf
player.play nicht mehr aufrufen.

Der Lauf arbeitet ausschliesslich mit Attrappen: kein Anbieter, kein Netz,
keine echte Wiedergabe, keine Datenbank, kein Debug-Server.

Aufruf: QT_QPA_PLATFORM=offscreen .venv/bin/python tests/abnahme-suche-reiter.py
"""
import os
import sys
import time

WURZEL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(WURZEL, 'src'))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'

from PyQt5.QtWidgets import QApplication, QListWidgetItem
from PyQt5.QtCore import Qt

ok = fail = 0


def pruef(name, bed, mess=""):
    global ok, fail
    print(f"{'OK    ' if bed else 'FEHLER'} {name:58s} {mess}", flush=True)
    if bed:
        ok += 1
    else:
        fail += 1


def warte(app, s):
    e = time.time() + s
    while time.time() < e:
        app.processEvents()
        time.sleep(0.02)


def warte_bis(app, bedingung, frist=5.0):
    e = time.time() + frist
    while time.time() < e:
        app.processEvents()
        if bedingung():
            return True
        time.sleep(0.02)
    return bedingung()


# --- Attrappen -------------------------------------------------------------

class AttrappenConfig:
    """Ersetzt die echte Datenbank vollstaendig."""

    def get_setting(self, schluessel, vorgabe=None):
        return vorgabe

    def set_setting(self, *a, **k):
        pass

    def get_providers(self):
        return [(1, "Attrappe", "xtream")]

    def get_provider(self, pid):
        return (1, "Attrappe", "xtream", "http://attrappe.invalid", "nutzer", "geheim")

    def __getattr__(self, name):
        return lambda *a, **k: []


class AttrappenAPI:
    server_url = "http://attrappe.invalid"
    username = "nutzer"
    password = "geheim"

    def __init__(self, *a, **k):
        pass

    def get_stream_url(self, stream_id, art="live", ext="ts"):
        return f"http://attrappe.invalid/{art}/{stream_id}.{ext}"

    def get_vod_categories(self):
        return [{"category_id": "1", "category_name": "Testfilme"}]

    def get_vod_streams(self, category_id=None):
        return []

    def get_live_streams(self, category_id=None):
        return []

    def get_series_categories(self):
        return [{"category_id": "1", "category_name": "Testserien"}]

    def get_series(self, category_id=None):
        return [
            {"series_id": "7", "name": "Andere Serie", "cover": ""},
            {"series_id": "42", "name": "Testserie", "cover": ""},
        ]

    def get_series_info(self, series_id):
        return {
            "info": {"name": "Testserie", "cover": "", "plot": "", "rating": "8"},
            "seasons": [{"season_number": 1, "name": "Staffel 1", "cover": ""}],
            "episodes": {"1": [
                {"id": "100", "episode_num": 1, "title": "Pilot",
                 "container_extension": "mkv", "info": {"duration": "3600"}},
                {"id": "101", "episode_num": 2, "title": "Zweite",
                 "container_extension": "mkv", "info": {"duration": "3300"}},
            ]},
        }

    def __getattr__(self, name):
        return lambda *a, **k: []


class AttrappenPlayer:
    """Zeichnet jeden Abspielaufruf auf, spielt nichts ab."""

    def __init__(self, *a, **k):
        self.aufrufe = []
        self.current_url = None
        self.volume = 80
        self.is_playing = False

    def play(self, url, window_id=None):
        self.aufrufe.append((url, window_id))
        self.current_url = url
        self.is_playing = True
        return True

    def stop(self):
        self.is_playing = False
        self.current_url = None

    def is_running(self):
        return False  # Spurabfrage und Spieluhr bleiben ruhig

    def is_muted(self):
        return False

    def __getattr__(self, name):
        return lambda *a, **k: None


class AttrappenDebugServer:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def is_running(self):
        return False


# --- Aufbau ----------------------------------------------------------------

app = QApplication(sys.argv)

import main_window as mw_modul
import search_browser
import vod_browser
import series_browser

mw_modul.Config = AttrappenConfig
mw_modul.XtreamAPI = AttrappenAPI
mw_modul.VlcPlayerBackend = AttrappenPlayer
mw_modul.PlayerBackend = AttrappenPlayer
mw_modul.DebugServer = AttrappenDebugServer

# Die Suche darf ihren alten Eigenweg nicht mehr besitzen
pruef("SearchBrowser hat keinen eigenen Abspielweg mehr",
      not hasattr(search_browser.SearchBrowser, "_start_playback"))
pruef("SearchBrowser meldet Treffer ueber open_requested",
      hasattr(search_browser.SearchBrowser, "open_requested"))

fenster = mw_modul.MainWindow()
fenster.player_timer.stop()
fenster.fd_monitor_timer.stop()
fenster.current_provider_id = 1
player = fenster.player

# Spion auf dem gemeinsamen Abspielkern des Hauptfensters
kern_aufrufe = []
echter_kern = fenster.spiele_in_videoflaeche


def kern_spion(url, titel, folgen=None, index=-1):
    kern_aufrufe.append({"url": url, "titel": titel, "folgen": folgen, "index": index})
    return echter_kern(url, titel, folgen, index)


fenster.spiele_in_videoflaeche = kern_spion

# Suche-Reiter oeffnen (lazy init)
fenster._open_global_search()
warte(app, 0.2)
suche = fenster._search_widget
pruef("Suche-Reiter ist geladen", suche is not None)
pruef("Suche ist mit dem Hauptfenster verbunden",
      suche.receivers(suche.open_requested) > 0)


def treffer_aktivieren(treffer):
    """Treffer wie per Doppelklick in der Suche ausloesen."""
    suche._letzte_aktivierung = 0.0
    item = QListWidgetItem(treffer["name"])
    item.setData(Qt.UserRole, treffer)
    suche.result_list.addItem(item)
    suche._on_result_double_click(item)
    warte(app, 0.1)


def bedienung_frei():
    if not mw_modul.V5_AVAILABLE:
        return True
    return (fenster.video_controls.seek_slider.isEnabled()
            and fenster.video_controls.btn_fwd10.isEnabled()
            and fenster.audio_subtitle_bar.audio_combo.isEnabled()
            and fenster.audio_subtitle_bar.subtitle_combo.isEnabled())


def bedienung_sperren():
    if mw_modul.V5_AVAILABLE:
        fenster.video_controls.set_enabled(False)
        fenster.audio_subtitle_bar.set_enabled(False)


wid = int(fenster.video_container.winId())

# --- Film ------------------------------------------------------------------
bedienung_sperren()
player.aufrufe.clear()
kern_aufrufe.clear()
treffer_aktivieren({"type": "vod", "name": "Testfilm", "stream_id": 555,
                    "logo": "", "rating": "7", "container_ext": "mkv", "url": None})
pruef("Film: Reiter Filme ist aktiv",
      fenster.content_tabs.currentIndex() == mw_modul.TAB_FILME,
      f"Reiter {fenster.content_tabs.currentIndex()}")
vb = fenster._vod_widget
pruef("Film: Filme-Reiter ist geladen", vb is not None)
pruef("Film: Film steht in der Filmliste",
      vb is not None and vb.movie_list.count() == 1
      and vb.movie_list.item(0).data(Qt.UserRole).get("stream_id") == 555)
pruef("Film: Film ist ausgewaehlt",
      vb is not None and vb.movie_list.currentRow() == 0)
pruef("Film: ueber den Abspielkern des Hauptfensters",
      len(kern_aufrufe) == 1 and kern_aufrufe[0]["url"] == "http://attrappe.invalid/vod/555.mkv",
      str([k["url"] for k in kern_aufrufe]))
pruef("Film: Player bekam die Videoflaeche",
      player.aufrufe == [("http://attrappe.invalid/vod/555.mkv", wid)], str(player.aufrufe))
pruef("Film: Spulleiste, Ton und Untertitel freigeschaltet", bedienung_frei())

# Der Filme-Reiter selbst (Detaildialog, Knopf Abspielen) nutzt denselben Weg
bedienung_sperren()
player.aufrufe.clear()
kern_aufrufe.clear()
dialog = vod_browser.VodInfoDialog(
    {"stream_id": 556, "name": "Zweitfilm", "container_extension": "mp4"},
    vb.api, vb.player, vb)
dialog._on_play()
pruef("Filme-Reiter: Detaildialog spielt ueber den Abspielkern",
      len(kern_aufrufe) == 1 and kern_aufrufe[0]["url"].endswith("/vod/556.mp4"),
      str([k["url"] for k in kern_aufrufe]))
pruef("Filme-Reiter: Player bekam die Videoflaeche",
      player.aufrufe == [("http://attrappe.invalid/vod/556.mp4", wid)], str(player.aufrufe))
pruef("Filme-Reiter: Bedienung freigeschaltet", bedienung_frei())
dialog.close()

# --- Serie -----------------------------------------------------------------
bedienung_sperren()
player.aufrufe.clear()
kern_aufrufe.clear()
treffer_aktivieren({"type": "series", "name": "Testserie", "stream_id": "42",
                    "logo": "", "rating": "8", "url": None})
pruef("Serie: Reiter Serien ist aktiv",
      fenster.content_tabs.currentIndex() == mw_modul.TAB_SERIEN,
      f"Reiter {fenster.content_tabs.currentIndex()}")
sb = fenster._series_widget
pruef("Serie: Serien-Reiter ist geladen", sb is not None)
pruef("Serie: Serie ist geoeffnet", sb is not None and sb.current_series_id == "42")
pruef("Serie: Staffeln und Folgen sichtbar",
      warte_bis(app, lambda: sb.seasons_list.count() >= 1 and sb.episodes_list.count() >= 2),
      f"{sb.seasons_list.count()} Staffeln, {sb.episodes_list.count()} Folgen")
warte_bis(app, lambda: sb.series_list.count() == 2, 3.0)
aktuell = sb.series_list.currentItem()
pruef("Serie: bleibt nach dem Laden der Gesamtliste ausgewaehlt",
      aktuell is not None and aktuell.data(Qt.UserRole) == "42",
      aktuell.text() if aktuell else "keine Auswahl")
pruef("Serie: Suche hat nichts selbst abgespielt", player.aufrufe == [], str(player.aufrufe))
sb._letzte_aktivierung = 0.0
sb._on_episode_double_clicked(sb.episodes_list.item(0))
pruef("Serie: Folge spielt ueber den Abspielkern mit Staffel",
      len(kern_aufrufe) == 1 and kern_aufrufe[0]["url"].endswith("/series/nutzer/geheim/100.mkv")
      and len(kern_aufrufe[0]["folgen"] or []) == 2,
      str([(k["url"][-20:], len(k["folgen"] or [])) for k in kern_aufrufe]))
pruef("Serie: Bedienung freigeschaltet", bedienung_frei())

# --- Live ------------------------------------------------------------------
bedienung_sperren()
player.aufrufe.clear()
kern_aufrufe.clear()
treffer_aktivieren({"type": "live", "name": "Testkanal", "stream_id": 9,
                    "logo": "", "category": "1", "url": None})
pruef("Live: Reiter Live TV ist aktiv",
      fenster.content_tabs.currentIndex() == mw_modul.TAB_LIVE_TV,
      f"Reiter {fenster.content_tabs.currentIndex()}")
pruef("Live: ueber den Abspielkern des Hauptfensters",
      len(kern_aufrufe) == 1 and kern_aufrufe[0]["url"] == "http://attrappe.invalid/live/9.ts"
      and not kern_aufrufe[0]["folgen"], str([k["url"] for k in kern_aufrufe]))
pruef("Live: Player bekam die Videoflaeche",
      player.aufrufe == [("http://attrappe.invalid/live/9.ts", wid)], str(player.aufrufe))
pruef("Live: Bedienung freigeschaltet", bedienung_frei())
pruef("Live: Titel in der Anzeige", "Testkanal" in fenster.now_playing_label.text(),
      fenster.now_playing_label.text())

# _play_channel nutzt denselben Kern
bedienung_sperren()
kern_aufrufe.clear()


class EinKanalConfig(AttrappenConfig):
    def get_channel(self, ch_id):
        return (ch_id, 1, "Listenkanal", "http://attrappe.invalid/live/77.ts",
                "", "1", "", "", "live")


fenster.config = EinKanalConfig()
kanal_item = QListWidgetItem("Listenkanal")
kanal_item.setData(Qt.UserRole, 77)
fenster._play_channel(kanal_item)
pruef("Live TV: _play_channel nutzt denselben Kern",
      len(kern_aufrufe) == 1 and kern_aufrufe[0]["url"].endswith("/live/77.ts"))
pruef("Live TV: Bedienung freigeschaltet", bedienung_frei())

print(f"\n{ok} OK, {fail} FEHLER", flush=True)
fenster.close()
warte(app, 0.3)
os._exit(0 if fail == 0 else 1)
