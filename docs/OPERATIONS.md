# Betrieb und Fehlersuche

## Laufzeit seit Start (24-h-Zähler)

Der frühere optionale 24-h-Zähler-Autoreset ist entfernt. Es gibt keinen
Endpunkt `/api/settings/runtime-24h-auto` und keine automatischen
Auth-Level-3-/RAM-Writes mehr. Eine auf älteren Installationen vorhandene
`runtime_24h_auto_state.json` im Datenverzeichnis und die SQLite-Tabelle
`runtime_24h_auto_setting_tx` bleiben unangetastet liegen, werden aber weder
gelesen noch beschrieben. Alte Prüfprotokolleinträge von
`system:auto-runtime24h` bleiben im Audit erhalten.

Der manuelle Write des Zählers `0x0f0e` (Zahnrad der Kachel, Auth 3,
Readback, Deauth, Audit `runtime-24h-counter-write`) bleibt für Tests
unverändert. `0x0f0e` ist `Hka_Mw1.ulMotorlaufsekunden` und wird bei jedem
Start auf 0 gesetzt; ab 6 h kann die Nachtabschaltung greifen, ab 86.370 s
die 24-h-Abschaltung.

## Einstellbare SC123-Abgasgrenze

Der Adminpfad liegt unter `System → Firmware → Abgas-Abschaltgrenze`. Er ist
nur verfügbar, wenn die installierte Reglerfirmware in zwei unmittelbar
aufeinanderfolgenden Block-50-Lesungen an Offset 31 exakt einen +1-Heartbeat
zeigt, die übrigen stabilen Block-50-Bytes gleich bleiben und zwei frische
Block-60-Lesungen bytegenau übereinstimmen. Bei Stock-Firmware oder nach einem
Rückflash lautet der Status sinngemäß `Firmwarefähigkeit nicht erkannt`;
Vorschau und Schreiben bleiben gesperrt.

Die Statusroute ist `GET /api/sc123-temperature-limit`, die Vorschau
`POST /api/sc123-temperature-limit/preview` mit ausschließlich `value`, der
Schreibendpunkt `POST /api/sc123-temperature-limit` mit `value`, `confirm`,
`write_enabled` und dem Einmaltoken. Alle Routen sind Admin-only und laufen
unter dem konfigurierten Base Path, zum Beispiel
`/dachs/api/sc123-temperature-limit`. Adresse, Block, Auth-Level und PW4 sind
nicht clientseitig wählbar.

Ein bestätigter Vorgang verwendet Auth 3 und höchstens einen vollständigen
Block-60-Schreibvorgang. Der Datensatz an Offset 40 bis 45 lautet
`53 43 31 01 Wert Komplement`; anschließend werden Block 60 genau einmal aus
dem RAM und der persistente Datensatz begrenzt mit Lesedienst 0x04 geprüft,
dann folgt Auth 0. Das Audit heißt `sc123-temperature-limit-write`. Nach jedem
Schreibversuch greift 30 Sekunden eine Wiederholungssperre; bei unklarem
Ergebnis zuerst Zustand und Audit prüfen, nicht erneut klicken. Historisch
belegt sind nur 180 und 200 °C. Der Bereich 201–240 °C ist technisch codierbar,
aber nicht herstellerseitig oder thermisch live validiert. Diese Funktion
installiert oder flasht keine Firmware.

## Manueller Entstörpfad

Der flüchtige Servicecode-Reset entspricht der Entstör-Taste am Gerät und braucht
keine Temperatur- oder Wiederanlaufpolitik mehr. Pflicht bleiben Adminrolle,
aktive Störung, frische kohärente Doppellesung, Störereignisidentität, Checkbox,
Einmaltoken, Auth 3, exaktes ACK/Echo, stabiler Readback und Auth 0. Eine alte
Zeile `OPEN_DACHS_SERVICE_RESET_TEMPERATURE_POLICY_APPROVED` in der Env-Datei
wird ignoriert und kann entfernt werden.

Vor Authentifizierung und letzter Sicherheitslesung persistiert ODM einen
Datensatz in `service_reset_write_intents`. Die 30-s-Bestätigung wird nach dem
Warten auf den Worker, vor Auth und direkt vor dem Frame erneut geprüft; die
letzte vollständige Doppellesung darf beim Frame höchstens eine Sekunde alt
sein. Intent-Auflösung und vollständiges Pflichtaudit werden atomar in einer
SQLite-Transaktion gespeichert. Nur ein bestätigter Write mit stabilem
Servicecode-0-Readback wird als `write-confirmed` aufgelöst; ein nachweislich
nicht gesendeter Versuch wird als abgebrochen protokolliert. Bleibt ein Intent
`pending`, darf der Webdienst neu gestartet werden, aber es darf kein
weiterer Entstörversuch erfolgen. Zuerst das Audit `manual-servicecode-reset`
und den aktuellen Reglerzustand fachlich prüfen und das gesamte Datenverzeichnis
sichern. Es gibt absichtlich keinen HTTP-Endpunkt und keinen automatischen
Timeout zum Löschen dieser Sperre. Eine manuelle Auflösung ist ein
Support-/Wartungseingriff und erst zulässig, wenn geklärt ist, ob das einmalige
Telegramm wirksam war; die Datenbankzeile nicht blind löschen oder verändern.

## Dienste

```bash
sudo systemctl status \
  open-dachs-manager-serial.service \
  open-dachs-manager-web.service --no-pager
```

Besitzer des seriellen Adapters prüfen:

```bash
fuser -v /dev/ttyUSB0
```

Nur `open-dachs-manager-serial.service` darf das Gerät geöffnet haben.
Weboberfläche, CLI und TUI verbinden sich stattdessen mit
`/run/open-dachs-manager/serial.sock`.

Beide Komponenten neu starten:

```bash
sudo systemctl restart open-dachs-manager-serial.service
sudo systemctl restart open-dachs-manager-web.service
```

Protokolle verfolgen:

```bash
sudo journalctl \
  -u open-dachs-manager-serial.service \
  -u open-dachs-manager-web.service -f
```

