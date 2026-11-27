import argparse
import hashlib
import ipaddress
import json
import logging
import os
import re
import ssl
import subprocess
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

from .credentials import Credentials, state_dir, tls_files
from .host import HostT3, write_private
from .t3 import T3Error

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}\Z")


def cli():
    parser = argparse.ArgumentParser(prog="t3-watchctl", description="Manage the T3 Code Watch bridge.")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("init", help="Initialize local TLS and network settings.")
    setup.add_argument("--bind", type=ipaddress.IPv4Address)
    setup.add_argument("--port", type=int)
    setup.add_argument("--endpoint", type=endpoint)
    commands.add_parser("serve", help="Run the pinned HTTPS bridge.")
    pair = commands.add_parser("pair", help="Print a private, single-use watch pairing URI.")
    pair.add_argument("--label", type=label, default="Galaxy Watch 6")
    pair.add_argument("--endpoint", type=endpoint)
    pair.add_argument("--lan", action="store_true", help="Pair to the direct local network address.")
    relay = commands.add_parser("relay", help="Configure the dedicated remote watch relay.")
    relay_sub = relay.add_subparsers(dest="relay_command", required=True)
    relay_sub.add_parser("prepare").add_argument("bindings_file")
    relay_sub.add_parser("set-url").add_argument("url")
    commands.add_parser("devices", help="List paired watches.")
    revoke = commands.add_parser("revoke", help="Revoke access by watch label.")
    revoke.add_argument("label", type=label)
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


def local_endpoint(port):
    try:
        routes = json.loads(subprocess.check_output(["ip", "-json", "-4", "route", "show", "default"], text=True))
        address = next(route["prefsrc"] for route in routes if route.get("prefsrc"))
        address = ipaddress.IPv4Address(address)
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        address = ipaddress.IPv4Address("127.0.0.1")
    return f"https://{address}:{port}"


def run(args):
    from .approvals import Approvals, StaleApproval, UnsupportedDecision
    from .permissions import InvalidModelSelection, InvalidPermissionMode, Permissions, UnknownThread
    from .relay import normalize_endpoint, prepare, relay_pairing_fields, relay_settings
    from .server import Bridge, serve
    from .usage import Usage

    credentials = Credentials(state_dir())
    settings_path = credentials.directory / "network.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    if args.command == "init":
        port = args.port if args.port is not None else settings.get("port", 38463)
        if not 1024 <= port <= 65535:
            raise ValueError("Use a port between 1024 and 65535.")
        tls_files(credentials.directory, create=True)
        write_private(settings_path, {"bind": str(args.bind or settings.get("bind", "0.0.0.0")),
                                      "port": port, "endpoint": args.endpoint or settings.get("endpoint")})
        return
    if args.command == "relay":
        if args.relay_command == "prepare":
            prepare(credentials.directory, args.bindings_file)
        else:
            remote = relay_settings(credentials.directory)
            if remote is None:
                raise ValueError("Prepare relay credentials before setting the URL.")
            remote["endpoint"] = normalize_endpoint(args.url)
            write_private(credentials.directory / "relay.json", remote)
        return
    if args.command == "devices":
        for name, created in credentials.devices():
            print(name, datetime.fromtimestamp(created, UTC).isoformat())
        return
    if args.command == "revoke":
        count = credentials.revoke(args.label)
        print(f"Revoked {count} paired device credential(s) for {args.label}.")
        return
    if args.command == "pair":
        remote = relay_settings(credentials.directory)
        if not args.lan and args.endpoint is None and remote and remote.get("endpoint"):
            fields = relay_pairing_fields(credentials.directory, remote)
        else:
            cert, _ = tls_files(credentials.directory)
            fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))).hexdigest()
            host = args.endpoint or settings.get("endpoint") or local_endpoint(settings["port"])
            fields = {"endpoint": host, "fingerprint": fingerprint}
        bootstrap = credentials.issue(args.label)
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
        print("Watch endpoint", settings.get("endpoint") or local_endpoint(settings["port"]))
        remote = relay_settings(credentials.directory)
        if remote and remote.get("endpoint"):
            print("Remote relay configured.")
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
        StaleApproval,
        UnsupportedDecision,
        Permissions(t3, config_fn=usage.config),
        UnknownThread,
        InvalidPermissionMode,
        InvalidModelSelection,
    )
    remote = relay_settings(credentials.directory)
    serve((settings["bind"], settings["port"]), bridge, remote if remote and remote.get("endpoint") else None)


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
