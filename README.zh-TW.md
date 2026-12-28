<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <strong>繁體中文</strong> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  輕量級 GTK 4 / Libadwaita 應用程式管理器，適用於 Debian / Ubuntu。<br />
  支援 <code>.deb</code>、<code>APT</code>、<code>AppImage</code>、<code>Flatpak</code>、<code>Snap</code> 與 <code>GitHub Releases</code>。
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="AppPilot 主畫面" />
</p>

---

## 功能

- **搜尋與安裝**：在同一個地方搜尋並安裝 APT、Flatpak、Snap 應用程式，或直接輸入 GitHub 儲存庫安裝並追蹤更新。
- **本機安裝包**：按兩下或拖入即可安裝 `.deb`、`.AppImage`、`.flatpakref` 與 `.flatpak`。
- **統一更新**：集中管理各來源應用程式，支援自動提醒。
- **應用程式管理**：瀏覽、搜尋並解除安裝已安裝的桌面應用程式。
- **外觀與語言**：支援 10 種語言及淺色 / 深色 / 跟隨系統主題。

---

## 安裝

> 支援 Ubuntu 24.04+、Debian 13+ 等 APT 桌面系統（需 Libadwaita 1.5+）。

### 方式一：APT 套件庫（建議）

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

### 方式二：`.deb` 套件

前往 [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下載 `apppilot_*_all.deb`：

```bash
sudo apt install ./apppilot_*_all.deb
```

### 方式三：AppImage（`x86_64` / `aarch64`）

前往 [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下載對應架構檔案：

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## 使用

- **單一 `.deb`**：直接按兩下即可安裝（`.AppImage` / `.flatpakref` / `.flatpak` 同理）。
- **多個 `.deb`**：對資料夾按右鍵 → **開啟方式** → **AppPilot**（也可直接拖入視窗）。
- **命令列啟動**：執行 `apppilot`，或 `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`。

---

## 更多

- 開發與打包：[CONTRIBUTING.md](CONTRIBUTING.md)
- 授權條款：[MITNC-1.0](LICENSE)