## Betrieb hinter einem Reverse Proxy (Nginx Proxy Manager)

ODM kann gleichzeitig direkt im LAN (`http://<ip>:8084`) und über einen
TLS-terminierenden Reverse Proxy (z. B. Nginx Proxy Manager, NPM) erreichbar
sein. Ohne Konfiguration verhält sich ODM unverändert: `X-Forwarded-*` wird
nie ausgewertet, jede Anfrage gilt als von der TCP-Gegenstelle stammend. Hinter
einem Proxy sieht ODM dann nur die Proxy-Adresse; der Login-Schutz zählt alle
Internetnutzer gemeinsam. Mit konfiguriertem Proxy gilt pro echtem Client:

```bash
# /etc/open-dachs-manager/open-dachs-manager.env  (root:root, 0600)
OPEN_DACHS_TRUSTED_PROXIES=192.0.2.10
```

Danach `systemctl restart open-dachs-manager-web.service`. Erlaubt sind
kommagetrennt einzelne IPv4/IPv6-Adressen oder CIDR-Netze
(`192.0.2.10,198.51.100.0/24,2001:db8::10`). Leer oder nicht gesetzt = aus.
Ungültige Einträge, Platzhalter und `0.0.0.0/0`/`::/0` brechen den Start mit
`Konfigurationsfehler` ab (Exit 2). Netze größer als /16 (IPv4) bzw. /48 (IPv6)
werden nur mit `OPEN_DACHS_TRUSTED_PROXIES_ALLOW_BROAD=1` akzeptiert.
**Nur die tatsächliche Proxy-Adresse eintragen**: Jede dort eingetragene
Gegenstelle darf die Client-Adresse beliebig behaupten.

Was ODM nur von einer eingetragenen Gegenstelle auswertet:

- `X-Forwarded-For`: von rechts, jeder vertraute Hop wird übersprungen, die
  erste nicht vertraute Adresse ist der Client; Einträge links davon sind vom
  Client frei erfunden und werden ignoriert. Ungültige, zu lange (> 1024 Zeichen,
  > 16 Hops) oder unlesbare Einträge in der vertrauten Kette werden verworfen, dann gilt die
  Proxy-Adresse. Mehrere `X-Forwarded-For`-Header werden wie ein Header
  behandelt.
- `X-Forwarded-Proto`: nur `http`/`https`, sonst gilt `http`.

Von jeder anderen Gegenstelle (Direktzugriff im LAN, Fremdgeräte) werden alle
Forwarded-Header ignoriert. Der Loopback-Bedienplatz-Listener
(`127.0.0.1`, `localhost-override`) wertet sie **nie** aus – dort werden sie
weiterhin mit HTTP 403 abgelehnt. Den Proxy niemals auf diesen Port zeigen
lassen; als Upstream dient ausschließlich der normale Port 8084.

Folgen mit konfigurierten Proxys:

- **Login-Schutz pro Client:** Fehlversuche werden je echter Client-IP gezählt
  (IPv6 je /64). Ein Angreifer sperrt weder andere Nutzer noch den
  Kontoinhaber (Details unten). Ohne `OPEN_DACHS_TRUSTED_PROXIES` ist die
  Proxy-Adresse der „Client“; der Schutz ist dann höchstens so gut wie
  bisher, wirkt aber nicht pro Internetnutzer.
- **Origin/Cookie:** Ist `OPEN_DACHS_PUBLIC_ORIGIN` **nicht** gesetzt, muss der
  `Origin` bei ändernden Anfragen `<Schema>://<Host>` entsprechen. Das Schema
  stammt bei vertrauter Gegenstelle aus `X-Forwarded-Proto`, sonst ist es
  `http`. So funktionieren `http://<ip>:8084` (LAN) und
  `https://<domain>` (Proxy) gleichzeitig. Das Session-Cookie erhält
  `Secure` nur bei `https` (vertraute Gegenstelle mit `X-Forwarded-Proto:
  https`). Der Direktzugriff per `http://<ip>:8084` bleibt Klartext im LAN;
  wer das nicht will, sperrt Port 8084 per Firewall auf den Proxy.
  Ist `OPEN_DACHS_PUBLIC_ORIGIN` gesetzt, gilt unverändert die strenge
  Festlegung auf genau diesen Origin (Secure-Cookie bei `https://`); der
  LAN-Direktzugriff per `http://<ip>` kann sich dann nicht mehr anmelden.
- **`/healthz`:** Über eine vertraute Gegenstelle antwortet `GET /healthz`
  nur `{"ok": true}`, `?deep=1` nur `{"ok": true|false}` mit HTTP 200/503 –
  ohne Version, Pfade und Serialdetails. Direktzugriff (LAN/lokal) bleibt wie
  im Abschnitt „Healthcheck“ beschrieben. Es ist keine weitere Einstellung nötig.

### Nginx Proxy Manager

NPM (openresty) reicht `Host` durch und setzt `X-Forwarded-For`
(`$proxy_add_x_forwarded_for`), `X-Forwarded-Proto` (`$scheme`) sowie
`X-Real-IP` standardmäßig; zusätzliche Einträge unter „Advanced“ sind nicht
nötig. Empfohlen im Proxy-Host: Forward-Ziel `http://<ODM-IP>:8084`,
„Force SSL“ und HSTS aktiv, „Websockets Support“ ist nicht erforderlich. Diese
Beschreibung wurde nicht gegen eine echte NPM-Instanz getestet; ob Header
tatsächlich ankommen, zeigt das Journal: ein abgelehnter Request (z. B. HTTP 403
wegen falschem Origin) oder ein gesperrter Login erscheint mit
`client=<echte Client-IP>` statt der Proxy-Adresse. Als Zusatzschutz außerhalb von ODM empfehlen sich eine NPM Access
List (IP-Beschränkung/Basic Auth), ein VPN oder ein vorgeschalteter
Zwei-Faktor-Dienst; ODM selbst bietet keine Zwei-Faktor-Anmeldung.

### Login-Schutz

