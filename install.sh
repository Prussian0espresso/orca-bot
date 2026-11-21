#!/usr/bin/env bash
# Installs ORCA Queue for the current user (Linux, no sudo: everything goes to the home directory).
#
#   bash install.sh              install or update (launcher in the app menu and on the desktop)
#   bash install.sh --service    also run headless as a systemd user service (starts after reboot)
#   bash install.sh --uninstall  remove the program (settings and queue state are kept)
#   bash install.sh --purge      remove the program together with settings and state
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA/orca-bot"
VENV="$APP_DIR/venv"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/orca-bot"
STATE_DIR="$HOME/.local/state/orca-bot"
DESKTOP_FILE="$DATA/applications/orca-bot.desktop"
UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/orca-bot.service"
DESK_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m  %s\n' "$*"; }
die()  { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

pkg_hint() {  # which package provides a missing dependency
    local deb="$1" rpm="$2" arch="$3"
    if   command -v apt-get >/dev/null; then echo "sudo apt install $deb"
    elif command -v dnf     >/dev/null; then echo "sudo dnf install $rpm"
    elif command -v pacman  >/dev/null; then echo "sudo pacman -S $arch"
    elif command -v zypper  >/dev/null; then echo "sudo zypper install $rpm"
    else echo "install the package: $deb"; fi
}

uninstall() {
    say "Removing ORCA Queue"
    if [ -f "$UNIT" ]; then
        systemctl --user disable --now orca-bot 2>/dev/null || true
        rm -f "$UNIT"; systemctl --user daemon-reload 2>/dev/null || true
    fi
    rm -f "$DESKTOP_FILE" "$DESK_DIR/orca-bot.desktop" "$HOME/.local/bin/orca-bot"
    rm -rf "$APP_DIR"
    if [ "${1:-}" = purge ]; then
        rm -rf "$CFG_DIR" "$STATE_DIR"; say "Settings and state removed."
    else
        say "Settings kept in $CFG_DIR, queue state in $STATE_DIR"
    fi
    exit 0
}

SERVICE=0
case "${1:-}" in
    --uninstall) uninstall ;;
    --purge)     uninstall purge ;;
    --service)   SERVICE=1 ;;
    "" )         ;;
    *)           die "unknown option $1 (available: --service, --uninstall, --purge)" ;;
esac

[ -f "$SRC/orca_bot.py" ] || die "orca_bot.py not found next to install.sh"

# ---------- system checks ----------
command -v python3 >/dev/null || die "python3 not found. $(pkg_hint python3 python3 python)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required"
python3 -c 'import venv, ensurepip' 2>/dev/null || die "the venv module is missing. $(pkg_hint python3-venv python3 python)"
if ! python3 -c 'import tkinter' 2>/dev/null; then
    warn "tkinter not found: the window will not open (the bot will run headless only)."
    warn "Install it with: $(pkg_hint python3-tk python3-tkinter tk)"
fi
command -v mpirun >/dev/null || warn "mpirun (OpenMPI) not found: ORCA will run on a single core only. $(pkg_hint openmpi-bin openmpi openmpi)"

# ---------- program files ----------
say "Copying the program to $APP_DIR"
mkdir -p "$APP_DIR" "$CFG_DIR" "$STATE_DIR" "$DATA/applications" "$HOME/.local/bin"
install -m 644 "$SRC/orca_bot.py" "$APP_DIR/orca_bot.py"
rm -f "$APP_DIR/calc_telegram.py"   # file name before 1.0.0
rm -rf "$APP_DIR/locales" && cp -r "$SRC/locales" "$APP_DIR/locales"
install -m 644 "$SRC/orca-bot.svg" "$APP_DIR/orca-bot.svg"
for p in orca-bot.png orca-bot-avatar.png; do [ -f "$SRC/$p" ] && install -m 644 "$SRC/$p" "$APP_DIR/$p"; done

# ---------- Python environment ----------
if [ ! -x "$VENV/bin/python" ]; then
    say "Creating the Python environment"
    python3 -m venv --system-site-packages "$VENV"   # system tkinter/matplotlib stay visible
fi
PIP=("$VENV/bin/python" -m pip install -q --disable-pip-version-check --upgrade)
spec() { grep -iE "^$1[<>=! ]" "$SRC/requirements.txt" 2>/dev/null | head -n1 || true; }  # version from requirements.txt
say "Installing pyTelegramBotAPI"
"${PIP[@]}" "$(s=$(spec pyTelegramBotAPI); echo "${s:-pyTelegramBotAPI>=4.14,<5}")"
say "Installing tkinterdnd2 (drag and drop into the window)"
"${PIP[@]}" "$(s=$(spec tkinterdnd2); echo "${s:-tkinterdnd2}")" \
    || warn "tkinterdnd2 failed to install; files can still be added with the Add files button"
