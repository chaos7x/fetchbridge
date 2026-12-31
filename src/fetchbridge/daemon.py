"""Dämon-Modus: Inotify-Überwachung des Quellverzeichnisses, Config-Hot-Reload."""

import logging
import os
import signal
import sys
import time
from pathlib import Path

from fetchbridge import config
from fetchbridge.healthcheck import write_heartbeat, write_heartbeat_if_due
from fetchbridge.logging_setup import setup_logging
from fetchbridge.mover import (
    RETRY_INTERVAL_SEC,
    process_file,
    process_found_file,
    retry_pending,
    scan_existing_files,
)

logger = logging.getLogger(__name__)

_shutdown_requested = False


def _handle_shutdown_signal(signum, _frame):
    global _shutdown_requested
    logger.info(f"Signal {signal.Signals(signum).name} empfangen, beende nach der aktuellen Datei...")
    _shutdown_requested = True


def install_signal_handlers():
    """
    Registriert SIGTERM/SIGINT für einen sauberen Shutdown. `systemctl stop`
    (und `docker stop`) senden SIGTERM, das Python OHNE eigenen Handler nicht
    in ein KeyboardInterrupt übersetzt - der Prozess würde sofort und ohne
    jede Log-Zeile beendet, im ungünstigsten Fall mitten in einem nicht-
    atomaren shutil.copy2()-Fallback (siehe mover._move_file()), was eine
    halb geschriebene Datei in TARGET_DIR zurücklassen könnte. Der Handler
    lässt die gerade laufende process_file()-Verarbeitung bewusst fertig
    werden (dort wird nicht geprüft) und stoppt danach nur die Annahme
    weiterer Events - registriert auch für SIGINT, damit sich Ctrl+C
    identisch verhält.
    """
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)


def shutdown_requested():
    return _shutdown_requested


def _ensure_source_dir_ready():
    """
    Validiert source_dir vor dem Start des InotifyTree-Watchers: muss
    existieren, und innerhalb eines Containers zusätzlich ein echtes
    Docker-Volume sein statt nur das vom Dockerfile per `mkdir -p` fest
    angelegte Verzeichnis (siehe config._is_dedicated_mount()) - sonst würde
    der Dämon unbemerkt ein leeres, flüchtiges Verzeichnis überwachen, in das
    ohne Mount nie etwas hineinkommt. Auf Bare-Metal ist ein normales, nicht
    eigens gemountetes Verzeichnis dagegen der Normalfall und darf nicht
    fehlschlagen (siehe config._running_in_container()).
    Eigene Funktion statt Inline-Code in run_daemon(), damit dies isoliert
    testbar ist, ohne die (nur im Dämon-Modus benötigte) inotify-Bibliothek
    zu importieren.
    """
    if not config.SOURCE_DIR.is_dir():
        logger.critical(
            f"❌ source_dir existiert nicht oder ist kein Verzeichnis: '{config.SOURCE_DIR}'. "
            "Prüfe Docker-Volume-Mount sowie SOURCE_DIR in Env/Config. Beende Prozess."
        )
        sys.exit(1)

    if config._running_in_container() and not config._is_dedicated_mount(config.SOURCE_DIR):
        logger.critical(
            f"❌ source_dir '{config.SOURCE_DIR}' ist kein gemountetes Docker-Volume, sondern "
            "nur das vom Image selbst angelegte Verzeichnis - vermutlich fehlt das Volume im "
            "'docker run -v ...'/compose. Beende Prozess."
        )
        sys.exit(1)


