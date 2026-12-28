<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <strong>Español</strong> · <a href="README.ru.md">Русский</a> · <a href="README.pt-BR.md">Português (Brasil)</a>
</p>

<p align="center">
  Gestor de aplicaciones ligero GTK 4 / Libadwaita para Debian y Ubuntu.<br />
  Compatible con <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code> y <code>GitHub Releases</code>.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="Pantalla principal de AppPilot" />
</p>

---

## Funciones

- **Buscar e instalar**: Encuentra e instala aplicaciones APT, Flatpak y Snap en un solo lugar, o pega un repositorio de GitHub para instalarlo y seguir sus actualizaciones.
- **Paquetes locales**: Instala directamente archivos `.deb`, `.AppImage`, `.flatpakref` y `.flatpak`.
- **Actualizaciones unificadas**: Gestiona las aplicaciones de todas tus fuentes en un solo lugar, con avisos automáticos.
- **Gestión de aplicaciones**: Explora, busca y desinstala aplicaciones de escritorio instaladas.
- **Temas e idiomas**: 10 idiomas y temas Claro, Oscuro y del Sistema.

---

## Instalación

> Requiere Ubuntu 24.04+, Debian 13+ o un escritorio APT similar (Libadwaita 1.5+).

### Opción 1: Repositorio APT (recomendado)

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

### Opción 2: Paquete `.deb`

Descarga `apppilot_*_all.deb` desde [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
sudo apt install ./apppilot_*_all.deb
```

### Opción 3: AppImage (`x86_64` / `aarch64`)

Descarga un AppImage desde [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## Uso

- **Paquete individual**: Haz doble clic en un `.deb` (o `.AppImage` / `.flatpakref` / `.flatpak`) para instalarlo.
- **Varios `.deb`**: Clic derecho en la carpeta → **Abrir con** → **AppPilot** (o arrástrala a la ventana).
- **GUI / CLI**: Ejecuta `apppilot`, o `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`.

---

## Enlaces

- Desarrollo y empaquetado: [CONTRIBUTING.md](CONTRIBUTING.md)
- Licencia: [MITNC-1.0](LICENSE)