Nur **Fehlversuche** zählen, jeweils vor der Passwortprüfung (PBKDF2):

| Schlüssel | Grenze | Wirkung |
| --- | --- | --- |
| IP | 10 Fehlversuche / 60 s | HTTP 429 für diese IP |
| Benutzer + IP | 5 Fehlversuche / 60 s | Sperre 60 s, dann 120 s, 240 s … max. 900 s |
| global | 200 Fehlversuche / 60 s | Notbremse, nur für unbekannte Clients |
| Benutzer (alle IPs) | 60 Fehlversuche / 10 min | sperrt nur unbekannte IPs |

„Bekannt“ ist ein Benutzer mit einer IP, von der er sich in den letzten
30 Tagen erfolgreich angemeldet hat (gespeichert als Hash in
`/var/lib/open-dachs-manager/login_known_clients.json`, keine Adressen).
Bekannte Clients unterliegen weiter den IP- und Benutzer+IP-Grenzen, werden
aber von globaler Notbremse und Konto-Sperre nicht getroffen. Gesperrte
Anfragen liefern HTTP 429 mit deutscher Meldung und `Retry-After`; das Journal
(INFO) nennt Grund, Client-IP und einen 8-stelligen Hash des Benutzernamens.
Grenzen: Ein verteilter Angriff mit vielen IPs kann Konto-Sperren für
*unbekannte* IPs auslösen (z. B. Anmeldung vom neuen Handy während eines
Angriffs); lokaler Bedienplatz und bekannte Heim-/Büro-IPs bleiben nutzbar.

## Zustandsprüfung

```bash
open-dachs doctor
open-dachs read block --block 20
curl http://127.0.0.1:8084/healthz
```

`doctor` muss `transport=serial-worker` und einen verfügbaren Worker-Socket
melden.

### Healthcheck

`GET /healthz` (ohne Login, unter Base Path z. B. `/dachs/healthz`) meldet nur
die Lebendigkeit des Webprozesses: immer HTTP 200 mit `ok: true`, dazu
`serial_health` (`healthy`, `stale`, `error` oder `disabled`). Dieses Verhalten
bleibt kompatibel und taugt als Liveness-Probe. Über einen vertrauten Proxy
(`OPEN_DACHS_TRUSTED_PROXIES`) liefert er nur `{"ok": true}`; siehe oben.

`GET /healthz?deep=1` ist die Readiness-Variante für Überwachung und
Alarmierung: HTTP 200 mit `ok: true` nur, wenn `serial_health.status` gleich
`healthy` ist (Motorstatus-Poll nicht älter als 10 Sekunden). Andernfalls
HTTP 503 mit `ok: false`, `serial_health`, `connection_state` und dem
gecachten `last_error` (auf 200 Zeichen gekürzt, Dateipfade ersetzt). Die
Antwort enthält weder Version noch Pfade und entsteht ausschließlich aus dem
Cache des Webprozesses: kein serieller Zugriff, kein Worker-Aufruf. Ein
gelatchter Worker zeigt sich daher nach wenigen Sekunden als `stale` oder
`error`. Den Zustand des Workers selbst (`transport_uncertain`,
`origin_reason`) liefert weiterhin `open-dachs doctor` beziehungsweise der
Worker-Status.

```bash
curl -fsS 'http://127.0.0.1:8084/healthz?deep=1'   # Exit 22 bei HTTP 503
```

Beim Webstart ist der Telemetrie-Cache noch leer; ein Statuswechsel in den
ersten 20 Sekunden nach Prozessstart wird deshalb nur auf DEBUG-Ebene
protokolliert, spätere Wechsel nach `stale`/`error` wie bisher als WARNING.

Block 22, 24 und 26 werden in einem Zielabstand von 0,75 Sekunden gelesen. Der
tatsächliche Abstand kann nur dann größer werden, wenn die seriellen Antworten
zusammen länger dauern. Block 20 und die weiteren langsam veränderlichen
Blöcke werden alle zehn Sekunden ergänzt.

Dauerhaft in SQLite landen weiterhin ausgewählte Betriebs- und Messwerte
aus Block 22, 24 und 26 gemeinsam in genau einer kompakten Snapshot-Zeile je
schnellem Zyklus. Zusätzlich zeichnet die adaptive Historie alle regulär
gelesenen Livewerte zunächst mit voller Auflösung auf. Maßgeblich ist
`Hka_Mw1.usDrehzahl`: Ab einer Drehzahl größer null bleiben die Stunde vor dem
Start, die vollständige Laufzeit und eine Stunde Nachlauf hochaufgelöst
erhalten. Ruhige Zeiträume bei Drehzahl null werden nach 24 Stunden in
15-Minuten-Fenster mit Anfang, Ende, Minimum, Maximum, Mittelwert,
Änderungszahl und Stichprobenzahl verdichtet. Dadurch bleiben Start- und
Stopvorgänge untersuchbar, ohne jahrelang jede unveränderte Sekunde abzulegen.

Die Liveanzeige enthält weiterhin zusätzliche Werte. Ein optionaler
Mindestabstand für Historien-Snapshots kann in
`/etc/open-dachs-manager/open-dachs-manager.env` gesetzt werden:

```text
OPEN_DACHS_HISTORY_INTERVAL=0
```

`0` bedeutet: jeden erfolgreichen Livezyklus speichern. Ein positiver Wert
drosselt nur die klassische 21-Werte-Historie, nicht die Liveanzeige oder die
adaptive Historie.

## 250-h-Diagnose

Die Berechnung läuft im dedizierten Hintergrundworker
`dachs-250h-diagnosis` und ausschließlich gegen die lokale SQLite-Historie.
Der Cache `diagnosis_250h_cache.json` liegt im Produktdatenverzeichnis, ist
auf 4 MiB begrenzt und wird mit Modus `0600`, Datei- und Verzeichnis-`fsync`
sowie atomarem `os.replace` geschrieben. Ein gültiger Cache wird beim Start
sofort ausgeliefert und anschließend erneuert.