def _mkdir_group_writable(path: Path) -> None:
    """
    Legt path an und erzwingt beim tatsächlichen Neuanlegen explizit 2775
    statt sich auf mkdir()s Standard-Mode zu verlassen: mkdir() allein würde
    das Gruppen-Schreibrecht durch das Prozess-Umask verlieren (Standard-
    Mode 0o777 wird umask-maskiert, z.B. auf 0o755 bei umask 022) - das
    Setgid-Bit selbst wird zwar vom Elternverzeichnis geerbt, das für die
    media-pipeline-Gruppe eigentlich nötige g+w aber nicht. Ohne das könnten
    tw-recorder/yt-upload (Gruppenmitglieder, aber nicht Owner) dort keine
    Dateien mehr ablegen/verschieben - exakt das Szenario, für das die
    2775-Rechte auf /srv/media-pipeline überhaupt eingeführt wurden.
    Nur beim tatsächlichen Neuanlegen gesetzt, sonst würde eine bewusste
    Admin-Anpassung überschrieben (derselbe Fix wie in debian/postinst.sh und
    tw-recorders _ensure_channel_dir()). Ein Fehlschlag beim mkdir() selbst
    wird bewusst NICHT abgefangen - das bleibt Sache der Aufrufer (teils
    fail-fast mit sys.exit(1), teils schon bisher ungefangen).
    """
    if path.is_dir():
        return
    # g+w über ein Umask von 002 beim mkdir() selbst, Setgid erbt das neue
    # Verzeichnis vom Elternverzeichnis: ein chmod(0o2775) allein scheitert
    # unter der systemd-Unit (RestrictSUIDSGID=true lehnt jedes chmod() mit
    # Setgid-Bit per seccomp mit EPERM ab), das Verzeichnis bliebe auf 2755.
    # chmod daher nur noch als Fallback, falls das Ergebnis trotzdem abweicht.
    old_umask = os.umask(0o002)
    try:
        path.mkdir(parents=True, exist_ok=True)
    finally:
        os.umask(old_umask)
    if (path.stat().st_mode & 0o7777) != 0o2775:
        try:
            path.chmod(0o2775)
        except OSError as e:
            logger.warning(f"Konnte Rechte von {path} nicht auf 2775 setzen: {e}")


def _ensure_target_dir_ready():
    """
    Legt target_dir bei Bedarf an und validiert innerhalb eines Containers
    zusätzlich, dass es sich um ein echtes Docker-Volume handelt statt nur
    um das vom Dockerfile fest angelegte Verzeichnis - ohne echtes Volume
    würden verschobene Dateien unbemerkt im flüchtigen Container-Layer
    landen und beim nächsten Neustart verloren gehen (schwerwiegender als
    bei source_dir, da bereits verarbeitete Dateien betroffen wären).
    """
    try:
        _mkdir_group_writable(config.TARGET_DIR)
    except OSError as e:
        logger.critical(f"❌ target_dir '{config.TARGET_DIR}' konnte nicht angelegt werden: {e}. Beende Prozess.")
        sys.exit(1)

    if config._running_in_container() and not config._is_dedicated_mount(config.TARGET_DIR):
        logger.critical(
            f"❌ target_dir '{config.TARGET_DIR}' ist kein gemountetes Docker-Volume, sondern "
            "nur das vom Image selbst angelegte Verzeichnis - verschobene Dateien gingen beim "
            "nächsten Container-Neustart verloren. Prüfe Docker-Volume-Mount. Beende Prozess."
        )
        sys.exit(1)


def _target_dir_usable(target_dir: Path) -> bool:
    """Wie _ensure_target_dir_ready(), aber ohne den laufenden Dämon zu beenden."""
    try:
        _mkdir_group_writable(target_dir)
    except OSError as e:
        logger.error(f"Neues target_dir '{target_dir}' konnte nicht angelegt werden: {e}.")
        return False
    if config._running_in_container() and not config._is_dedicated_mount(target_dir):
        logger.error(f"Neues target_dir '{target_dir}' ist kein gemountetes Docker-Volume.")
        return False
    return True


def _reload_config(active: dict) -> dict:
    """
    Lädt die geänderte Konfiguration und übernimmt sie, soweit sie brauchbar
    ist. Gibt die danach geltende Konfiguration zurück.
    """
    cfg = config.load_config()

    # Eine bisher lesbare Datei hat jetzt einen Fehler: ihre Werte fielen sonst
    # still auf die Defaults zurück und Dateien landeten im falschen Ziel.
    # Dateien, die schon beim Laden davor unlesbar waren, blockieren nichts.
    newly_broken = set(cfg["unreadable_files"]) - set(active["unreadable_files"])
    if newly_broken:
        logger.error(f"Config fehlerhaft ({', '.join(sorted(newly_broken))}), behalte die bisherigen Einstellungen.")
        return active

    if cfg["source_dir"] != config.SOURCE_DIR:
        logger.warning(
            f"source_dir geändert ({config.SOURCE_DIR} -> {cfg['source_dir']}), "
            "dies erfordert einen Neustart des Fetchbridge-Prozesses, da "
            "InotifyTree fest an den Startpfad gebunden ist. "
            "Änderung wird ignoriert, bis der Prozess neu gestartet wird."
        )
        return active

    if cfg["target_dir"] != config.TARGET_DIR and not _target_dir_usable(cfg["target_dir"]):
        logger.error(f"Behalte bisheriges target_dir '{config.TARGET_DIR}'.")
        cfg["target_dir"] = config.TARGET_DIR

    config.TARGET_DIR = cfg["target_dir"]
    config.ALLOWED_EXTENSIONS = cfg["allowed_extensions"]
    config.TEMP_EXTENSIONS = cfg["temp_extensions"]
    config.CLEANUP_EMPTY_DIRS = cfg["cleanup_empty_dirs"]
    config.STABILITY_CHECK_INTERVAL = cfg["stability_check_interval"]
    config.STABILITY_MAX_CHECKS = cfg["stability_max_checks"]
    logging.getLogger().setLevel(cfg["log_level"])
    if cfg["log_file"] != active["log_file"]:
        setup_logging(cfg)
    return cfg


