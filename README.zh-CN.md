<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  轻量级 GTK 4 / Libadwaita 应用管理器，面向 Debian / Ubuntu。<br />
  支持 <code>.deb</code>、<code>APT</code>、<code>AppImage</code>、<code>Flatpak</code>、<code>Snap</code> 与 <code>GitHub Releases</code>。
</p>

---

## 功能

- **搜索安装**：统一搜索并安装 APT、Snap 与 Flatpak 应用，也支持输入 GitHub 仓库（`owner/repo`、HTTPS 或 SSH 链接）并一键关联本地应用更新。
- **应用详情**：支持 Flatpak / Snap 截图轮播与大图预览、上游发布日期，以及 GitHub Releases 的 Markdown 更新日志。
- **本地安装包**：安装 `.deb`、`.AppImage`、`.flatpakref` 和 `.flatpak`，自动预览图标。
- **更新提醒**：集中更新 APT、Flatpak、Snap 与 GitHub Releases，按「应用程序 / 系统与依赖」分组，支持点击查看详情与单项更新，默认开启定时通知。
- **图形化交互**：支持 `debconf` 弹窗、配置冲突对比及按需终端输入。
- **应用管理**：筛选、搜索、卸载已安装的桌面应用。
- **故障修复**：一键修复 `dpkg` 中断，定位锁进程。
- **外观与语言**：支持 10 种语言及浅色 / 深色 / 跟随系统。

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
