# piface-web-control

Web-UI und LOGO!-artiger Funktionsbausteinplan-Editor (FBD) für den **PiFace Digital 2** I/O-HAT am Raspberry Pi. Umgeht die nicht mehr gepflegte `pifacedigitalio`-Lib (defekt auf aktuellen Bookworm-Kerneln), indem der MCP23S17 direkt über `/dev/spidev0.0` angesprochen wird.

*[English version: README.md](README.md)*

![Screenshot](screen-final.png)

## Features

- **Tab Manuell** — 8 Output-Toggle-Buttons (Outputs 0+1 schalten zusätzlich die On-Board-Relais K0/K1), 8 Live-Input-Anzeigen (50 ms WebSocket-Push), 8 virtuelle Test-Schalter, benannte Licht-Patterns mit eingebautem Editor.
- **Tab Logik** — Drag-and-Drop-FBD-Editor mit 30+ Bausteintypen: AND/OR/NAND/NOR/XOR/NOT, Timer (TON/TOF/TP), Treppenlicht, Blinker, Zähler, RS-/D-/JK-Flipflops, 8-Bit-Schieberegister, Flankenerkennung, Wochenzeitschalter, Komparator, Debounce, Betriebsstundenzähler, virtuelle Test-Inputs, DS18B20-Temperatur, direkte Pi-GPIO-Bausteine, Pattern-Start-Trigger. Pan/Zoom, Live-Verbindungs-Highlight während der Laufzeit, Undo/Redo, Copy/Paste, Programme als JSON speichern/laden/exportieren. 50 ms-Scan-Zyklus mit Back-Edge-Behandlung (SPS-typisch).
- **Tab Statistik** — Schaltzyklen und Betriebsstunden pro Output, Input-Änderungen, Engine-Starts, Live-Oszilloskop (30 s Sliding-Window für alle 16 Kanäle).
- **Tab Einstellungen** — HTTP-Basic-Auth (Rollen Admin/Viewer), MQTT-Bridge mit Home-Assistant-Auto-Discovery, Webhook-Fan-Out bei Input-Events, Pattern-Auto-Trigger über Input-Bitmuster, ZIP-Backup/Restore, optionaler Git-Auto-Push.
- **REST-API** — `/api/state`, `/api/outputs[/<pin>]`, `/api/inputs`, `/api/programs[/<name>][/run]`, `/api/programs/stop`, `/api/stats`, `/api/scope`, `/api/backup`, `/api/import`, `/api/webhooks`, `/api/triggers`, `/api/settings`, `/api/block-defs`.
- **WebSocket** — gleiche Oberfläche plus Live-Input/Output-Deltas, Engine-Status, Block-Level-Wertabfrage.
- **Optionaler HDMI-Kiosk-Modus** — bootet direkt in Chromium-Vollbild auf `http://localhost:5000/`.

## Hardware

| Komponente | Hinweise |
|---|---|
| Raspberry Pi | Pi 3 B / 3 B+ / 4 / 5 (entwickelt auf Pi 3 B v1.2) |
| PiFace Digital 2 HAT | MCP23S17 über SPI |
| Speicher | 8 GB SD-Karte oder größer |
| Netzwerk | Kabelgebundenes Ethernet empfohlen für Kiosk-Einsatz |
| Display (optional) | HDMI 1920×1080 für den Kiosk-Modus-Autostart |
| 1-Wire-Temperatursensor (optional) | DS18B20 an GPIO4, wenn der Temperatur-Baustein genutzt wird |

Mehrere PiFace-Boards können gestackt werden — beim Instanziieren von `PiFace` `hw_addr=1..3` übergeben. HAEN wird automatisch aktiviert, sobald `hw_addr != 0`.

## Schnellstart

Auf einem frisch installierten Raspberry Pi OS Lite (64-Bit, Bookworm):

```bash
# SPI aktivieren (einmalig)
sudo raspi-config nonint do_spi 0
# User in SPI-/GPIO-/I2C-Gruppen aufnehmen
sudo usermod -aG gpio,i2c,spi "$USER"
# Reboot, damit Gruppenmitgliedschaft und SPI greifen
sudo reboot
```

Nach dem Reboot:

```bash
sudo apt update
sudo apt install -y git python3-venv python3-pip

git clone https://github.com/Bazilus/piface-web-control.git ~/piface-app
cd ~/piface-app
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

# Ausprobieren
.venv/bin/python app.py
```

Im Browser `http://<pi-ip>:5000/` (oder `http://<hostname>.local:5000/`) öffnen. Beim ersten Input-Druck sollte die entsprechende Anzeige aufleuchten; ein Klick auf einen Output schaltet die zugehörige On-Board-LED (und bei Output 0/1 auch das Relais).

### Autostart per systemd

Die mitgelieferte Unit-Datei nimmt User `dirk` und `/home/dirk/piface-app` an. Bei abweichendem User oder Pfad `piface-app.service` vor dem Installieren anpassen:

```bash
sudo cp piface-app.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now piface-app.service
sudo systemctl status piface-app.service
```

Logs: `journalctl -u piface-app.service -f`.

### Optional: HDMI-Kiosk-Modus

Bootet den Pi direkt in Chromium-Vollbild auf `http://localhost:5000/`. Setzt eine Desktop-fähige X-Umgebung voraus — das Skript installiert die benötigten Teile, geht aber von Pi OS Lite aus:

