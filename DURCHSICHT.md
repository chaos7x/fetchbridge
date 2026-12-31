# Durchsicht auf Fehler

Zweig `claude/project-thread-7971bu`, Ausgangsstand v1.8.10.2. Reihenfolge:
zuerst die Stellen, an denen Daten verloren gehen können.

| # | Teil | Stand |
|---|---|---|
| 1 | `mover.py`: Verschieben, Kopieren, Scan, Aufräumen | offen |
| 2 | `inotify_tree.py`: Verzeichnisüberwachung | offen |
| 3 | `daemon.py`: Ablauf, Neuladen der Config, Beenden | offen |
| 4 | `config.py`: Werte lesen und prüfen | offen |
| 5 | `healthcheck.py`, `logging_setup.py`, `main.py` | offen |
| 6 | Init-Skript, systemd-Unit, rc.d, `entrypoint.sh`, Build-Skripte | offen |