if ! "$VENV/bin/python" -c 'import matplotlib' 2>/dev/null; then
    say "Installing matplotlib (structure previews)"
    "${PIP[@]}" "$(s=$(spec matplotlib); echo "${s:-matplotlib}")" \
        || warn "matplotlib failed to install; structure previews are disabled, everything else works"
fi

# ---------- settings ----------
if [ -f "$SRC/orca_bot.env" ] && [ ! -f "$CFG_DIR/orca_bot.env" ]; then
    echo
    warn "orca_bot.env with a bot token was found next to the installer."
    warn "Use it on ONE computer only: every computer needs its own bot."
    read -r -p "Use this file here? [y/N] " ans || ans=""
    case "$ans" in
        [YyДдТт]*) install -m 600 "$SRC/orca_bot.env" "$CFG_DIR/orca_bot.env"
                 sed -i '/^ORCA_PATH=/d' "$CFG_DIR/orca_bot.env"   # the ORCA path is detected again
                 say "Settings copied to $CFG_DIR/orca_bot.env" ;;
        *)       say "OK, the setup window opens on first launch." ;;
    esac
fi

# ---------- launcher and icon ----------
cat > "$APP_DIR/orca-bot" <<EOF
#!/bin/sh
exec "$VENV/bin/python" "$APP_DIR/orca_bot.py" "\$@"
EOF
chmod 755 "$APP_DIR/orca-bot"
ln -sf "$APP_DIR/orca-bot" "$HOME/.local/bin/orca-bot"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=ORCA Queue
GenericName=ORCA job queue
GenericName[ru]=Очередь расчётов ORCA
GenericName[uk]=Черга розрахунків ORCA
Comment=Run ORCA quantum chemistry jobs and control them from Telegram
Comment[ru]=Запуск расчётов ORCA и управление ими из Telegram
Comment[uk]=Запуск розрахунків ORCA та керування ними з Telegram
Exec="$APP_DIR/orca-bot"
Icon=$APP_DIR/orca-bot.svg
Terminal=false
Categories=Science;Chemistry;
Keywords=orca;chemistry;telegram;dft;
StartupWMClass=orca-bot
Actions=setup;

[Desktop Action setup]
Name=Setup (token, ORCA path)
Name[ru]=Настройка (токен, путь к ORCA)
Name[uk]=Налаштування (токен, шлях до ORCA)
Exec="$APP_DIR/orca-bot" --setup
EOF
chmod 644 "$DESKTOP_FILE"
update-desktop-database "$DATA/applications" >/dev/null 2>&1 || true

if [ -d "$DESK_DIR" ]; then
    install -m 755 "$DESKTOP_FILE" "$DESK_DIR/orca-bot.desktop"
    # GNOME: mark the launcher as trusted, otherwise it asks "Allow launching"
    gio set "$DESK_DIR/orca-bot.desktop" metadata::trusted true >/dev/null 2>&1 || true
    say "Desktop launcher: $DESK_DIR/orca-bot.desktop"
fi

# ---------- service (optional) ----------
if [ "$SERVICE" = 1 ]; then
    [ -f "$CFG_DIR/orca_bot.env" ] || die "configure the bot before installing the service: run $APP_DIR/orca-bot --setup"
    mkdir -p "$(dirname "$UNIT")"
    cat > "$UNIT" <<EOF
[Unit]
Description=ORCA Telegram queue bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart="$APP_DIR/orca-bot" --no-gui
WorkingDirectory=%h
Restart=on-failure
RestartSec=30
# if the bot crashes, ORCA keeps running and the bot re-attaches after the restart
KillMode=process
TimeoutStopSec=40
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now orca-bot
    loginctl enable-linger "$USER" 2>/dev/null || warn "could not enable linger: the bot runs only while you are logged in"
    say "Service started. Logs: journalctl --user -u orca-bot -f"
    warn "While the service runs, the launcher only reports that the bot is already running; use Telegram."
fi

echo
say "Done. ORCA Queue is in the application menu and on the desktop."
say "From a terminal: orca-bot   (setup: orca-bot --setup)"
[ -f "$CFG_DIR/orca_bot.env" ] || say "The setup window opens on first launch; enter your bot token there."
