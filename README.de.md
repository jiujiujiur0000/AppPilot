<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <strong>Deutsch</strong> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Schlanker GTK 4 / Libadwaita-App-Manager für Debian und Ubuntu.<br />
  Unterstützt <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code> und <code>GitHub Releases</code>.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="AppPilot-Startbildschirm" />
</p>

---

## Funktionen

- **Suchen & Installieren**: APT-, Flatpak- und Snap-Apps an einem Ort finden und installieren oder ein GitHub-Repository einfügen, um es zu installieren und Updates zu verfolgen.
- **Lokale Pakete**: `.deb`-, `.AppImage`-, `.flatpakref`- und `.flatpak`-Dateien direkt installieren.
- **Zentrale Updates**: Apps aus allen Quellen an einem Ort verwalten, mit automatischen Benachrichtigungen.
- **App-Verwaltung**: Installierte Desktop-Apps durchsuchen, filtern und deinstallieren.
- **Designs & Sprachen**: 10 Sprachen sowie Hell-, Dunkel- und System-Design.

---

## Installation

> Erfordert Ubuntu 24.04+, Debian 13+ oder einen vergleichbaren APT-Desktop (Libadwaita 1.5+).

### Option 1: APT-Repository (empfohlen)

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://jiujiujiur0000.github.io/AppPilot/apppilot.gpg | sudo tee /etc/apt/keyrings/apppilot.gpg >/dev/null
echo "Types: deb
URIs: https://jiujiujiur0000.github.io/AppPilot
Suites: stable
Components: main
Architectures: all
Signed-By: /etc/apt/keyrings/apppilot.gpg" | sudo tee /etc/apt/sources.list.d/apppilot.sources >/dev/null

sudo apt update && sudo apt install apppilot
```

### Option 2: `.deb`-Paket

`apppilot_*_all.deb` von [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) herunterladen:

```bash
sudo apt install ./apppilot_*_all.deb
```

### Option 3: AppImage (`x86_64` / `aarch64`)

Passendes AppImage von [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) herunterladen:

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## Verwendung

- **Einzelnes Paket**: Eine `.deb`-Datei (oder `.AppImage` / `.flatpakref` / `.flatpak`) per Doppelklick installieren.
- **Mehrere `.deb`-Pakete**: Rechtsklick auf den Ordner → **Öffnen mit** → **AppPilot** (oder in das Fenster ziehen).
- **GUI / CLI**: `apppilot` oder `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>` ausführen.

---

## Links

- Entwicklung & Paketierung: [CONTRIBUTING.md](CONTRIBUTING.md)
- Lizenz: [MITNC-1.0](LICENSE)
