#!/usr/bin/env python3
"""SMarTrPlay - VLC Player Backend (libvlc über python-vlc).

Ersetzt das ffplay-Unterprozess-Backend aus player.py. ffplay liest Tasten
nur aus seinem eigenen SDL-Fenster, deshalb waren Pause, Spulen, Stummschalten
und Lautstärke über die Standardeingabe wirkungslos. Dieses Backend steuert
libvlc direkt: jeder Befehl wirkt sofort auf die laufende Wiedergabe, und
Position sowie Dauer sind abfragbar.
"""

import logging
import os
import queue
import subprocess
import threading
import time

import vlc

logger = logging.getLogger('SMarTrPlay')

# Argumente für die einzige vlc.Instance dieses Backends.
#
# Bewusst NICHT gesetzt: "--no-xlib".
# Begründung: play() bettet das Videobild per set_xwindow() in ein Qt-Fenster
# ein. Dafür braucht der X11-Videotreiber von libvlc eine eigene Xlib-Verbindung.
# Mit "--no-xlib" kann libvlc das Fremdfenster nicht übernehmen, das eingebettete
# Qt-Fenster bleibt schwarz. Im Einbettungstest mit Xvfb wurde nachgewiesen:
# ohne "--no-xlib" rendert libvlc in das Qt-Fenster, mit "--no-xlib" schlägt
# das Einbetten fehl. Der kopflose Selbsttest mit Dummy-Ausgaben läuft mit
# beiden Varianten, für die grafische Anwendung ist nur die Variante ohne
# "--no-xlib" brauchbar.
#
# "--quiet": libvlc schreibt keine Meldungen auf die Konsole, Fehler laufen
#            über self.last_error und das Protokoll.
# "--network-caching=3000": 3000 Millisekunden Netzpuffer, vorgeschrieben für
#            IPTV-Streams, damit schwankende Quellen nicht sofort abreißen.
# "--no-video-title-show": der Medientitel wird nicht ins laufende Bild gezeichnet.
VLC_ARGS = (
    "--quiet",
    "--network-caching=3000",
    "--no-video-title-show",
)

# Wie lange der Bedienfaden hoechstens auf libVLC wartet, in Sekunden.
#
# Warum es diese Grenzen gibt: libVLC haelt in fast jedem Aufruf die Sperre
# des Eingabefadens (lock_input). stop() und set_media() halten sie, waehrend
# sie auf das Ende des alten Eingabefadens warten. Haengt dieser in einem
# stockenden Netzstrom, warten ALLE weiteren Aufrufe mit, auch get_time(),
# video_set_spu() oder audio_get_track_description(). Liefen sie im
# Bedienfaden, stuende die ganze Oberflaeche: Untertitel liessen sich nicht
# ausschalten, das Menue reagierte nicht, GNOME bot "Beenden erzwingen" an.
# Deshalb laeuft jeder libVLC-Aufruf in einem eigenen Arbeitsfaden, und der
# Bedienfaden wartet nur kurz auf das Ergebnis.
ABFRAGE_WARTEZEIT = 0.15   # Lesen: Zustand, Position, Spuren
BEFEHL_WARTEZEIT = 0.15    # Setzen: Spur, Untertitel, Lautstaerke, Pause
START_WARTEZEIT = 0.4      # play(): stop, set_media und play in einem Zug
FREIGABE_WARTEZEIT = 1.5   # release() beim Programmende
# Ab dieser Laufzeit gilt ein Auftrag als haengend. Dann fragt der
# Bedienfaden libVLC gar nicht erst und nimmt den zuletzt bekannten Stand.
HAENGT_AB = 0.1
# So viele wartende Auftraege gelten ebenfalls als Stau.
STAU_AB = 8


class _Auftrag:
    """Ein libVLC-Aufruf in der Warteschlange des Arbeitsfadens."""

    __slots__ = ("funktion", "name", "fertig", "wert", "fehler")

    def __init__(self, funktion, name):
        self.funktion = funktion
        self.name = name
        self.fertig = threading.Event()
        self.wert = None
        self.fehler = None