def _source_dir_id(on_error=None):
    """Identität des Verzeichnisses hinter source_dir, None wenn es fehlt."""
    try:
        st = config.SOURCE_DIR.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:  # z.B. kurzzeitig gestörtes Netzlaufwerk
        logger.warning(f"source_dir '{config.SOURCE_DIR}' nicht prüfbar: {e}")
        return on_error
    return st.st_dev, st.st_ino


def _start_watch(inotify_tree):
    # Watch-Mask auf die tatsächlich relevanten Events beschränkt (abgeschlossene
    # Schreibvorgänge und Verschiebungen ins Verzeichnis). Ohne diese Einschränkung
    # abonniert InotifyTree ALLE Event-Typen, inkl. reiner Verzeichnis-Lesezugriffe -
    # genau solche erzeugt cleanup_empty_dirs() selbst (iterdir()/rmdir() auf dem
    # überwachten Baum), was sonst unnötige Selbst-Events erzeugen würde.
    watch_mask = inotify_tree.IN_CLOSE_WRITE | inotify_tree.IN_MOVED_TO
    try:
        tree = inotify_tree.InotifyTree(str(config.SOURCE_DIR), mask=watch_mask)
    except Exception as e:  # noqa: BLE001 - jeder Fehler hier soll fail-fast mit klarer Meldung beenden statt mit kryptischem Traceback
        logger.critical(f"❌ Konnte InotifyTree für '{config.SOURCE_DIR}' nicht starten: {e}. Beende Prozess.")
        sys.exit(1)
    logger.debug(f"InotifyTree Überwachung gestartet auf: {config.SOURCE_DIR}")
    return tree


