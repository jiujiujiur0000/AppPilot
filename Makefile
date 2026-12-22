PREFIX ?= /usr
BINDIR ?= $(PREFIX)/bin
LIBEXECDIR ?= $(PREFIX)/libexec/apppilot
DATADIR ?= $(PREFIX)/share
PKGDATADIR ?= $(DATADIR)/apppilot
ICONDIR ?= $(DATADIR)/icons/hicolor/scalable/apps
APPDIR ?= $(DATADIR)/applications
POLKITDIR ?= $(DATADIR)/polkit-1/actions
LOCALEDIR ?= $(DATADIR)/locale

REPO_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PO_FILES := $(wildcard po/*.po)
LOCALES := $(patsubst po/%.po,%,$(PO_FILES))
MO_FILES := $(patsubst po/%.po,build/locale/%/LC_MESSAGES/apppilot.mo,$(PO_FILES))
USER_APPDIR ?= $(HOME)/.local/share/applications
USER_ICON_THEME ?= $(HOME)/.local/share/icons/hicolor
USER_ICONDIR ?= $(USER_ICON_THEME)/scalable/apps

.PHONY: all clean install uninstall test deb appimage apt-repo dev-link dev-unlink locales

all: locales
	python3 -m py_compile bin/apppilot lib/apppilot_formats.py lib/apppilot_updates.py lib/apppilot_search.py libexec/apppilot-root-helper
	bash -n bin/apppilot-cli scripts/build-apt-repo.sh scripts/build-appimage.sh scripts/nautilus-open-apppilot

locales: $(MO_FILES)

build/locale/%/LC_MESSAGES/apppilot.mo: po/%.po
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
	install -m 0755 bin/apppilot "$(DESTDIR)$(BINDIR)/apppilot"
	install -m 0755 bin/apppilot-cli "$(DESTDIR)$(BINDIR)/apppilot-cli"
	install -m 0755 libexec/apppilot-root-helper "$(DESTDIR)$(LIBEXECDIR)/apppilot-root-helper"
	install -m 0644 lib/apppilot_formats.py "$(DESTDIR)$(PKGDATADIR)/apppilot_formats.py"
	install -m 0644 lib/apppilot_updates.py "$(DESTDIR)$(PKGDATADIR)/apppilot_updates.py"
	install -m 0644 lib/apppilot_search.py "$(DESTDIR)$(PKGDATADIR)/apppilot_search.py"
	install -m 0644 data/dev.apppilot.AppPilot.desktop "$(DESTDIR)$(APPDIR)/dev.apppilot.AppPilot.desktop"
	install -m 0644 data/dev.apppilot.AppPilot.policy "$(DESTDIR)$(POLKITDIR)/dev.apppilot.AppPilot.policy"
	install -m 0644 data/apppilot.svg "$(DESTDIR)$(ICONDIR)/apppilot.svg"
	for lang in $(LOCALES); do \
		install -d "$(DESTDIR)$(LOCALEDIR)/$$lang/LC_MESSAGES"; \
		install -m 0644 "build/locale/$$lang/LC_MESSAGES/apppilot.mo" "$(DESTDIR)$(LOCALEDIR)/$$lang/LC_MESSAGES/apppilot.mo"; \
	done

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/apppilot"
	rm -f "$(DESTDIR)$(BINDIR)/apppilot-cli"
	rm -f "$(DESTDIR)$(LIBEXECDIR)/apppilot-root-helper"
	rmdir --ignore-fail-on-non-empty "$(DESTDIR)$(LIBEXECDIR)" 2>/dev/null || true
	rm -f "$(DESTDIR)$(PKGDATADIR)/apppilot_formats.py"
	rm -f "$(DESTDIR)$(PKGDATADIR)/apppilot_updates.py"
	rm -f "$(DESTDIR)$(PKGDATADIR)/apppilot_search.py"
	rmdir --ignore-fail-on-non-empty "$(DESTDIR)$(PKGDATADIR)" 2>/dev/null || true
	rm -f "$(DESTDIR)$(APPDIR)/dev.apppilot.AppPilot.desktop"
	rm -f "$(DESTDIR)$(POLKITDIR)/dev.apppilot.AppPilot.policy"
	rm -f "$(DESTDIR)$(ICONDIR)/apppilot.svg"
	for lang in $(LOCALES); do \
		rm -f "$(DESTDIR)$(LOCALEDIR)/$$lang/LC_MESSAGES/apppilot.mo"; \
	done

test: all
	python3 tests/test_apppilot.py

deb:
	dpkg-buildpackage -us -uc -b
	mkdir -p dist
	mv -f ../apppilot_*_all.deb ../apppilot_*.buildinfo ../apppilot_*.changes dist/

appimage: all
	bash scripts/build-appimage.sh dist --arch x86_64
	bash scripts/build-appimage.sh dist --arch aarch64

apt-repo: deb
	bash scripts/build-apt-repo.sh dist apt-repo

dev-link: all
	install -d "$(USER_APPDIR)" "$(USER_ICONDIR)"
	rm -f "$(USER_APPDIR)/debpilot-dev.desktop" "$(USER_APPDIR)/dev.debpilot.DebPilot.desktop"
	if [ -L "$(USER_ICONDIR)/debpilot.svg" ]; then rm -f "$(USER_ICONDIR)/debpilot.svg"; fi
	ln -sf "$(REPO_DIR)/data/apppilot.svg" "$(USER_ICONDIR)/apppilot.svg"
	sed -e 's|^Exec=.*|Exec=$(REPO_DIR)/bin/apppilot %F|' \
	    -e 's|^Name=.*|Name=AppPilot (Dev)|' \
	    -e 's|^Name\[zh\]=.*|Name[zh]=AppPilot (开发版)|' \
	    -e 's|^Name\[zh_CN\]=.*|Name[zh_CN]=AppPilot (开发版)|' \
	    data/dev.apppilot.AppPilot.desktop > "$(USER_APPDIR)/dev.apppilot.AppPilot.desktop"
	@if command -v desktop-file-validate >/dev/null 2>&1; then \
		desktop-file-validate "$(USER_APPDIR)/dev.apppilot.AppPilot.desktop"; \
	fi
	@if command -v gtk4-update-icon-cache >/dev/null 2>&1; then \
		gtk4-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	elif command -v gtk-update-icon-cache >/dev/null 2>&1; then \
		gtk-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	fi
	@if command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database "$(USER_APPDIR)"; \
	fi
	xdg-mime default dev.apppilot.AppPilot.desktop application/vnd.debian.binary-package application/x-deb

dev-unlink:
	rm -f "$(USER_APPDIR)/dev.apppilot.AppPilot.desktop" "$(USER_APPDIR)/dev.debpilot.DebPilot.desktop" "$(USER_APPDIR)/debpilot-dev.desktop"
	@if [ -L "$(USER_ICONDIR)/apppilot.svg" ]; then rm -f "$(USER_ICONDIR)/apppilot.svg"; fi
	@if [ -L "$(USER_ICONDIR)/debpilot.svg" ]; then rm -f "$(USER_ICONDIR)/debpilot.svg"; fi
	@if command -v gtk4-update-icon-cache >/dev/null 2>&1; then \
		gtk4-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	elif command -v gtk-update-icon-cache >/dev/null 2>&1; then \
		gtk-update-icon-cache -f -t -q "$(USER_ICON_THEME)"; \
	fi
	@if command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database "$(USER_APPDIR)"; \
	fi
	@if [ -f /usr/share/applications/dev.apppilot.AppPilot.desktop ]; then \
		xdg-mime default dev.apppilot.AppPilot.desktop application/vnd.debian.binary-package application/x-deb; \
	elif [ -f "$(HOME)/.config/mimeapps.list" ]; then \
		sed -i '/=dev\.apppilot\.AppPilot\.desktop$$/d;/=dev\.debpilot\.DebPilot\.desktop$$/d;/=debpilot-dev\.desktop$$/d' "$(HOME)/.config/mimeapps.list"; \
	fi
