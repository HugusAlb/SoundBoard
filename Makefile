VENV   := .venv
PYTHON := $(VENV)/bin/python
PIP    := $(VENV)/bin/pip
PYINST := $(VENV)/bin/pyinstaller

APP_NAME    := soundboard
APP_VERSION := 1.0
ARCH        := amd64

APT_DEPS := pkg-config libasound2-dev libjack-jackd2-dev python3-dev python3-tk ffmpeg

.PHONY: sys-deps venv install run build appimage deb install-system clean

sys-deps:
	sudo apt install -y $(APT_DEPS)

venv:
	python3 -m venv $(VENV)

install: venv
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements.txt

run:
	$(PYTHON) soundboard.py

# ── Empacotamento ──────────────────────────────────────────────────────────────

build: install
	$(PIP) install pyinstaller
	$(PYINST) --clean soundboard.spec
	@echo "Executável: dist/Soundboard"

appimage: build
	@bash build_appimage.sh

deb: build
	@rm -rf deb_pkg
	@mkdir -p deb_pkg/DEBIAN \
	           deb_pkg/usr/local/bin \
	           deb_pkg/usr/share/applications \
	           deb_pkg/usr/share/pixmaps
	@cp dist/Soundboard deb_pkg/usr/local/bin/$(APP_NAME)
	@chmod +x deb_pkg/usr/local/bin/$(APP_NAME)
	@cp soundboard.desktop deb_pkg/usr/share/applications/$(APP_NAME).desktop
	@printf "Package: $(APP_NAME)\nVersion: $(APP_VERSION)\nArchitecture: $(ARCH)\n\
Maintainer: IFPE\nDepends: libasound2, libportaudio2, ffmpeg\n\
Description: Soundboard MIDI com integração Discord\n" \
	    > deb_pkg/DEBIAN/control
	@dpkg-deb --build deb_pkg $(APP_NAME)_$(APP_VERSION)_$(ARCH).deb
	@rm -rf deb_pkg
	@echo "Pacote gerado: $(APP_NAME)_$(APP_VERSION)_$(ARCH).deb"

install-system: build
	sudo cp dist/Soundboard /usr/local/bin/$(APP_NAME)
	sudo chmod +x /usr/local/bin/$(APP_NAME)
	sudo cp soundboard.desktop /usr/share/applications/$(APP_NAME).desktop
	sudo update-desktop-database /usr/share/applications
	@echo "Instalado! Use 'soundboard' no terminal ou no menu de apps."

clean:
	rm -rf $(VENV) dist build __pycache__ deb_pkg *.deb \
	        *.AppImage AppDir $(APP_NAME)-$(APP_VERSION)-x86_64.AppImage
