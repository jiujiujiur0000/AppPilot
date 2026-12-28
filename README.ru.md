<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <strong>Русский</strong> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Лёгкий менеджер приложений GTK 4 / Libadwaita для Debian и Ubuntu.<br />
  Поддерживает <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code> и <code>GitHub Releases</code>.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="Главный экран AppPilot" />
</p>

---

## Возможности

- **Поиск и установка**: Находите и устанавливайте приложения APT, Flatpak и Snap в одном месте или вставьте репозиторий GitHub для установки и отслеживания обновлений.
- **Локальные пакеты**: Устанавливайте файлы `.deb`, `.AppImage`, `.flatpakref` и `.flatpak` напрямую.
- **Единые обновления**: Управляйте приложениями из всех источников в одном окне с автоматическими уведомлениями.
- **Управление приложениями**: Просматривайте, ищите и удаляйте установленные приложения.
- **Темы и языки**: 10 языков и светлая, тёмная или системная тема.

---

## Установка

> Требуется Ubuntu 24.04+, Debian 13+ или аналогичная система с APT (Libadwaita 1.5+).

### Способ 1: Репозиторий APT (рекомендуется)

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

### Способ 2: Пакет `.deb`

Скачайте `apppilot_*_all.deb` со страницы [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
sudo apt install ./apppilot_*_all.deb
```

### Способ 3: AppImage (`x86_64` / `aarch64`)

Скачайте AppImage со страницы [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## Использование

- **Один пакет**: Дважды нажмите на `.deb` (или `.AppImage` / `.flatpakref` / `.flatpak`) для установки.
- **Несколько `.deb`**: Правый клик по папке → **Открыть с помощью** → **AppPilot** (или перетащите её в окно).
- **GUI / CLI**: Запустите `apppilot` или `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`.

---

## Ссылки

- Разработка и сборка: [CONTRIBUTING.md](CONTRIBUTING.md)
- Лицензия: [MITNC-1.0](LICENSE)
