# Installation

## Unterstützte Umgebung

- Debian, Raspberry Pi OS oder eine vergleichbare Linux-Distribution mit systemd
- optischer USB-Lesekopf am Dachs-MSR2-Regler
- Root-Rechte über `sudo`
- TCP-Port `8084`, erreichbar nur aus dem vorgesehenen lokalen Netzwerk

Der Manager kommuniziert ausschließlich über den seriellen Adapter mit dem
Regler. Die Anlagenverbindung wird nicht auf TCP/IP umgestellt.

## 1. Lesekopf anschließen

Getestet ist die Anbindung über einen optischen USB-Lesekopf. Als günstiges
Beispiel für einen Lesekopf nach DIN EN 62056-21 beziehungsweise IEC
62056-21 eignet sich der
[ELV USB-IEC, Artikel 158713](https://de.elv.com/p/elv-lesekopf-mit-usb-schnittstelle-fuer-digitale-zaehler-usb-iec-P158713/).
Andere kompatible USB-Leseköpfe sollten ebenfalls funktionieren.

Die Normangabe beschreibt die optische Schnittstelle des Lesekopfs. Die
MSR2-Nutzdaten verwenden ein eigenes binäres Protokoll. Ein klassischer
RS232-Lesekopf könnte mit passendem Linux-Gerätepfad funktionieren, ist aber
noch nicht praktisch getestet.

Nach dem Anschließen den stabilen Gerätepfad prüfen:

```bash
ls -la /dev/ttyUSB* /dev/serial/by-id/* 2>/dev/null
```

`/dev/serial/by-id/...` ist `/dev/ttyUSB0` vorzuziehen, weil sich die
ttyUSB-Nummer nach dem Umstecken anderer USB-Geräte ändern kann.

## 2. Repository klonen

```bash
git clone https://github.com/x3muha/open-dachs-manager.git
cd open-dachs-manager
```

## 3. Installieren

Im Normalfall genügt:

```bash
sudo ./install.sh
```

Auf Debian und Raspberry Pi OS erkennt der Installer fehlende Systempakete
und installiert `python3`, `python3-venv`, `python3-pip`, `git` und
`ca-certificates` automatisch über `apt`. Danach erstellt er die isolierte
Python-Umgebung und installiert die benötigten Python-Pakete. Eine manuelle
Python-Vorbereitung ist nicht erforderlich.

Verfügbare Optionen:

```text
--serial-port PFAD  serielles Gerät ausdrücklich wählen (experimentell auch
                    socket://HOST:PORT, siehe unten)
--web-host ADRESSE  Bind-Adresse, Standard 0.0.0.0
--web-port PORT     HTTP-Port, Standard 8084
--base-path PFAD    URL-Präfix, zum Beispiel /dachs
--service-codes-file PFAD
                    lokale Diagnoseergänzung mit Ursachen/Maßnahmen installieren
--no-start          installieren, Dienste aber nicht starten
--replace-legacy    aktive dachs-v3-Dienste ablösen und Daten übernehmen
```

Beispiel mit ausdrücklich gewähltem Adapter:

```bash
sudo ./install.sh \
  --serial-port /dev/serial/by-id/usb-FTDI_USB__-__Serial-if00-port0
```

Der Installer legt folgende Komponenten an:

| Pfad | Zweck |
|---|---|
| `/opt/open-dachs-manager/venv` | isolierte Python-Installation |
| `/etc/open-dachs-manager/open-dachs-manager.env` | von root verwaltete Konfiguration |
| `/var/lib/open-dachs-manager` | Benutzer, SQLite-Historie und Berichte |
| `/var/lib/open-dachs-manager/backup-archive` | automatische Wartungsbackups; Verzeichnis `0700`, Dateien `0600`, Besitzer `open-dachs:open-dachs` |
| `/var/lib/open-dachs-manager/maintenance_settings.json` | persistenter Wartungs-Testmodus nach der ersten Änderung |
| `/var/lib/open-dachs-manager/dashboard_settings.json` | gemeinsame Auswahl und Reihenfolge der Übersichtskacheln |
| `/var/lib/open-dachs-manager/soot_filter_settings.json` | lokale Temperaturkennlinie der geschätzten Rußfilteranzeige |
| `/var/lib/open-dachs-manager/api_settings.json` | globale API-Schreibfreigabe und serverseitiges Auth-Level; entsteht erst nach einer Änderung |
| `/var/lib/open-dachs-manager/local_access_settings.json` | optionaler Loopback-Bedienplatz mit Port und Rolle; entsteht erst nach einer Änderung |
| `/var/lib/open-dachs-manager/servicecodes_de.properties` | optionale lokale Diagnoseergänzung für Ursachen und Maßnahmen |
| `/run/open-dachs-manager/serial.sock` | Socket des gemeinsamen Serialworkers |
| `/etc/systemd/system/open-dachs-manager-*.service` | systemd-Dienste |

Die Dienste laufen als unprivilegierter Systembenutzer `open-dachs`. Der
Installer fügt diesen Benutzer der erkannten Gerätegruppe des Adapters hinzu.
Nur der Webdienst erhält zusätzlich ausschließlich `CAP_NET_BIND_SERVICE`,
damit der optionale Loopback-Bedienplatz den HTTP-Standardport 80 direkt
binden darf; weitere Root- oder Netzwerkfähigkeiten erhält er nicht.
Bei jeder Installation oder Aktualisierung stellt er außerdem sicher, dass das
Backup-Archiv als `open-dachs:open-dachs` mit Verzeichnisrechten `0700`
existiert. Das Archiv wird bei Updates nicht geleert.

## Integrierter Fehlerkatalog und optionale Diagnosedetails

Der Manager bringt seine deutschen Fehler-Klartexte in
`fault_catalog_de.json` mit. Die Datei verwendet das eigene Schema
`open-dachs-manager/fault-catalog/v1`; es wird keine komplette XML- oder
Properties-Datei des alten Systems in das Softwarepaket übernommen. Dadurch
erscheint beispielsweise Code 163 direkt als `SC 163 · Leistung zu klein`.

Wenn eine rechtmäßig vorhandene `Servicecodes_de.properties` aus der lokalen
Dachs-Web-Installation verfügbar ist, kann der Installer daraus zusätzlich
Ursachen und Maßnahmen als lokale Datendetails einbinden:

```bash
sudo ./install.sh \
  --service-codes-file /pfad/zu/Servicecodes_de.properties
```

Die Datei wird mit eingeschränkten Rechten nach
`/var/lib/open-dachs-manager/servicecodes_de.properties` kopiert und bei
Updates weiterverwendet. Sie gehört bewusst nicht zum öffentlichen
Open-Source-Paket. Die Code-Klartexte funktionieren auch ohne diese Datei.

## Reverse Proxy und Subpfad

Direktbetrieb und EDOMI-API bleiben standardmäßig unter
`http://<pi>:8084/`. Der eingebaute Dienst terminiert absichtlich kein TLS;
HTTPS wird bei Bedarf von einem vorgeschalteten nginx übernommen. Soll ein
Proxy den Präfix an das Backend weiterreichen, wird er bei der Installation
gesetzt:

```bash
sudo ./install.sh --base-path /dachs
curl http://127.0.0.1:8084/dachs/healthz
```

Öffentliche Beispiel-URL: `https://tools.example/dachs/`; intern lauscht der
Dienst weiter auf `0.0.0.0:8084`. Entfernt der Proxy den Präfix bereits vor
dem Weiterleiten, bleibt der Base Path leer. Der Healthcheck lautet dann
weiter `/healthz`.

Hinter einem TLS-Proxy (z. B. Nginx Proxy Manager) trägt man dessen Adresse in
`/etc/open-dachs-manager/open-dachs-manager.env` ein:
`OPEN_DACHS_TRUSTED_PROXIES=192.0.2.10`. Dann wertet ODM von genau dieser
Gegenstelle `X-Forwarded-For`/`X-Forwarded-Proto` aus (Login-Schutz pro echtem
Client, `Secure`-Cookie unter `https`), und `http://<ip>:8084` im LAN
funktioniert parallel. `OPEN_DACHS_PUBLIC_ORIGIN` ist dafür nicht nötig. Details
und Grenzen: [OPERATIONS.md](OPERATIONS.md#betrieb-hinter-einem-reverse-proxy-nginx-proxy-manager).

Der optionale lokale Benutzer besitzt einen getrennten Listener auf
`127.0.0.1:<Port>`. Ein Reverse Proxy darf ausschließlich den normalen
Web-Port 8084 als Upstream verwenden und niemals auf diesen Loopback-Port
zeigen. Host-, Origin- und Forwarding-Prüfungen sperren normale versehentliche
Weiterleitungen; ein Proxy, der Ziel, Host, Origin und Proxyspuren absichtlich
als lokalen Browser umschreibt, ist technisch nicht unterscheidbar und deshalb
eine unzulässige Konfiguration.

## 4. Erste Anmeldung

Bei einem neuen Datenverzeichnis erzeugt der Webdienst zufällige Admin- und
Gastpasswörter. Der Installer zeigt sie einmalig an. Solange das erste
Startprotokoll noch vorhanden ist, lassen sie sich auch dort ablesen:

```bash
sudo journalctl -u open-dachs-manager-web.service | \
  sed -n '/Web-Erstzugang/,+2p'
```

Das anfängliche Admin-Passwort anschließend unter
`System → Benutzer & Berechtigungen` ändern. Dort können Administratoren
weitere Admin- oder Lesekonten anlegen, Rollen und Aktivstatus verwalten und
Passwörter zurücksetzen. Jeder angemeldete Benutzer kann sein eigenes Passwort
ändern. Relevante Kontoänderungen beenden die offenen Sitzungen des Kontos. Im
Datenverzeichnis werden Passwort-Hashes und keine Klartextpasswörter
gespeichert.

Für einen Browser direkt auf demselben Rechner lässt sich dort außerdem
`Lokaler Benutzer` aktivieren. Standard sind Port 8085 und die Rolle Gast (nur lesen); Admin
ist eine bewusste Wahl. Bestehende Einstellungen (z. B. Port 80) bleiben bei einem Update unverändert. Die
Funktion selbst bleibt bis zur bewussten Aktivierung aus. Der Listener ist
fest an IPv4-Loopback `127.0.0.1` gebunden, der Bind-Host ist nicht
konfigurierbar. Port und Rolle werden ohne Dienstneustart übernommen. Der
lokale Benutzer besitzt kein Passwort und keinen portübergreifend nutzbaren
Session-Cookie.

API-Tokens werden unter `System → API & Tokens` erzeugt. Das vollständige
Token wird nur einmal angezeigt; in SQLite bleibt ausschließlich sein Hash.
Bei einer Neuinstallation ist die globale API-Schreibfreigabe aus. Eine später
absichtlich geänderte Einstellung wird in `api_settings.json` gespeichert und
bleibt bei Updates erhalten.

Der Wartungsabschluss startet im Testmodus. Unter `System → Wartungsabschluss`
kann ein Admin später zwischen rein lokalem Testabschluss und kontrolliertem
Reglerabschluss umschalten. Die Auswahl bleibt bei Updates und Neustarts
erhalten; auch eine ältere, ausschließlich per Environment gesetzte Auswahl
wird beim ersten Update übernommen. Das Umschalten selbst schreibt nicht in den Regler.

## Migration von der Entwicklungsinstallation

```bash
sudo ./install.sh --replace-legacy
```

Der Installer stoppt und deaktiviert `dachs-v3-web.service` sowie
`dachs-v3-serial-worker.service`. Danach wird `/var/lib/dachs-v3-web` nur dann
in das neue Datenverzeichnis kopiert, wenn dieses noch leer ist. Die alten
Dateien bleiben als Rückfallquelle erhalten.

## Aktualisieren

Normale Produktaktualisierungen erfolgen als Administrator unter
`System → Updates`. ODM akzeptiert ausschließlich stabile Releases mit
kanonischem Manifest, gepinnter Ed25519-Signatur und geprüftem Wheel. Die
Installation startet erst nach Passwort-Reauthentifizierung, exakter Vorschau
und Bestätigung; Automatik ist standardmäßig aus.

`sudo ./install.sh` aus einem separat geprüften Quellbaum bleibt als manueller
Wiederherstellungsweg. Lokale Datenbank, Benutzerdatei und das getrennte
Verzeichnis `backup-archive` bleiben dabei erhalten. Die beiden Dienste werden
erst neu gestartet, nachdem Paket und Konfiguration vollständig installiert
wurden.

## Deinstallieren

Programm entfernen, Messwerte, Benutzer und Berichte aber behalten:

```bash
sudo ./uninstall.sh
```

Zusätzlich alle lokalen Anwendungsdaten löschen:

```bash
sudo ./uninstall.sh --purge-data
```

Das vollständige Löschen ist ohne vorherige Sicherung von
`/var/lib/open-dachs-manager` nicht rückgängig zu machen.

## Release-Layout und Update-Helfer (1.8.17)

Installationen verwenden /opt/open-dachs-manager/releases/<version>-<digest>/venv
und den root-eigenen Symlink /opt/open-dachs-manager/current. Beide festen
Produktdienste starten aus current/venv. install.sh migriert eine bisherige
Installation einmalig in dieses Layout und installiert außerdem den root-eigenen
Helfer, die systemd-path/service-Units und den öffentlichen Release-Schlüssel.
Der Webdienst behält NoNewPrivileges=true und schreibt nur verifizierte
Staging-Dateien sowie die atomare Anfrage. Vor dem ersten öffentlichen Tag muss
das GitHub-Secret ODM_RELEASE_SIGNING_KEY exakt zum gepinnten Schlüssel gehören.

## Netzwerk-Serial statt USB-Gerät (experimentell)

Statt `/dev/ttyUSB0` kann der Port eine Netzwerk-Brücke sein. Das ist
**experimentell und nicht mit echter Hardware geprüft** (siehe
[Betrieb](OPERATIONS.md#netzwerk-serial-experimentell) und
[Sicherheitsmodell](SAFETY.md#netzwerk-serial-experimentell)):

```bash
sudo ./install.sh --serial-port socket://192.0.2.10:2323
# oder
sudo ODM_SERIAL_PORT=socket://192.0.2.10:2323 ./install.sh
```

Der Installer prüft den Wert mit derselben Regel wie das Produkt
(`serial_port.py`): nur `socket://HOST:PORT`, Port Pflicht, keine Anmeldedaten,
kein Pfad, keine Optionen, nur private, lokale oder verbindungslokale Ziele.
Ein öffentlich routbares Ziel wird abgelehnt, es sei denn, der Aufruf setzt
ausdrücklich `OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST=1` (wird dann in die
Umgebungsdatei übernommen; dringend abzuraten, siehe Sicherheitsmodell). Bei
einer URL überspringt der Installer die Geräteerkennung, die Gerätegruppen und
die Prüfung auf ein belegtes Gerät und startet den Worker, der sich beim Start
mit der Brücke verbinden muss (ist sie nicht erreichbar, endet der Dienst und
systemd startet ihn neu). Hostnamen werden erst beim Verbindungsaufbau
aufgelöst und jede aufgelöste Adresse wird gegen dieselbe Regel geprüft.

Der signierte Aktualisierer kennt die URL-Form seit dem Hilfsprogramm 1.2.0:
Für eine URL entfällt dort die Prüfung des Gerätebesitzers (es gibt kein
Gerät); alles andere bleibt gleich.

Der Serialworker schreibt zusätzlich einen kleinen Zähler nach
`/var/lib/open-dachs-manager/serial_reconnect_state.json` (nur Zeitstempel und
Ereignisart); dafür ist dieses Verzeichnis in seiner Dienstdatei beschreibbar
eingetragen.
