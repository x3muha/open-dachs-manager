# Asset-Hinweise

Der Quellcode und die Projektdokumentation stehen unter der MIT-Lizenz. Für das
folgende Bild gilt diese Lizenz ausdrücklich nicht:

| Datei | Herkunft und Nutzung |
|---|---|
| `src/open_dachs_manager/web/dachs-generator-motor.png` | Vom Projekt- und Anlagenbetreiber für die technische Generator-/Motorvisualisierung sowie für die Verteilung als Bestandteil dieses Repositories und seiner Installationspakete bereitgestellt. Enthaltene Marken, Beschriftungen, Produktgestaltung und sonstige Rechte Dritter verbleiben bei ihren jeweiligen Rechteinhabern. Das Bild wird nicht unter MIT unterlizenziert; eine Weiterverwendung außerhalb dieses Projekts erfordert eine eigene Berechtigung. |

Das Bild enthält keine eingebetteten EXIF-, Text- oder Standortmetadaten.

## Dokumentationsbilder

Die Bilder unter `docs/assets/` sind Teil der README-Dokumentation und stehen
wie der übrige Quelltext unter der MIT-Lizenz. Das auf einzelnen Screenshots
sichtbare Generator-/Motorbild (siehe Tabelle oben) bleibt davon ausgenommen.

| Datei | Inhalt | Stand der Erzeugung |
|---|---|---|
| `src/open_dachs_manager/web/favicon.svg`, `favicon-32.png`, `apple-touch-icon.png` | Eigenes Projekt-Icon (stilisiertes Dachsgesicht), im Dezember 2026 für Open Dachs Manager erstellt; steht unter der MIT-Lizenz des Projekts | Dezember 2026 (V3 1.9.0) |
| `docs/assets/screenshots/dashboard.png` | Übersicht mit Wirkleistung Ist/Soll, Live-Kacheln und Prozessbild einschließlich der getrennten Aktionen Dachs Ein/Aus | Dezember 2026 (V3 1.9.0) |
| `docs/assets/screenshots/wartung.png` | Geführte Wartung mit Wartungsstatus und lokalem Archiv der Snapshots und Protokolle | Dezember 2026 (V3 1.9.0) |
| `docs/assets/screenshots/wartungsbericht.png` | Seite 1 des digitalen Wartungsnachweises (HTML-Export, als A4 gerendert) | Dezember 2026 (V3 1.9.0) |
| `docs/assets/screenshots/netzschutz.png` | Rot gekennzeichnete Netzschutz-Felder (CPU 2, Block 16) | Dezember 2026 (V3 1.9.0) |
| `docs/assets/architektur.svg` | Systemarchitektur: Clients, Web-Dienst, FIFO-Serialworker, Lesekopf, MSR2, SQLite, Update-Helper, SMTP | Dezember 2026 (V3 1.9.0) |

### Herkunft der Screenshots: ausschließlich synthetische Demo-Daten

Alle Screenshots stammen aus einer eigens gestarteten, lokal gebundenen
Demo-Instanz mit einem simulierten Regler. Es gab dabei weder eine serielle
Verbindung noch einen Zugriff auf eine laufende Anlage. Sichtbare Werte
(Seriennummer `DEMO-0001`, Temperaturen, Zählerstände, Netzwerte,
Verlaufskurven, Wartungsprotokolle) sind erfunden. Kopieren Sie keine
Screenshots einer echten Anlage in das Repository: Seriennummer, Adressen,
Namen, E-Mail-Adressen, Host- und Netzwerkangaben sowie reale Messreihen
gehören nicht in ein öffentliches Repository.

### Bilder neu erzeugen

1. Eine eigene Instanz mit einem Wegwerf-Datenverzeichnis (zum Beispiel unter
   `/tmp`) und einem nur auf `127.0.0.1` lauschenden Port starten. Statt
   des echten Reglers einen simulierten Dienst einsetzen
   (`DachsService` ersetzen, `session()`/`read_block()` liefern synthetische
   Blöcke; Muster stehen in `tests/test_v3_core.py`,
   `tests/test_service_code_reset.py` und `tests/test_hardening_web.py`).
   Niemals `OPEN_DACHS_SERIAL_PORT` oder den Worker-Socket auf ein reales
   Gerät richten.
2. Als Admin mit einem Wegwerfpasswort anmelden; die Historie in der
   Demo-SQLite mit synthetischen Samples füllen, einen Wartungsbericht im
   Testmodus abschließen.
3. Screenshots mit einem Headless-Browser aufnehmen (Breite 1440 px nach
   Skalierung; PNG verlustfrei optimieren, jeweils unter etwa 400 KB).
   Der Wartungsnachweis entsteht aus dem HTML-Export des Berichts, gerendert
   als A4-Seite (120 dpi, 992 × 1404 px).
4. Vor dem Einchecken jedes Bild prüfen: keine echten Anlagendaten, keine
   Fehlermeldungen oder leeren Karten, deutsche Oberfläche, keine Metadaten
   (`exiftool -all=`).

`architektur.svg` ist handgepflegt. Änderungen am Aufbau (neue Dienste,
Schnittstellen, Ports) sind dort mitzuführen; die Schrift- und Farbwerte
folgen den vorhandenen CSS-Klassen der Datei.