class VlcArbeitsfaden:
    """Fuehrt libVLC-Aufrufe der Reihe nach in einem eigenen Faden aus.

    Die Reihenfolge bleibt erhalten (stop vor set_media vor play). Der Faden
    ist ein Daemon: haengt libVLC beim Programmende, haelt er den Prozess
    nicht auf.
    """

    def __init__(self, name="VlcArbeitsfaden"):
        self._schlange = queue.Queue()
        self._aktiv_seit = None
        self._aktiv_name = ""
        self._faden = threading.Thread(target=self._schleife, name=name, daemon=True)
        self._faden.start()

    def _schleife(self):
        while True:
            auftrag = self._schlange.get()
            if auftrag is None:
                return
            self._aktiv_name = auftrag.name
            self._aktiv_seit = time.monotonic()
            try:
                auftrag.wert = auftrag.funktion()
            except Exception as fehler:
                auftrag.fehler = fehler
            finally:
                self._aktiv_seit = None
                auftrag.fertig.set()

    def einreihen(self, funktion, name=""):
        """Auftrag anhaengen und sofort zurueckkehren."""
        auftrag = _Auftrag(funktion, name)
        self._schlange.put(auftrag)
        return auftrag

    def haengt(self):
        """True, wenn der laufende Auftrag zu lange dauert oder sich Auftraege stauen."""
        seit = self._aktiv_seit
        if seit is not None and time.monotonic() - seit > HAENGT_AB:
            return True
        return self._schlange.qsize() > STAU_AB

    def haengender_auftrag(self):
        """Name des haengenden Auftrags, fuer Protokoll und Diagnose."""
        return self._aktiv_name if self._aktiv_seit is not None else ""

    def beenden(self):
        """Den Faden nach den bereits eingereihten Auftraegen enden lassen."""
        self._schlange.put(None)


