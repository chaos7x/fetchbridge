# Durchsicht auf Fehler

Ausgangsstand v1.8.10.2, behoben in 1.8.11. Jeder behobene Fehler hat einen
Test, der vorher scheiterte. Fehler in fremden Paketen waren nicht Thema.

| # | Teil | Stand |
|---|---|---|
| 1 | `mover.py`: Verschieben, Kopieren, Scan, Aufräumen | erledigt |
| 2 | `inotify_tree.py`: Verzeichnisüberwachung | erledigt |
| 3 | `daemon.py`: Ablauf, Neuladen der Config, Beenden | erledigt |
| 4 | `config.py`: Werte lesen und prüfen | erledigt |
| 5 | `healthcheck.py`, `logging_setup.py`, `main.py` | erledigt |
| 6 | Init-Skript, systemd-Unit, rc.d, `entrypoint.sh`, Build-Skripte | erledigt |

## Behoben

### 1. mover.py
- Beim Kopieren (RO-Quelle oder verschiedene Mounts) lag die halbe Datei sofort unter dem echten Namen in `incoming` und blieb bei voller Platte dort liegen.
- Wurde das Original während des Kopierens weitergeschrieben, löschte fetchbridge es trotzdem.
- RO-Quelle: jedes weitere Event für dieselbe Datei erzeugte eine weitere Kopie (`video_1.mkv`). Ebenso, wenn das Löschen nach dem Kopieren scheiterte.
- Eine während der Kopie angelegte gleichnamige Zieldatei wurde überschrieben.
- Fehlgeschlagene oder noch wachsende Dateien blieben bis zum Neustart liegen.
- Startscan: eine pausierende Kopie wurde nach 2 s halb verschoben.
- Startscan: lief nach SIGTERM weiter. Mit `cleanup_empty_dirs` stürzte er unter Python 3.11 ab.
- Namenskollision bei sehr langem Namen oder unzugängliches Ziel beendeten den Dämon.
- `stability_max_checks = 1` verschob nie etwas.
- `target_dir` innerhalb von `source_dir`: endloses Umbenennen.

### 2. inotify_tree.py
- Dateien in hineinverschobenen oder gerade erst angelegten Ordnern wurden nie gemeldet.
- Nicht überwachbares `source_dir`, erreichtes `max_user_watches` und übergelaufene Event-Warteschlange blieben unbemerkt.
- Umlaut-Namen passten unter einer Latin-1-Locale zu keiner Datei.

### 3. daemon.py
- Während des Startscans fertig gewordene Dateien und geänderte Config gingen verloren.
- Gelöschtes, umbenanntes oder übermountetes `source_dir`: Dämon lief blind weiter.
- Neuladen: Tippfehler in der Config setzte `target_dir` still auf den Default, unbrauchbares `target_dir` beendete den Dämon, im Container fehlte die Volume-Prüfung, `log_file` wurde entgegen der README nicht übernommen.

### 4. config.py
- `source_dir =` (leer) überwachte das aktuelle Verzeichnis, unter systemd `/`.
- Ungültige Zahlen (`2,5`) und unbekanntes `log_level` beendeten den Dämon. Leere Zahlen-Variablen in `.env` verhinderten jeden Aufruf.

### 5. healthcheck.py, logging_setup.py
- Heartbeat veraltete bei langen Kopien, im Startscan und mit `CONFIG_CHECK_INTERVAL` über 60.
- Heartbeat aus der Zukunft oder `nan` galt als gesund.
- Logzeilen mit nicht darstellbaren Dateinamen gingen verloren, die alte Logdatei blieb offen.

### 6. Skripte
- Init-Skript: zweites `start` startete einen zweiten Dämon, `restart` startete einen gestoppten Dienst nicht.
- `entrypoint.sh`: `docker run … -v` schlug fehl.

## Bewusst so gelassen (Entscheidung Marc, 2026-12-31)

- RO-Quelle (auch: Ordner ohne Schreibrecht für fetchbridge): nach jedem Neustart wird alles noch einmal kopiert, weil das Gedächtnis nur im Prozess lebt. Eine Statusdatei wird dafür nicht eingeführt.

## Verdacht, nicht belegt und nicht geändert

- Kopieren+Löschen ohne `fsync()`: bei Stromausfall kurz danach könnten auf ext4 Kopie und Original fehlen.
- `os.rename()` überschreibt eine Zieldatei, die zwischen Namensprüfung und Umbenennen entsteht (Mikrosekunden).
- `--healthcheck` kann die Heartbeat-Datei genau zwischen Leeren und Schreiben lesen (Docker fängt das mit 3 Versuchen ab).
- Eine Config, die ein Editor gerade leer geschrieben hat, gilt kurz als gültig und leer.
- `cleanup_empty_dirs` kann einen Ordner entfernen, in den tw-recorder gleich schreiben will.
- Nach einer Änderung von `source_dir` werden bis zum Neustart auch alle anderen Änderungen ignoriert (evtl. Absicht, nur `source_dir` ist dokumentiert).

## Nicht geprüft

- Echter Betrieb unter systemd, Devuan, Docker und FreeBSD. Unit, rc.d und Build-Skripte sind nur gelesen.
