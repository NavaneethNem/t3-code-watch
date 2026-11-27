# T3 Code Watch

A standalone Wear OS companion app, Linux host bridge, and zero-knowledge Cloudflare Worker relay for [T3 Code](https://github.com/pingdotgg/t3code). Monitor live model quota limits, review and approve shell commands, receive local wrist alerts, and switch thread models/thinking levels and runtime permissions from anywhere over Wi-Fi or LTE.

<p align="center">
  <img src="watch-preview/home.png" width="170" alt="Connected home screen showing pending approval">
  <img src="watch-preview/usage.png" width="170" alt="Codex session and weekly usage limits">
  <img src="watch-preview/review.png" width="170" alt="Exact command and workspace inspection">
  <img src="watch-preview/confirm.png" width="170" alt="Two-step command approval confirmation">
</p>

## Features

- **Remote command approvals:** Review pending `command` requests (`kind=command`, `status=pending`, `live`) showing the exact sanitized command text (control characters visibly escaped) and session workspace `cwd`, with mandatory two-step **Approve once** / **Deny command** confirmation and `409` stale-request protection.
- **Local Wear OS notifications (no Firebase required):** Receive high-importance wrist alerts whenever the Tile, watch-face complication, open app, or 15-minute `JobScheduler` background sync sees a new pending command approval or a provider quota window newly crossing **90% used** (deduplicated per reset cycle; auto-cancels cleared approvals; tapping opens **Review command** directly).
- **Live quota dashboard, Tile & Complication:** Track Session, 5-hour, and Weekly usage percentages and reset times across active providers (including Codex and zero-turn read-only Antigravity `/usage` probing), plus a dedicated **T3 Code Status** Tile and `SHORT_TEXT` / `LONG_TEXT` watch-face complication.
- **Thread management from your wrist:** Inspect active threads (`Working`, model, thinking level, permission mode), switch **Supervised / Auto-accept edits / Full access** (`thread.runtime-mode.set`), and switch **Provider → Model → Thinking level** (`provider.switch`) for the next turn.
- **Zero-knowledge remote relay:** Connect over watch Wi-Fi or LTE through a private Cloudflare Worker Durable Object (`t3-watch-relay`) using ephemeral `AES-256-GCM` keys wrapped in `RSA-OAEP-3072` — zero open inbound router ports, VPNs, or plaintext exposure on Cloudflare. Also supports direct pinned-TLS pairing on a local LAN or Tailscale IP.

## Architecture

```mermaid
flowchart LR
    Watch["Wear OS App, Tile & Complication\n(Android API 30+, E2EE + Android Keystore)"]
    Relay["Cloudflare Worker Relay\n(Durable Object WebSocket /host <-> POST /v1/rpc)"]
    Bridge["t3-watch-bridge (Python 3.11+)\nLocal TLS Server + T3 Client"]
    T3["T3 Code Host Server\n(127.0.0.1 API / WebSocket RPC)"]

    Watch -->|"HTTPS POST /v1/rpc\nRSA-OAEP-3072 + AES-256-GCM"| Relay
    Relay <-->|"Outbound WSS /host\nCiphertext only"| Bridge
    Watch -.->|"Optional direct LAN\nPinned self-signed TLS :38463"| Bridge
    Bridge <-->|"Scoped local token\norchestration:read / operate"| T3
```

## Project Layout

| Path | Purpose |
| --- | --- |
| [`bridge/`](bridge/) | Python host service (`t3-watchctl`), T3 client, approvals, thread/model control, usage collector, and relay client |
| [`watch/`](watch/) | Standalone Wear OS Java app (`MainActivity`, `StatusTileService`, `StatusComplicationService`, `AlertNotifier`, `AlertSyncJobService`, `RelayTransport`) |
| [`relay/`](relay/) | Cloudflare Worker + Durable Object (`worker.mjs`, `wrangler.toml`) forwarding opaque encrypted RPC packets |
| [`scripts/`](scripts/) | Setup automation (`install-host.sh`, `enable-remote.sh`, `install-watch.sh`) |
| [`tests/`](tests/) | Unit tests covering approvals, relay cryptography, permissions, model switching, and usage filtering |
| [`watch-preview/`](watch-preview/) | Reference Wear OS screenshots and preview gallery (`gallery.html`) |

## Prerequisites

### Host machine (Linux)
- **T3 Code** running locally (tested on `v0.1.9`, providing `t3 auth session issue`)
- **Python 3.11+** (`pip` / `venv` fallback if system packages aren't installed)
- **OpenSSL** & a **systemd `--user`** session
- For remote LTE/off-LAN access: a free **Cloudflare** account with [`wrangler`](https://developers.cloudflare.com/workers/wrangler/) signed in (`wrangler login`)

### Building the Wear OS APK
- **Android SDK Platform 35** (`platforms;android-35`) & **Build Tools 36.0.0** (`build-tools;36.0.0`)
- **JDK 17–25** (Gradle 9.5 does not run on JDK 26+; set `T3_WATCH_JAVA_HOME` if your default `javac` is newer)
- **Wear OS 3+ watch** (`minSdk 30`, e.g., Samsung Galaxy Watch 4/5/6/7/Ultra) with Wireless debugging enabled

---

## Quick Start Setup

### 1. Install the host bridge service

Clone this repository and install the bridge CLI (`~/.local/bin/t3-watchctl`) and `systemd --user` service (`t3-watch-bridge.service`):

```sh
git clone https://github.com/NavaneethNem/t3-code-watch.git
cd t3-code-watch
./scripts/install-host.sh
```

By default, the local HTTPS bridge listens on `0.0.0.0:38463` using a generated self-signed TLS certificate stored privately under `~/.local/state/t3-watch-bridge/`.

*(Optional)* You can also install the Python package locally in a virtual environment with `pip install -e .`.

### 2. Enable remote Cloudflare relay *(recommended for Wi-Fi + LTE)*

Deploy [`relay/worker.mjs`](relay/worker.mjs) to your own Cloudflare Workers account and configure the bridge's outbound WebSocket tunnel:

```sh
wrangler login          # once, if not already signed in
./scripts/enable-remote.sh
```

What this does automatically:
1. Generates an `RSA-3072` keypair and shared relay access secrets under `~/.local/state/t3-watch-bridge/` (`0700` permissions).
2. Deploys the Worker with Wrangler (`--secrets-file` bindings for `WATCH_HOST_ACCESS` and derived `WATCH_CLIENT_ACCESS`).
3. Saves the deployed `https://t3-watch-relay.<subdomain>.workers.dev` URL into `relay.json` and restarts `t3-watch-bridge.service`.

*(Prefer LAN / Tailscale only?)* Skip `enable-remote.sh` and pass `--endpoint https://YOUR_HOST_IP:38463` during watch installation or `t3-watchctl init`.

### 3. Pair & install onto your Wear OS watch

1. Enable Developer options on your watch (**Settings → About watch → Software information**, tap **Software version** repeatedly).
2. Open **Developer options → Wireless debugging**, connect the watch to the same Wi-Fi network as your host, tap **Pair new device**, and pair/connect ADB:

   ```sh
   adb pair WATCH_IP:PAIRING_PORT
   adb connect WATCH_IP:CONNECTION_PORT
   ```

3. Build an enrolled APK (embeds a single-use 15-minute pairing code into assets inside a temporary build dir) and install it:

   ```sh
   # If your default system JDK is 26+, point Gradle at JDK 17-25:
   export T3_WATCH_JAVA_HOME=/path/to/jdk-21

   ./scripts/install-watch.sh WATCH_IP:CONNECTION_PORT
   ```

   *(For direct private-LAN pairing instead of the remote relay, pass `https://HOST_LAN_IP:38463` as the second argument.)*

4. Open **T3 Code Watch** on your watch within **15 minutes**:
   - The app automatically exchanges the single-use bootstrap token for a persistent device credential stored encrypted via **Android Keystore**.
   - Tap **Allow** on the notification prompt so local approval and 90% usage alerts can buzz on your wrist.
   - Once **● Connected** appears, you can disable Wireless debugging on the watch.

**Upgrading later without re-pairing:** `./watch/build.sh` writes [`watch/build/t3-code-watch.apk`](watch/build/t3-code-watch.apk) signed with the same persistent local key (`~/.local/state/t3-watch-bridge/signing/watch.p12`). Installing with `adb install -r watch/build/t3-code-watch.apk` preserves your pairing.

**Moving an existing LAN pairing to the relay:** Enable the relay, rerun `./scripts/install-watch.sh WATCH_IP:CONNECTION_PORT` without the optional LAN address, and open the app within 15 minutes. Tap **Switch to relay** to connect. The app keeps the current pairing until the relay accepts the new one. Tap **Keep current pairing** to dismiss that offer.

**Manual pairing URI:** Run `t3-watchctl pair` (or `t3-watchctl pair --lan`) to print a `t3watch://pair?...` URI and paste it manually on the watch pairing screen.

---

## Using the Watch

### Watch alerts (approvals & 90% usage)
Alerts are generated **100% locally on the watch** (zero Firebase or external push provider setup) whenever a state refresh runs—via **Main App** polling (every `12s` while open), **Tile** refreshes (`1m` freshness), **watch-face complication** refreshes (`UPDATE_PERIOD_SECONDS = 300`), or the persisted `15m` **`JobScheduler`** background sync (`BootReceiver` re-arms across reboots):

- **Command approvals (`approvals` channel):** Alerts once when a new `pending` command appears, shows thread + exact command + `cwd`, auto-cancels if handled on desktop, and taps directly into **Review command** with two-step confirmation intact.
- **90% usage limits (`usage_limits` channel):** Establishes a quiet baseline on initial sync, then alerts **once per reset cycle** whenever any fresh provider quota window crosses `>= 90%` (re-arming after usage drops below `85%` or the reset window advances).
- Toggle **Approvals · On/Off** and **90% limits · On/Off** or review permission status in **Settings → Alerts**. *(Note: during prolonged watch screen-off deep Doze, Wear OS can defer background Tile and JobScheduler wakeups until the next maintenance window.)*

### Command approvals
Open **Command approvals** to inspect pending shell requests (`kind=command`, `status=pending`, `live`). Control characters in commands and paths are escaped visibly before you confirm **Approve once** or **Deny command** on a separate confirmation screen. Non-command prompts and entries without verifiable command text cannot be approved from the watch.

### Threads, permissions, models & thinking level
Tap **Threads** on the home screen (opens directly if only one active thread exists) to switch:
- **Model & thinking:** Drill down **Provider → Model → Thinking level** and confirm to dispatch `provider.switch` for the next turn.
- **Permissions:** Switch **Supervised**, **Auto-accept edits**, or **Full access** with two-step confirmation (`thread.runtime-mode.set`).

### Tile & watch-face complication
- **Tile carousel:** Long-press any tile → **Add tile (`+`)** → **T3 Code Status**. Displays the active model's quota pool, including Session and Weekly or Monthly percentages when available, the pending approval count, the last-checked time, and an **Open app** shortcut.
- **Watch face:** Long-press your watch face → **Customize / Edit** → pick a `SHORT_TEXT` or `LONG_TEXT` complication slot → **T3 Code Watch → T3 Code Status**.

### Antigravity / Gemini quota reading
When Antigravity (`agy`) is installed and signed in with personal OAuth in its default instance scope, the bridge reads quotas via T3 Code's official zero-turn read-only CLI command (`agy -p /usage --output-format json`) without starting a conversation or incurring turns.

---

## CLI Reference (`t3-watchctl`)

| Command | Description |
| --- | --- |
| `t3-watchctl init [--bind IP] [--port PORT] [--endpoint URL]` | Initialize local TLS certificate and network settings |
| `t3-watchctl serve` | Run the pinned HTTPS bridge (and relay client if configured) |
| `t3-watchctl pair [--label NAME] [--lan] [--endpoint URL]` | Issue a single-use, 15-minute `t3watch://pair?...` URI |
| `t3-watchctl devices` | List paired watches and enrollment timestamps |
| `t3-watchctl revoke LABEL` | Revoke all device credentials and pending enrollments for a watch label |
| `t3-watchctl relay {prepare FILE\|set-url URL}` | Prepare Worker secrets or set the deployed Cloudflare relay origin |
| `t3-watchctl doctor` | Verify T3 Code connectivity, live quota snapshots, and relay status |

## Security & Privacy Model

- **Credential isolation:** Watch tokens are generated on-device (`256-bit` random), encrypted on the watch with **Android Keystore**, and stored on the host solely as `SHA-256` digests in `~/.local/state/t3-watch-bridge/devices.sqlite` (`0600`). The host's scoped T3 token (`orchestration:read`, `orchestration:operate`) never leaves the host.
- **Zero-knowledge relay:** [`relay/worker.mjs`](relay/worker.mjs) authenticates RPC callers using `SHA-256("t3-watch-relay:v1:access\0" || pubkey_der)` and forwards encrypted frames to `/host`. Inner payloads are encrypted on-device with ephemeral `AES-256-GCM` keys wrapped with the host's `RSA-OAEP-3072` public key (`±120s` clock skew guard + UUID replay cache). Separate domain-separation AADs (`t3-watch-relay:v1:request` and `t3-watch-relay:v1:response`) bind each direction.
- **Least-privilege surface:** Only allowlisted routes (`/v1/pair`, `/v1/state`, `/v1/approvals/decision`, `/v1/threads/permissions`, `/v1/threads/model`) are reachable; local HTTPS accepts only loopback and RFC 1918 / CGNAT IPv4 ranges; no general command execution endpoint exists.

## Development & Testing

Run the Python bridge & relay test suite:

```sh
python3 -m unittest discover -s tests -v
```

Build the standalone release APK (unsigned enrollment):

```sh
T3_WATCH_JAVA_HOME=/path/to/jdk-21 ./watch/build.sh
```

Preview the reference watch screens locally by opening [`watch-preview/gallery.html`](watch-preview/gallery.html) in a browser.

## License

Released under the [MIT License](LICENSE).
