#!/usr/bin/env bash
# Installazione su Raspberry Pi OS (Bookworm). Eseguire dall'utente normale:
#   bash install.sh
# Si puo' rieseguire per aggiornare lo script: argh.env non viene sovrascritto.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "Non eseguire come root: lo script usa sudo dove serve." >&2
    exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${ARGH_INSTALL_DIR:-$HOME/argh-rfi}"
USER_NAME="$(id -un)"

echo "==> Pacchetti di sistema"
sudo apt update
sudo apt install -y rtl-sdr librtlsdr-dev python3-venv

echo "==> Driver DVB disattivato e accesso USB"
echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/rtl-sdr.conf >/dev/null
sudo usermod -aG plugdev "$USER_NAME"

echo "==> File del programma in $DEST"
mkdir -p "$DEST"
if [ "$SRC" != "$(cd "$DEST" && pwd)" ]; then
    cp "$SRC/argh_rfi_monitor.py" "$SRC/requirements.txt" "$SRC/argh.env.example" "$DEST/"
fi

echo "==> Ambiente Python"
[ -x "$DEST/venv/bin/python" ] || python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install -r "$DEST/requirements.txt"

if [ ! -f "$DEST/argh.env" ]; then
    install -m 600 "$DEST/argh.env.example" "$DEST/argh.env"
    echo "Creato $DEST/argh.env (da compilare)"
fi

echo "==> Servizio systemd (installato, non ancora avviato)"
sed -e "s|^User=.*|User=$USER_NAME|" -e "s|/home/admin/argh-rfi|$DEST|g" \
    "$SRC/argh-rfi.service" | sudo tee /etc/systemd/system/argh-rfi.service >/dev/null
sudo systemctl daemon-reload
# Se il servizio era gia' attivo, riparte con la nuova versione
sudo systemctl try-restart argh-rfi

cat <<MSG

Installazione completata. Prossimi passi:
  1. sudo reboot                       (driver DVB e gruppo plugdev)
  2. nano $DEST/argh.env               (coordinate, antenna, chiave API)
  3. prove: vedi README, sezione "Prove prima di attivare il servizio"
  4. sudo systemctl enable --now argh-rfi
MSG
