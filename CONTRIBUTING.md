# Contributing & Release Guide

> Also available in [简体中文 README](README.zh-CN.md) · [English README](README.md)

This guide covers repository layout, running from source, adding translations, running automated tests, and building Debian packages / static APT repositories.

## Repository Layout

```text
AppPilot/
├── bin/
│   ├── apppilot              # GTK 4 + Libadwaita GUI application
│   └── apppilot-cli          # Interactive terminal installer companion
├── lib/
│   ├── apppilot_formats.py   # .deb / AppImage / Flatpak / Snap helpers
│   ├── apppilot_search.py    # Unified APT / Snap / Flatpak store search
│   └── apppilot_updates.py   # Software updates & background notification timer
├── libexec/
│   └── apppilot-root-helper  # Privileged helper (PTY + Status-Fd + Debconf Passthrough)
├── data/
│   ├── apppilot.svg
│   ├── dev.apppilot.AppPilot.desktop
│   └── dev.apppilot.AppPilot.policy
├── po/
│   ├── LINGUAS               # Enabled translation locales
│   ├── apppilot.pot          # Gettext translation template
│   └── *.po                  # Per-language catalogs
├── debian/                   # Debian packaging metadata (control / rules / templates / manpages)
├── scripts/
│   ├── build-appimage.sh     # Portable AppImage builder (x86_64 / aarch64)
│   ├── build-apt-repo.sh     # Static APT repository & GPG signature builder
│   └── nautilus-open-apppilot # Nautilus right-click install script
├── .github/workflows/
│   └── release-apt-repo.yml  # GitHub Actions CI for test, .deb/AppImage build, Release, and Pages
└── tests/
    └── test_apppilot.py      # Backend, i18n, and GTK4 GUI automated tests
```

## Local Development, Testing & Packaging

```bash
# Compile locale catalogs (.mo), check syntax, and run all automated tests
make all && make test

# Link desktop handler directly to this checkout for rapid local debugging
make dev-link

# Unlink development desktop entry
make dev-unlink

# Build Debian package (outputs dist/apppilot_*.deb)
make deb

# Build portable AppImages (outputs dist/AppPilot-*.AppImage)
make appimage

# Build local static APT repository (outputs apt-repo/)
make apt-repo
```

## Updating or Adding Translations

UI and helper strings use GNU `gettext` (`apppilot` domain).

```bash
# Refresh po/apppilot.pot from source files
xgettext --from-code=UTF-8 --language=Python --keyword=_ -o po/apppilot.pot \
  bin/apppilot lib/apppilot_formats.py lib/apppilot_updates.py lib/apppilot_search.py libexec/apppilot-root-helper
xgettext --from-code=UTF-8 --language=Shell --keyword=_ --join-existing -o po/apppilot.pot bin/apppilot-cli

# Merge new strings into existing catalogs
for lang in $(cat po/LINGUAS); do
    msgmerge --update --backup=none "po/${lang}.po" po/apppilot.pot
done
```

When adding a new locale `<lang>`, add `<lang>` to `po/LINGUAS`, create `po/<lang>.po`, and add matching localized entries to `data/dev.apppilot.AppPilot.desktop`, `data/dev.apppilot.AppPilot.policy`, and `debian/apppilot.templates`.

## CI Release & Static APT Repo (Forks)

1. In GitHub **Settings → Pages**, set **Source: GitHub Actions** and allow `v*` tag deployments under the `github-pages` environment.
2. Generate a passwordless GPG signing key:
   ```bash
   gpg --batch --passphrase '' --quick-generate-key "AppPilot APT Repository <you@example.com>" rsa4096 sign 0
   ```
3. Store the 40-character key fingerprint in secret `GPG_KEY_ID` and ASCII-armored private key in `GPG_PRIVATE_KEY`.
4. Push a `v*` tag (for example `git tag v0.7.0 && git push origin v0.7.0`) to test, build `.deb`/AppImage, attach assets to a GitHub Release, and deploy the signed APT repository to GitHub Pages.
