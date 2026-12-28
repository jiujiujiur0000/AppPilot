<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <strong>Français</strong> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Gestionnaire d'applications GTK 4 / Libadwaita léger pour Debian et Ubuntu.<br />
  Prend en charge <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code> et <code>GitHub Releases</code>.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="Écran d'accueil d'AppPilot" />
</p>

---

## Fonctionnalités

- **Recherche et installation** : Trouvez et installez des applications APT, Flatpak et Snap, ou collez un dépôt GitHub pour l'installer et suivre ses mises à jour.
- **Paquets locaux** : Installez directement vos fichiers `.deb`, `.AppImage`, `.flatpakref` et `.flatpak`.
- **Mises à jour unifiées** : Gérez vos applications depuis toutes vos sources avec alertes automatiques.
- **Gestion des applications** : Parcourez, recherchez et désinstallez vos applications de bureau.
- **Thèmes et langues** : 10 langues et thèmes Clair, Sombre et Système.

---

## Installation

> Requiert Ubuntu 24.04+, Debian 13+ ou un bureau APT similaire (Libadwaita 1.5+).

### Option 1 : Dépôt APT (recommandé)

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

### Option 2 : Paquet `.deb`

Téléchargez `apppilot_*_all.deb` depuis [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) :

```bash
sudo apt install ./apppilot_*_all.deb
```

### Option 3 : AppImage (`x86_64` / `aarch64`)

Téléchargez une image AppImage depuis [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) :

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## Utilisation

- **Paquet unique** : Double-cliquez sur un fichier `.deb` (ou `.AppImage` / `.flatpakref` / `.flatpak`) pour l'installer.
- **Plusieurs `.deb`** : Clic droit sur le dossier → **Ouvrir avec** → **AppPilot** (ou glissez-le dans la fenêtre).
- **GUI / CLI** : Lancez `apppilot`, ou `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`.

---

## Liens

- Développement et empaquetage : [CONTRIBUTING.md](CONTRIBUTING.md)
- Licence : [MITNC-1.0](LICENSE)
