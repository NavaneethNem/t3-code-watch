#!/usr/bin/env bash
set -euo pipefail

umask 077
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
state_home="${XDG_STATE_HOME:-$HOME/.local/state}"
install_dir="$data_home/t3-watch-bridge"
unit_dir="$data_home/systemd/user"
bin_dir="$HOME/.local/bin"
mkdir -p -- "$install_dir/bridge" "$unit_dir" "$bin_dir"
install -m 644 -- "$repo"/bridge/*.py "$install_dir/bridge/"
install -m 644 -- "$repo/requirements.txt" "$install_dir/"
python="$(command -v python3)"
if ! "$python" -c 'import aiohttp, cryptography' 2>/dev/null; then
  "$python" -m venv "$install_dir/venv"
  python="$install_dir/venv/bin/python"
  "$python" -m pip install --disable-pip-version-check -r "$install_dir/requirements.txt"
fi

{
  printf '#!/usr/bin/env bash\n'
  printf 'export XDG_STATE_HOME=%q\n' "$state_home"
  printf 'cd -- %q\n' "$install_dir"
  printf 'exec %q -m bridge "$@"\n' "$python"
} > "$bin_dir/t3-watchctl"
chmod 700 "$bin_dir/t3-watchctl"
"$bin_dir/t3-watchctl" init "$@"

cat > "$unit_dir/t3-watch-bridge.service" <<UNIT
[Unit]
Description=T3 Code Watch HTTPS bridge
After=network.target

[Service]
Type=notify
ExecStart="$bin_dir/t3-watchctl" serve
Restart=on-failure
RestartSec=3
TimeoutStartSec=25
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable t3-watch-bridge.service
systemctl --user restart t3-watch-bridge.service
systemctl --user is-active t3-watch-bridge.service
printf 'Host tools installed: %s\n' "$bin_dir/t3-watchctl"
