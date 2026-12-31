"""Datei-Verarbeitung: RW/RO-Erkennung, Verschieben/Kopieren, Aufräumen leerer Ordner."""

import contextlib
import errno
import hashlib
import logging
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from fetchbridge import config
from fetchbridge.healthcheck import write_heartbeat_if_due

logger = logging.getLogger(__name__)


# Dateien, deren Kopie schon in TARGET_DIR gelandet ist, während das Original
# liegen blieb (RO-Quelle, oder Löschen nach dem Kopieren fehlgeschlagen).
# Ohne das Gedächtnis erzeugt jedes weitere Event für dieselbe unveränderte
# Datei eine zusätzliche Kopie (video_1.mkv) und damit einen doppelten Upload.
# Gilt nur bis zum Neustart des Prozesses.
_copied: set[tuple] = set()


# Dateien, die noch nicht verarbeitet werden konnten (wächst noch, Platte voll,
# Ziel nicht erreichbar). retry_pending() versucht sie erneut - ohne das blieben
# sie bis zum nächsten Neustart liegen, weil kein weiteres Event mehr kommt.
_pending: set[Path] = set()

COPY_CHUNK_BYTES = 8 * 1024 * 1024
RETRY_INTERVAL_SEC = 60
# Dateien ohne abschließendes Event (Startscan, neuer Unterordner) gelten erst
# als fertig, wenn sie so lange unverändert sind: ein Kopiervorgang kann länger
# als die Stabilitätsprüfung pausieren. Gleicher Wert wie yt-uploads
# incoming_settle_seconds.
SETTLE_SEC = 60


