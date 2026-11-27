import argparse
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

from .credentials import Credentials, state_dir, tls_days_remaining, tls_files, tls_public_key_pin
from .host import HostT3, write_private
from .t3 import T3Error

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}\Z")
DEVICE_ID = re.compile(r"[0-9a-f]{32}\Z")


def cli():
    parser = argparse.ArgumentParser(prog="t3-watchctl", description="Manage the T3 Code Watch bridge.")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("init", help="Initialize local TLS and network settings.")
    setup.add_argument("--bind", type=ipaddress.IPv4Address)
    setup.add_argument("--port", type=int)
    setup.add_argument("--endpoint", type=endpoint)
    setup.add_argument(
        "--lan", action="store_true",
        help="Listen on all LAN interfaces (0.0.0.0) even when remote relay is configured.",
    )
    setup.add_argument(
        "--renew", action="store_true",
        help="Renew the LAN TLS certificate while keeping the existing public key pin.",
    )
    commands.add_parser("serve", help="Run the pinned HTTPS bridge.")
    pair = commands.add_parser("pair", help="Print a private, single-use watch pairing URI.")
    pair.add_argument("--label", type=label, default="Galaxy Watch 6")
    pair.add_argument("--endpoint", type=endpoint)
    pair.add_argument("--lan", action="store_true", help="Pair to the direct local network address.")
    pair.add_argument(
        "--read-only", action="store_true",
        help="Issue a read-only watch credential that cannot approve or edit threads.",
    )
    relay = commands.add_parser("relay", help="Configure the dedicated remote watch relay.")
    relay_sub = relay.add_subparsers(dest="relay_command", required=True)
    relay_sub.add_parser("prepare").add_argument("bindings_file")
    relay_sub.add_parser("set-url").add_argument("url")
    commands.add_parser("devices", help="List paired watches.")
    revoke = commands.add_parser("revoke", help="Revoke access by device ID or watch label.")
    revoke.add_argument("target", metavar="ID_OR_LABEL", type=device_or_label)
    commands.add_parser("doctor", help="Check the host bridge's connection to T3 Code.")
    return parser.parse_args()


def endpoint(value):
    parsed = urlsplit(value)
    try:
        if (parsed.scheme != "https" or parsed.hostname is None or not parsed.port
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None
                or not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname)):
            raise ValueError()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use an HTTPS hostname or IPv4 address and explicit port.") from exc
    return f"https://{parsed.hostname}:{parsed.port}"


def label(value):
    if not LABEL.fullmatch(value):
        raise argparse.ArgumentTypeError("Use a watch label of up to 40 letters, digits, spaces, dots, dashes or underscores.")
    return value


def device_or_label(value):
    if DEVICE_ID.fullmatch(value) or LABEL.fullmatch(value):
        return value
    raise argparse.ArgumentTypeError(
        "Use a 32-character hex device ID or a watch label of up to 40 letters, digits, spaces, dots, dashes or underscores."
    )


def local_endpoint(port):
    try:
        routes = json.loads(subprocess.check_output(["ip", "-json", "-4", "route", "show", "default"], text=True))
        address = next(route["prefsrc"] for route in routes if route.get("prefsrc"))
        address = ipaddress.IPv4Address(address)
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        address = ipaddress.IPv4Address("127.0.0.1")
    return f"https://{address}:{port}"


def _format_ts(ts):
    if ts is None:
        return "never"
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _effective_bind(settings, remote):
    bind_host = settings["bind"]
    if remote and remote.get("endpoint") and bind_host == "0.0.0.0" and not settings.get("explicit_bind"):
        return "127.0.0.1"
    return bind_host


