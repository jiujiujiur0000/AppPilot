<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Lightweight GTK 4 / Libadwaita app manager for Debian and Ubuntu.<br />
  Supports <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code>, and <code>GitHub Releases</code>.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="AppPilot home screen" />
</p>

---

## Features

- **Search & Install**: Find and install APT, Flatpak, and Snap apps, or paste a GitHub repo to install and track updates.
- **Local Packages**: Install `.deb`, `.AppImage`, `.flatpakref`, and `.flatpak` files directly.
- **Unified Updates**: Manage updates from all sources in one place with automatic alerts.
- **App Management**: Browse, search, and uninstall installed desktop apps.
- **Themes & Languages**: 10 languages with Light, Dark, and System themes.

---

## Install

> Requires Ubuntu 24.04+, Debian 13+, or similar APT desktop (Libadwaita 1.5+).

### Option 1: APT Repository (Recommended)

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

### Option 2: `.deb` Package

Download `apppilot_*_all.deb` from [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
sudo apt install ./apppilot_*_all.deb
```

### Option 3: AppImage (`x86_64` / `aarch64`)

Download an AppImage from [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## Usage

- **Single package**: Double-click a `.deb` (or `.AppImage` / `.flatpakref` / `.flatpak`) to install.
- **Multiple `.deb`s**: Right-click the folder → **Open With** → **AppPilot** (or drag it into the window).
- **GUI / CLI**: Run `apppilot`, or `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`.

---

## Links

- Development & packaging: [CONTRIBUTING.md](CONTRIBUTING.md)
- License: [MITNC-1.0](LICENSE)
