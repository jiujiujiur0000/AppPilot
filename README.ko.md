<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <strong>한국어</strong><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Debian 및 Ubuntu용 경량 GTK 4 / Libadwaita 앱 관리자.<br />
  <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code>, <code>GitHub Releases</code>를 지원합니다.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="AppPilot 홈 화면" />
</p>

---

## 기능

- **검색 및 설치**: 한곳에서 APT, Flatpak, Snap 앱을 검색하고 설치하거나 GitHub 저장소를 붙여 넣어 설치 및 업데이트를 추적합니다.
- **로컬 패키지**: `.deb`, `.AppImage`, `.flatpakref`, `.flatpak` 파일을 바로 설치합니다.
- **통합 업데이트**: 모든 소스의 앱을 한곳에서 관리하며 자동 알림을 지원합니다.
- **앱 관리**: 설치된 데스크톱 앱을 탐색, 검색, 제거합니다.
- **테마 및 언어**: 10개 언어와 라이트 / 다크 / 시스템 테마를 지원합니다.

---

## 설치

> Ubuntu 24.04+, Debian 13+ 등의 APT 데스크톱 환경(Libadwaita 1.5+)이 필요합니다.

### 방법 1: APT 저장소 (권장)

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

### 방법 2: `.deb` 패키지

[Releases](https://github.com/jiujiujiur0000/AppPilot/releases)에서 `apppilot_*_all.deb`를 다운로드합니다:

```bash
sudo apt install ./apppilot_*_all.deb
```

### 방법 3: AppImage (`x86_64` / `aarch64`)

[Releases](https://github.com/jiujiujiur0000/AppPilot/releases)에서 아키텍처에 맞는 AppImage를 다운로드합니다:

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## 사용법

- **단일 패키지**: `.deb`(또는 `.AppImage` / `.flatpakref` / `.flatpak`)를 더블 클릭하여 설치합니다.
- **여러 `.deb`**: 폴더를 마우스 오른쪽 클릭 → **다른 프로그램으로 열기** → **AppPilot**(창으로 끌어다 놓기도 가능).
- **GUI / CLI**: `apppilot` 또는 `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`를 실행합니다.

---

## 링크

- 개발 및 패키징: [CONTRIBUTING.md](CONTRIBUTING.md)
- 라이선스: [MITNC-1.0](LICENSE)