def run(args):
    from .approvals import Approvals
    from .messages import ThreadMessages
    from .permissions import Permissions
    from .relay import prepare, relay_pairing_fields, relay_reachable, relay_settings, set_endpoint
    from .server import Bridge, serve
    from .usage import Usage

    credentials = Credentials(state_dir())
    settings_path = credentials.directory / "network.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    if args.command == "init":
        port = args.port if args.port is not None else settings.get("port", 38463)
        if not 1024 <= port <= 65535:
            raise ValueError("Use a port between 1024 and 65535.")
        if args.lan and args.bind is not None and str(args.bind) == "127.0.0.1":
            raise ValueError("Cannot combine --lan with loopback --bind 127.0.0.1.")
        remote = relay_settings(credentials.directory)
        remote_configured = bool(remote and remote.get("endpoint"))
        if args.bind is not None:
            bind = str(args.bind)
            explicit_bind = True
        elif args.lan:
            bind = "0.0.0.0"
            explicit_bind = True
        elif settings.get("explicit_bind") or (
            settings.get("bind") not in (None, "0.0.0.0", "127.0.0.1")
        ):
            bind = settings["bind"]
            explicit_bind = True
        else:
            bind = "127.0.0.1" if remote_configured else "0.0.0.0"
            explicit_bind = False
        tls_files(credentials.directory, create=not args.renew, renew=args.renew)
        write_private(settings_path, {
            "bind": bind,
            "port": port,
            "endpoint": args.endpoint if args.endpoint is not None else settings.get("endpoint"),
            "explicit_bind": explicit_bind,
        })
        if args.renew:
            days = tls_days_remaining(credentials.directory)
            pin = tls_public_key_pin(credentials.directory)
            print(f"Renewed LAN TLS certificate ({days} day(s) remaining, pin {pin}).")
        return
    if args.command == "relay":
        if args.relay_command == "prepare":
            prepare(credentials.directory, args.bindings_file)
        else:
            set_endpoint(credentials.directory, args.url)
            if settings and not settings.get("explicit_bind") and settings.get("bind") == "0.0.0.0":
                write_private(settings_path, {**settings, "bind": "127.0.0.1", "explicit_bind": False})
        return
    if args.command == "devices":
        devices = credentials.devices()
        if not devices:
            print("No paired watches.")
            return
        label_width = max(len("LABEL"), *(len(device.label) for device in devices))
        print(f"{'ID':32}  {'LABEL':<{label_width}}  {'ACCESS':6}  {'CREATED':20}  {'LAST_SEEN':20}  EXPIRES")
        for device in devices:
            access = "ro" if device.read_only else "rw"
            created = _format_ts(device.created)
            last_seen = _format_ts(device.last_seen)
            expires = _format_ts(device.expires_at)
            print(f"{device.id:32}  {device.label:<{label_width}}  {access:6}  {created:20}  {last_seen:20}  {expires}")
        return
    if args.command == "revoke":
        if DEVICE_ID.fullmatch(args.target):
            count = credentials.revoke_device(args.target)
            if count == 0:
                count = credentials.revoke(args.target)
        else:
            count = credentials.revoke(args.target)
        print(f"Revoked {count} paired device credential(s) for {args.target}.")
        return
    if args.command == "pair":
        remote = relay_settings(credentials.directory)
        if not args.lan and args.endpoint is None and remote and remote.get("endpoint"):
            fields = relay_pairing_fields(credentials.directory, remote)
        else:
            pin = tls_public_key_pin(credentials.directory)
            port = settings.get("port", 38463)
            host = args.endpoint or settings.get("endpoint") or local_endpoint(port)
            fields = {"endpoint": host, "public_key_pin": pin}
            if args.lan and settings and _effective_bind(settings, remote) == "127.0.0.1":
                print(
                    "Note: the bridge currently binds 127.0.0.1 (relay-only). Run 't3-watchctl init --lan' to also accept LAN connections.",
                    file=sys.stderr,
                )
        bootstrap = credentials.issue(args.label, read_only=args.read_only)
        print("t3watch://pair?" + urlencode({**fields, "bootstrap": bootstrap}))
        return
    t3 = HostT3(credentials.directory)
    usage = Usage(rpc=t3.rpc, get=t3.get)
    if args.command == "doctor":
        snapshot = t3.get("/api/orchestration/shell?omitIdleSubagents=1")
        providers = usage.providers()
        print(f"T3 Code connected. {len(snapshot['threads'])} thread(s), {len(providers)} provider(s).")
        for row in usage.snapshot(wait=True):
            used = f"{row['used_percent']}% used" if "used_percent" in row else "unavailable"
            print(f"{row['provider']} · {row['label']} · {used} ({row['status']})")
        try:
            days = tls_days_remaining(credentials.directory)
        except ValueError as exc:
            print(f"WARNING: {exc}")
        else:
            if days < 0:
                print(f"WARNING: LAN TLS certificate expired {-days} day(s) ago. Run: t3-watchctl init --renew")
            elif days < 30:
                print(f"WARNING: LAN TLS certificate expires in {days} day(s). Run: t3-watchctl init --renew")
            else:
                print(f"LAN TLS certificate valid for {days} day(s).")
        remote = relay_settings(credentials.directory)
        remote_active = bool(remote and remote.get("endpoint"))
        port = settings.get("port", 38463)
        bind_host = _effective_bind(settings, remote) if settings else None
        if not remote_active or (bind_host is not None and bind_host != "127.0.0.1"):
            print("Watch endpoint", settings.get("endpoint") or local_endpoint(port))
        elif settings:
            print(f"Local bridge bound to 127.0.0.1:{port} (relay-only).")
        if remote_active:
            reachable = relay_reachable(credentials.directory, remote)
            if reachable:
                print(f"Remote relay reachable at {remote['endpoint']}.")
            else:
                print(f"WARNING: Remote relay configured at {remote['endpoint']}, but live check failed.")
        return
    if not settings:
        raise ValueError("Run the host installer before starting the bridge.")
    try:
        usage.snapshot()
    except T3Error:
        pass
    bridge = Bridge(
        credentials,
        usage,
        Approvals(t3),
        Permissions(t3, config_fn=usage.config),
        get_shell=lambda: t3.get("/api/orchestration/shell?omitIdleSubagents=1"),
        messages=ThreadMessages(t3),
    )
    remote = relay_settings(credentials.directory)
    active_remote = remote if remote and remote.get("endpoint") else None
    serve((_effective_bind(settings, active_remote), settings["port"]), bridge, active_remote)


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        run(cli())
    except (OSError, ValueError, KeyError, T3Error, subprocess.SubprocessError) as exc:
        raise SystemExit(f"T3 Code Watch Bridge: {exc}") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
