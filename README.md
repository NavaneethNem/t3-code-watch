# T3 Code Watch

A standalone Wear OS companion app, Linux host bridge, and zero-knowledge Cloudflare Worker relay for [T3 Code](https://github.com/pingdotgg/t3code). Read thread messages, monitor live model quota limits, review and approve shell commands, receive local wrist alerts, and manage thread models and permissions over Wi-Fi or LTE.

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
- **Thread chat:** Read recent user and agent messages from active and recently settled threads. The chat opens at the newest message and refreshes while you read.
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
| [`tests/`](tests/) | Unit tests covering approvals, credentials, relay cryptography & Java interop, permissions, model switching, and usage filtering |
| [`watch-preview/`](watch-preview/) | Reference Wear OS screenshots and preview gallery (`gallery.html`) |

## Prerequisites

### Host machine (Linux)
- **T3 Code** running locally (tested on `v0.1.9`, providing `t3 auth session issue`)
- **Python 3.11+** (`pip` / `venv` fallback if system packages aren't installed)
- **OpenSSL** & a **systemd `--user`** session
- For remote LTE/off-LAN access: a free **Cloudflare** account with [`wrangler`](https://developers.cloudflare.com/workers/wrangler/) signed in (`wrangler login`)

### Building the Wear OS APK
- **Android SDK Platform 35** (`platforms;android-35`) & **Build Tools 36.0.0** (`build-tools;36.0.0`)
- **JDK 17 or 21** recommended (JDK 17–25 supported; Gradle 9.5 does not run on JDK 26+, so set `T3_WATCH_JAVA_HOME` if your default `javac` is newer)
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

Before a remote relay is configured, the local HTTPS bridge defaults to binding `0.0.0.0:38463` using a generated self-signed TLS certificate stored privately under `~/.local/state/t3-watch-bridge/`. Once a remote relay is configured, it defaults to `127.0.0.1:38463` (loopback-only) unless `--lan` or `--bind` is passed.

*(Optional)* You can also install the Python package locally in a virtual environment with `pip install -e .`.

### 2. Enable remote Cloudflare relay *(recommended for Wi-Fi + LTE)*

Deploy [`relay/worker.mjs`](relay/worker.mjs) to your own Cloudflare Workers account and configure the bridge's outbound WebSocket tunnel:

```sh
wrangler login          # once, if not already signed in
./scripts/enable-remote.sh
```

What this does automatically:
1. Generates an `RSA-3072` keypair and separate 256-bit relay access tokens under `~/.local/state/t3-watch-bridge/` (`0700` permissions).
2. Deploys the Worker with Wrangler (`--secrets-file` bindings for `WATCH_HOST_ACCESS` and `WATCH_CLIENT_ACCESS`).
3. Saves the deployed `https://t3-watch-relay.<subdomain>.workers.dev` URL into `relay.json`, switches an implicit `0.0.0.0` bridge listener to `127.0.0.1` (relay-only), and restarts `t3-watch-bridge.service`.

*(Need direct LAN / Tailscale access alongside the relay?)* Run `t3-watchctl init --lan` (or pass `--bind IP`), restart `t3-watch-bridge.service`, and pair with `t3-watchctl pair --lan`. *(Prefer LAN / Tailscale only?)* Skip `enable-remote.sh` and pass `--endpoint https://YOUR_HOST_IP:38463` during watch installation or `t3-watchctl init`.

### 3. Pair & install onto your Wear OS watch

1. Enable Developer options on your watch (**Settings → About watch → Software information**, tap **Software version** repeatedly).
2. Open **Developer options → Wireless debugging**, connect the watch to the same Wi-Fi network as your host, tap **Pair new device**, and pair/connect ADB:

   ```sh
   adb pair WATCH_IP:PAIRING_PORT
   adb connect WATCH_IP:CONNECTION_PORT
   ```

3. Build an enrolled APK (embeds a single-use 15-minute pairing code into assets inside a temporary build dir) and install it:

   ```sh
   # If your default system JDK is 26+, point Gradle at JDK 17 or 21:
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

**Manual pairing URI:** Run `t3-watchctl pair` (or `t3-watchctl pair --lan`) to print a `t3watch://pair?...` URI and paste it manually on the watch pairing screen. Add `--read-only` to pair a least-privilege watch that can inspect quotas, approvals, and threads without approving commands or modifying threads.

---

## Using the Watch

### Watch alerts (approvals & 90% usage)
Alerts are generated **100% locally on the watch** (zero Firebase or external push provider setup) whenever a state refresh runs—via **Main App** polling (every `12s` while open), **Tile** refreshes (`1m` freshness), **watch-face complication** refreshes (`UPDATE_PERIOD_SECONDS = 300`), or the persisted `15m` **`JobScheduler`** background sync (`BootReceiver` re-arms across reboots):

- **Command approvals (`approvals` channel):** Alerts once when a new `pending` command appears, shows thread + exact command + `cwd` when unlocked while redacting details on the lock screen (`VISIBILITY_PRIVATE`), auto-expires after **15 minutes**, auto-cancels if handled on desktop, and taps directly into **Review command** with two-step confirmation intact.
- **90% usage limits (`usage_limits` channel):** Establishes a quiet baseline on initial sync, then alerts **once per reset cycle** whenever any fresh provider quota window crosses `>= 90%` (re-arming after usage drops below `85%` or the reset window advances).
- Toggle **Approvals · On/Off** and **90% limits · On/Off** or review permission status in **Settings → Alerts**. *(Note: during prolonged watch screen-off deep Doze, Wear OS can defer background Tile and JobScheduler wakeups until the next maintenance window.)*

### Command approvals
Open **Command approvals** to inspect pending shell requests (`kind=command`, `status=pending`, `live`). Control characters in commands and paths are escaped visibly before you confirm **Approve once** or **Deny command** on a separate confirmation screen. Non-command prompts and entries without verifiable command text cannot be approved from the watch.

### Thread messages

Open **Threads**, choose an active or recently settled thread, and tap **Messages**. The chat shows up to 16 recent user and agent messages and refreshes about every 12 seconds while open. Tap a long bubble to expand it. Older history and the full text of long replies are available in T3 Code.

Messages require a standard watch pairing. For an existing installation, update both the host bridge and the watch APK. The existing relay can carry messages without a Worker update.

### Threads, permissions, models & thinking level
Tap **Threads** on the home screen (opens directly if only one thread is listed) to switch:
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
| `t3-watchctl init [--bind IP] [--port PORT] [--endpoint URL] [--lan] [--renew]` | Initialize or update local TLS and network settings. Defaults bind to `127.0.0.1` when remote relay is configured (or `0.0.0.0` without a relay) unless `--lan` (`0.0.0.0`) or `--bind IP` is passed (`--lan` cannot be combined with `--bind 127.0.0.1`). `--renew` re-signs a fresh 730-day LAN TLS certificate while keeping the existing private key and SPKI `public_key_pin`. |
| `t3-watchctl serve` | Run the pinned HTTPS bridge (and outbound relay client when configured) |
| `t3-watchctl pair [--label NAME] [--lan] [--endpoint URL] [--read-only]` | Issue a single-use, 15-minute `t3watch://pair?...` URI (default label `Galaxy Watch 6`). Uses the configured remote relay unless `--lan` or `--endpoint` is passed; `--read-only` pairs a least-privilege quota/status watch (`ro`) that cannot approve commands or edit threads. |
| `t3-watchctl devices` | List paired watches with device IDs (`32`-char hex), labels, access level (`rw`/`ro`), and `CREATED`, `LAST_SEEN`, and `EXPIRES` UTC timestamps |
| `t3-watchctl revoke ID_OR_LABEL` | Revoke paired device credentials (and any pending enrollments for a label) by 32-character hex device ID or watch label |
| `t3-watchctl relay {prepare FILE\|set-url URL}` | Prepare Worker secrets (`WATCH_HOST_ACCESS`, `WATCH_CLIENT_ACCESS`) in `FILE` or save the deployed Cloudflare relay origin (defaulting an implicit `0.0.0.0` bind to `127.0.0.1`) |
| `t3-watchctl doctor` | Check T3 Code connection (threads & providers), active limits / live quota snapshots, LAN TLS certificate days remaining (warning under 30 days or when expired), bind/endpoint status, and remote relay reachability when configured |

## Security & Privacy Model

- **Credential isolation, 1-year expiry & `--read-only` scope:** Watch tokens are generated on-device (`256-bit` random), encrypted on the watch with **Android Keystore**, and stored on the host solely as `SHA-256` digests in `~/.local/state/t3-watch-bridge/devices.sqlite` (`0600`). Paired credentials expire after **1 year (`365` days)** by default (tracked in `t3-watchctl devices` and revocable early via `t3-watchctl revoke ID_OR_LABEL`). Optional `--read-only` (`ro`) pairings can read `GET /v1/state`. Conversation reads and changes require a standard pairing. The host's scoped T3 token (`orchestration:read`, `orchestration:operate`) never leaves the host.
- **Conversation data:** The chat endpoint reads the selected thread on demand. It returns bounded user and agent message text through the same pinned TLS or end-to-end encrypted relay connection. The watch holds the messages in memory while the chat is open.
- **Zero-knowledge relay & `POST` replay protection:** [`relay/worker.mjs`](relay/worker.mjs) enforces separate constant-time bearer tokens (`crypto.subtle.timingSafeEqual`) for host and watch callers—`WATCH_HOST_ACCESS` on the bridge's `GET /host` WebSocket and `WATCH_CLIENT_ACCESS` (delivered during pairing as `relay_access`) on watch `POST /v1/rpc` requests, returning `404` otherwise—and forwards opaque encrypted packets. Inner payloads use ephemeral `AES-256-GCM` keys wrapped in the host's `RSA-OAEP-3072` public key with separate domain-separation AADs (`t3-watch-relay:v1:request` / `t3-watch-relay:v1:response`), a `±120s` clock-skew guard, and per-UUID `POST` replay protection (`409` `relay_replay`) across the `240s` acceptance window.
- **SPKI `public_key_pin` LAN pinning & key-preserving renewal:** Direct LAN/Tailscale connections pin the `SHA-256` SubjectPublicKeyInfo hash (`public_key_pin`) of the bridge's ECDSA P-256 keypair (legacy `fingerprint` pairings auto-upgrade after a verified sync). Running `t3-watchctl init --renew` re-signs a new 730-day certificate using the existing `bridge.key` so existing watch pins remain valid without re-pairing.
- **Least-privilege surface & systemd sandboxing:** The bridge exposes `/v1/pair`, `/v1/state`, `/v1/approvals/decision`, `/v1/threads/messages/<id>`, `/v1/threads/permissions`, and `/v1/threads/model`. Local HTTPS accepts only loopback and RFC 1918 / CGNAT IPv4 ranges and defaults to binding `127.0.0.1` once remote relay is configured unless you pass `--lan` or `--bind`. `t3-watch-bridge.service` runs under `systemd --user` sandboxing (`UMask=0077`, `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, `ReadWritePaths` scoped to bridge state and `$T3CODE_HOME/userdata`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK`, `LockPersonality=true`).
- **Lock-screen redacted & auto-expiring alerts:** Approval notifications set `VISIBILITY_PRIVATE` with a redacted lock-screen summary (`"T3 Code"` / `"Command approval waiting"`) so commands and paths stay hidden until unlocked, and auto-expire after **15 minutes** (or auto-cancel when handled on desktop).

## Development & Testing

Run the Python bridge, credentials, and Java/Python relay interop test suite:

```sh
python3 -m unittest discover -s tests -v
```

Run the Cloudflare Worker + Durable Object Miniflare tests (install dependencies once with `npm ci --prefix relay` if needed):

```sh
npm test --prefix relay
```

Build and sign the standalone release APK (unsigned enrollment; requires Android SDK Platform 35, Build Tools 36.0.0, and **JDK 17 or 21** — Gradle 9.5 does not run on JDK 26+):

```sh
./watch/build.sh
# Or when your default system JDK is 26+:
T3_WATCH_JAVA_HOME=/path/to/jdk-21 ./watch/build.sh
```

Preview the reference watch screens locally by opening [`watch-preview/gallery.html`](watch-preview/gallery.html) in a browser.

## License

Released under the [MIT License](LICENSE).
