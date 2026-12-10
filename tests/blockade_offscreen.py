#!/usr/bin/env python3
"""Prüfung: Der Bedienfaden blockiert nie — weder bei totem Server noch bei hängendem libVLC.

Läuft ohne Bildschirm (QT_QPA_PLATFORM=offscreen), ohne echten Anbieter und
ohne Netz nach draußen. Der "tote Server" ist ein lokaler Socket, der
Verbindungen annimmt und nie antwortet. Die Datenbank ist eine frische
Wegwerf-Datenbank in einem temporären HOME mit erfundenen Kanälen.
libVLC wird durch eine Attrappe ersetzt, deren video_set_spu fünf Sekunden
hängt und dabei — wie libVLC — die Eingabesperre hält.

Gemessen wird mit einem QTimer-Herzschlag (alle 20 ms): jede Lücke über
200 ms zählt als Blockade. Bei einer Blockade schreibt ein Wächterfaden den
Stapel des Bedienfadens mit, damit die Stelle sofort sichtbar ist.

Aufruf (aus dem Projektordner):
    QT_QPA_PLATFORM=offscreen .venv/bin/python tests/blockade_offscreen.py
Ausgabe: je Prüfsatz OK oder FEHLER, am Ende "ERGEBNIS: n/m bestanden".
Rückgabewert 0 nur, wenn alles bestanden ist.
"""

import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Wegwerf-HOME, bevor config.py die Pfade festlegt: die echte Datenbank des
# Nutzers wird nie angefasst.
_HOME = tempfile.mkdtemp(prefix="smartrplay-blockade-")
os.environ["HOME"] = _HOME

HIER = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HIER, "..", "src"))

LUECKE_GRENZE = 0.2  # Sekunden

# ---------------------------------------------------------------------------
# Toter Server: nimmt an, antwortet nie
# ---------------------------------------------------------------------------
_srv = socket.socket()
_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
_srv.bind(("127.0.0.1", 0))
_srv.listen(100)
TOTER_PORT = _srv.getsockname()[1]
_gehalten = []


def _annehmen():
    while True:
        try:
            verbindung, _ = _srv.accept()
            _gehalten.append(verbindung)
        except OSError:
            return


threading.Thread(target=_annehmen, daemon=True).start()

# ---------------------------------------------------------------------------
# Wegwerf-Datenbank mit veraltetem Cache (älter als eine Stunde)
# ---------------------------------------------------------------------------
from config import Config  # noqa: E402

_cfg = Config()
_pid = _cfg.add_provider("Testanbieter", "xtream", f"http://127.0.0.1:{TOTER_PORT}", "nutzer", "geheim")
_kanaele = [{
    "name": f"Testkanal {i}", "url": f"http://127.0.0.1:{TOTER_PORT}/live/x/y/{i}.ts",
    "category": "Test", "tvg_id": str(1000 + i), "type": "live",
} for i in range(300)]
_cfg.add_channels_for_type(_pid, _kanaele, "live")
_cfg.save_cache_meta(_pid, "live", len(_kanaele))
with sqlite3.connect(str(Config.DB_PATH)) as _conn:
    _conn.execute("UPDATE cache_meta SET cached_at = datetime('now', '-3 days')")
_cfg.set_setting("letzter_provider", str(_pid))

# ---------------------------------------------------------------------------
# Anwendung offscreen, Debug-Server durch Attrappe ersetzt (Port 8421 kann
# von der laufenden App des Nutzers belegt sein)
# ---------------------------------------------------------------------------
from PyQt5.QtWidgets import QApplication  # noqa: E402
from PyQt5.QtCore import QTimer, QEventLoop, QThread  # noqa: E402

import main_window as mw  # noqa: E402
import fadenpark  # noqa: E402


class _DebugAttrappe:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def is_running(self):
        return False


mw.DebugServer = _DebugAttrappe

app = QApplication(sys.argv)
HAUPT = threading.get_ident()

# Herzschlag und Wächter
_letzter = [time.monotonic()]
_luecken = []
_stapel = []


def _schlag():
    jetzt = time.monotonic()
    if jetzt - _letzter[0] > LUECKE_GRENZE:
        _luecken.append(round(jetzt - _letzter[0], 3))
    _letzter[0] = jetzt


_herz = QTimer()
_herz.timeout.connect(_schlag)
_herz.start(20)


