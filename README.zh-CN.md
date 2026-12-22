<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  轻量级 GTK 4 / Libadwaita 应用管理器，面向 Debian / Ubuntu。<br />
  支持 <code>.deb</code>、<code>APT</code>、<code>AppImage</code>、<code>Flatpak</code> 与 <code>Snap</code>。
</p>

---

## 功能

- **搜索安装**：统一搜索并安装 APT、Snap 与 Flatpak 应用。
- **本地安装包**：安装 `.deb`、`.AppImage`、`.flatpakref` 和 `.flatpak`，自动预览图标。
- **更新提醒**：集中更新 APT、Flatpak 与 Snap，默认开启定时通知。
- **图形化交互**：支持 `debconf` 弹窗、配置冲突对比及按需终端输入。
- **应用管理**：筛选、搜索、卸载已安装的桌面应用。
- **故障修复**：一键修复 `dpkg` 中断，定位锁进程。
- **外观与语言**：支持 10 种语言及浅色 / 深色 / 跟随系统。

---

## 安装

> 支持 Ubuntu 24.04+、Debian 12+ 等 APT 桌面系统。

### APT 源（推荐）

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

### `.deb` 包

前往 [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下载 `apppilot_*_all.deb`：

```bash
sudo apt install ./apppilot_*_all.deb
```

### AppImage（`x86_64` / `aarch64`）

前往 [Releases](https://github.com/jiujiujiur0000/AppPilot/releases) 下载对应架构文件：

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## 使用

- **图形界面**：运行 `apppilot`，或双击、拖拽安装包到窗口。
- **命令行**：`apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`
- **Nautilus 右键菜单**（源码目录）：

  ```bash
  mkdir -p ~/.local/share/nautilus/scripts
  ln -sf "$(pwd)/scripts/nautilus-open-apppilot" "$HOME/.local/share/nautilus/scripts/使用 AppPilot 安装"
  ```

---

## 更多

- 开发与打包：[CONTRIBUTING.md](CONTRIBUTING.md)
- 协议：[MITNC-1.0](LICENSE)
