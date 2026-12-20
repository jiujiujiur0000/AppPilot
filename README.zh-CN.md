<p align="center">
  <img src="data/debpilot.svg" width="84" alt="DebPilot icon" />
</p>

<h1 align="center">DebPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  轻量、现代的本地 <code>.deb</code>、<code>AppImage</code> 与 <code>Flatpak</code> 图形化安装器，支持统一管理与卸载已安装的 <code>.deb</code>、<code>AppImage</code>、<code>Flatpak</code> 与 <code>Snap</code> 桌面应用（<strong>GTK 4 + Libadwaita</strong>）。
</p>

---

## 核心特性

- **秒开预检与图标预览**：即时识别安装 / 升级 / 降级 / 残留配置状态并分析依赖，自动提取 `.deb` 内部应用图标展示。
- **实时进度与透明日志**：原生 `apt` 进度条搭配可展开的完整输出面板，安装过程清晰可控。
- **图形化交互接管**：支持 `debconf` 协议弹窗（EULA / 单选 / 多选 / 密码）、`/etc/` 配置冲突对比与伪终端输入。
- **卸载、清理与一键修复**：支持普通卸载与 Purge 彻底清理配置，以及 `dpkg` 中断修复、锁进程识别和更新源重试。
- **统一管理已安装桌面应用**：支持查看、筛选（「用户安装」与「系统应用」）、搜索并批量卸载 `.deb`、`AppImage`、`Flatpak` 与 `Snap` 桌面应用，展示格式标签与占用空间。
- **多语言与主题切换**：内置支持 English、简体中文、繁體中文、日本語、한국어、Français、Deutsch、Español、Русский、Português (Brasil)，并支持浅色 / 深色 / 跟随系统外观一键切换。

---

## 安装与使用

> 适用系统：Ubuntu 24.04+ / Debian 12+ 等基于 APT 且预装 GTK 4 / Libadwaita 的桌面发行版。

### 方式一：通过 APT 源安装（推荐，可随系统更新）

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

### 方式二：直接下载 `.deb` 安装

前往 [GitHub Releases](https://github.com/jiujiujiur0000/DebPilot/releases) 下载最新的 `debpilot_*_all.deb`，然后安装：

```bash
sudo apt install ./debpilot_*_all.deb
```

### 方式三：下载 AppImage（`x86_64` / `aarch64` 便携单文件）

前往 [GitHub Releases](https://github.com/jiujiujiur0000/DebPilot/releases) 下载最新的 `DebPilot-*-x86_64.AppImage` 或 `DebPilot-*-aarch64.AppImage`，赋予执行权限后直接运行（复用系统 Python 3 与 GTK 4 / Libadwaita）：

```bash
chmod +x DebPilot-*-x86_64.AppImage
./DebPilot-*-x86_64.AppImage
```

### 使用方式

- **图形界面**：双击 `.deb`、`.AppImage`、`.flatpakref` 或 `.flatpak` 文件，或运行 `debpilot [FILE]` 后将安装包拖拽进窗口。
- **命令行工具**：`debpilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`

---

## 参与开发与许可协议

- 源码目录、本地调试（`make dev-link`）、多语言翻译、测试与打包发布说明请见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 本项目采用 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)（`LicenseRef-MITNC-1.0`）协议。