def _fingerprint(path: Path) -> tuple:
    st = path.stat()
    return (path.name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def is_file_stable(filepath: Path) -> bool:
    """
    Prüft per Dateigrößenvergleich über die Zeit, ob eine Datei noch von
    einem anderen Prozess (z.B. tw-recorders ffmpeg-Remux) beschrieben wird.

    Eigentlich sorgt schon die Watch-Maske in daemon.py (IN_CLOSE_WRITE /
    IN_MOVED_TO) dafür, dass process_file() erst nach einem abgeschlossenen
    Schreibvorgang aufgerufen wird - diese Prüfung ist die zusätzliche
    Absicherung für den seltenen Fall, dass ein Schreiber die Datei danach
    noch einmal öffnet (Flush-Close-Reopen-Verhalten), oder für Netzwerk-
    Mounts, bei denen inotify-Events verzögert/unzuverlässig ankommen.
    """
    last_size = -1
    # +1: für N Vergleiche braucht es N+1 Messungen. Mit nur N Messungen kam
    # stability_max_checks=1 nie zu einem Vergleich - es wurde nie verschoben.
    for check_num in range(config.STABILITY_MAX_CHECKS + 1):
        if check_num:
            time.sleep(config.STABILITY_CHECK_INTERVAL)
            write_heartbeat_if_due()
        try:
            current_size = filepath.stat().st_size
        except OSError as e:
            logger.error(f"Fehler bei Dateigrößenprüfung von {filepath}: {e}")
            return False

        if last_size != -1 and current_size == last_size:
            return True

        if last_size != -1:
            logger.info(
                f"Datei wächst noch ({current_size / (1024 * 1024):.1f} MB): {filepath.name} "
                f"- warte... ({check_num}/{config.STABILITY_MAX_CHECKS})"
            )

        last_size = current_size

    logger.warning(
        f"Datei wird nach {config.STABILITY_MAX_CHECKS * config.STABILITY_CHECK_INTERVAL:.0f}s "
        f"immer noch geschrieben, überspringe vorerst: {filepath.name}"
    )
    return False


def _copy_file(src: Path, dst: Path):
    """
    Kopiert src unter einem versteckten Zwischennamen ins Zielverzeichnis und
    benennt erst die vollständige Kopie in dst um. Eine Kopie direkt unter dem
    endgültigen Namen würde yt-upload schon halb fertig sehen und bliebe bei
    einem Abbruch (Platte voll, Prozess beendet) als kaputtes Video liegen.
    Der Zwischenname hängt nur vom Quellpfad ab: Reste eines per SIGKILL
    beendeten Laufs überschreibt der nächste Versuch derselben Datei. Er ist
    außerdem kurz, damit auch sehr lange Dateinamen nicht über NAME_MAX gehen.
    """
    tmp = dst.parent / f".fetchbridge-{hashlib.sha256(os.fsencode(src)).hexdigest()[:16]}.part"
    try:
        tmp.unlink(missing_ok=True)
        before = src.stat()
        # Vorab prüfen statt bei jedem neuen Versuch die Platte vollzuschreiben,
        # auf der womöglich gerade noch eine Aufnahme läuft.
        if shutil.disk_usage(dst.parent).free < before.st_size:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(dst.parent))
        # Stückweise statt shutil.copy2(), damit der Heartbeat bei großen
        # Videos nicht veraltet und der Healthcheck fälschlich anschlägt.
        with open(src, "rb") as fsrc, open(tmp, "xb") as fdst:
            while chunk := fsrc.read(COPY_CHUNK_BYTES):
                fdst.write(chunk)
                write_heartbeat_if_due()
        shutil.copystat(src, tmp)
        # Wurde während des Kopierens weitergeschrieben, fehlt der Kopie das
        # Ende - und _move_file() würde danach das vollständige Original löschen.
        after = src.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError(errno.EBUSY, "Quelldatei wurde während des Kopierens geändert", str(src))
        # Der Name kann während einer langen Kopie von anderer Seite belegt worden sein.
        if dst.exists():
            dst = _free_target_path(src.name)
            logger.info(f"Zielname inzwischen belegt, nutze stattdessen: {dst.name}")
        os.replace(tmp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _move_file(src: Path, dst: Path):
    """
    Versucht zuerst einen atomaren os.rename() - der hängt nur einen
    Verzeichniseintrag um und ist im Mikrosekundenbereich fertig, unabhängig
    von der Dateigröße. shutil.move() macht intern zwar dasselbe, fängt
    einen fehlschlagenden rename() dabei aber still ab und fällt unbemerkt
    auf Kopieren+Löschen zurück - das Log sieht in beiden Fällen identisch
    aus, obwohl Letzteres bei großen Dateien um Größenordnungen länger
    dauert. Hier wird der konkrete Fehlschlag-Grund stattdessen geloggt
    (z.B. EXDEV bei unterschiedlichen Mounts trotz vermeintlich gleicher
    Partition, oder fehlende Schreibrechte auf TARGET_DIR, die
    is_writable() nie prüft - die schaut nur auf die Quelle).
    """
    try:
        os.rename(src, dst)
    except OSError as e:
        logger.warning(
            f"os.rename() fehlgeschlagen ({e.strerror}, errno={e.errno}) - "
            f"vermutlich unterschiedliche Mounts trotz vermeintlich gleicher "
            f"Partition, oder fehlende Schreibrechte auf dem Zielverzeichnis. "
            f"Falle zurück auf Kopieren+Löschen (langsamer): {src.name}"
        )
        _copy_file(src, dst)
        try:
            src.unlink()
        except OSError as unlink_error:
            _copied.add(_fingerprint(src))
            logger.error(
                f"Kopie liegt im Ziel, aber das Original ließ sich nicht löschen und "
                f"bleibt liegen: {src} ({unlink_error})"
            )


def is_writable(path: Path) -> bool:
    parent = path.parent if path.is_file() else path
    writable = os.access(parent, os.W_OK)
    logger.debug(f"Mount-Prüfung für '{parent}': Writable={writable}")
    return writable


def cleanup_empty_dirs(directory: Path):
    if directory == config.SOURCE_DIR or not directory.is_relative_to(config.SOURCE_DIR):
        logger.debug(f"Aufräumen übersprungen (Ausnahme/Basis-Ordner): {directory}")
        return

    if not is_writable(directory):
        logger.debug(f"Aufräumen übersprungen (RO-Mount): {directory}")
        return

    try:
        current = directory
        while current != config.SOURCE_DIR and current.is_dir():
            if not any(current.iterdir()):
                current.rmdir()
                logger.info(f"🧹 Leeres Verzeichnis entfernt: {current}")
                current = current.parent
            else:
                logger.debug(f"Verzeichnis nicht leer, stoppe Aufräumen: {current}")
                break
    except OSError as e:
        logger.warning(f"Fehler beim Aufräumen von {directory}: {e}")


def _free_target_path(filename: str) -> Path:
    """Freier Name in TARGET_DIR, bei Kollision mit angehängter Nummer (video_1.mkv)."""
    dest_path = config.TARGET_DIR / filename
    stem, suffix = dest_path.stem, dest_path.suffix
    counter = 1
    while dest_path.exists():
        # Dateinamen dürfen höchstens 255 Bytes lang sein (Umlaute zählen
        # doppelt, Emojis vierfach) - der angehängte Zähler darf das nicht sprengen.
        while len(os.fsencode(f"{stem}_{counter}{suffix}")) > 255:
            stem = stem[:-1]
        dest_path = config.TARGET_DIR / f"{stem}_{counter}{suffix}"
        counter += 1
        logger.debug(f"Ziel existiert bereits. Neuer Name: {dest_path.name}")
    return dest_path


def process_file(filepath: Path):
    """
    Verschiebt/kopiert eine fertige Datei. Ein Dateisystemfehler betrifft nur
    diese eine Datei: er wird geloggt und beendet nie den Dämon.
    """
    _pending.discard(filepath)
    try:
        done = _process_file(filepath)
    except OSError as e:
        logger.warning(f"Fehler bei Verarbeitung von {filepath.name}: {e} - neuer Versuch folgt")
        done = False
    if not done:
        _pending.add(filepath)


def process_found_file(filepath: Path):
    """
    Wie process_file(), aber für Dateien, die nur gefunden wurden, ohne dass
    ein Event den Abschluss des Schreibens gemeldet hat: frisch geänderte
    werden erst nach SETTLE_SEC Ruhe verarbeitet. Schließt der Schreiber die
    Datei vorher, erledigt das IN_CLOSE_WRITE-Event sie sofort.
    """
    try:
        st = filepath.lstat()
    except OSError:
        _pending.discard(filepath)
        return
    if 0 <= time.time() - max(st.st_mtime, st.st_ctime) < SETTLE_SEC:
        logger.debug(f"Noch zu frisch, warte auf Ruhe: {filepath}")
        _pending.add(filepath)
        return
    process_file(filepath)


def retry_pending(should_stop: Callable[[], bool] = lambda: False):
    """Versucht zurückgestellte Dateien erneut (alle RETRY_INTERVAL_SEC vom Dämon aufgerufen)."""
    for filepath in sorted(_pending):
        if should_stop():
            return
        process_found_file(filepath)


def _process_file(filepath: Path) -> bool:
    """Gibt False zurück, wenn die Datei später noch einmal versucht werden soll."""
    # Symlinks explizit ablehnen, BEVOR is_file() (folgt Symlinks!) geprüft
    # wird: shutil.copy2()/shutil.move() folgen Symlinks standardmäßig und
    # würden den Inhalt des Linkziels nach TARGET_DIR kopieren/verschieben -
    # ein Symlink mit erlaubter Endung (z.B. "x.mkv -> /etc/shadow") in
    # SOURCE_DIR wäre damit ein Primitive für beliebigen Dateizugriff.
    if filepath.is_symlink():
        logger.warning(f"⚠️ Ignoriere Symlink (Sicherheitsrisiko, wird nicht verfolgt): {filepath}")
        return True

    if not filepath.is_file():
        logger.debug(f"Ignoriere (Keine reguläre Datei oder existiert nicht mehr): {filepath}")
        return True

    ext = filepath.suffix.lower()

    if ext in config.TEMP_EXTENSIONS or filepath.name.startswith("."):
        logger.debug(f"Ignoriere Temp/Versteckte Datei: {filepath.name}")
        return True

    # Liegt target_dir innerhalb von source_dir, melden sich die eben
    # verschobenen Dateien selbst wieder als neu und würden endlos umbenannt
    # (video_1.mkv, video_1_1.mkv, ...).
    target_real = Path(os.path.realpath(config.TARGET_DIR))
    if target_real.is_relative_to(os.path.realpath(config.SOURCE_DIR)) \
            and Path(os.path.realpath(filepath)).is_relative_to(target_real):
        logger.debug(f"Ignoriere Datei im Zielverzeichnis: {filepath}")
        return True

    if ext not in config.ALLOWED_EXTENSIONS:
        logger.debug(f"Ignoriere nicht unterstützte Endung '{ext}': {filepath.name}")
        return True

    if not is_file_stable(filepath):
        return False

    if _fingerprint(filepath) in _copied:
        logger.debug(f"Bereits kopiert, unverändert: {filepath}")
        return True

    dest_path = _free_target_path(filepath.name)
    source_parent = filepath.parent

    if is_writable(filepath):
        logger.info(f"🚚 Verschiebe (RW): {filepath.name} -> {dest_path.name}")
        _move_file(filepath, dest_path)
        logger.info(f"✅ Verschieben erfolgreich: {dest_path.name}")
        if config.CLEANUP_EMPTY_DIRS:
            cleanup_empty_dirs(source_parent)
    else:
        logger.info(f"📋 Kopiere (RO): {filepath.name} -> {dest_path.name}")
        _copy_file(filepath, dest_path)
        _copied.add(_fingerprint(filepath))
        logger.info(f"✅ Kopieren erfolgreich: {dest_path.name}")
    return True


def scan_existing_files(should_stop: Callable[[], bool] = lambda: False):
    logger.info("Scanne nach bereits vorhandenen fertigen Dateien...")
    found_count = 0
    # os.walk statt rglob(): process_file() entfernt während des Durchlaufs
    # Dateien und (cleanup_empty_dirs) ganze Ordner - rglob() bricht darüber
    # unter Python 3.11 (Bookworm) mit FileNotFoundError ab, os.walk überspringt sie.
    for dirpath, _, filenames in os.walk(config.SOURCE_DIR):
        for filename in filenames:
            if should_stop():
                logger.info("Scan abgebrochen (Beenden angefordert).")
                return
            write_heartbeat_if_due()
            filepath = Path(dirpath) / filename
            if filepath.suffix.lower() in config.ALLOWED_EXTENSIONS:
                found_count += 1
                logger.debug(f"Scan hat Datei gefunden: {filepath}")
                process_found_file(filepath)
    logger.debug(f"Initialer Scan beendet. {found_count} passende Datei(en) gescannt.")