def run_daemon():
    # Lazy statt Modul-Top-Level-Import: --healthcheck/--version sollen auch
    # funktionieren, wenn inotify nicht verfügbar ist (inotify_tree wirft
    # ImportError, wenn die libc kein inotify bereitstellt, z.B. OpenBSD/
    # macOS/FreeBSD < 14.5) - nur der Dämon-Modus braucht es tatsächlich.
    from fetchbridge import inotify_tree

    install_signal_handlers()

    # Hash VOR dem Laden: eine Änderung während des (evtl. langen) Startscans
    # gälte sonst als schon bekannt und würde nie übernommen.
    last_cfg_hash, _ = config.get_config_hash()
    cfg = config.load_config()
    config.SOURCE_DIR = cfg["source_dir"]
    config.TARGET_DIR = cfg["target_dir"]
    config.ALLOWED_EXTENSIONS = cfg["allowed_extensions"]
    config.TEMP_EXTENSIONS = cfg["temp_extensions"]
    config.CLEANUP_EMPTY_DIRS = cfg["cleanup_empty_dirs"]
    config.STABILITY_CHECK_INTERVAL = cfg["stability_check_interval"]
    config.STABILITY_MAX_CHECKS = cfg["stability_max_checks"]
    # Log-Level VOR setup_logging() setzen: setup_logging() selbst loggt am
    # Ende eine INFO-Zusammenfassung, welches Log-System gerade aktiv ist
    # (aktive Handler + Grund) - kommt die Level-Zuweisung erst danach, steht
    # der Root-Logger währenddessen noch auf dem Python-Default WARNING und
    # verschluckt genau diese Meldung stillschweigend.
    logging.getLogger().setLevel(cfg["log_level"])
    setup_logging(cfg)

    logger.info("Starte Inotify-Fetchbridge mit RO/RW-Erkennung...")

    # Aufgelöste Konfiguration sichtbar machen - sonst ist bei falschem
    # source_dir/target_dir (z.B. durch Config-Datei oder Env-Var) im Log
    # nicht erkennbar, welche Pfade tatsächlich verwendet werden.
    used_config_files = [str(f) for f in ([config.CONFIG_FILE] if config.CONFIG_FILE.is_file() else [])] + \
        [str(f) for f in (sorted(config.CONF_D_DIR.glob("*.conf")) if config.CONF_D_DIR.is_dir() else [])]
    logger.info(
        f"Aufgelöste Konfiguration: source_dir={config.SOURCE_DIR} target_dir={config.TARGET_DIR} "
        f"allowed_extensions={sorted(config.ALLOWED_EXTENSIONS)} log_level={cfg['log_level']} "
        f"cleanup_empty_dirs={config.CLEANUP_EMPTY_DIRS} "
        f"config_files={used_config_files if used_config_files else 'keine (nur Defaults/Env)'}"
    )

    _ensure_source_dir_ready()
    _ensure_target_dir_ready()

    watched_id = _source_dir_id()
    i = _start_watch(inotify_tree)

    # Scan erst NACH dem Start der Überwachung: der Scan kann bei vielen oder
    # großen Dateien lange dauern, und was währenddessen fertig wurde, bliebe
    # sonst bis zum nächsten Neustart liegen. Doppelte Meldungen (Scan und
    # Event) sind unkritisch, process_file() überspringt Erledigtes.
    scan_existing_files(shutdown_requested)
    write_heartbeat()

    last_cfg_check = time.monotonic()
    last_retry = time.monotonic()

    # WICHTIG: event_gen() mit timeout_s beendet sich nach einem einzigen
    # Idle-Timeout ohne Event selbst (StopIteration) - es ist KEIN
    # wiederkehrender periodischer Wecker! Ohne die äußere while-Schleife
    # stirbt der komplette Daemon-Prozess (exit code 0, ohne Exception),
    # sobald z.B. mal >CONFIG_CHECK_INTERVAL Sekunden lang keine Datei
    # reinkommt - Docker startet ihn dann per Restart-Policy endlos neu.
    while not shutdown_requested():
        for event in i.event_gen(yield_nones=True, timeout_s=config.CONFIG_CHECK_INTERVAL):
            if shutdown_requested():
                logger.info("Dämon-Modus beendet (Signal empfangen).")
                return

            # Nicht erst am Ende des Idle-Zyklus: der dauert CONFIG_CHECK_INTERVAL
            # Sekunden und kann damit länger sein als HEARTBEAT_MAX_AGE.
            write_heartbeat_if_due()

            if (time.monotonic() - last_cfg_check) >= config.CONFIG_CHECK_INTERVAL:
                last_cfg_check = time.monotonic()

                # inotify hängt am Verzeichnis selbst, nicht am Pfad: nach
                # Löschen, Umbenennen oder Übermounten von source_dir kämen
                # nie wieder Events, bei weiterhin "gesundem" Heartbeat.
                current_id = _source_dir_id(on_error=watched_id)
                if current_id is None:
                    logger.critical(f"❌ source_dir '{config.SOURCE_DIR}' ist verschwunden. Beende Prozess.")
                    sys.exit(1)
                if current_id != watched_id:
                    logger.warning(f"source_dir '{config.SOURCE_DIR}' wurde ausgetauscht, starte Überwachung neu.")
                    watched_id = current_id
                    i.close()
                    i = _start_watch(inotify_tree)
                    scan_existing_files(shutdown_requested)
                    break

                current_cfg_hash, _ = config.get_config_hash()
                if current_cfg_hash != last_cfg_hash:
                    last_cfg_hash = current_cfg_hash
                    logger.info("🔄 Config-Änderung erkannt, lade neu...")
                    cfg = _reload_config(cfg)

            if (time.monotonic() - last_retry) >= RETRY_INTERVAL_SEC:
                retry_pending(shutdown_requested)
                last_retry = time.monotonic()

            if event is None:
                continue

            (_, type_names, path, filename) = event

            logger.debug(f"Inotify-Event empfangen: {type_names} für {path}/{filename}")

            if config.WATCH_EVENTS.intersection(type_names):
                full_path = Path(path) / filename
                logger.debug(f"Relevantes Event {type_names} auf {filename} -> Starte Verarbeitung")
                process_file(full_path)
                write_heartbeat()
            elif "IN_Q_OVERFLOW" in type_names:
                logger.warning("Event-Warteschlange des Kernels übergelaufen, scanne source_dir neu.")
                scan_existing_files(shutdown_requested)
            elif "IN_CREATE" in type_names:
                # In einem neuen Unterordner vorgefunden, Schreiber evtl. noch aktiv.
                process_found_file(Path(path) / filename)

        # event_gen() ist idle-timeout-bedingt ausgelaufen -> neu anstoßen,
        # statt den Daemon zu beenden.
        logger.debug("event_gen() Idle-Timeout erreicht, starte Watch-Zyklus neu.")
        write_heartbeat()

    logger.info("Dämon-Modus beendet (Signal empfangen).")
