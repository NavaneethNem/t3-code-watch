# T3 Code Watch — Open-source Wear OS smartwatch app for T3 Code

T3 Code Watch is an open-source Wear OS client for [T3 Code](https://github.com/pingdotgg/t3code). The smartwatch app lets you review shell command approvals, read agent replies, and check model usage limits from your wrist. A local HTTPS bridge connects to T3 Code on your Linux computer. An optional zero-knowledge relay carries end-to-end encrypted requests over Wi-Fi or LTE when your watch is away from the computer's network.

[GitHub Pages](https://navaneethnem.github.io/t3-code-watch/) · [Releases](https://github.com/NavaneethNem/t3-code-watch/releases) · [Installation](#installation--setup) · [Watch pairing](#pairing-your-wear-os-watch)

## Features

- **Remote shell command approvals.** Review the command, thread and working directory before approving it once or denying it. The watch asks for confirmation, and the bridge checks that the same request is still pending in T3 Code.
- **Read recent agent replies.** Open **Threads → a thread → Messages** to read up to 16 recent user and agent messages. The view refreshes about every 12 seconds while open. Tap a long bubble to expand it. The bridge limits each message to 2,400 characters. Open T3 Code for the full history.
- **Model usage limits.** See percentages and reset times for available provider windows, including session, weekly or monthly allowances. Fresh, stale and unavailable readings are marked on the watch.
- **Thread controls.** Use **Model & thinking** to select an available provider, model and thinking level for the next turn. Use **Permissions** to confirm a change to **Supervised**, **Auto-accept edits**, or **Full access**.
- **Wear OS Tile and watch face complication.** Add **T3 Code Status** for the active model's quota and pending approval count. The complication supports short- and long-text slots.
- **On-watch alerts.** Enable **Approvals** and **90% limits** in **Settings → Alerts**. The watch creates notifications from refreshes in the app, Tile, complication and scheduled background checks. Android can defer background checks during Doze. Approval notifications hide command details on the lock screen and open the review screen when tapped.

[Reference watch screens](watch-preview/gallery.html)

## Architecture

| Component | Role |
| --- | --- |
| [Wear OS app](watch/) | Standalone Java app with a Tile and complication. It uses a device token stored with Android Keystore protection. |
| [Linux HTTPS bridge](bridge/) | Python service that reads local T3 Code state and submits explicit approval, model and permission changes. It discovers the T3 Code port from `${T3CODE_HOME:-$HOME/.t3}/userdata/server-runtime.json` and uses loopback HTTP and WebSocket orchestration v2. The host's scoped T3 credential stays on the host. |
| [Cloudflare Worker relay](relay/) | Optional Worker and Durable Object. The bridge opens an outbound WebSocket to `/host`. The watch sends encrypted packets over HTTPS to `POST /v1/rpc`. Cloudflare forwards the ciphertext between them. |

### Direct Wi-Fi and remote Wi-Fi or LTE

- **Direct:** The watch connects to the bridge over pinned HTTPS on TCP `38463` by default. The bridge accepts IPv4 loopback, RFC 1918 and CGNAT source addresses. Use a reachable host IPv4 address for LAN or Tailscale pairing.
- **Remote:** The relay origin uses public HTTPS on port `443`. The bridge connects outbound, so remote access needs no inbound router port forwarding. Watch requests and bridge replies use AES-256-GCM with per-request key material wrapped by the bridge's RSA-3072 public key using RSA-OAEP. The Worker authenticates the watch and host with separate relay secrets and can see connection metadata. It forwards encrypted command, quota and message contents.
- **Local credentials:** The bridge automatically requests `orchestration:read` and `orchestration:operate` from the local `t3` CLI. Pairing codes are single-use and expire after 15 minutes. Paired watch tokens expire after 365 days and can be revoked sooner. The bridge stores watch token hashes in its private state directory.

## Prerequisites

- **Linux host:** T3 Code running locally, with a `t3` CLI that supports `t3 auth session issue`. The bridge uses `t3` on the service's `PATH` or `~/.t3/bin/t3`. Install Python 3.11 or later, with `venv` and `pip` if the system Python lacks `aiohttp` or `cryptography`. The installer needs a running systemd user session.
- **Watch:** A Wear OS smartwatch with Android API 30 or later, such as Galaxy Watch 6. Use Android SDK Platform-Tools for ADB. Wireless ADB availability and menus vary by watch and OS version.
- **Building from source:** Android SDK Platform 35, Build Tools 36.0.0, JDK 17 or 21, OpenSSL, and `flock`. Use the checked-in Gradle wrapper. Put a JDK on `PATH` for `javac` and `keytool`. Android SDK Command-line Tools provide `sdkmanager`; you can also install the SDK packages from Android Studio.
- **Optional remote access:** A Cloudflare account with Workers, Durable Objects, a `workers.dev` subdomain, and an authenticated [Wrangler CLI](https://developers.cloudflare.com/workers/wrangler/).

## Installation & Setup

### 1. Install the bridge

```sh
git clone https://github.com/NavaneethNem/t3-code-watch.git
cd t3-code-watch
./scripts/install-host.sh
~/.local/bin/t3-watchctl doctor
```

The installer writes `~/.local/bin/t3-watchctl`, installs the bridge under `${XDG_DATA_HOME:-$HOME/.local/share}/t3-watch-bridge`, and starts `t3-watch-bridge.service` as a systemd user service. State lives under `${XDG_STATE_HOME:-$HOME/.local/state}/t3-watch-bridge`. Set `T3CODE_HOME` before running the installer if T3 Code uses a custom home directory.

A new LAN-only setup binds to `0.0.0.0:38463`. Configuring the relay changes an implicit LAN bind to `127.0.0.1:38463`. Use `./scripts/install-host.sh --lan` to explicitly keep LAN access alongside the relay, or `--bind HOST_IPV4` to select a specific interface. Use `--port PORT` to choose a TCP port from 1024 through 65535. These options configure the bridge listener.

### 2. Choose LAN access or deploy the optional relay

For LAN access, keep the watch and computer on a network that lets them reach each other. When pairing, supply the computer's reachable IP and the bridge port. To save a default advertised endpoint, run `./scripts/install-host.sh --endpoint https://HOST_IPV4:38463` with your own host address. The endpoint setting changes what the watch connects to, independently of the listen address.

For remote access, run the following from the checkout on your Linux host.

```sh
wrangler login
./scripts/enable-remote.sh
~/.local/bin/t3-watchctl doctor
```

The script installs or updates the bridge, creates or reuses the relay credentials, deploys the `t3-watch-relay` Worker with `WATCH_HOST_ACCESS` and `WATCH_CLIENT_ACCESS`, saves the returned `https://t3-watch-relay.<subdomain>.workers.dev` origin, and restarts the bridge. Set `WRANGLER` to the executable's full path if it is outside `PATH`. Once configured, new watch pairings use the relay by default.

### 3. Prepare an APK

Use `t3-code-watch.apk` from [GitHub Releases](https://github.com/NavaneethNem/t3-code-watch/releases) if available. It uses the manual pairing flow below. For the automatic pairing flow, build from source with the installer.

To build your own signed APK for manual pairing or an upgrade, install the required Android SDK packages and run the build script.

```sh
sdkmanager "platform-tools" "platforms;android-35" "build-tools;36.0.0"
./watch/build.sh
```

The default output is `watch/build/t3-code-watch.apk`. The build script resolves the SDK through `ANDROID_SDK_ROOT`, `ANDROID_HOME`, then `$HOME/Android/Sdk`. `T3_WATCH_JAVA_HOME` selects the JDK used by Gradle. `T3_ANDROID_BUILD_TOOLS` overrides `36.0.0`, and `T3_WATCH_APK` overrides the output path. Keep the local signing files under `${XDG_STATE_HOME:-$HOME/.local/state}/t3-watch-bridge/signing` for upgrades of your own builds.

`install-watch.sh` sets `T3_WATCH_ENROLLMENT_FILE` and `T3_WATCH_APK` for its private build. When an enrollment file is supplied, `build.sh` requires an output path other than the default APK. It sets the Gradle inputs `T3_WATCH_BUILD_DIR` and `T3_WATCH_ASSET_DIR` to keep the enrollment build in temporary storage.

## Pairing Your Wear OS Watch

### Connect ADB to the watch

Enable developer options, ADB debugging and Wireless debugging on the watch. On a network shared by the watch and your ADB computer, choose **Pair new device**. Use the pairing port shown with the code, then the connection port shown on the main Wireless debugging screen.

```sh
adb pair WATCH_IP:PAIRING_PORT
adb connect WATCH_IP:CONNECTION_PORT
adb devices -l
```

Replace `WATCH_SERIAL` in the commands below with the watch entry from `adb devices -l`. See the [Android wireless debugging guide](https://developer.android.com/training/wearables/get-started/debug-wifi) for device-specific troubleshooting.

### Option A. Build and pair automatically

Run the installer with your watch serial. Use the form without an endpoint when the relay is configured, or supply the bridge's explicit HTTPS endpoint for LAN pairing.

```sh
# Use the configured relay or the bridge's saved default endpoint.
./scripts/install-watch.sh WATCH_SERIAL

# Alternative for direct LAN pairing. Replace HOST_IPV4 with the bridge host's address.
./scripts/install-watch.sh WATCH_SERIAL https://HOST_IPV4:38463
```

Run one of the two commands. The script verifies that the ADB target reports Wear OS, creates a temporary APK with a private enrollment code, and installs it. Open **T3 Code Watch** within 15 minutes to complete the exchange. Set `T3_WATCH_CTL` only if the installer needs a different `t3-watchctl` executable.

### Option B. Install an APK and pair manually

```sh
adb -s WATCH_SERIAL install -r /path/to/t3-code-watch.apk

# Use the configured relay, if present.
~/.local/bin/t3-watchctl pair

# Alternative for direct LAN pairing.
~/.local/bin/t3-watchctl pair --lan --endpoint https://HOST_IPV4:38463
```

Generate one pairing code and paste the entire `t3watch://pair?...` URI into the watch app within 15 minutes. Treat the URI as private. Add `--read-only` to the chosen `pair` command for a status watch. It can inspect quota, approval and thread status. Reading chat, approving or denying commands, and editing thread settings require a standard pairing.

Allow notifications if you want wrist alerts. When the app shows **Connected**, you can switch off Wireless debugging. The app connects through the paired LAN endpoint or relay during normal use.

### Upgrade or migrate a pairing

- **Upgrade:** Install the updated APK with `adb -s WATCH_SERIAL install -r /path/to/t3-code-watch.apk`. A matching signing key preserves app data and pairing. Continue using the same signing source for upgrades. A GitHub release build and a self-built APK may use different keys.
- **Move a source-built LAN installation to the relay:** Enable the relay, rerun `./scripts/install-watch.sh WATCH_SERIAL` without an endpoint, then open the app and choose **Switch to relay**. The app keeps the old pairing until the new one succeeds.
- **Chat compatibility:** Update the host bridge and the watch app for chat. Run `./scripts/install-host.sh` from the updated checkout and upgrade a watch APK signed by the same key.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Watch is missing from ADB | Verify both devices are on the same Wi-Fi network and use the current connection port. Watch firmware or Wi-Fi may isolate peers. Check `adb devices -l` for stale or duplicate entries. |
| Watch cannot reach the LAN bridge | Use the Linux host's reachable IPv4 address and bridge port. Run `~/.local/bin/t3-watchctl doctor` and `systemctl --user status t3-watch-bridge.service`. With a relay enabled, choose `--lan` or `--bind` if you also need direct access. Allow the port through any local firewall for your private network. |
| Relay works intermittently or shows offline | Keep the Linux host and T3 Code awake and online. Check `doctor` and `journalctl --user -u t3-watch-bridge.service -n 50` for the bridge's connection state. Verify the watch clock if an error mentions clock skew. |
| Pairing URI expires or is rejected | Generate a fresh URI and finish enrollment within 15 minutes. For LAN pairing, confirm you used the current host address and port. |
| APK update reports a signature mismatch | Install an APK from the same signing source as the existing app. Changing signing sources requires a fresh installation and pairing. |
| Direct HTTPS certificate expired | Run `~/.local/bin/t3-watchctl init --renew` and `systemctl --user restart t3-watch-bridge.service`. Renewal retains the existing key and its SPKI pin. A legacy pairing that still uses a certificate fingerprint may need to be paired again. |
| Usage limits are missing | `doctor` shows which provider windows T3 Code can report. The Antigravity fallback probe uses `agy -p /usage --output-format json` only for a supported, authenticated personal OAuth setup and accepts a zero-turn response. |
| Chat is unavailable | Verify the watch uses a standard pairing, the thread is available in T3 Code, and the bridge and APK both support chat. |
| Background alerts arrive late | Check the watch's notification permission and **Settings → Alerts**. The background job requests a 15-minute interval, and Wear OS controls when it runs. Open the app for an immediate check. |

## Bridge CLI reference

| Command | What it does |
| --- | --- |
| `t3-watchctl init [--bind IP] [--port PORT] [--endpoint URL] [--lan] [--renew]` | Configure the listener and advertised endpoint. `--renew` replaces a LAN certificate using its existing private key. |
| `t3-watchctl serve` | Run the bridge and start the outbound relay client when configured. |
| `t3-watchctl pair [--label NAME] [--lan] [--endpoint URL] [--read-only]` | Issue a 15-minute pairing URI. `--lan` or an explicit endpoint selects a direct connection. Use `--label` to name the watch in the device list. |
| `t3-watchctl devices` | List device IDs, labels, access level and UTC timestamps. |
| `t3-watchctl revoke ID_OR_LABEL` | Revoke a watch by ID or revoke watches and pending enrollment codes by label. |
| `t3-watchctl relay prepare FILE` | Stage Worker secrets in a private file. |
| `t3-watchctl relay set-url URL` | Save the deployed relay HTTPS origin. |
| `t3-watchctl doctor` | Check local T3 Code access, quota status, TLS certificate lifetime and relay reachability. |

See the [bridge CLI](bridge/__main__.py), [HTTPS routes](bridge/server.py), [relay transport](bridge/relay.py) and [Worker](relay/worker.mjs) for the wire details.

## Development

The project contains [Java Wear OS sources](watch/src/), the [Python bridge](bridge/), the [Cloudflare Worker](relay/worker.mjs), and [setup scripts](scripts/). Run the checks below from the repository root with Python 3.11+, a JDK on `PATH` for Java relay interoperability tests, and Node.js 24 for the Worker tests.

```sh
python3 -m pip install -e .
python3 -m unittest discover -s tests -v
npm ci --prefix relay
npm test --prefix relay
./watch/build.sh
```

The [MIT license](LICENSE) applies to the project.
