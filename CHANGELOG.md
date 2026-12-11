# Changelog

Alle nennenswerten Aenderungen stehen hier. Das Format folgt
[Keep a Changelog](https://keepachangelog.com/de/1.1.0/), die Versionen
[Semantic Versioning](https://semver.org/lang/de/):

* **Major** - inkompatible Aenderung der Konfiguration oder des Verhaltens
* **Minor** - neue Funktion, rueckwaertskompatibel
* **Patch** - Fehlerbehebung oder reine Doku-Aenderung

Neue Eintraege kommen unter `[Unreleased]`. `scripts/release.py` macht daraus
beim Release einen datierten Abschnitt (siehe README, Abschnitt "Releases").

## [Unreleased]

## [1.5.0] - 2026-12-11

### Neu

* **Sketch ueber die BLE-USB-Bruecke hochladen:** `blv_neopixel flash DATEI.hex`
  spricht den Bootloader des Nanos (Optiboot oder alter Bootloader, STK500)
  ueber Bluetooth an, schreibt und prueft den Sketch - kein Abstecken, kein
  avrdude. `flash --read DATEI.hex` sichert vorher den alten Sketch.
* `ble://`: Jeder Slot der Bruecke hat eine Sperrdatei; ein zweites Programm
  auf demselben Slot (etwa `flash` bei laufendem Dienst) bricht mit einer
  klaren Meldung ab, statt die Daten des anderen zu zerstoeren.

## [1.4.0] - 2026-12-11

### Geaendert

* `port = ble://...`: Der Nano an Hub-Port 2 oder 4 der BLE-USB-Bruecke ist
  Slot 2 und wird als `port = ble://ADRESSE/2` eingetragen (Bruecken-Firmware
  ab moonraker-lcd 1.18.0: eine Adresse, eigene Merkmale pro Slot). Teilt sich
  der NeoPixel-Nano die Bruecke mit dem Display-Nano, nutzen beide Dienste
  dieselbe Bluetooth-Verbindung; beim Schliessen gibt der Dienst nur seine
  Merkmale frei, statt die Verbindung zu trennen.
* `ble-scan` zeigt pro Bruecke die Eintraege fuer beide Slots.

## [1.3.1] - 2026-12-11

### Behoben

* `port = ble://...`: Unter BlueZ meldete bleak die MTU nicht, die Daten gingen
  deshalb in 20-Byte-Stuecken hinaus und jede Verbindung schrieb eine Warnung
  ins Log. Jetzt wird die MTU abgefragt (bis 244 Byte pro Paket).

## [1.3.0] - 2026-12-09

### Neu

* `port = ble://AA:BB:CC:DD:EE:FF`: Der Nano haengt per USB an einer
  BLE-USB-Bruecke (ESP32-S3, Firmware im moonraker-lcd-status-Repo unter
  `firmware/ble-usb-bridge`) statt am Pi. Die Middleware setzt die Baudrate an
  der Bruecke, verbindet nach einem Abbruch neu (Pause 5 s, verdoppelt bis 60 s)
  und wartet ohne `reset_delay`, weil die Bruecke den Arduino nie zuruecksetzt.
  Braucht das Python-Paket `bleak` (installiert `install.sh` mit, nicht aber das
  Update ueber Moonraker).
* `blv_neopixel ble-scan` listet die Bruecken in Reichweite mit ihrer Adresse.

## [1.2.2] - 2026-11-24

### Behoben
- Nach einem Klipper-Neustart (FIRMWARE_RESTART) blockierte die Erneuerung des
  Abonnements die Leseschleife, ueber die ihre Antwort kommen muss: Die Ringe
  zeigten bis zum Ablauf von `connect_timeout` (10 s) keine Temperaturen, dann
  baute die Middleware die Verbindung neu auf. Das Abonnement laeuft jetzt in
  einer eigenen Aufgabe, die mit der Sitzung endet; schlaegt es fehl, wird neu
  verbunden.
- `install.sh` hielt zwei CH340 fuer einen: Ohne Seriennummer teilen sie sich
  einen Namen unter `/dev/serial/by-id/`. Gezaehlt werden jetzt die
  Schnittstellen selbst; bei mehreren Adaptern wird nichts eingetragen und jede
  Buchse einmal mit ihrem Pfad unter `/dev/serial/by-path/` aufgelistet.
- `install.sh` liess ohne eindeutigen Treffer den Beispielpfad aus der Vorlage
  stehen, statt `port` zu leeren. Er konnte auf einen fremden CH340 zeigen, und
  der Dienst wurde dann trotzdem gestartet.

### Doku
- README, Konfiguration und `ports`: bei zwei CH340 am selben Pi den Pfad unter
  `/dev/serial/by-path/` verwenden.

## [1.2.1] - 2026-11-22

### Doku
- README: Drucker-SSR ueber einen GPIO (GPIO27) schalten. Die Firmware setzt
  den Pin beim Booten auf HIGH (`gpio=27=op,dh`), ein
  systemd-shutdown-Hook setzt ihn am Ende des Herunterfahrens auf LOW. Damit
  darf ein USB-HAT seinen Strom direkt von der GPIO-Leiste bekommen, ohne das
  Abschalten des Druckers zu verhindern. Dazu Verdrahtung, Pin-Wahl,
  Testablauf und Hinweise zur Stromversorgung des Hubs.

## [1.2.0] - 2026-11-21

### Hinzugefuegt
- Releaseverwaltung: dieses CHANGELOG, `scripts/release.py` (Version, Tag und
  GitHub-Release in einem Schritt) und Tests, die Version und CHANGELOG
  abgleichen.
- `--version` und die erste Zeile im Dienst-Log zeigen neben der Version auch
  den genauen Git-Stand (z. B. `1.1.0 (v1.1.0-3-g1983b41)`), damit auf dem Pi
  erkennbar ist, welcher Stand laeuft.
- `install.sh` setzt die `origin`-URL des Klons automatisch in den
  vorgeschlagenen `[update_manager]`-Block ein.

### Geaendert
- `install.sh` traegt die serielle Schnittstelle nur noch ein, wenn unter
  `/dev/serial/by-id/` genau ein USB-Seriell-Adapter (CH340, FTDI, CP210x,
  Prolific) steht. Arduino-, Klipper- und Probe-Geraete zaehlen nicht mit,
  weil das an einem Drucker meist die MCUs sind. Bei null oder mehreren
  Treffern bleibt `port` leer, die vorhandenen Geraete werden aufgelistet.
- `install.sh` startet den Dienst nicht, solange `[serial] port` auf kein
  vorhandenes Geraet zeigt.
- Beispielkonfiguration: realer Beispielpfad fuer den Port.

### Behoben
- Der von `install.sh` ausgegebene `[update_manager]`-Block enthielt kein
  `primary_branch: main`; Moonraker nimmt sonst `master` an.
- Befehle in README, `install.sh`-Ausgabe und Konfiguration nannten
  `python -m blv_neopixel` ohne Wechsel in den Projektordner und fuehrten zu
  `No module named blv_neopixel`. `install.sh` wechselt jetzt selbst dorthin.

### Doku
- README: Abschnitt "Strom und USB-Hub am Pi" (ein ueber die GPIO-Leiste
  versorgter Hub hebelt das Abschalten der USB-Ports beim Herunterfahren aus),
  neue Zeilen in der Fehlersuche, Beschreibung der Port-Erkennung.

## [1.1.0] - 2026-11-18

Erste Version.

### Hinzugefuegt
- Middleware zwischen Moonraker/Klipper und dem Arduino-Sketch
  [NeoPixelBLVmgn](https://github.com/mule1972/NeoPixelBLVmgn): liest den
  Druckerzustand ueber die Moonraker-Websocket-API und schickt ihn im
  Duet-Protokoll an den Arduino.
- Beide Sketch-Generationen, umschaltbar ueber `[printer] sketch_version`:
  V4.0/V4.1 (Objektmodell, Standard; beantwortet die `M409`-Abfragen des
  Sketches) und V3.0 (flaches M408-JSON).
- Rahmenpruefung vor jedem Senden gegen die Parser-Eigenheiten beider Sketches
  (`duet.py`, `duet_om.py`).
- Nachbau beider Sketch-Parser samt LED-Logik (`sketchmodel.py`) fuer
  `selftest` und `--preview`.
- Serielle Ausgabe ohne Arduino-Reset (DTR), Wiederverbindung bei Moonraker-
  und Port-Verlust, Sendetakt aus Abfrage, Zustandsaenderung und Heartbeat.
- Kommandozeile: `run`, `config`, `ports`, `selftest`, `simulate`, `frame`,
  `dump`.
- systemd-Dienst, `install.sh`, kommentierte Beispielkonfiguration,
  Dokumentation zu beiden Protokollen und den Arduino-Einstellungen.
- 122 Unit-Tests ohne Fremdpakete und ein Integrationstest mit
  Fake-Moonraker.
