#!/usr/bin/env bash
set -e

APP_NAME="soundboard"
APP_VERSION="1.0"
APPDIR="AppDir"

echo "==> Montando AppDir..."
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin"

cp dist/Soundboard "$APPDIR/usr/bin/$APP_NAME"
chmod +x "$APPDIR/usr/bin/$APP_NAME"

cp soundboard.desktop "$APPDIR/$APP_NAME.desktop"

# Ícone genérico de áudio se não houver um customizado
ICON_FILE="$APPDIR/$APP_NAME.png"
if [ ! -f "$ICON_FILE" ]; then
    if command -v convert &>/dev/null; then
        convert -size 256x256 xc:"#1e1e2e" \
            -fill "#a6e3a1" -font DejaVu-Sans-Bold -pointsize 72 \
            -gravity Center -annotate 0 "SB" \
            "$ICON_FILE" 2>/dev/null || touch "$ICON_FILE"
    else
        # Fallback: PNG mínimo 1x1 para não falhar
        printf '\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82' \
            > "$ICON_FILE"
    fi
fi

# AppRun — ponto de entrada do AppImage
cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/bin/soundboard" "$@"
EOF
chmod +x "$APPDIR/AppRun"

echo "==> Baixando appimagetool se necessário..."
TOOL="./appimagetool-x86_64.AppImage"
if [ ! -f "$TOOL" ]; then
    curl -fsSL \
        "https://github.com/AppImage/AppImageKit/releases/download/continuous/appimagetool-x86_64.AppImage" \
        -o "$TOOL"
    chmod +x "$TOOL"
fi

echo "==> Gerando AppImage..."
ARCH=x86_64 "$TOOL" "$APPDIR" "${APP_NAME}-${APP_VERSION}-x86_64.AppImage"

echo ""
echo "AppImage gerado: ${APP_NAME}-${APP_VERSION}-x86_64.AppImage"
echo "Para rodar:  chmod +x ${APP_NAME}-${APP_VERSION}-x86_64.AppImage && ./${APP_NAME}-${APP_VERSION}-x86_64.AppImage"
