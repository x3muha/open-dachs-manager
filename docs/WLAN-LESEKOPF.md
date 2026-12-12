# Kurzanleitung: WLAN-IR-Lesekopf statt USB (Testversion)

Stand: 12.12.2026 · ab Version V3 1.10.0b1 · **experimentell**

Diese Anleitung beschreibt, wie Open Dachs Manager statt eines USB-Lesekopfs
einen WLAN-IR-Lesekopf mit Serial-zu-TCP-Brücke nutzt, zum Beispiel einen
ESP32-basierten Lesekopf mit Tasmota. Open Dachs Manager spricht die Brücke
direkt an; `socat` oder ein virtueller serieller Port sind **nicht** nötig.

> **Ehrlicher Stand:** Der Netzwerkweg ist nur gegen Software-Testgegenstellen
> geprüft. Mit einem echten WLAN-Lesekopf an einem echten MSR2 wurde er noch
> **nicht** getestet. Ob ein bestimmter Lesekopf optisch (Ausrichtung,
> Signalpolarität, Empfindlichkeit) und zeitlich zum MSR2 passt, ist offen.
> Rückmeldungen mit Gerätetyp und Ergebnis sind sehr willkommen.

## Was du brauchst

- Einen WLAN-IR-Lesekopf (Sende- **und** Empfangsdiode), dessen Firmware eine
  transparente Serial-zu-TCP-Brücke kann, zum Beispiel Tasmota mit
  TCP-Bridge oder ESPHome mit UART-TCP.
- Open Dachs Manager ab V3 1.10.0b1 auf einem Linux-Rechner im selben,
  eigenen Netz (Raspberry Pi, Mini-PC oder eine virtuelle Maschine).
- Eine feste IP-Adresse für den Lesekopf (DHCP-Reservierung im Router).

## 1. Lesekopf als Brücke einrichten (Beispiel Tasmota)

1. Ein eventuell vorhandenes Zähler-Skript (SML) **abschalten**. Es würde
   sonst die Bytes auf der Schnittstelle selbst auswerten.
2. In der Tasmota-Konfiguration die beiden Pins des IR-Kopfs als
   `TCP Tx` (Sendediode) und `TCP Rx` (Empfangsdiode) zuweisen. Welche GPIOs
   das sind, steht in der Dokumentation bzw. im Tasmota-Template des
   Herstellers – bitte dort nachsehen, nicht raten.
3. In der Tasmota-Konsole:

   ```
   SerialLog 0
   TCPBaudrate 19200
   TCPConfig 8N1
   TCPStart 8880
   ```

   Die Schnittstelle des MSR2 läuft mit **19200 Baud, 8N1**. Bei einer
   Netzwerkbrücke stellt die Brücke selbst die Baudrate ein; die Einstellung
   in Open Dachs Manager wirkt dort nicht. Der Port (hier `8880`) ist frei
   wählbar.
4. Damit die Brücke nach einem Stromausfall wieder startet:

   ```
   Rule1 ON System#Boot DO TCPStart 8880 ENDON
   Rule1 1
   ```

Kennt die Tasmota-Konsole `TCPStart` nicht, enthält die installierte
Tasmota-Variante keine TCP-Bridge; dann braucht es eine Variante mit
TCP-Bridge. Den Lesekopf wie einen USB-Kopf mittig und gerade vor die optische
Schnittstelle des Reglers setzen.

## 2. Open Dachs Manager auf die Brücke umstellen

**Neuinstallation:**

```bash
sudo ./install.sh --serial-port socket://192.168.1.50:8880
```

**Bestehende Installation:** In `/etc/open-dachs-manager/open-dachs-manager.env`
die Zeile ändern

```
OPEN_DACHS_SERIAL_PORT=socket://192.168.1.50:8880
```

und den Serialworker neu starten:

```bash
sudo systemctl restart open-dachs-manager-serial.service
```

Adresse und Port durch die eigenen ersetzen. Erlaubt ist nur die Form
`socket://HOST:PORT`, und nur mit Zielen im eigenen Netz (private, lokale
Adressen). Öffentliche Adressen werden abgelehnt.

## 3. Prüfen

- In der Weboberfläche muss oben `Seriell OK` mit allen Blöcken stehen und die
  Werte (Temperaturen, Betriebsstunden) müssen plausibel sein.
- Auf der Konsole:

  ```bash
  systemctl status open-dachs-manager-serial.service
  journalctl -u open-dachs-manager-serial.service -n 50
  ```

- Zeigt die Oberfläche „Seriell gestört“: Erreichbarkeit der Brücke prüfen
  (`ping`, Port), Zählerskript wirklich aus, Pins nicht vertauscht,
  Baudrate 19200 8N1, Kopf richtig ausgerichtet.

Erst wenn das Lesen über mindestens einen Tag stabil läuft, Schreibfunktionen
(Ein/Aus, Entstören, Einstellungen) über die Brücke verwenden.

## 4. Verbindungsabbrüche

Bricht die WLAN-Verbindung ab, verbindet sich der Worker höchstens **dreimal
je 24 Stunden** selbst wieder. Danach bleibt er gesperrt und meldet das in der
Oberfläche; dann Ursache beheben und den Serialworker bewusst neu starten.
Eine unterbrochene Schreibhandlung wird **nie** wiederholt. Einzelheiten:
[Sicherheitsmodell](SAFETY.md#wiederherstellung-nach-verbindungsverlust).

## 5. Sicherheit

- Die Brücke ist **unverschlüsselt und ohne Anmeldung**. Wer sie im Netz
  erreicht, kann mit der Heizung sprechen; die Anmeldung am Regler läuft im
  Klartext darüber.
- Den Lesekopf deshalb nur in einem eigenen, abgeschotteten Netz (eigenes
  WLAN/VLAN) betreiben, **nie** ins Internet weiterleiten, und nur Open Dachs
  Manager darf sich mit der Brücke verbinden (eine zweite Verbindung stört
  die Kommunikation).

## 6. Zurück auf USB

`OPEN_DACHS_SERIAL_PORT` wieder auf den Gerätepfad setzen (zum Beispiel
`/dev/serial/by-id/usb-…` oder `/dev/ttyUSB0`) und den Serialworker neu
starten.

## Hinweis zur Testversion

1.10.0b1 ist eine Testversion. Sie wird über die eingebaute Aktualisierung
nicht angeboten und pausiert dort die automatische Aktualisierung, bis sie
von Hand durch eine stabile Version ersetzt wird. Installation von Hand mit
`install.sh` aus dem Quellstand oder mit dem Wheel des Releases.