def _waechter():
    gemeldet = None
    while True:
        time.sleep(0.05)
        if time.monotonic() - _letzter[0] > 0.3 and _letzter[0] != gemeldet:
            gemeldet = _letzter[0]
            rahmen = sys._current_frames().get(HAUPT)
            if rahmen is not None:
                _stapel.append("".join(traceback.format_stack(rahmen)[-6:]))


threading.Thread(target=_waechter, daemon=True).start()


def laufen(sekunden):
    """Ereignisschleife eine Weile laufen lassen."""
    schleife = QEventLoop()
    QTimer.singleShot(int(sekunden * 1000), schleife.quit)
    schleife.exec_()


def luecken_zuruecksetzen():
    _letzter[0] = time.monotonic()
    del _luecken[:]
    del _stapel[:]


ERGEBNISSE = []


def pruefe(name, ok, messwert):
    ERGEBNISSE.append(bool(ok))
    print(f"{'OK     ' if ok else 'FEHLER '} {name:62s} {messwert}", flush=True)
    if not ok and _stapel:
        print("        Stapel des Bedienfadens bei der Blockade:\n" + _stapel[-1], flush=True)


def ms(t0):
    return (time.monotonic() - t0) * 1000


# ---------------------------------------------------------------------------
# 1. Start bei totem Server
# ---------------------------------------------------------------------------
t0 = time.monotonic()
fenster = mw.MainWindow()
fenster.show()
dauer_start = ms(t0)
luecken_zuruecksetzen()
pruefe("1  Fenster steht trotz totem Server sofort", dauer_start < 1500, f"{dauer_start:.0f} ms")

laufen(0.5)
pruefe("2  Gespeicherte Liste ist nach 0,5 s sichtbar",
       fenster.channel_list.count() >= 300, f"{fenster.channel_list.count()} Zeilen")

# Anmeldung scheitert nach höchstens 2 x 4 s + 0,5 s
laufen(10)
pruefe("3  Hinweis 'Server nicht erreichbar, zeige gespeicherte Liste'",
       fenster.server_hinweis.isVisible()
       and "Server nicht erreichbar, zeige gespeicherte Liste" in fenster.server_hinweis_text.text(),
       repr(fenster.server_hinweis_text.text()[:70]))
pruefe("4  Kein modaler Dialog", app.activeModalWidget() is None, repr(app.activeModalWidget()))
pruefe("5  Späterer erneuter Versuch ist geplant", fenster._wiederholung_timer.isActive(),
       f"in {fenster._wiederholung_timer.remainingTime()} ms")
pruefe("6  Liste bleibt nach dem Fehlschlag stehen", fenster.channel_list.count() >= 300,
       f"{fenster.channel_list.count()} Zeilen")
pruefe("7  Ereignisschleife reaktiv während Anmeldung (Lücken < 200 ms)",
       not _luecken, f"Lücken: {_luecken}")

# ---------------------------------------------------------------------------
# 2. Kanalklicks: jeder startet einen EPG-Abruf gegen den toten Server
# ---------------------------------------------------------------------------
luecken_zuruecksetzen()
dauern = []
for zeile in range(4):
    eintrag = fenster.channel_list.item(zeile)
    t0 = time.monotonic()
    fenster._on_channel_click(eintrag)
    dauern.append(round(ms(t0)))
    app.processEvents()
laufen(0.3)
pruefe("8  Vier Kanalklicks bei hängendem EPG-Abruf je < 200 ms",
       max(dauern) < 200, f"{dauern} ms, geparkt: {fadenpark.anzahl_geparkt()}")
pruefe("9  Keine Lücken beim Durchklicken", not _luecken, f"Lücken: {_luecken}")

# ---------------------------------------------------------------------------
# 3. Fadenpark im Bedienfaden: kein langes wait()
# ---------------------------------------------------------------------------


class _LangerFaden(QThread):
    def run(self):
        time.sleep(2)


faden = _LangerFaden()
faden.start()
t0 = time.monotonic()
fadenpark.entsorge_faden(faden, wartezeit_ms=3000, name="LangerFaden")
pruefe("10 entsorge_faden(3000 ms) im Bedienfaden kehrt sofort zurück",
       ms(t0) < 150, f"{ms(t0):.0f} ms")

