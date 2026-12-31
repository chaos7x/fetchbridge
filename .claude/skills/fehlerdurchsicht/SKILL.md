---
name: fehlerdurchsicht
description: Prüft neue oder geänderte Funktionen in fetchbridge auf echte Fehler (Datenverlust, falsche Ergebnisse, fehlende Fehlerbehandlung, Sonderfälle) und belegt jeden Fund mit einem Test. Nutzen, sobald ein Feature oder Fix fertig programmiert ist und bevor der PR geöffnet wird, oder wenn eine Durchsicht gewünscht ist.
---

# Fehlerdurchsicht für neue Änderungen

Ziel ist, normale Fehler zu finden, bevor eine Änderung gemergt wird: falsche Ergebnisse,
Datenverlust, fehlende Fehlerbehandlung, nicht geschlossene Dateien und Verbindungen,
Sonderfälle. Keine Stil-Kritik, kein Umbau. Fehler in Abhängigkeiten (Kernel, Python) sind kein
Thema, wohl aber, wie fetchbridge auf sie reagiert.

## Umfang

- Geprüft wird die Änderung samt Umkreis: jede geänderte Datei ganz lesen, dazu alle
  Aufrufer der geänderten Funktionen und alles, was diese selbst aufrufen.
- Ist beim Aufruf ein Ziel genannt (PR, Branch, Datei), gilt dieses.
- Das ganze Projekt nur auf ausdrücklichen Wunsch. Dann den Code in Teile gliedern, die Liste
  in `DURCHSICHT.md` führen (offen / erledigt) und dort beginnen, wo Daten verloren gehen können.

```bash
git fetch origin main
git diff origin/main...HEAD   # Commits des Branches
git status --short            # dazu noch nicht committete und neue Dateien
```

## Ablauf

1. **Vorwissen:** `DURCHSICHT.md` lesen. Dort stehen frühere Funde, offene Verdachtsfälle und
   bewusste Entscheidungen. Entschiedenes nicht erneut vorschlagen. Prüfen, ob die Änderung
   einen offenen Verdacht jetzt auslöst.
2. **Werkzeuge:** Erst die Tests, dann ruff, mypy und pylint. Jede Meldung zu geändertem Code
   dort nachprüfen, die meisten sind harmlos.

   ```bash
   pytest -q
   ruff check src/fetchbridge/
   mypy --ignore-missing-imports src/fetchbridge/
   pylint --disable=C,R src/fetchbridge/
   ```

   mypy und pylint stehen nicht in `requirements-test.txt`. Fehlen sie, in ein venv außerhalb
   des Repos installieren, nicht in die Projektdateien aufnehmen.
3. **Lesen:** Die Prüflisten unten durchgehen und jeden Verdacht bis zum Aufrufer verfolgen.
4. **Belegen:** Jeden Fehler mit einem kleinen Test in `tests/` nachstellen, der vorher
   scheitert. Wo möglich mit echten Dateien statt Mocks. Was sich nicht
   belegen lässt, kommt als Verdacht in `DURCHSICHT.md` und wird nicht geändert.
5. **Beheben:** So klein wie möglich, ein Commit je Fehler, der Test gehört dazu. Ältere
   Fehler im Umkreis ebenfalls in eigenen Commits. Danach dieselbe Fehlerart im übrigen Code
   suchen.
6. **Prüfen:** Am Ende alle Tests und ruff laufen lassen und `DURCHSICHT.md` ergänzen:
   behobene ältere Fehler, neuer Verdacht, Ungeprüftes. Erledigten Verdacht dort austragen.

**Vorher fragen**, wenn eine Korrektur Verhalten ändert, das gewollt sein könnte, etwa weil es
in README oder Beispiel-Config beschrieben ist.

## Prüfliste Python

- Veränderliche Standardwerte (`def f(x=[])`), Ändern einer Liste während der Schleife
- Zu breites `except`, verschluckte Ausnahmen, Fehler ohne Logzeile oder mit Exit-Code 0
- `open()` ohne `with` oder `encoding`, offene Pipes, nicht abgewartete Prozesse
- Zeitzonen, Zeitumstellung, Änderungsdatum in der Zukunft, Rundung bei float
- Gemeinsame Daten in Threads, vergessenes `await`
- Leer, None, sehr groß, sehr lang (Dateinamen über 240 Bytes), Umlaute, Latin-1-Bytes,
  `%`, `:`, `{}`, Punkt oder führendes `-` im Namen
- Pfade: relativ, Symlink, anderes Dateisystem, fehlende Rechte, Linux und FreeBSD

## Prüfliste aus früheren Funden