`GET /api/diagnosis/250h` liefert den Cachezustand; `?refresh=1` plant eine
manuelle Aktualisierung ein. Weitere Trigger sind Dienststart, die nächste
lokale Mitternacht in `Europe/Berlin` und ein nach fünf stabilen Sekunden
bestätigter Motorstopp. `running`, `stale`, `last_error`,
`generated_at`, `trigger_reason` und `next_midnight` dienen der
Betriebsdiagnose. Berechnungs- oder Persistenzfehler beenden den Worker nicht;
der letzte gültige Stand bleibt verfügbar. Die Funktion führt keine seriellen
Reads, Authentifizierungen oder Writes aus.

## Lokale EDOMI-API

Die Maschinen-API liegt unter `/api/v1/` beziehungsweise unter dem
konfigurierten Base Path. Sie verwendet Bearer-Tokens, die ausschließlich im
Adminbereich **System → API & Tokens** erstellt werden. Das vollständige Token
wird nur einmal beim Erstellen gezeigt; in der Datenbank liegt nur sein
SHA-256-Hash.

Lesen und Historie sind über getrennte Berechtigungen steuerbar. Schreiben ist
zusätzlich global deaktiviert und muss im Systembereich absichtlich
freigeschaltet werden. Die API nimmt nur logische Block-/Feld-/Wert-Aktionen
entgegen; Authentifizierung, PW4-Berechnung, Schreiben, ACK, Readback und Audit
bleiben vollständig im Server. Jeder Schreibaufruf benötigt eine eindeutige
`request_id`, damit EDOMI-Wiederholungen nicht doppelt schreiben. Der Server
reserviert sie atomar pro Token. Dieselbe ID mit anderem Inhalt oder während
einer noch nicht eindeutig abgeschlossenen Aktion ergibt HTTP 409.

Der eingebaute Dienst bleibt bewusst bei lokalem HTTP. TLS endet – falls
benötigt – am vorgeschalteten nginx. Port 8084 nicht direkt ins Internet
weiterleiten.

Bei konfiguriertem `OPEN_DACHS_BASE_PATH=/dachs` lauten Oberfläche und
Healthcheck intern `http://127.0.0.1:8084/dachs/` beziehungsweise
`/dachs/healthz`. Ein Reverse Proxy muss den Präfix in diesem Modus an den
Webdienst weiterreichen.

## SMTP- und E-Mail-Betrieb

Unter `System → E-Mail` werden SMTP-Host, Port, Sicherheitsmodus, Benutzer,
Passwort, Absender, Empfänger, öffentliche ODM-Adresse, Kategorien, Temperaturregeln und
Textvorlagen gepflegt. Neue Installationen und Updates aktivieren den Versand
niemals automatisch. Eine Testmail wird ebenfalls zunächst persistent in die
Outbox eingereiht und erst vom separaten Dispatcher versendet.

Die öffentliche Adresse muss eine kanonische HTTPS-Adresse einschließlich
Base Path sein, zum Beispiel `https://tools.example.de/dachs`. Sie wird nicht
aus `Host`- oder Proxy-Headern geraten. Das SMTP-Passwort steht ausschließlich
in einer versionierten Datei `/var/lib/open-dachs-manager/secrets/smtp-<generation>.json`; Verzeichnis und Datei
müssen 0700/0600 und Eigentum des Webdienstes besitzen. Konfiguration, Audit,
Backups und HTTP-Antworten enthalten das Passwort nicht.

Standard ist STARTTLS mit TLS mindestens 1.2 und normaler
Zertifikatsprüfung. Ein privates TLS-Relay wird ausschließlich durch root in
`/etc/open-dachs-manager/open-dachs-manager.env` exakt freigegeben:

```text
OPEN_DACHS_SMTP_PRIVATE_ALLOWLIST=relay.intern:587
```

Für ein internes Relay ohne TLS muss in der Oberfläche der Modus
`plain-internal` gewählt und eine getrennte root-Freigabe gesetzt werden:

```text
OPEN_DACHS_SMTP_PLAIN_ALLOWLIST=relay.intern:25
```

Dieser Modus akzeptiert nur nicht öffentlich routbare Zieladressen und
verbietet SMTP-Benutzer sowie Passwort. Mehrere Werte werden mit Komma
getrennt. `install.sh` bewahrt beide syntaktisch gültigen Allowlists, erzeugt
aber standardmäßig leere Werte.
Jeder Empfänger erhält eine eigene Mail. Die SQLite-Outbox wiederholt
vorübergehende Fehler begrenzt und markiert nach acht Versuchen `Aufgegeben`.
Die gleiche Message-ID bleibt über Retries stabil; eine doppelte Zustellung
nach dem engen Relay-250/SQLite-Crashfenster bleibt SMTP-bedingt möglich.
Konfigurationsfehler pausieren den Dispatcher auch über einen Webdienst-Neustart
hinweg bis zum nächsten Speichern; entfernte Empfänger und Kategorien widerrufen
wartende Einträge. Settingswechsel und Versand sind so serialisiert, dass nach
einem bestätigten Speichern kein alter Relay-/Empfängerstand mehr verwendet wird. Maximal 500
aktive Outboxzeilen, eine Testmail je 60 Sekunden, drei frische
Temperatur-Grenzmessungen und eine Stunde Temperatur-Cooldown begrenzen Flooding.
Terminale Inhalte bleiben 90 Tage, das redigierte Benachrichtigungsprotokoll
365 Tage erhalten; Pending/Failed wird nicht durch Retention gelöscht. Die
Bereinigung läuft unabhängig vom Serialmonitor im SMTP-Dispatcher.

## Lokaler Touch-Bedienplatz

Unter `System → Benutzer & Berechtigungen → Lokaler Benutzer` kann ein zweiter
HTTP-Listener aktiviert werden. Er bindet unveränderlich nur
`127.0.0.1`; Port 1 bis 65535 und die Rolle `admin` oder `guest` sind frei
wählbar. Standard sind Port 8085 und die Rolle Gast (bestehende Werte bleiben bei Updates erhalten), der Listener selbst ist
standardmäßig aus. Änderungen werden laufend übernommen; ein Portkonflikt
lässt den bisherigen Listener und die gespeicherte Einstellung unverändert.