# ---------------------------------------------------------------------------
# 4. Untertitel bei hängendem libVLC
# ---------------------------------------------------------------------------


class _HaengendesLibvlc:
    """Attrappe des vlc.MediaPlayer. Wie libVLC hält jeder Aufruf die
    Eingabesperre; video_set_spu hängt fünf Sekunden darin."""

    def __init__(self):
        self.sperre = threading.Lock()
        self.spu = 3
        self.spu_aufrufe = []

    def _kurz(self, wert):
        with self.sperre:
            return wert

    def video_set_spu(self, spur):
        with self.sperre:
            time.sleep(5)
            self.spu = spur
            self.spu_aufrufe.append(spur)
            return 0

    def get_state(self):
        import vlc
        return self._kurz(vlc.State.Playing)

    def get_time(self):
        return self._kurz(5000)

    def get_length(self):
        return self._kurz(0)

    def is_seekable(self):
        return self._kurz(0)

    def audio_get_track_description(self):
        return self._kurz([(-1, b"Disable"), (1, b"Deutsch")])

    def video_get_spu_description(self):
        return self._kurz([(-1, b"Disable"), (3, b"Deutsch UT")])

    def audio_get_track(self):
        return self._kurz(1)

    def video_get_spu(self):
        return self._kurz(self.spu)

    def audio_set_track(self, spur):
        return self._kurz(0)

    def audio_set_volume(self, wert):
        return self._kurz(0)

    def audio_set_mute(self, wert):
        return self._kurz(None)

    def set_pause(self, wert):
        return self._kurz(None)

    def stop(self):
        return self._kurz(None)

    def get_media(self):
        return None

    def release(self):
        return None


spieler = fenster.player
attrappe = _HaengendesLibvlc()
echter = spieler.player
spieler.player = attrappe
spieler.is_playing = True
spieler.current_url = "http://127.0.0.1/attrappe.ts"
fenster.audio_subtitle_bar.set_enabled(True)
fenster._lade_spuren_vom_player(erzwingen=True)
feld = fenster.audio_subtitle_bar.subtitle_combo
pruefe("11 Aktive Untertitelspur ist im Feld markiert",
       feld.currentData() == "3", f"markiert: {feld.currentText()!r} ({feld.currentData()})")

luecken_zuruecksetzen()
t0 = time.monotonic()
feld.setCurrentIndex(feld.findData("-1"))  # Nutzer wählt „Aus“
dauer_aus = ms(t0)
pruefe("12 Untertitel aus: Bedienung kehrt sofort zurück", dauer_aus < 200, f"{dauer_aus:.0f} ms")
pruefe("13 Feld zeigt sofort „Aus“", feld.currentData() == "-1", repr(feld.currentText()))

# Während libVLC noch in video_set_spu hängt, läuft alles weiter
t0 = time.monotonic()
for _ in range(3):
    fenster._check_player()
    fenster._lade_spuren_vom_player(erzwingen=True)
    fenster._toggle_mute()
    fenster._toggle_mute()
dauer_bedienung = ms(t0)
pruefe("14 Taktgeber, Spurabfrage, Stummschalten bei hängendem libVLC",
       dauer_bedienung < 300, f"{dauer_bedienung:.0f} ms für 3 Runden")
t0 = time.monotonic()
spieler.stop()
gestartet = spieler.play("http://127.0.0.1/attrappe2.ts")
dauer_neu = ms(t0)
pruefe("15 stop() und play() bei hängendem libVLC blockieren nicht",
       dauer_neu < 700 and gestartet, f"{dauer_neu:.0f} ms, play()={gestartet}")
laufen(1.0)
pruefe("16 Ereignisschleife reaktiv während libVLC hängt", not _luecken, f"Lücken: {_luecken}")

# Die Wahl wird im Hintergrund nachgeholt
laufen(4.5)
pruefe("17 libVLC hat „Aus“ nach dem Hängen übernommen",
       attrappe.spu_aufrufe[:1] == [-1], f"Aufrufe: {attrappe.spu_aufrufe}")

# Aufräumen ohne echten libVLC-Aufruf auf der Attrappe
spieler.player = echter

bestanden = sum(ERGEBNISSE)
print(f"\nERGEBNIS: {bestanden}/{len(ERGEBNISSE)} bestanden", flush=True)
os._exit(0 if bestanden == len(ERGEBNISSE) else 1)
