<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  轻量级 GTK 4 / Libadwaita 应用管理器，面向 Debian / Ubuntu。<br />
  支持 <code>.deb</code>、<code>APT</code>、<code>AppImage</code>、<code>Flatpak</code>、<code>Snap</code> 与 <code>GitHub Releases</code>。
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="AppPilot 主界面" />
</p>

---

## 功能

- **搜索与安装**：在一处搜索并安装 APT、Flatpak、Snap 应用，或直接输入 GitHub 仓库安装并关联更新。
- **本地安装包**：双击或拖入安装 `.deb`、`.AppImage`、`.flatpakref` 与 `.flatpak`。
- **统一更新**：集中管理各来源应用，支持自动提醒。
- **应用管理**：浏览、搜索并卸载已安装的桌面应用。
- **外观与语言**：支持 10 种语言与浅色 / 深色 / 跟随系统主题。

---

## 安装

> 支持 Ubuntu 24.04+、Debian 13+ 等 APT 桌面系统（需 Libadwaita 1.5+）。

### 方式一：APT 源（推荐）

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

### 方式二：`.deb` 包

前往 [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下载 `apppilot_*_all.deb`：

```bash
sudo apt install ./apppilot_*_all.deb
```

### 方式三：AppImage（`x86_64` / `aarch64`）

前往 [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下载对应架构文件：

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## 使用

- **单个 `.deb`**：直接双击即可安装（`.AppImage` / `.flatpakref` / `.flatpak` 同理）。
- **多个 `.deb`**：右键文件夹 → **打开方式** → **AppPilot**（也可直接拖入窗口）。
- **命令启动**：运行 `apppilot`，或 `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`。

---

## 更多

- 开发与打包：[CONTRIBUTING.md](CONTRIBUTING.md)
- 协议：[MITNC-1.0](LICENSE)