Der lokale Browser verwendet keinen Login-Cookie. Der normale Listener bleibt
loginpflichtig, und die Maschinen-API `/api/v1/*` verlangt auf beiden Ports
weiter ihren Bearer-Token. Im Audit heißt der lokale Akteur eindeutig
`localhost-override`. nginx oder ein anderer Reverse Proxy darf niemals auf
den lokalen Port zeigen; sein Upstream bleibt der normale Web-Port 8084.

## CLI und TUI gleichzeitig mit der Weboberfläche

Folgende Befehle dürfen bei laufender Weboberfläche verwendet werden:

```bash
open-dachs read decoded --blocks 20,22,24,26
open-dachs tui --block 20 --all-blocks --dry-run
```

Die Warteschlange schützt vollständige Sitzungen. Ein großes Backup oder ein
Wartungssnapshot verzögert deshalb kurze Leseaufträge, aber kein serielles
Telegramm wird mit einem anderen Auftrag vermischt.

## Netzwerk-Serial (experimentell)

> **Experimentell, nicht mit echter Hardware validiert.** Verifiziert wurde nur
> gegen eine Software-Testgegenstelle auf 127.0.0.1 (echte Sockets, MSR2-Telegramme,
> eingespeiste Fehler). Offen sind Signalpolarität, optische Ausrichtung und das
> Antwortverhalten eines bestimmten Lesekopfs an einem echten MSR2.

Der Port in `OPEN_DACHS_SERIAL_PORT` (und `--port`/`--serial-port`) darf statt
eines Gerätepfads `socket://HOST:PORT` sein. Der Worker öffnet ihn über
`serial.serial_for_url`; Produkt, Warteschlange und Sicherheitsvertrag sehen
unverändert einen seriellen Anschluss. Nur dieses Schema ist erlaubt (kein
`loop://`, `spy://`, `alt://`, `file://`, `rfc2217://` …), HOST ist eine
IPv4-Adresse, eine IPv6-Adresse in eckigen Klammern oder ein Hostname, der Port
ist Pflicht, Anmeldedaten, Pfad, Optionen und Zonenkennungen sind nicht
erlaubt. Ungültiges beendet Worker, Webdienst und CLI beim Start mit einer
deutschen Meldung (Exit-Code 2).

**Zielrichtlinie:** nur Loopback, private, verbindungslokale und andere nicht
öffentliche Adressen. Hostnamen werden bei jedem Verbindungsaufbau aufgelöst,
jede aufgelöste Adresse wird geprüft und nur zu einer geprüften Adresse
verbunden. Öffentlich routbare Ziele nur mit
`OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST=1` – davon wird abgeraten.

**Was das Produkt nicht tut:** Es stellt keine Baudrate und keine Rahmung ein
(19200 Baud, 8N1 liegt auf der Brücke), nutzt das exklusive Gerätesperr-Flag
nicht und öffnet keine zweite Verbindung; `open-dachs doctor` prüft bei einer
URL nur Syntax und Richtlinie und verbindet sich nie (nur der Worker ist
Client der Brücke). Status und `ping` zeigen `transport_kind` (`device` oder
`socket`) ohne Adresse; `/healthz` ist unverändert.

**Verbindungsaufbau:** TCP mit 5 s Zeitlimit, `TCP_NODELAY`, TCP-Keepalive
(30 s Ruhe, 10 s Abstand, 3 Versuche). Danach wartet der Worker bis zu 0,5 s
Stille ab und verwirft dabei **alles**, was die Brücke aus ihrem Puffer
ausliefert (hartes Maximum 2 s; sendet die Brücke dauernd, wird die
Verbindung verweigert). Erst danach beginnt der normale Betrieb mit der
bestehenden Prüfung auf anstehende Eingaben.

**Zeitverhalten:** Der Antwort-Zeitlimit `OPEN_DACHS_TIMEOUT` (Standard 0,9 s)
gilt je Austausch. Der Monitorzyklus von 0,75 s umfasst etwa zwölf Austausche;
WLAN-Schwankungen von einigen Dutzend Millisekunden je Telegramm verlängern den
Zyklus spürbar, ein Stillstand über dem Zeitlimit führt zu `ack_timeout` oder
`data_timeout` und zur dauerhaften Sperre (siehe unten). Kabelgebundenes
Ethernet ist WLAN vorzuziehen. Das Zeitlimit nicht blind erhöhen.

**Beispielkonfigurationen der Brückenseite (Beispiel, nicht verifiziert):**

```text
# Tasmota-Konsole (Beispiel, nicht verifiziert)
TCPBaudRate 19200
TCPConfig 8N1
TCPStart 2323

# ser2net (Beispiel, nicht verifiziert)
2323:raw:0:/dev/ttyUSB0:19200 8DATABITS NONE 1STOPBIT
```

Signalpolarität, optische Ausrichtung und das tatsächliche Antwortverhalten am
echten MSR2 sind damit nicht geklärt. Nur **ein** Client darf sich mit der
Brücke verbinden; läuft ein zweiter (Handy-App, Testwerkzeug), laufen
Telegramme durcheinander und der Worker sperrt dauerhaft.

**Wiederherstellung nach Verbindungsverlust:** Siehe nächster Abschnitt. Mit
`OPEN_DACHS_SERIAL_RECONNECT_MAX_PER_DAY=0` gilt das rein dauerhafte Verhalten
(wie beim Abziehen eines USB-Kabels): Verlust → Sperre → bewusster Neustart von
`open-dachs-manager-serial.service`.

## Wiederherstellung nach Verbindungsverlust

Der Serialworker stellt den Anschluss nach einem Verlust unter engen
Bedingungen selbst wieder her. Das gilt seit dieser Änderung für **alle**
Anschlussarten (USB-Gerät und Netzwerk-Brücke) und ändert damit das Verhalten
bestehender USB-Anlagen; es sollte zunächst beobachtet werden (Journal und
Statusfelder) und lässt sich mit `0` abschalten. Es ist ausschließlich mit
Software-Testgegenstellen geprüft, nicht an echter Hardware.

