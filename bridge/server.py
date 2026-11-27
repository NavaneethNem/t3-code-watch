import json
import ipaddress
import logging
import os
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .credentials import HEX, tls_files

LOG = logging.getLogger("t3-watch-bridge")
STATE_CACHE_SECONDS = 3
MAX_REQUEST = 2048
MAX_CONNECTIONS = 12
CLIENT_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
))


def timestamp():
    return datetime.now(UTC).isoformat(timespec="seconds")


class Bridge:
    def __init__(self, credentials, usage, approvals, stale_approval, unsupported_decision=ValueError,
                 permissions=None, unknown_thread=LookupError, invalid_mode=ValueError,
                 invalid_model=ValueError):
        self.credentials = credentials
        self.usage = usage
        self.approvals = approvals
        self.stale_approval = stale_approval
        self.unsupported_decision = unsupported_decision
        self.permissions = permissions
        self.unknown_thread = unknown_thread
        self.invalid_mode = invalid_mode
        self.invalid_model = invalid_model
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="t3-watch-state")
        self.cached = None
        self.cached_at = 0.0

    def state(self):
        with self.lock:
            if self.cached is not None and time.monotonic() - self.cached_at < STATE_CACHE_SECONDS:
                return self.cached
            futures = [
                ("usage", self.executor.submit(self.usage.snapshot)),
                ("approvals", self.executor.submit(self.approvals.list_pending)),
            ]
            if self.permissions is not None:
                futures.append(("threads", self.executor.submit(self.permissions.list_threads)))
            state = {"usage": [], "approvals": []}
            errors = {
                "usage": "T3 Code usage is temporarily unavailable.",
                "approvals": "T3 Code approvals are temporarily unavailable.",
                "threads": "T3 Code threads are temporarily unavailable.",
            }
            for name, future in futures:
                try:
                    state[name] = future.result()
                except Exception as exc:
                    LOG.warning("%s unavailable (%s)", name, type(exc).__name__)
                    state[name + "_error"] = errors[name]
            if self.permissions is not None and hasattr(self.permissions, "list_catalog"):
                try:
                    state["catalog"] = self.permissions.list_catalog()
                except Exception as exc:
                    LOG.warning("catalog unavailable (%s)", type(exc).__name__)
            if "usage_error" not in state and hasattr(self.usage, "active_usage"):
                try:
                    active = self.usage.active_usage(state["usage"])
                    if active is not None:
                        state["active_usage"] = active
                except Exception as exc:
                    LOG.warning("active_usage unavailable (%s)", type(exc).__name__)
            state["updated_at"] = timestamp()
            self.cached = state
            self.cached_at = time.monotonic()
            return state

    def decide(self, request_id, decision):
        try:
            self.approvals.decide(request_id, decision)
        finally:
            with self.lock:
                self.cached = None

    def set_permissions(self, thread_id, mode):
        if self.permissions is None:
            raise self.unsupported_decision("Thread permissions are unavailable.")
        try:
            self.permissions.set_mode(thread_id, mode)
        finally:
            with self.lock:
                self.cached = None

    def set_model(self, thread_id, provider_id, model_id, option_id="", option_value=""):
        if self.permissions is None or not hasattr(self.permissions, "set_model"):
            raise self.unsupported_decision("Thread model switching is unavailable.")
        try:
            self.permissions.set_model(thread_id, provider_id, model_id, option_id, option_value)
        finally:
            with self.lock:
                self.cached = None

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, tls, bridge):
        self.tls = tls
        self.bridge = bridge
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def verify_request(self, request, client_address):
        peer = ipaddress.ip_address(client_address[0])
        return any(peer in network for network in CLIENT_NETWORKS)

    def process_request_thread(self, request, address):
        connection = request
        try:
            request.settimeout(8)
            connection = self.tls.wrap_socket(request, server_side=True)
            self.finish_request(connection, address)
        except (TimeoutError, ConnectionError, ssl.SSLError):
            pass
        except Exception as exc:
            LOG.error("HTTPS request failed (%s)", type(exc).__name__)
        finally:
            self.shutdown_request(connection)
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "T3Watch"
    sys_version = ""

    def log_message(self, *_):
        pass

    def respond(self, status, payload):
        data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def bearer(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            return ""
        bearer = headers[0][7:]
        return bearer if HEX.fullmatch(bearer) else ""

    def body(self):
        lengths = self.headers.get_all("Content-Length", [])
        try:
            size = int(lengths[0]) if len(lengths) == 1 else 0
            if not 0 < size <= MAX_REQUEST or self.headers.get("Transfer-Encoding") is not None:
                raise ValueError()
            if self.headers.get_content_type() != "application/json":
                raise ValueError()
            body = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError()
            return body
        except (ValueError, RecursionError):
            self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid request."})
            return None

    def do_GET(self):
        bridge = self.server.bridge
        if not bridge.credentials.authorized(self.bearer()):
            self.respond(HTTPStatus.UNAUTHORIZED, {"error": "Watch pairing required."})
        elif self.path == "/v1/state":
            self.respond(HTTPStatus.OK, bridge.state())
        else:
            self.respond(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})

    def do_POST(self):
        bridge = self.server.bridge
        bearer = self.bearer()
        if self.path == "/v1/pair":
            self.pair(bridge, bearer)
            return
        if not bridge.credentials.authorized(bearer):
            self.respond(HTTPStatus.UNAUTHORIZED, {"error": "Watch pairing required."})
        elif self.path == "/v1/approvals/decision":
            self.decision(bridge)
        elif self.path == "/v1/threads/permissions":
            self.set_permissions(bridge)
        elif self.path == "/v1/threads/model":
            self.set_model(bridge)
        else:
            self.respond(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})

    def pair(self, bridge, bearer):
        if not bearer:
            self.respond(HTTPStatus.UNAUTHORIZED, {"error": "Pairing code required."})
            return
        body = self.body()
        if body is None:
            return
        token = body.get("token")
        if isinstance(token, str) and bridge.credentials.pair(bearer, token):
            self.respond(HTTPStatus.OK, {"ok": True})
        else:
            self.respond(HTTPStatus.UNAUTHORIZED, {"error": "Pairing code expired or already used."})

    def decision(self, bridge):
        body = self.body()
        if body is None:
            return
        request_id, decision = body.get("id"), body.get("decision")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 512 or decision not in ("approve", "deny"):
            self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid approval decision."})
            return
        try:
            bridge.decide(request_id, decision)
        except bridge.stale_approval:
            self.respond(HTTPStatus.CONFLICT, {"error": "This request is no longer pending."})
        except bridge.unsupported_decision:
            self.respond(HTTPStatus.CONFLICT, {"error": "This decision is unavailable for the current request."})
        except Exception as exc:
            LOG.warning("T3 decision unavailable (%s)", type(exc).__name__)
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "T3 Code could not confirm this decision. Refresh the request."})
        else:
            LOG.info("T3 Code acknowledged an explicit %s from a paired watch", decision)
            self.respond(HTTPStatus.OK, {"ok": True})

    def set_permissions(self, bridge):
        body = self.body()
        if body is None:
            return
        thread_id, mode = body.get("id"), body.get("mode")
        if (not isinstance(thread_id, str) or not 1 <= len(thread_id) <= 200
                or mode not in ("approval-required", "auto-accept-edits", "full-access")):
            self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid permission update."})
            return
        try:
            bridge.set_permissions(thread_id, mode)
        except bridge.invalid_mode:
            self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid permission update."})
        except (bridge.unknown_thread, bridge.unsupported_decision):
            self.respond(HTTPStatus.CONFLICT, {"error": "This thread is no longer available."})
        except Exception as exc:
            LOG.warning("T3 permission update unavailable (%s)", type(exc).__name__)
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "T3 Code could not update permissions. Refresh the thread list."})
        else:
            LOG.info("T3 Code updated thread permissions from a paired watch")
            self.respond(HTTPStatus.OK, {"ok": True})

    def set_model(self, bridge):
        body = self.body()
        if body is None:
            return
        thread_id = body.get("id")
        provider_id = body.get("provider_id")
        model_id = body.get("model")
        option_id = body.get("option_id") or ""
        option_value = body.get("option_value") or ""
        if (not isinstance(thread_id, str) or not 1 <= len(thread_id) <= 200
                or not isinstance(provider_id, str) or not 1 <= len(provider_id) <= 64
                or not isinstance(model_id, str) or not 1 <= len(model_id) <= 128
                or not isinstance(option_id, str) or len(option_id) > 64
                or not isinstance(option_value, str) or len(option_value) > 64):
            self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid model update."})
            return
        try:
            bridge.set_model(thread_id, provider_id, model_id, option_id, option_value)
        except bridge.invalid_model:
            self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid model selection."})
        except (bridge.unknown_thread, bridge.unsupported_decision):
            self.respond(HTTPStatus.CONFLICT, {"error": "This thread is no longer available."})
        except Exception as exc:
            LOG.warning("T3 model switch unavailable (%s)", type(exc).__name__)
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "T3 Code could not switch models. Refresh the thread list."})
        else:
            LOG.info("T3 Code switched thread model from a paired watch")
            self.respond(HTTPStatus.OK, {"ok": True})


def serve(address, bridge, remote=None):
    cert, key = tls_files(bridge.credentials.directory)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    with Server(address, tls, bridge) as server:
        if remote is not None:
            from .relay import Relay

            Relay(bridge.credentials.directory, remote, server.server_address).start()
        LOG.info("Listening at %s:%d (HTTPS)", *server.server_address)
        notification = os.environ.get("NOTIFY_SOCKET")
        if notification:
            if notification.startswith("@"):
                notification = "\0" + notification[1:]
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
                notifier.sendto(b"READY=1", notification)
        try:
            server.serve_forever()
        finally:
            bridge.close()
