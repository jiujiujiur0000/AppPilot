<p align="center">
  <img src="data/debpilot.svg" width="84" alt="DebPilot icon" />
</p>

<h1 align="center">DebPilot</h1>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  A lightweight, modern GUI installer for local <code>.deb</code>, <code>AppImage</code>, and <code>Flatpak</code> packages, with unified installed desktop app management for <code>.deb</code>, <code>AppImage</code>, <code>Flatpak</code>, and <code>Snap</code> (<strong>GTK 4 + Libadwaita</strong>).
</p>

---

## Key Features

- **Instant Preflight & Icon Preview**: Detects install, upgrade, downgrade, and residual-config (`rc`) states, simulates dependencies with `apt-get`, and extracts embedded app icons directly from `.deb` archives.
- **Live Progress & Transparent Logs**: Native `APT::Status-Fd` progress bar paired with a collapsible full output panel so every step stays clear and inspectable.
- **Native Interactive Handling**: Renders `debconf` passthrough dialogs (EULA, select, multiselect, boolean, string, password), handles `/etc/` conffile conflict prompts with diff preview, and provides an interactive PTY input bar.
- **Uninstall, Purge & One-Click Recovery**: Supports both package removal and complete configuration purge, plus one-click `dpkg --configure -a` repair, lock-holder identification, and source-refresh retries.
- **Unified Installed Desktop Apps Manager**: Browse, filter (*User Installed* vs *System Apps*), search, and uninstall `.deb`, `AppImage`, `Flatpak`, and `Snap` desktop apps with format badges, disk usage, and mixed batch removal.
- **Multilingual & Theme Support**: Automatically follows your system locale across 10 languages (English, 简体中文, 繁體中文, 日本語, 한국어, Français, Deutsch, Español, Русский, Português (Brasil)) with instant Light / Dark / Follow System appearance switching.

---

## Installation & Usage

> Supported systems: Ubuntu 24.04+, Debian 12+, and other APT-based Linux desktops with GTK 4 / Libadwaita.

### Option 1: Install via APT Repository (Recommended for automatic updates)

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://jiujiujiur0000.github.io/DebPilot/debpilot.gpg | sudo tee /etc/apt/keyrings/debpilot.gpg >/dev/null
echo "Types: deb
URIs: https://jiujiujiur0000.github.io/DebPilot
Suites: stable
Components: main
Architectures: all
Signed-By: /etc/apt/keyrings/debpilot.gpg" | sudo tee /etc/apt/sources.list.d/debpilot.sources >/dev/null

sudo apt update && sudo apt install debpilot
```

### Option 2: Download `.deb` Directly

Download the latest `debpilot_*_all.deb` from [GitHub Releases](https://github.com/jiujiujiur0000/DebPilot/releases) and install it:

```bash
sudo apt install ./debpilot_*_all.deb
```

### Option 3: Download AppImage (Portable `x86_64` / `aarch64`)

Download `DebPilot-*-x86_64.AppImage` or `DebPilot-*-aarch64.AppImage` from [GitHub Releases](https://github.com/jiujiujiur0000/DebPilot/releases) and run it directly (reuses your system Python 3, GTK 4, and Libadwaita):

```bash
chmod +x DebPilot-*-x86_64.AppImage
./DebPilot-*-x86_64.AppImage
```

### Usage

- **GUI Installer**: Double-click any `.deb`, `.AppImage`, `.flatpakref`, or `.flatpak` file, or run `debpilot [FILE]` and drag-and-drop packages into the window.
- **CLI Companion**: `debpilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`

---

## Development & License

- See [CONTRIBUTING.md](CONTRIBUTING.md) for repository layout, local debugging (`make dev-link`), translations (`po/`), testing, and release packaging.
- Licensed under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) (`LicenseRef-MITNC-1.0`).