**Konfiguration** (Umgebungsdatei `/etc/open-dachs-manager/open-dachs-manager.env`
oder Option `--reconnect-max-per-day`):

| Einstellung | Standard | Wirkung |
|---|---|---|
| `OPEN_DACHS_SERIAL_RECONNECT_MAX_PER_DAY` | `3` | Verlustereignisse je gleitenden 24 h, in denen wiederverbunden werden darf. `0` = aus (alt: dauerhafte Sperre). Höchstens `10`; ungültig → Startfehler. |
| `OPEN_DACHS_SERIAL_USB_RESET` | aus | `1` aktiviert Stufe 2 (USB-Adapter-Reset, nur Geräte-Pfade). |
| `OPEN_DACHS_WEB_DATA_DIR` | `/var/lib/open-dachs-manager` | Ort der Zustandsdatei `serial_reconnect_state.json`. |

**Berechtigte Auslöser** sind Verbindungs-/Geräteverlust (`read_failed`,
`write_failed`) und – nur bei rein lesender Operation – `ack_timeout`,
`data_timeout`, `partial_write`. Alle protokollseitigen Sperren (`noise`,
`bad_crc`, `unexpected_ack`, `negative_ack`, `partial_ack`, `unsolicited_data`,
`duplicate_device_seq`, `pending_input`, `trailing_input`, `sync_not_positive`,
`ack_write_failed`) bleiben dauerhaft gesperrt. Die vollständige
Entscheidungstabelle steht im [Sicherheitsmodell](SAFETY.md#wiederherstellung-nach-verbindungsverlust).

**Ablauf bei rein lesendem Verlust:** Eine Einheit des Budgets wird
verbraucht und gespeichert (auch über Neustarts). Der Anschluss wird hart
geschlossen und in höchstens drei Versuchen mit Wartezeiten von 2 s, 5 s und
10 s neu geöffnet, danach wartet der Worker auf eine lange Stille (mindestens
2 s, höchstens 6 s) und verwirft dabei alles. Der Zustand (Paketzähler,
Sequenzgedächtnis, Puffer) beginnt neu. Der Client, dessen Anfrage den Verlust
bemerkt hat, bekommt trotzdem einen Fehler; nichts wird wiederholt. Während der
Wiederherstellung warten andere Clients in der Warteschlange (im ungünstigsten
Fall rund eine Minute, bei USB-Geräten bis etwa 70 s, zuzüglich der lesenden
Zustandsaufnahme; die Standardwartezeit der Clients beträgt 120 s).

**Ablauf bei Verlust während Schreiben/Anmelden/Abmelden:** wie oben, danach
sendet der Worker genau den im Lease registrierten Abmelde-Rahmen einmal und
liest eine feste Liste lesend aus (Block 22 und 24, RAM `0x0ea1`, `0x1b5a` und
den Laufzeitzähler `0x0f0e`). Der betroffene Client erhält einen strukturierten
Fehler (`ConnectionLostDuringOperation`) mit `outcome="unknown"`,
`reconnected`, `privilege_cleanup` (`confirmed`/`failed`/`not_needed`),
`state_snapshot` (nur ganze Zahlen) und `action_repeated=false`. Die Handlung
wird **nie** wiederholt, es gibt keine neue Anmeldung; die Zustandsaufnahme
beweist nicht, ob der Schreibbefehl angekommen ist. Im Web erscheint das als
`recovery` im Prüfprotokoll der unklaren Aktion (Entstören und Dachs Ein/Aus);
für die übrigen Schreibpfade ist das Anhängen an das Prüfprotokoll Folgearbeit –
der Fehler selbst wird überall durchgereicht. Neu anstoßen muss der Bediener
bewusst (neue Vorschau/neuer Token).

**Geräte-Pfade (USB), Stufe 1** (immer): Anschluss hart schließen, ca. 1 s
Pause, Ein- und Ausgabepuffer verwerfen, bis zu ca. 10 s warten, bis der
Gerätepfad (wieder) als Zeichengerät existiert, wieder öffnen (`exclusive`
wie bisher), lange Stille abwarten. **Stufe 2** (optional, aus):
`OPEN_DACHS_SERIAL_USB_RESET=1` löst vor dem Wiederöffnen genau einmal je
Verlustereignis `USBDEVFS_RESET` für den USB-Adapter aus (Bus und Gerät aus
`/sys`, Aufruf auf `/dev/bus/usb/BBB/DDD`; kein Shell-Aufruf, kein `unbind`,
kein Hilfsprogramm). Der Reset betrifft nur den USB-Adapter, nie den Regler.
Fehlen die Rechte, steht „USB-Reset nicht möglich (Rechte)“ im Journal und der
Worker macht mit Stufe 1 weiter. Der Installer richtet keine Rechte ein. Wer
Stufe 2 nutzen will, kann eine udev-Regel nur für sein Adapter-Paar anlegen
(Beispiel, an die eigene Anlage anpassen; Vendor-/Produktnummer mit `lsusb`
prüfen, `open-dachs` ist die Gruppe des Dienstbenutzers):

```text
# /etc/udev/rules.d/90-open-dachs-usb-reset.rules (Beispiel, nicht verifiziert)
SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="6001", GROUP="open-dachs", MODE="0660"
```

**Statusfelder** (`open-dachs doctor --json`, Worker-`ping`):
`network_reconnects_24h`, `reconnect_budget_remaining`, `last_reconnect_at`
(Unix-Zeit), `last_reconnect_reason` (`link_lost` oder `timeout`),
`transport_kind`, `origin_reason.reconnect` (`pending`, `budget_exhausted`,
`state_unusable`, `attempts_failed`, `cleanup_unconfirmed`, `snapshot_failed`,
`snapshot_incomplete`, `refused_write_or_auth`). Jede Wiederherstellung steht
als Warnung im Journal (Kategorie und verbleibendes Budget, nie Adresse,
Nutzdaten oder PW4).

**Nach erschöpftem Budget oder fehlgeschlagener Wiederherstellung:** Der Worker
bleibt gesperrt und meldet z. B. „Verbindung zum seriellen Anschluss 3× in 24 h
verloren – automatische Wiederverbindung gesperrt, manuelle Prüfung/Worker-Neustart
nötig“; die Weboberfläche zeigt die serielle Verbindung als gestört,
`/healthz?deep=1` bleibt bei einer Sperre bei 503. Ursache prüfen (Kabel,
Adapter, Brücke, WLAN, Stromversorgung), dann bewusst
`sudo systemctl restart open-dachs-manager-serial.service`. **Der Neustart
setzt das Budget nicht zurück**, damit eine Neustartschleife es nicht umgeht.
Zum bewussten Zurücksetzen den Worker stoppen, die Zustandsdatei löschen und
wieder starten:

```bash
sudo systemctl stop open-dachs-manager-serial.service
sudo rm /var/lib/open-dachs-manager/serial_reconnect_state.json
sudo systemctl start open-dachs-manager-serial.service
```

Eine unlesbare Zustandsdatei wird nie stillschweigend repariert: das Budget
gilt dann als erschöpft (Meldung „Zustandsdatei unlesbar“) und die Sperre
bleibt; erst Prüfen oder Löschen der Datei bei gestopptem Worker hebt das auf.

## Direkter serieller Notbetrieb

Der direkte Modus umgeht die Warteschlange und darf niemals gleichzeitig mit
dem Worker laufen:

```bash
sudo systemctl stop open-dachs-manager-web.service
sudo systemctl stop open-dachs-manager-serial.service

sudo /opt/open-dachs-manager/venv/bin/open-dachs \
  --direct-serial \
  --port /dev/serial/by-id/<adapter> \
  read block --block 20
```

Anschließend den normalen Betrieb wiederherstellen:

```bash
sudo systemctl start open-dachs-manager-serial.service
sudo systemctl start open-dachs-manager-web.service
```

## Datensicherung

Für eine konsistente Kopie auf Dateisystemebene nur den Webdienst stoppen:

```bash
sudo systemctl stop open-dachs-manager-web.service
sudo tar -C /var/lib -czf open-dachs-manager-data.tgz open-dachs-manager
sudo systemctl start open-dachs-manager-web.service
```

Das Archiv geschützt aufbewahren. Es enthält Passwort-Hashes, Anlagenwerte,
Wartungsberichte, automatische Reglerabbilder und Audit-Informationen.

Automatische Wartungsbackups liegen einzeln unter
`/var/lib/open-dachs-manager/backup-archive/`. Das Verzeichnis gehört
`open-dachs:open-dachs` und hat Modus `0700`; jede JSON-Datei hat Modus `0600`.
Jeder neue Eintrag muss Metadaten, Datei, Abbild-SHA-256 und Datei-SHA-256
konsistent binden und 42 erfolgreiche von 42 angeforderten Sicherungszielen
mit exakt 36 Restore-Zielen ausweisen. Geprüfte ältere Archive behalten ihren
38/38-Altvertrag.
Das Löschen eines Wartungsberichts löscht dieses Sicherungsabbild nicht.
Die Dateien werden nicht automatisch ausgedünnt. Das lokale Archiv liegt auf
demselben Datenträger wie die Anwendung und ersetzt daher keine regelmäßige
Sicherung des gesamten Datenverzeichnisses auf ein anderes System oder Medium.

Prüfen, ohne Inhalte auszugeben:

```bash
sudo stat -c '%U:%G %a %n' /var/lib/open-dachs-manager/backup-archive
sudo find /var/lib/open-dachs-manager/backup-archive -maxdepth 1 -type f \
  -printf '%u:%g %m %f\n'
```

Regler-Backup über den Serialworker:

```bash
open-dachs backup create \
  --all-blocks \
  --output open-dachs-controller-backup.json
```

Ein Wartungsabschluss mit Status `completing` darf nicht erneut gestartet
oder gelöscht werden. `uncertain` bedeutet, dass ein möglicher Schreibversuch
nicht eindeutig durch ACK und Rückleseprüfung abgeschlossen wurde. In diesem
Fall Reglerzustand und Audit zuerst fachlich prüfen; keinen blinden Wiederholungs-
oder Löschversuch ausführen.

## Performance und Caches

Diese Caches leben nur im Speicher des Webdienstes, ändern kein Datenbankschema
und lassen sich durch einen Neustart des Dienstes leeren.

| Cache | Schlüssel | Gültigkeit | Zweck |
| --- | --- | --- | --- |
| `GET /api/history-batch` (Antwort-Bytes) | Rolle, Zeitfenster (`hours` bzw. normalisiertes `from`/`to`), `limit`, Serienliste | mindestens 5 s; bei langen Fenstern `Fenster/1000` (höchstens 60 s) | identische Diagramm-Abfragen mehrerer Browser/Tabs teilen sich eine Berechnung |
| Bearer-Token-Prüfung (`/api/v1/*`) | SHA-256 des Tokens | 5 s, nur Erfolgsfälle | kein DB-/Dateizugriff pro EDOMI-Abfrage |

Regeln:

- **Aktualität:** Eine zwischengespeicherte Antwort ist höchstens
  `Fenster/1000` alt (≈ 1 Pixel im Diagramm); bei 1–5 h Fenstern 5 s, bei 24 h
  höchstens 60 s. Fehler (z. B. HTTP 503 „history busy") werden nie
  zwischengespeichert.
- **Gleichzeitige identische Abfragen** teilen sich eine Berechnung
  (single-flight); schlägt sie fehl oder wird sie abgebrochen, rechnen die
  Wartenden selbst. Die Leser-Zulassung (max. 2 gleichzeitige *verschiedene*
  Berechnungen) bleibt unverändert; darüber antwortet der Dienst weiterhin
  mit `503` + `Retry-After`.
- **Rollen:** Die Rolle (`admin`/`guest`) ist Teil des Schlüssels; es gibt keinen
  Cache über Rollen- oder Anmeldegrenzen. Die Anmeldung wird vor dem Cache geprüft.
- **Token-Widerruf:** Deaktivieren/Löschen eines Tokens sowie jede Änderung an
  Benutzern (Rolle, Aktivierung, Löschen) leeren den Token-Cache sofort. Eine
  Änderung außerhalb des Dienstes (z. B. wiederhergestellte Datenbank) wirkt
  spätestens nach 5 s. Ungültige Tokens werden nie zwischengespeichert; die
  Prüfung bleibt vollständig (Scope, Eigentümer-Admin, Aktivierung).
- **`last_used_at`** eines Tokens wird weiterhin höchstens einmal pro Minute
  geschrieben, aber nur noch best effort: ist die Datenbank-Schreibsperre
  belegt, wartet die Authentifizierung nicht, sondern der nächste Aufruf holt
  die Aktualisierung nach.
- **Stündliche Verdichtung** (`compact_adaptive_history`) hält die
  Schreibsperre nur noch je 15-Minuten-Bucket statt über den gesamten Lauf; der
  Monitor und Token-Aufrufe blockieren dadurch nicht mehr mehrere Sekunden.
- Hintergrund-Browser-Tabs fragen die Diagramme nicht mehr ab
  (`document.hidden`); beim Sichtbarwerden aktualisiert der nächste Takt sofort.
- Es wird **kein** zusätzlicher Index benötigt: alle Pfade von
  `/api/history-batch` (`history_samples`-Zeitindex, Zusammenfassungs-Sidecar,
  `measurements`-Index) nutzen bereits Indizes (`EXPLAIN QUERY PLAN` im
  Performance-Bericht). Die Last ist reine Python-Dekodierung der
  Randzeilen (~18 000 JSON-Zeilen je 2000-Punkte-Abfrage).

Diagnose: Anfragen länger als 1 s erscheinen als `slow request` im Dienst-Log
(`LOG_SLOW_REQUEST_SECONDS`).

## Fehlerbehebung

### Worker-Socket fehlt

```bash
sudo systemctl status open-dachs-manager-serial.service --no-pager
sudo journalctl -u open-dachs-manager-serial.service -n 50 --no-pager
ls -l /run/open-dachs-manager/serial.sock
```

### Serielles Gerät ist belegt

```bash
fuser -v /dev/ttyUSB0
ps aux | grep -i '[d]achs\|[t]tyUSB\|[p]yserial'
```

Direkte V2-, KNX- oder Diagnoseprogramme stoppen. Einen unbekannten Prozess
nicht beenden, bevor sein Zweck geklärt wurde.

### Webdienst läuft, kann aber nicht lesen

Zuerst den Worker prüfen, danach das konfigurierte Gerät:

```bash
sudo sed -n '1,20p' /etc/open-dachs-manager/open-dachs-manager.env
ls -la /dev/ttyUSB* /dev/serial/by-id/* 2>/dev/null
```

### Fehlercode erscheint ohne Klartext

Der integrierte Katalog liegt im installierten Python-Paket als
`fault_catalog_de.json` und verwendet das Schema
`open-dachs-manager/fault-catalog/v1`. Ein bekannter aktiver Code muss in der
API und Oberfläche gemeinsam mit seinem Text erscheinen, zum Beispiel
`SC 163 · Leistung zu klein`.

```bash
/opt/open-dachs-manager/venv/bin/python -c \
  'from open_dachs_manager.mapping import PackRepository; print(PackRepository().service_catalog("163")["items"])'
```

Fehlt nur die ausführliche Ursachen-/Maßnahmenliste, ist das kein Defekt des
Klartextkatalogs. Diese Details stammen weiterhin aus der optionalen lokalen
`servicecodes_de.properties`.

Konfigurationen, Regler-Backups und Webdaten vor dem Einfügen in öffentliche
Issues immer auf vertrauliche Anlageninformationen prüfen.

## Signierte Produktupdates

Status und Einstellungen stehen unter **System → Updates**. Manuell: prüfen,
Admin-Passwort für eine frische Vorschau eingeben, angezeigte Bestätigung exakt
übernehmen und anwenden. Ein kurzer Browser-Abbruch beim Dienstwechsel ist
normal; die Oberfläche fragt den persistenten Jobstatus nach dem Neustart ab.
Recovery: update-helper-state.json und root-eigene update-evidence prüfen.
current muss ein root-eigener Symlink direkt auf ein Releaseverzeichnis sein.

### Signierter Updater: Snapshot und Recovery

Der Root-Helfer hält Status, Evidenz und Backups ausschließlich unter
`/var/lib/open-dachs-manager-updater` (root:root, 0700). Vor dem Dienststopp
erzeugt er eine konsistente SQLite-Onlinekopie und eine begrenzte Root-Custody
der nicht in SQLite liegenden veränderlichen Produktdaten (Benutzer,
Einstellungen, Secrets und kritische lokale Archive). Jede Phase wird atomar
und mit `fsync` in globalem Status und anfragebezogener Evidenz gespeichert.
Bei unverändertem DB-Schema wird bei einem Code-Rollback **nicht** die
Datenbank zurückgespielt; dadurch gehen seit dem Snapshot eingegangene Daten
nicht verloren. Ein Schemawechsel ist für automatische Releases gesperrt und
benötigt einen eigenen geprüften Migrations-/Rollbackplan.

Die Release-Kompatibilität stammt aus `release-metadata.json`; der Workflow
verlangt für die konkrete Paketversion einen exakten Eintrag. Damit können
zukünftige Tags nicht still die heutigen Schema-/Rollback-Aussagen erben. Der
Release-Job benennt `release-approval` als geschützte GitHub-Environment; der
Repository-Administrator muss die erforderlichen Reviewer/Branchregeln in
GitHub tatsächlich konfigurieren. Alle verwendeten Actions sind auf die im
Workflow kommentierten unveränderlichen Upstream-Commit-SHAs gepinnt.
