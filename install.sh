#!/bin/sh
# Install ytm for the current user on Linux (no root). Needs python3 with venv, mpv, and optionally playerctl.
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${YTM_HOME:-$HOME/.local/share/ytm}"
BIN="$HOME/.local/bin"
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
command -v ffmpeg >/dev/null || [ -x "$HOME/.local/share/ytm/ffmpeg" ] || echo "note: ffmpeg is not installed; only the optional Background audio of public jams needs it (apt install ffmpeg, dnf install ffmpeg, pacman -S ffmpeg)"
command -v mpv >/dev/null || echo "note: mpv is not installed; install it with your package manager (apt install mpv, dnf install mpv, pacman -S mpv)"
mkdir -p "$DEST" "$BIN"
[ -x "$DEST/venv/bin/python" ] || python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install -q --upgrade pip
"$DEST/venv/bin/pip" install -q -r "$SRC/requirements.txt"
for f in ytm.py ytm_sync.py ytm_external.py ytm_jam.py ytm_relay.py ytm_qr.py ytm_lyrics.py ytm_tunnel.py ytm_jam_page.html; do
  [ -f "$DEST/$f" ] && cp "$DEST/$f" "$DEST/$f.bak-install"
  cp "$SRC/$f" "$DEST/$f"
done
# cloudflared for public jams: kept in the ytm folder, no sudo, a system one is left alone. A failure here never stops the install.
"$DEST/venv/bin/python" "$DEST/ytm.py" update-cloudflared --if-missing || echo "note: cloudflared was not installed (public jams will say so); retry later with: ytm update-cloudflared"
cat > "$BIN/ytm" <<WRAP
#!/bin/sh
exec "$DEST/venv/bin/python" "$DEST/ytm.py" "\$@"
WRAP
chmod +x "$BIN/ytm"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "note: add $BIN to your PATH";; esac
echo "installed: run  ytm play \"daft punk get lucky\""
