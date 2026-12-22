PREFIX ?= /usr
BINDIR ?= $(PREFIX)/bin
LIBEXECDIR ?= $(PREFIX)/libexec/debpilot
DATADIR ?= $(PREFIX)/share
PKGDATADIR ?= $(DATADIR)/debpilot
ICONDIR ?= $(DATADIR)/icons/hicolor/scalable/apps
APPDIR ?= $(DATADIR)/applications
POLKITDIR ?= $(DATADIR)/polkit-1/actions
LOCALEDIR ?= $(DATADIR)/locale

REPO_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PO_FILES := $(wildcard po/*.po)
LOCALES := $(patsubst po/%.po,%,$(PO_FILES))
MO_FILES := $(patsubst po/%.po,build/locale/%/LC_MESSAGES/debpilot.mo,$(PO_FILES))
USER_APPDIR ?= $(HOME)/.local/share/applications
USER_ICON_THEME ?= $(HOME)/.local/share/icons/hicolor
USER_ICONDIR ?= $(USER_ICON_THEME)/scalable/apps

.PHONY: all clean install uninstall test deb appimage apt-repo dev-link dev-unlink locales

all: locales
	python3 -m py_compile bin/debpilot lib/debpilot_formats.py lib/debpilot_updates.py libexec/debpilot-root-helper
	bash -n bin/debpilot-cli scripts/build-apt-repo.sh scripts/build-appimage.sh

locales: $(MO_FILES)

build/locale/%/LC_MESSAGES/debpilot.mo: po/%.po
	mkdir -p $(dir $@)
	msgfmt --check -o $@ $<

clean:
	rm -rf build bin/__pycache__ lib/__pycache__ libexec/__pycache__ tests/__pycache__

install: all
	install -d "$(DESTDIR)$(BINDIR)"
	install -d "$(DESTDIR)$(LIBEXECDIR)"
	install -d "$(DESTDIR)$(PKGDATADIR)"
	install -d "$(DESTDIR)$(APPDIR)"
	install -d "$(DESTDIR)$(POLKITDIR)"
	install -d "$(DESTDIR)$(ICONDIR)"
	install -m 0755 bin/debpilot "$(DESTDIR)$(BINDIR)/debpilot"
	install -m 0755 bin/debpilot-cli "$(DESTDIR)$(BINDIR)/debpilot-cli"
	install -m 0755 libexec/debpilot-root-helper "$(DESTDIR)$(LIBEXECDIR)/debpilot-root-helper"
	install -m 0644 lib/debpilot_formats.py "$(DESTDIR)$(PKGDATADIR)/debpilot_formats.py"
	install -m 0644 lib/debpilot_updates.py "$(DESTDIR)$(PKGDATADIR)/debpilot_updates.py"
	install -m 0644 data/dev.debpilot.DebPilot.desktop "$(DESTDIR)$(APPDIR)/dev.debpilot.DebPilot.desktop"
	install -m 0644 data/dev.debpilot.DebPilot.policy "$(DESTDIR)$(POLKITDIR)/dev.debpilot.DebPilot.policy"
	install -m 0644 data/debpilot.svg "$(DESTDIR)$(ICONDIR)/debpilot.svg"
	for lang in $(LOCALES); do \
		install -d "$(DESTDIR)$(LOCALEDIR)/$$lang/LC_MESSAGES"; \
		install -m 0644 "build/locale/$$lang/LC_MESSAGES/debpilot.mo" "$(DESTDIR)$(LOCALEDIR)/$$lang/LC_MESSAGES/debpilot.mo"; \
	done

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/debpilot"
	rm -f "$(DESTDIR)$(BINDIR)/debpilot-cli"
	rm -f "$(DESTDIR)$(LIBEXECDIR)/debpilot-root-helper"
	rmdir --ignore-fail-on-non-empty "$(DESTDIR)$(LIBEXECDIR)" 2>/dev/null || true
	rm -f "$(DESTDIR)$(PKGDATADIR)/debpilot_formats.py"
	rm -f "$(DESTDIR)$(PKGDATADIR)/debpilot_updates.py"
	rmdir --ignore-fail-on-non-empty "$(DESTDIR)$(PKGDATADIR)" 2>/dev/null || true
	rm -f "$(DESTDIR)$(APPDIR)/dev.debpilot.DebPilot.desktop"
	rm -f "$(DESTDIR)$(POLKITDIR)/dev.debpilot.DebPilot.policy"
	rm -f "$(DESTDIR)$(ICONDIR)/debpilot.svg"
	for lang in $(LOCALES); do \
		rm -f "$(DESTDIR)$(LOCALEDIR)/$$lang/LC_MESSAGES/debpilot.mo"; \
	done

test: all
	python3 tests/test_debpilot.py

deb:
	dpkg-buildpackage -us -uc -b
	mkdir -p dist
	mv -f ../debpilot_*_all.deb ../debpilot_*.buildinfo ../debpilot_*.changes dist/

appimage: all
	bash scripts/build-appimage.sh dist --arch x86_64
	bash scripts/build-appimage.sh dist --arch aarch64

apt-repo: deb
	bash scripts/build-apt-repo.sh dist apt-repo

dev-link: all
	install -d "$(USER_APPDIR)" "$(USER_ICONDIR)"
	rm -f "$(USER_APPDIR)/debpilot-dev.desktop"
	ln -sf "$(REPO_DIR)/data/debpilot.svg" "$(USER_ICONDIR)/debpilot.svg"
	sed -e 's|^Exec=.*|Exec=$(REPO_DIR)/bin/debpilot %F|' \
	    -e 's|^Name=.*|Name=DebPilot (Dev)|' \
	    -e 's|^Name\[zh\]=.*|Name[zh]=DebPilot 安装器 (开发版)|' \
	    -e 's|^Name\[zh_CN\]=.*|Name[zh_CN]=DebPilot 安装器 (开发版)|' \
	    data/dev.debpilot.DebPilot.desktop > "$(USER_APPDIR)/dev.debpilot.DebPilot.desktop"
	@if command -v desktop-file-validate >/dev/null 2>&1; then \
		desktop-file-validate "$(USER_APPDIR)/dev.debpilot.DebPilot.desktop"; \
	fi
	@if command -v gtk4-update-icon-cache >/dev/null 2>&1; then \
		gtk4-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	elif command -v gtk-update-icon-cache >/dev/null 2>&1; then \
		gtk-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	fi
	@if command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database "$(USER_APPDIR)"; \
	fi
	xdg-mime default dev.debpilot.DebPilot.desktop application/vnd.debian.binary-package application/x-deb

dev-unlink:
	rm -f "$(USER_APPDIR)/dev.debpilot.DebPilot.desktop" "$(USER_APPDIR)/debpilot-dev.desktop"
	@if [ -L "$(USER_ICONDIR)/debpilot.svg" ]; then rm -f "$(USER_ICONDIR)/debpilot.svg"; fi
	@if command -v gtk4-update-icon-cache >/dev/null 2>&1; then \
		gtk4-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	elif command -v gtk-update-icon-cache >/dev/null 2>&1; then \
		gtk-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	fi
	@if command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database "$(USER_APPDIR)"; \
	fi
	@if [ -f /usr/share/applications/dev.debpilot.DebPilot.desktop ]; then \
		xdg-mime default dev.debpilot.DebPilot.desktop application/vnd.debian.binary-package application/x-deb; \
	elif [ -f "$(HOME)/.config/mimeapps.list" ]; then \
		sed -i '/=dev\.debpilot\.DebPilot\.desktop$$/d;/=debpilot-dev\.desktop$$/d' "$(HOME)/.config/mimeapps.list"; \
	fi
