<p align="center">
  <img src="data/apppilot.svg" width="84" alt="AppPilot icon" />
</p>

<h1 align="center">AppPilot</h1>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a><br />
  <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.es.md">Español</a> · <a href="README.ru.md">Русский</a> · <strong>Português (Brasil)</strong>
</p>

<p align="center">
  Gerenciador de aplicativos leve em GTK 4 / Libadwaita para Debian e Ubuntu.<br />
  Suporta <code>.deb</code>, <code>APT</code>, <code>AppImage</code>, <code>Flatpak</code>, <code>Snap</code> e <code>GitHub Releases</code>.
</p>

<p align="center">
  <img src="docs/screenshot-home.png" width="760" alt="Tela inicial do AppPilot" />
</p>

---

## Recursos

- **Buscar e instalar**: Encontre e instale aplicativos APT, Flatpak e Snap em um só lugar, ou cole um repositório do GitHub para instalar e acompanhar atualizações.
- **Pacotes locais**: Instale arquivos `.deb`, `.AppImage`, `.flatpakref` e `.flatpak` diretamente.
- **Atualizações unificadas**: Gerencie aplicativos de todas as fontes em um só lugar, com alertas automáticos.
- **Gerenciamento de aplicativos**: Navegue, pesquise e desinstale aplicativos de desktop instalados.
- **Temas e idiomas**: 10 idiomas e temas Claro, Escuro e do Sistema.

---

## Instalação

> Requer Ubuntu 24.04+, Debian 13+ ou um desktop APT similar (Libadwaita 1.5+).

### Opção 1: Repositório APT (recomendado)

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

### Opção 2: Pacote `.deb`

Baixe `apppilot_*_all.deb` em [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
sudo apt install ./apppilot_*_all.deb
```

### Opção 3: AppImage (`x86_64` / `aarch64`)

Baixe um AppImage em [Releases](https://github.com/jiujiujiur0000/AppPilot/releases):

```bash
chmod +x AppPilot-*-x86_64.AppImage
./AppPilot-*-x86_64.AppImage
```

---

## Uso

- **Pacote único**: Dê um clique duplo em um `.deb` (ou `.AppImage` / `.flatpakref` / `.flatpak`) para instalar.
- **Vários `.deb`**: Clique com o botão direito na pasta → **Abrir com** → **AppPilot** (ou arraste-a para a janela).
- **GUI / CLI**: Execute `apppilot`, ou `apppilot-cli [-s|--simulate] [--no-pause] <FILE.deb>`.

---

## Links

- Desenvolvimento e empacotamento: [CONTRIBUTING.md](CONTRIBUTING.md)
- Licença: [MITNC-1.0](LICENSE)
