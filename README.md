<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  A lightweight GTK 4 / Libadwaita app search, installer, and updater for Debian/Ubuntu desktops — supporting <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, and <code>Snap</code>.
</p>

---

## Key Features

- **Unified App Search & Install**: Search across APT (desktop apps prioritized with local DEP-11 icons), Snap, and Flatpak from the home page, with a one-toggle Flathub setup in Settings.
- **Local Package Installation**: Install `.deb`, `.AppImage`, `.flatpakref`, and `.flatpak` packages via the Nautilus right-click script (`scripts/nautilus-open-apppilot`), CLI, or drag-and-drop, with instant metadata, icon extraction, and dependency previews.
- **Software Updates & Background Notifications**: Check and install APT, Flatpak, and Snap updates in one place, backed by a default-on zero-resident-memory `systemd --user` timer (`--check-updates-notify`).
- **Native Interactive Handling**: Renders `debconf` passthrough dialogs (EULA, select, multiselect, boolean, string, password), handles `/etc/` conffile conflict prompts with diff preview, and provides an interactive PTY input bar only when prompted.
- **Installed Apps Manager & Recovery**: Browse, filter (*User Installed* vs *System Apps*), search, and uninstall `.deb`, `AppImage`, `Flatpak`, and `Snap` desktop apps, plus one-click `dpkg --configure -a` repair and lock-holder diagnostics.
- **Multilingual & Theme Support**: Automatically follows your system locale across 10 languages (English, 简体中文, 繁體中文, 日本語, 한국어, Français, Deutsch, Español, Русский, Português (Brasil)) with Light / Dark / Follow System appearance switching.

---

## Installation & Usage

> Supported systems: Ubuntu 24.04+, Debian 12+, and other APT-based Linux desktops with GTK 4 / Libadwaita.

### Option 1: Install via APT Repository (Recommended for automatic updates)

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

> Upgrading from **DebPilot** (`debpilot`): the `apppilot` Debian package declares `Replaces`/`Breaks`/`Provides: debpilot`, reads legacy `~/.config/debpilot/settings.json` as a fallback, recognizes legacy `X-DebPilot-*` AppImage shortcuts, and cleans up the legacy `debpilot-update-check.timer` automatically.

### Option 2: Download `.deb` Directly

Download the latest `apppilot_*_all.deb` from [GitHub Releases](https://github.com/jiujiujiur0000/AppPilot/releases) and install it:

```bash
sudo apt install ./apppilot_*_all.deb
```

### Option 3: Download AppImage (Portable `x86_64` / `aarch64`)

Download `AppPilot-*-x86_64.AppImage` or `AppPilot-*-aarch64.AppImage` from [GitHub Releases](https://github.com/jiujiujiur0000/AppPilot/releases) and run it directly (reuses your system Python 3, GTK 4, and Libadwaita):

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

### Usage

- **GUI**: Run `apppilot` to open the search home page, double-click any `.deb` / `.AppImage` / `.flatpakref` / `.flatpak` file, or drag packages into the window.
- **CLI Companion**: `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`

---

## Development & License

- See [CONTRIBUTING.md](CONTRIBUTING.md) for repository layout, local debugging (`make dev-link`), translations (`po/`), testing, and release packaging.
- Licensed under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) (`LicenseRef-MITNC-1.0`).
