<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <strong>日本語</strong> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Debian / Ubuntu 向けの軽量 GTK 4 / Libadwaita アプリマネージャー。<br />
  <code>.deb</code>、<code>APT</code>、<code>AppImage</code>、<code>Flatpak</code>、<code>Snap</code>、<code>GitHub Releases</code> に対応。
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="AppPilot ホーム画面" />
</p>

---

## 機能

- **検索とインストール**：APT、Flatpak、Snap のアプリを一か所で検索・インストール。GitHub リポジトリを直接入力してインストール・更新追跡することもできます。
- **ローカルパッケージ**：`.deb`、`.AppImage`、`.flatpakref`、`.flatpak` を直接インストール。
- **一括更新**：各ソースのアプリをまとめて管理し、自動通知に対応。
- **アプリ管理**：インストール済みのデスクトップアプリを一覧・検索・アンインストール。
- **テーマと言語**：10 言語とライト / ダーク / システム準拠テーマに対応。

---

## インストール

> Ubuntu 24.04+、Debian 13+ などの APT デスクトップ環境（Libadwaita 1.5+）が必要です。

### 方法 1：APT リポジトリ（推奨）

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

### 方法 2：`.deb` パッケージ

[Releases](https://github.com/jiujiujiur0000/AppPilot/releases) から `apppilot_*_all.deb` をダウンロードします：

```bash
sudo apt install ./apppilot_*_all.deb
```

### 方法 3：AppImage（`x86_64` / `aarch64`）

[Releases](https://github.com/jiujiujiur0000/AppPilot/releases) から対応アーキテクチャの AppImage をダウンロードします：

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## 使い方

- **単一パッケージ**：`.deb`（または `.AppImage` / `.flatpakref` / `.flatpak`）をダブルクリックしてインストール。
- **複数の `.deb`**：フォルダを右クリック → **別のアプリで開く** → **AppPilot**（ウィンドウへのドラッグ＆ドロップにも対応）。
- **GUI / CLI**：`apppilot` または `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>` を実行。

---

## リンク

- 開発・パッケージング：[CONTRIBUTING.md](CONTRIBUTING.md)
- ライセンス：[MITNC-1.0](LICENSE)