class VlcPlayerBackend:
    """Wiedergabe-Backend auf Basis einer einzelnen vlc.Instance.

    Eine Instanz, ein MediaPlayer, ein Arbeitsfaden fuer alle libVLC-Aufrufe.
    Der Bedienfaden wartet nie laenger als die Grenzen oben; antwortet libVLC
    nicht rechtzeitig, liefern Abfragen den zuletzt bekannten Stand und
    Befehle laufen im Hintergrund zu Ende.
    Jede öffentliche Methode fängt ihre Ausnahmen ab; nach außen fliegt nie
    eine Ausnahme. Fehler landen in self.last_error, im Protokoll und sind
    über get_error() abfragbar.
    """

    def __init__(self, extra_args=None):
        """Backend anlegen und den MediaPlayer erzeugen.

        extra_args ist optional und nur für Tests gedacht (der kopflose
        Selbsttest übergibt "--vout=dummy" und "--aout=dummy", damit keine
        grafische Oberfläche nötig ist). Ohne Argument verhält sich der
        Konstruktor genau wie in der Pflicht-Schnittstelle vorgeschrieben.
        """
        # Von außen lesbare Eigenschaften
        self.current_url = None
        self.volume = 80
        self.is_playing = False
        self.last_error = ""

        # Interner Zustand
        self._muted = False
        self._pause_requested = False
        self._released = False
        self._window_id = None
        self._subtitle_file = None
        self._ytdl_process = None
        self._ytdl_pipe_read = None
        # Zuletzt bekannter Stand aus libVLC. Ihn liefern die Abfragen, wenn
        # libVLC gerade nicht antwortet.
        self._stand = self._grundstand()
        self.instance = None
        self.player = None
        self._arbeiter = VlcArbeitsfaden()
        try:
            argumente = list(VLC_ARGS)
            if extra_args:
                argumente.extend(str(a) for a in extra_args)
            self.instance = vlc.Instance(*argumente)
            if not self.instance:
                raise RuntimeError("vlc.Instance konnte nicht erzeugt werden")
            self.player = self.instance.media_player_new()
            if not self.player:
                raise RuntimeError("MediaPlayer konnte nicht erzeugt werden")
        except Exception as fehler:
            self.instance = None
            self.player = None
            self.last_error = "VLC-Initialisierung fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)

    # ------------------------------------------------------------------
    # Arbeitsfaden: kurze Wartezeit im Bedienfaden, Rest im Hintergrund
    # ------------------------------------------------------------------

    @staticmethod
    def _grundstand():
        return {
            "zustand": vlc.State.NothingSpecial,
            "zeit": 0,
            "laenge": 0,
            "spulbar": False,
            "ton": [],
            "ut": [],
            "ton_aktiv": -1,
            "ut_aktiv": -1,
        }

    def _lesen(self, name, funktion):
        """Abfrage im Arbeitsfaden. Liefert (True, Wert) oder (False, None).

        Haengt libVLC bereits, wird gar nicht erst gefragt; der Aufrufer
        nimmt dann den gemerkten Stand.
        """
        if self.player is None or self._released or self._arbeiter.haengt():
            return (False, None)
        auftrag = self._arbeiter.einreihen(funktion, name)
        if not auftrag.fertig.wait(ABFRAGE_WARTEZEIT):
            logger.debug("libVLC-Abfrage %s antwortet nicht rechtzeitig", name)
            return (False, None)
        if auftrag.fehler is not None:
            logger.debug("libVLC-Abfrage %s fehlgeschlagen: %s", name, auftrag.fehler)
            return (False, None)
        return (True, auftrag.wert)

    def _befehl(self, name, funktion, wartezeit=BEFEHL_WARTEZEIT):
        """Befehl im Arbeitsfaden einreihen und hoechstens kurz warten.

        Liefert (fertig, Wert, Fehler). fertig=False heisst: der Befehl laeuft
        noch im Hintergrund und wird dort zu Ende gefuehrt, der Bedienfaden
        ist frei.
        """
        haengt = self._arbeiter.haengt()
        auftrag = self._arbeiter.einreihen(funktion, name)
        if haengt:
            # Je Haenger nur eine Warnung, sonst fuellt der Sekundentakt das Protokoll
            haenger = self._arbeiter.haengender_auftrag()
            if haenger != getattr(self, "_gemeldeter_haenger", None):
                self._gemeldeter_haenger = haenger
                logger.warning(
                    "libVLC haengt in '%s', Befehle laufen im Hintergrund nach (zuerst %s)",
                    haenger, name,
                )
            return (False, None, None)
        if auftrag.fertig.wait(wartezeit):
            return (True, auftrag.wert, auftrag.fehler)
        logger.info("libVLC-Befehl %s dauert, er laeuft im Hintergrund zu Ende", name)
        return (False, None, None)

    def libvlc_haengt(self):
        """True, wenn libVLC gerade in einem Aufruf festhaengt (fuer Anzeige und Tests)."""
        return self._arbeiter.haengt()

    # ------------------------------------------------------------------
    # Wiedergabe steuern
    # ------------------------------------------------------------------

    def play(self, url, window_id=None):
        """Medium laden und abspielen.

        window_id ist eine X11-Fenster-ID (int) aus Qt winId(). Ist sie
        gesetzt, wird das Videobild mit set_xwindow() in dieses Fenster
        eingebettet. Der Netzpuffer steht über die Instanz-Argumente auf
        3000 Millisekunden. Bei einem Fehler wird False geliefert und
        self.last_error gesetzt. Antwortet libVLC nicht innerhalb von
        START_WARTEZEIT (alter Strom haengt beim Anhalten), laeuft der Start
        im Arbeitsfaden weiter und play() liefert True.
        """
        if self._released:
            self.last_error = "Backend wurde bereits freigegeben"
            logger.error(self.last_error)
            return False
        try:
            if self.player is None:
                self.last_error = "Kein MediaPlayer vorhanden, play() abgelehnt"
                logger.error(self.last_error)
                return False
            if not url:
                self.last_error = "play() ohne URL aufgerufen"
                logger.error(self.last_error)
                return False

            alter_ytdl = self._ytdl_abgeben()
            adresse = str(url)
            self.current_url = adresse
            if window_id is not None and int(window_id) != 0:
                self._window_id = int(window_id)
            fenster = self._window_id
            untertitel = None
            if self._subtitle_file and os.path.isfile(self._subtitle_file):
                # Gemerkte Untertiteldatei einmalig an dieses Medium hängen
                untertitel = self._subtitle_file
                self._subtitle_file = None
            lautstaerke = self.volume
            stumm = self._muted

            def starten():
                self._ytdl_aufraeumen(alter_ytdl)
                self.player.stop()
                medium = self.instance.media_new(adresse)
                try:
                    if untertitel:
                        medium.add_option(":sub-file=%s" % untertitel)
                    self.player.set_media(medium)
                finally:
                    medium.release()
                if fenster is not None:
                    self.player.set_xwindow(fenster)
                    # Qt soll Eingaben behalten, sonst schluckt das eingebettete
                    # libvlc-Fenster Tastatur und Maus und die Bedienelemente
                    # der Anwendung wären tot.
                    try:
                        self.player.video_set_key_input(False)
                        self.player.video_set_mouse_input(False)
                    except Exception:
                        pass
                # Gespeicherte Lautstärke und Stummschaltung sofort anwenden,
                # damit der neue Stream mit den erwarteten Werten startet.
                try:
                    self.player.audio_set_volume(lautstaerke)
                    self.player.audio_set_mute(stumm)
                except Exception:
                    # Ohne aktive Audiospur lehnt libvlc das Setzen ab; die Werte
                    # bleiben gemerkt und gelten, sobald Ton da ist.
                    pass
                rueckgabe = self.player.play()
                if rueckgabe != 0:
                    logger.error("libvlc hat die Wiedergabe abgelehnt (Rückgabe %s)", rueckgabe)
                return rueckgabe

            # Neuer Strom: der alte Spurstand gilt nicht mehr
            self._stand = self._grundstand()
            self._stand["zustand"] = vlc.State.Opening
            self.is_playing = True
            self._pause_requested = False
            fertig, rueckgabe, fehler = self._befehl("play", starten, START_WARTEZEIT)
            if fertig and (fehler is not None or rueckgabe != 0):
                if fehler is not None:
                    self.last_error = "play() fehlgeschlagen: %s" % fehler
                else:
                    self.last_error = "libvlc hat die Wiedergabe abgelehnt (Rückgabe %s)" % rueckgabe
                logger.error(self.last_error)
                self.current_url = None
                self.is_playing = False
                self._stand["zustand"] = vlc.State.Error
                return False
            self.last_error = ""
            return True
        except Exception as fehler:
            self.last_error = "play() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            return False

    def stop(self):
        """Wiedergabe anhalten, yt-dlp-Rohr schließen und Medium entladen.

        Kehrt sofort zurück; haengt libVLC beim Anhalten eines stockenden
        Stroms, fuehrt der Arbeitsfaden das Anhalten zu Ende.
        """
        if self._released:
            return
        try:
            alter_ytdl = self._ytdl_abgeben()
            if self.player is not None:
                def anhalten():
                    self._ytdl_aufraeumen(alter_ytdl)
                    self.player.stop()
                fertig, _, fehler = self._befehl("stop", anhalten)
                if fertig and fehler is not None:
                    raise fehler
            else:
                self._ytdl_aufraeumen(alter_ytdl)
        except Exception as fehler:
            self.last_error = "stop() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
        self.is_playing = False
        self._pause_requested = False
        self.current_url = None
        self._stand["zustand"] = vlc.State.Stopped

    def pause(self):
        """Zwischen Pause und Weiter umschalten, ohne die Wiedergabe neu zu starten."""
        self.set_paused(not self.is_paused())

    def set_paused(self, paused):
        """Pausezustand setzen (True = Pause, False = Weiter)."""
        if self._released:
            return
        try:
            if self.player is None:
                return
            wert = 1 if paused else 0
            fertig, _, fehler = self._befehl("set_pause", lambda: self.player.set_pause(wert))
            if fertig and fehler is not None:
                raise fehler
            # libvlc übernimmt den Befehl asynchron; die Absicht wird gemerkt,
            # damit is_paused() direkt nach dem Aufruf bereits das Ziel meldet.
            self._pause_requested = bool(paused) and self.is_playing
        except Exception as fehler:
            self.last_error = "set_paused() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)

    def _zustand(self):
        """libVLC-Zustand, bei haengendem libVLC der zuletzt bekannte."""
        ok, zustand = self._lesen("get_state", lambda: self.player.get_state())
        if ok:
            self._stand["zustand"] = zustand
            return zustand
        return self._stand["zustand"]

    def is_paused(self):
        """True, solange die Wiedergabe pausiert ist."""
        try:
            if self.player is None:
                return False
            zustand = self._zustand()
            if zustand == vlc.State.Paused:
                return True
            # Während der Umschaltphase (Öffnen, Puffern, Spielen) gilt die
            # gemerkte Absicht, bis libvlc den Zustand übernommen hat.
            if self._pause_requested and zustand in (
                vlc.State.Playing,
                vlc.State.Buffering,
                vlc.State.Opening,
            ):
                return True
            return False
        except Exception as fehler:
            logger.debug("is_paused() fehlgeschlagen: %s", fehler)
            return False

    def seek_relative(self, seconds):
        """Relativ spulen, negative Werte spulen zurück. Nur bei spulbarem Medium."""
        try:
            if self.player is None:
                return
            schritt_ms = int(seconds) * 1000

            def spulen():
                if self.player.is_seekable() != 1:
                    return
                jetzt_ms = self.player.get_time()
                self.player.set_time(max(0, int(jetzt_ms) + schritt_ms))

            fertig, _, fehler = self._befehl("seek_relative", spulen)
            if fertig and fehler is not None:
                raise fehler
        except Exception as fehler:
            self.last_error = "seek_relative() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)

    def seek_to(self, seconds):
        """Absolut auf ganze Sekunden springen. Nur bei spulbarem Medium."""
        try:
            if self.player is None:
                return
            ziel_ms = max(0, int(seconds)) * 1000

            def springen():
                if self.player.is_seekable() != 1:
                    return
                self.player.set_time(ziel_ms)

            fertig, _, fehler = self._befehl("seek_to", springen)
            if fertig and fehler is not None:
                raise fehler
        except Exception as fehler:
            self.last_error = "seek_to() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)

    def is_seekable(self):
        """True, wenn das aktuelle Medium spulbar ist (Live-Streams sind es nicht)."""
        try:
            if self.player is None:
                return False
            ok, wert = self._lesen("is_seekable", lambda: self.player.is_seekable())
            if ok:
                self._stand["spulbar"] = (wert == 1)
            return self._stand["spulbar"]
        except Exception as fehler:
            logger.debug("is_seekable() fehlgeschlagen: %s", fehler)
            return False

    def get_position(self):
        """(Position in ganzen Sekunden, Dauer in ganzen Sekunden).

        Bei Live-Streams oder unbekannter Dauer ist die Dauer 0.
        """
        try:
            if self.player is None:
                return (0, 0)
            ok, werte = self._lesen(
                "get_position", lambda: (self.player.get_time(), self.player.get_length())
            )
            if ok:
                position_ms, dauer_ms = werte
                self._stand["zeit"] = int(position_ms) // 1000 if position_ms and position_ms > 0 else 0
                self._stand["laenge"] = int(dauer_ms) // 1000 if dauer_ms and dauer_ms > 0 else 0
            return (self._stand["zeit"], self._stand["laenge"])
        except Exception as fehler:
            logger.debug("get_position() fehlgeschlagen: %s", fehler)
            return (0, 0)

    # ------------------------------------------------------------------
    # Ton
    # ------------------------------------------------------------------

    def set_volume(self, volume):
        """Lautstärke 0 bis 100 setzen, wirkt sofort auf die laufende Wiedergabe."""
        try:
            wert = max(0, min(100, int(volume)))
        except (TypeError, ValueError):
            return
        self.volume = wert
        try:
            if self.player is not None and not self._released:
                # Ohne aktive Audiospur nimmt libvlc den Wert nicht an; er bleibt
                # gemerkt und wird beim nächsten play() erneut angewendet.
                self._befehl("audio_set_volume", lambda: self.player.audio_set_volume(wert))
        except Exception as fehler:
            logger.debug("audio_set_volume fehlgeschlagen: %s", fehler)

    def get_volume(self):
        """Gemerkte Lautstärke 0 bis 100, deckungsgleich mit dem an libvlc übergebenen Wert."""
        return self.volume

    def mute(self):
        """Stummschaltung umschalten."""
        self.set_muted(not self.is_muted())

    def set_muted(self, muted):
        """True = stumm schalten, False = Ton einschalten."""
        self._muted = bool(muted)
        wert = self._muted
        try:
            if self.player is not None and not self._released:
                self._befehl("audio_set_mute", lambda: self.player.audio_set_mute(wert))
        except Exception as fehler:
            logger.debug("audio_set_mute fehlgeschlagen: %s", fehler)

    def is_muted(self):
        """True, wenn die Wiedergabe stummgeschaltet ist."""
        return self._muted

    def is_running(self):
        """True, solange tatsächlich abgespielt oder pausiert wird."""
        try:
            if self.player is None or self._released or not self.is_playing:
                return False
            zustand = self._zustand()
            return zustand in (
                vlc.State.Playing,
                vlc.State.Paused,
                vlc.State.Opening,
                vlc.State.Buffering,
            )
        except Exception as fehler:
            logger.debug("is_running() fehlgeschlagen: %s", fehler)
            return False

    # ------------------------------------------------------------------
    # Tonspuren und Untertitel
    # ------------------------------------------------------------------

    def _spuren_lesen(self):
        """Laeuft im Arbeitsfaden: alle Spurangaben in einem Zug."""
        ton = []
        for spur_id, name in self.player.audio_get_track_description() or []:
            if int(spur_id) == -1:
                continue  # libvlc-Eintrag "Disable" ist keine echte Tonspur
            ton.append((int(spur_id), self._spurname(name)))
        ut = []
        for spur_id, name in self.player.video_get_spu_description() or []:
            if int(spur_id) == -1:
                ut.append((-1, "Aus"))
            else:
                ut.append((int(spur_id), self._spurname(name)))
        if not any(spuren_id == -1 for spuren_id, _ in ut):
            # Der Ausschalter gehört auch dann in die Liste, wenn libvlc
            # ihn gerade nicht meldet.
            ut.insert(0, (-1, "Aus"))
        return {
            "ton": ton,
            "ut": ut,
            "ton_aktiv": int(self.player.audio_get_track()),
            "ut_aktiv": int(self.player.video_get_spu()),
        }

    def get_track_state(self):
        """Ton- und Untertitelspuren samt aktiver Spur in einem Zug.

        Liefert ein Wörterbuch mit "ton", "ut" (Listen aus (id, Name)),
        "ton_aktiv", "ut_aktiv" (id, -1 = keine/aus) und "frisch" (False,
        wenn libVLC nicht antwortete und der gemerkte Stand geliefert wird).
        """
        try:
            ok, werte = (False, None)
            if self.player is not None:
                ok, werte = self._lesen("spuren", self._spuren_lesen)
            if ok:
                self._stand.update(werte)
            return {
                "ton": list(self._stand["ton"]),
                "ut": list(self._stand["ut"]) or [(-1, "Aus")],
                "ton_aktiv": self._stand["ton_aktiv"],
                "ut_aktiv": self._stand["ut_aktiv"],
                "frisch": bool(ok),
            }
        except Exception as fehler:
            logger.debug("get_track_state() fehlgeschlagen: %s", fehler)
            return {"ton": [], "ut": [(-1, "Aus")], "ton_aktiv": -1, "ut_aktiv": -1, "frisch": False}

    def get_audio_tracks(self):
        """Verfügbare Tonspuren als Liste von (id, Name)."""
        return self.get_track_state()["ton"]

    def get_subtitle_tracks(self):
        """Verfügbare Untertitelspuren als Liste von (id, Name). id -1 bedeutet aus."""
        return self.get_track_state()["ut"]

    def set_audio_track(self, track_id):
        """Tonspur wählen. Liefert False, wenn libvlc die Spur nicht annimmt.

        Antwortet libVLC nicht sofort, wird die Wahl im Hintergrund
        nachgeholt und True geliefert.
        """
        try:
            if self.player is None or self._released:
                return False
            spur = int(track_id)

            def setzen():
                rueckgabe = self.player.audio_set_track(spur)
                if rueckgabe != 0:
                    logger.error("Tonspur %s nicht wählbar (Rückgabe %s)", spur, rueckgabe)
                return rueckgabe

            self._stand["ton_aktiv"] = spur
            fertig, rueckgabe, fehler = self._befehl("audio_set_track", setzen)
            if not fertig:
                return True
            if fehler is not None:
                raise fehler
            if rueckgabe == 0:
                return True
            self.last_error = "Tonspur %s nicht wählbar (Rückgabe %s)" % (track_id, rueckgabe)
            return False
        except Exception as fehler:
            self.last_error = "set_audio_track() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            return False

    def set_subtitle_track(self, track_id):
        """Untertitelspur wählen, -1 schaltet die Untertitel aus.

        Antwortet libVLC nicht sofort, wird die Wahl im Hintergrund
        nachgeholt und True geliefert; die Oberfläche bleibt bedienbar.
        """
        try:
            if self.player is None or self._released:
                return False
            spur = int(track_id)

            def setzen():
                rueckgabe = self.player.video_set_spu(spur)
                if rueckgabe != 0:
                    logger.error("Untertitelspur %s nicht wählbar (Rückgabe %s)", spur, rueckgabe)
                return rueckgabe

            self._stand["ut_aktiv"] = spur
            fertig, rueckgabe, fehler = self._befehl("video_set_spu", setzen)
            if not fertig:
                return True
            if fehler is not None:
                raise fehler
            if rueckgabe == 0:
                return True
            self.last_error = "Untertitelspur %s nicht wählbar (Rückgabe %s)" % (track_id, rueckgabe)
            return False
        except Exception as fehler:
            self.last_error = "set_subtitle_track() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            return False

    def set_subtitle_file(self, path):
        """Untertiteldatei laden.

        Läuft gerade ein Medium, wird die Datei sofort an die laufende
        Wiedergabe gehängt. Ist noch nichts geladen, wird der Pfad gemerkt
        und beim nächsten play() als Option angehängt.
        """
        try:
            if not path or not os.path.isfile(path):
                self.last_error = "Untertiteldatei fehlt: %s" % path
                logger.error(self.last_error)
                return False
            self._subtitle_file = os.path.abspath(path)
            if self.player is None or self._released:
                return True
            pfad = self._subtitle_file

            def anhaengen():
                medium = self.player.get_media()
                if medium is None:
                    # Es ist kein Medium geladen, der Pfad gilt für den nächsten Start.
                    return None
                try:
                    adresse = "file://%s" % pfad
                    return vlc.libvlc_media_player_add_slave(
                        self.player, 0, adresse.encode("utf-8"), True
                    )
                finally:
                    medium.release()

            fertig, rueckgabe, fehler = self._befehl("add_slave", anhaengen)
            if not fertig:
                # Läuft im Hintergrund; der gemerkte Pfad bleibt als Rückfall
                return True
            if fehler is not None:
                raise fehler
            if rueckgabe is None:
                return True
            if rueckgabe == 0:
                # Sofort aktiv, ein erneutes Anhängen beim nächsten play()
                # derselben Quelle ist nicht nötig.
                self._subtitle_file = None
                return True
            # Hot-Anhängen fehlgeschlagen; der gemerkte Pfad greift beim
            # nächsten play() über die Option :sub-file=.
            self.last_error = "libvlc hat die Untertiteldatei nicht angenommen (Rückgabe %s)" % rueckgabe
            logger.error(self.last_error)
            return False
        except Exception as fehler:
            self.last_error = "set_subtitle_file() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            return False

    def set_subtitle_delay(self, delay_ms):
        """Untertitel-Versatz in Millisekunden setzen."""
        try:
            if self.player is None or self._released:
                return
            wert = int(delay_ms)
            fertig, _, fehler = self._befehl(
                "video_set_spu_delay", lambda: self.player.video_set_spu_delay(wert)
            )
            if fertig and fehler is not None:
                raise fehler
        except Exception as fehler:
            self.last_error = "set_subtitle_delay() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)

    # ------------------------------------------------------------------
    # Zustand und Fehler
    # ------------------------------------------------------------------

    def get_error(self):
        """Letzte Fehlermeldung oder leerer String."""
        return self.last_error

    def get_state(self):
        """Zustand als Text: playing, paused, stopped, ended, error oder buffering."""
        try:
            if self.player is None or self._released:
                return "stopped"
            zustand = self._zustand()
            if zustand == vlc.State.Playing:
                return "playing"
            if zustand == vlc.State.Paused:
                return "paused"
            if zustand == vlc.State.Ended:
                return "ended"
            if zustand == vlc.State.Error:
                return "error"
            if zustand in (vlc.State.Opening, vlc.State.Buffering):
                return "buffering"
            # Nichts Besonderes und Gestoppt laufen beide auf stopped hinaus.
            return "stopped"
        except Exception as fehler:
            logger.debug("get_state() fehlgeschlagen: %s", fehler)
            return "stopped"

    def release(self):
        """Alles freigeben, für das Programmende. Darf mehrfach aufgerufen werden.

        Wartet höchstens FREIGABE_WARTEZEIT; hängt libVLC, endet das Programm
        trotzdem (der Arbeitsfaden ist ein Daemon).
        """
        if self._released:
            return
        self._released = True
        self.is_playing = False
        self.current_url = None
        self._pause_requested = False
        alter_ytdl = self._ytdl_abgeben()
        spieler = self.player
        instanz = self.instance
        self.player = None
        self.instance = None

        def freigeben():
            try:
                self._ytdl_aufraeumen(alter_ytdl)
            except Exception as fehler:
                logger.error("yt-dlp-Bereinigung fehlgeschlagen: %s", fehler)
            if spieler is not None:
                try:
                    spieler.stop()
                except Exception as fehler:
                    logger.debug("stop() vor der Freigabe fehlgeschlagen: %s", fehler)
                try:
                    medium = spieler.get_media()
                    if medium is not None:
                        medium.release()
                except Exception:
                    pass
                spieler.release()
            if instanz is not None:
                instanz.release()

        auftrag = self._arbeiter.einreihen(freigeben, "release")
        self._arbeiter.beenden()
        if not auftrag.fertig.wait(FREIGABE_WARTEZEIT):
            logger.warning("libVLC gibt nicht rechtzeitig frei, das Programm endet trotzdem")
            return
        if auftrag.fehler is not None:
            self.last_error = "Player-Freigabe fehlgeschlagen: %s" % auftrag.fehler
            logger.error(self.last_error)

    # ------------------------------------------------------------------
    # YouTube und Netflix
    # ------------------------------------------------------------------

    def play_youtube(self, url):
        """YouTube abspielen: yt-dlp schreibt den Stream nach stdout, libvlc liest die Pipe.

        Schlägt das fehl (yt-dlp fehlt oder lehnt die Adresse ab), wird der
        Link mit xdg-open an den Browser übergeben.
        """
        if self._released:
            self.last_error = "Backend wurde bereits freigegeben"
            logger.error(self.last_error)
            return False
        prozess = None
        lese_fd = None
        try:
            if not url:
                self.last_error = "play_youtube() ohne URL aufgerufen"
                logger.error(self.last_error)
                return False
            self.stop()
            lese_fd, schreib_fd = os.pipe()
            try:
                prozess = subprocess.Popen(
                    ["yt-dlp", "--no-playlist", "-o", "-", str(url)],
                    stdout=schreib_fd,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
            except Exception as fehler:
                self.last_error = "yt-dlp nicht startbar: %s" % fehler
                logger.error(self.last_error)
                os.close(schreib_fd)
                os.close(lese_fd)
                return self._extern_oeffnen(url)
            # Nur yt-dlp hält die Schreibseite offen; im Elternprozess schließen,
            # damit libvlc das Datenende erkennt, sobald yt-dlp endet.
            os.close(schreib_fd)
            # play() ruft zuerst stop() und beendet damit nur noch ein altes
            # yt-dlp-Rohr; das neue Prozessobjekt wird erst nach Erfolg gemerkt.
            if self.play("fd://%d" % lese_fd):
                self._ytdl_process = prozess
                self._ytdl_pipe_read = lese_fd
                return True
            self._prozess_beenden(prozess)
            os.close(lese_fd)
            return self._extern_oeffnen(url)
        except Exception as fehler:
            self.last_error = "play_youtube() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            if prozess is not None:
                self._prozess_beenden(prozess)
            if lese_fd is not None:
                try:
                    os.close(lese_fd)
                except OSError:
                    pass
            return self._extern_oeffnen(url)

    def open_netflix(self, url):
        """Netflix-Link im Standardbrowser öffnen (DRM-Inhalte kann libvlc nicht abspielen)."""
        try:
            if not url:
                self.last_error = "open_netflix() ohne URL aufgerufen"
                logger.error(self.last_error)
                return False
            return self._extern_oeffnen(url)
        except Exception as fehler:
            self.last_error = "open_netflix() fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            return False

    # ------------------------------------------------------------------
    # Interne Hilfsfunktionen
    # ------------------------------------------------------------------

    @staticmethod
    def _spurname(name):
        """Spurname von libvlc (Bytes) in lesbaren Text wandeln."""
        if isinstance(name, bytes):
            return name.decode("utf-8", "replace")
        return str(name)

    def _ytdl_abgeben(self):
        """Laufendes yt-dlp-Paar (Prozess, Lese-Ende) aus dem Zustand nehmen.

        Läuft im Bedienfaden und blockiert nicht; das eigentliche Beenden
        übernimmt _ytdl_aufraeumen im Arbeitsfaden.
        """
        paar = (self._ytdl_process, self._ytdl_pipe_read)
        self._ytdl_process = None
        self._ytdl_pipe_read = None
        return paar

    def _ytdl_aufraeumen(self, paar):
        """yt-dlp-Prozess beenden und das Lese-Ende der Pipe schließen (wartet bis 0,4 s)."""
        prozess, lese_fd = paar
        if prozess is not None:
            self._prozess_beenden(prozess)
        if lese_fd is not None:
            try:
                os.close(lese_fd)
            except OSError:
                pass

    def _ytdl_beenden(self):
        """Laufenden yt-dlp-Prozess beenden und das Lese-Ende der Pipe schließen."""
        self._ytdl_aufraeumen(self._ytdl_abgeben())

    @staticmethod
    def _prozess_beenden(prozess):
        """Prozess höflich beenden und nach kurzer Frist erzwungen abschließen."""
        try:
            prozess.terminate()
        except Exception:
            pass
        try:
            prozess.wait(timeout=0.2)
            return
        except Exception:
            pass
        try:
            prozess.kill()
            prozess.wait(timeout=0.2)
        except Exception:
            pass

    def _extern_oeffnen(self, url):
        """Adresse mit xdg-open an den Browser übergeben."""
        try:
            subprocess.Popen(
                ["xdg-open", str(url)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
            self.current_url = str(url)
            return True
        except Exception as fehler:
            self.last_error = "xdg-open fehlgeschlagen: %s" % fehler
            logger.error(self.last_error)
            return False