```bash
sudo apt install -y --no-install-recommends \
    xserver-xorg xinit openbox chromium-browser unclutter curl
cd ~/piface-app/kiosk
chmod +x install.sh xinitrc
./install.sh
sudo reboot
```

Die Kiosk-Skripte sind auf den User `dirk` festgenagelt. `install.sh`, `bash_profile_kiosk`, `getty-autologin.conf` und `xinitrc` bei abweichendem Usernamen anpassen.

### Optional: HTTPS via Caddy

Der Flask-Entwicklungsserver spricht HTTP. Für HTTPS davor mit selbstsigniertem Zertifikat (für ein LAN-Gerät völlig ausreichend):

```bash
sudo apt install -y caddy
sudo mkdir -p /etc/caddy/certs
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout /etc/caddy/certs/piface.key \
    -out    /etc/caddy/certs/piface.crt \
    -subj "/CN=piface.local"
```

In `/etc/caddy/Caddyfile`:

```
{
    auto_https off
}

:80, :443 {
    tls /etc/caddy/certs/piface.crt /etc/caddy/certs/piface.key
    reverse_proxy localhost:5000
}
```

Dann `sudo systemctl restart caddy`. Der Browser warnt beim Erstbesuch wegen Self-Signed — einmal akzeptieren, oder `piface.crt` dauerhaft in den Trust-Store importieren.

### Optional: MQTT-Bridge / Home Assistant

Im Tab **Einstellungen** MQTT aktivieren und Host, Port, optional Credentials und einen Topic-Prefix (Default `piface`) eintragen. Home-Assistant-Auto-Discovery wird unter `homeassistant/...` publiziert, sodass alle 8 Inputs und 8 Outputs automatisch als Binary Sensors bzw. Switches erscheinen.

## Architektur

```
piface-app/
  app.py              Flask + Flask-SocketIO Entry-Point. Besitzt den I/O-Poll-Thread,
                      die MQTT-Bridge, REST-Routen, WebSocket-Handler, Settings, Backups.
  piface.py           Direkter MCP23S17-Treiber (spidev). Multi-Board-Stacking via hw_addr.
  logic.py            Block-Katalog + Eval-Engine + Topo-Sort mit Back-Edge-Behandlung.
  hardware.py         Optionale GPIO- (gpiozero) und DS18B20-Provider (1-Wire).
  templates/          Jinja2-Templates (Single Page).
  static/             Frontend-JS/-CSS (vanilla, kein Build-Step).
  kiosk/              Optionale X-/Chromium-/agetty-Config für HDMI-Kiosk-Autostart.
  piface-app.service  systemd-Unit.
  programs.json       Vier Demo-Programme (Treppenlicht, Selbsthaltung, Blinker, Klick-Zähler).
```

**Warum eigener MCP23S17-Treiber?** Die alte `pifacedigitalio`-Lib wirft `OSError [Errno 22]` auf dem SPI-Driver aktueller Pi-OS-Kernel. Der Treiber in `piface.py` hat ~100 Zeilen, spricht SPI direkt und unterstützt Board-Stacking.

**Warum `async_mode="threading"` für Flask-SocketIO?** Eventlet wird nicht mehr gepflegt und bricht auf Python ≥3.11; Gevent hat eigene Deployment-Hürden. Threading-Mode mit dem Werkzeug-Dev-Server reicht für eine Handvoll gleichzeitiger Clients im LAN. `socketio.run(..., allow_unsafe_werkzeug=True)` ist nötig, um den Dev-Server mit SocketIO zu starten.

## Laufzeit-Dateien (entstehen beim ersten Start, von git ignoriert)

| Datei | Inhalt |
|---|---|
| `patterns.json` | Gespeicherte Licht-Patterns (Default-Set wird beim Fehlen erzeugt) |
| `settings.json` | Auth, MQTT-Bridge, Webhook-Liste, Pattern-Trigger, Git-Config |
| `triggers.json` | Pattern-Auto-Trigger-Regeln |
| `webhooks.json` | Webhook-Ziel-URLs |
| `stats.json` | Schaltzyklen, Betriebsstunden, Input-Änderungen |
| `events.log` | Append-only Input-/Output-Event-Log |

Beliebige dieser Dateien zum Reset des jeweiligen Subsystems löschen; die App legt sie beim nächsten Start mit sicheren Defaults neu an.

## Sicherheitshinweise

- Der Flask-Dev-Server bindet auf allen Interfaces. **Port 5000 nicht ins öffentliche Internet stellen.** Für Netze jenseits des LAN den optionalen Caddy-Front-End plus Basic-Auth nutzen.
- Default-Flask-`SECRET_KEY` ist `"piface-local-only"`. `PIFACE_SECRET_KEY` als Umgebungsvariable setzen, sobald die App über vertrauenswürdige Netze hinaus erreichbar ist.
- Die MQTT-Bridge überträgt Credentials im Klartext, sofern kein TLS-Broker konfiguriert ist — `port: 8883` setzen und einen TLS-erzwingenden Broker nutzen.
- Webhook-Fan-Out nutzt `urllib` ohne Certificate-Pinning. Nur an vertrauenswürdige Endpunkte schicken.

## Lizenz

Apache License 2.0. Siehe [LICENSE](LICENSE).
