<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  轻量级 GTK 4 / Libadwaita 应用搜索、安装与更新工具，面向 Debian/Ubuntu 桌面，支持 <code>.deb</code>、<code>APT</code>、<code>AppImage</code>、<code>Flatpak</code> 与 <code>Snap</code>。
</p>

---

## 核心特性

- **统一搜索与安装**：首页直接搜索 APT（优先展示带本地 DEP-11 图标的桌面应用）、Snap 与 Flatpak 应用，设置页一键启停 Flathub。
- **本地安装包支持**：双击、拖拽或通过 Nautilus 右键脚本（`scripts/nautilus-open-apppilot`）安装 `.deb`、`.AppImage`、`.flatpakref` 与 `.flatpak`，自动提取应用图标并完成依赖预检。
- **软件更新与后台提醒**：统一检查并更新 APT、Flatpak 与 Snap，配合默认开启的零常驻内存 `systemd --user` 定时器（`--check-updates-notify`）推送更新通知。
- **图形化交互接管**：支持 `debconf` 协议弹窗（EULA / 单选 / 多选 / 密码）、`/etc/` 配置冲突对比，仅在需要交互时显示终端输入栏。
- **已安装管理与一键修复**：统一浏览、筛选（「用户安装」与「系统应用」）、搜索并卸载 `.deb`、`AppImage`、`Flatpak` 与 `Snap` 桌面应用，支持 `dpkg` 中断修复与锁进程诊断。
- **多语言与主题切换**：内置支持 English、简体中文、繁體中文、日本語、한국어、Français、Deutsch、Español、Русский、Português (Brasil)，支持浅色 / 深色 / 跟随系统外观切换。

---

## 安装与使用

> 适用系统：Ubuntu 24.04+ / Debian 12+ 等基于 APT 且预装 GTK 4 / Libadwaita 的桌面发行版。

### 方式一：通过 APT 源安装（推荐，可随系统更新）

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

> 从旧版 **DebPilot**（`debpilot`）升级：`apppilot` 包已声明 `Replaces`/`Breaks`/`Provides: debpilot`，兼容读取旧版 `~/.config/debpilot/settings.json` 与 `X-DebPilot-*` AppImage 快捷方式，并自动清理旧版 `debpilot-update-check.timer`。

### 方式二：直接下载 `.deb` 安装

前往 [GitHub Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下载最新的 `apppilot_*_all.deb`，然后安装：

```bash
sudo apt install ./apppilot_*_all.deb
```

### 方式三：下载 AppImage（`x86_64` / `aarch64` 便携单文件）

前往 [GitHub Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下载最新的 `AppPilot-*-x86_64.AppImage` 或 `AppPilot-*-aarch64.AppImage`，赋予执行权限后直接运行（复用系统 Python 3 与 GTK 4 / Libadwaita）：

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

### 使用方式

- **图形界面**：直接运行 `apppilot` 打开搜索首页，或双击 / 拖拽 `.deb`、`.AppImage`、`.flatpakref`、`.flatpak` 文件安装。
- **命令行工具**：`apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`

---

## 参与开发与许可协议

- 源码目录、本地调试（`make dev-link`）、多语言翻译、测试与打包发布说明请见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 本项目采用 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)（`LicenseRef-MITNC-1.0`）协议。
