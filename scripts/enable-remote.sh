#!/usr/bin/env bash
set -euo pipefail

umask 077
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
watchctl="$HOME/.local/bin/t3-watchctl"
wrangler="${WRANGLER:-$(command -v wrangler || true)}"
if [[ ! -x "$wrangler" ]]; then
  printf 'Set WRANGLER to a signed-in Cloudflare Wrangler executable.\n' >&2
  exit 1
fi

scratch="$(mktemp -d -t t3-watch-relay.XXXXXXXX)"
cleanup() {
  for file in "$scratch/bindings.json" "$scratch/deploy.out"; do
    if [[ -e "$file" ]]; then rm -- "$file"; fi
  done
  rmdir -- "$scratch"
}
trap cleanup EXIT

"$repo/scripts/install-host.sh"
"$watchctl" relay prepare "$scratch/bindings.json"
CI=1 "$wrangler" deploy --config "$repo/relay/wrangler.toml" --secrets-file "$scratch/bindings.json" \
  --no-autoconfig | tee "$scratch/deploy.out"
url="$(grep -Eo 'https://t3-watch-relay\.[A-Za-z0-9.-]+\.workers\.dev' "$scratch/deploy.out" | sort -u || true)"
if [[ ! "$url" =~ ^https://t3-watch-relay\.[A-Za-z0-9.-]+\.workers\.dev$ ]]; then
  printf 'Wrangler did not report a single public workers.dev address.\n' >&2
  exit 1
fi
"$watchctl" relay set-url "$url"
systemctl --user restart t3-watch-bridge.service
printf 'Remote watch relay configured.\n'