Diese Fehlerarten gab es in yt-upload, tw-recorder oder fetchbridge schon:

- **Gleicher Zielname:** Wird eine vorhandene Datei überschrieben, oder die Quelle gelöscht,
  obwohl nichts geschrieben wurde? ffmpeg ab 6 endet ohne `-y` mit Exit-Code 0, auch wenn es
  nicht überschreibt.
- **Halbe Dateien:** Erst unter temporärem Namen schreiben, dann umbenennen. Abbruch, volle
  Platte und noch wachsende Dateien durchspielen.
- **Löschen per Muster:** Trifft das Muster auch fremde Dateien (`video_*` und `video_party.mkv`)?
- **Dämon überlebt:** Eine einzelne kaputte, verschwundene oder nicht verschiebbare Datei darf
  weder den Dämon beenden noch die übrigen Dateien blockieren.
- **Stopp und Neustart:** Was passiert bei SIGTERM mitten im Lauf, was bei einem Absturz?
  Werden liegen gebliebene Dateien wieder aufgenommen?
- **Config und Umgebungsvariablen:** Tippfehler, leere Werte, `%`, falsche Kodierung und
  Hot-Reload durchspielen. Ein Fehler darf den Dämon nicht beenden und keine Regel still
  abschalten, sondern gibt eine Warnung.
- **Netz:** Verbindungsabbruch mitten in der Antwort, Zeitlimit, leere oder unerwartete
  Antwort. `http.client.IncompleteRead` ist kein `OSError`.
- **Heartbeat:** Läuft er bei langen Vorgängen weiter? Sonst hält Docker den Container für tot.

Besonders in fetchbridge:

- **Kopieren und Löschen:** Das Original erst löschen, wenn die Kopie vollständig ist und sich
  das Original währenddessen nicht geändert hat.
- **Beide Wege testen:** Umbenennen auf demselben Dateisystem und Kopieren über Mounts hinweg.
- **Nur lesbare Quelle:** Weitere Events dürfen keine zweite Kopie erzeugen. Dass nach einem
  Neustart erneut kopiert wird, ist so entschieden.
- **Verpasste Ereignisse:** neue und hineinverschobene Ordner, Überlauf der Warteschlange,
  Watch-Limit, verschwundenes `source_dir`, Dateien während des Startscans.
- **Zusammenspiel:** tw-recorder schreibt in die Quelle, yt-upload liest das Ziel. Keiner darf
  eine halbe Datei sehen.

## Prüfliste Dienste und Pakete

Mitprüfen, sobald sich Pfade, Rechte, Prozesse, Optionen oder Signale ändern:

- **Alle Startwege:** `debian/fetchbridge.service`, `debian/init.d/fetchbridge`, `freebsd/rc.d/fetchbridge`
  und `entrypoint.sh`. Neue Dateien auch in `docker-release.yml` und `freebsd/build-pkg.py`
  eintragen, sonst fehlen sie im Paket.
- **systemd:** `/srv/media-pipeline` bleibt ein einziger `ReadWritePaths`-Eintrag, sonst
  scheitert Verschieben mit EXDEV. Unter `RestrictSUIDSGID=true` nie das setgid-Bit per chmod
  setzen. Startet fetchbridge einmal Kindprozesse, braucht die Unit `KillMode=mixed`.
- **init.d:** `start-stop-daemon --exec` erkennt keine Python-Skripte, daher `--startas`,
  `--pidfile` und `--user`. Zweites `start` und `restart` bei gestopptem Dienst testen.
- **Rechte:** so viel wie nötig, mehr nicht. Medienordner 2775, Dateien 0664.
- **Installation:** Dienste nie automatisch aktivieren, nur einen Hinweis ausgeben.
- **Doku:** Neue Optionen stehen in README, Beispiel-Config und `--help` gleich.

## Schwesterprojekte

yt-upload, tw-recorder und fetchbridge haben ähnlichen Code:
`inotify_tree.py`, `logging_setup.py`, Config-Einlesen, `entrypoint.sh`, init.d.
Steckt ein Fund in solchem Code, im Bericht nennen, dass er dort wahrscheinlich auch vorkommt.

## Bericht

Kurz und auf Deutsch: was war falsch, wen trifft es, was ist behoben, was bleibt Verdacht,
was ist ungeprüft (echte Mounts, echtes systemd, Devuan, FreeBSD). Geändertes
Verhalten eigens nennen. Ohne Fund das genauso klar sagen. Version nach den Regeln in
`CLAUDE.md` im selben PR anheben: Fixes PATCH, neue Funktionen MINOR.
