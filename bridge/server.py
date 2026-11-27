import ipaddress
import json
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
from urllib.parse import unquote

from .credentials import HEX, tls_files
from .errors import InvalidModelSelection, InvalidPermissionMode, StaleApproval, UnknownThread, UnsupportedDecision
from .threads import valid_thread_id

LOG = logging.getLogger("t3-watch-bridge")
STATE_CACHE_SECONDS = 3
MAX_REQUEST = 2048
MAX_CONNECTIONS = 12
CONNECTION_DEADLINE = 12
CLIENT_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
))
ROUTES = {
    "/v1/state": "GET",
    "/v1/pair": "POST",
    "/v1/approvals/decision": "POST",
    "/v1/threads/permissions": "POST",
    "/v1/threads/model": "POST",
}
MESSAGES_PREFIX = "/v1/threads/messages/"


def _message_thread_id(path):
    if path.startswith(MESSAGES_PREFIX):
        encoded = path[len(MESSAGES_PREFIX):]
        if len(encoded) <= 600:
            thread_id = unquote(encoded)
            if valid_thread_id(thread_id):
                return thread_id
    return None


def route_method(path):
    return ROUTES.get(path) or ("GET" if _message_thread_id(path) is not None else None)


def error(status, message, code=None):
    data = {"error": message}
    if code is not None:
        data["code"] = code
    return status, data


class Bridge:
    def __init__(self, credentials, usage, approvals, permissions=None, *, get_shell=None, messages=None):
        self.credentials = credentials
        self.usage = usage
        self.approvals = approvals
        self.permissions = permissions
        self.get_shell = get_shell
        self.messages = messages
        self.lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="t3-watch-state")
        self.cached = None
        self.cached_at = 0.0
        self.revision = 0

    def state(self):
        with self.refresh_lock:
            with self.lock:
                if self.cached is not None and time.monotonic() - self.cached_at < STATE_CACHE_SECONDS:
                    return self.cached
                revision = self.revision
            state = self.read_state()
            with self.lock:
                if self.revision == revision:
                    self.cached = state
                    self.cached_at = time.monotonic()
            return state

    def read_state(self):
        state = {"usage": [], "approvals": []}
        usage = self.executor.submit(self.usage.snapshot)
        shell = None
        shell_issue = False
        if self.get_shell is not None:
            try:
                shell = self.get_shell()
            except Exception as exc:
                LOG.warning("T3 thread snapshot unavailable (%s)", type(exc).__name__)
                shell_issue = True

        def read(name, func, **kwargs):
            try:
                state[name] = func(**kwargs)
            except Exception as exc:
                LOG.warning("%s unavailable (%s)", name, type(exc).__name__)
                state[name + "_error"] = f"T3 Code {name} is temporarily unavailable."

        if shell_issue:
            state["approvals_error"] = "T3 Code approvals are temporarily unavailable."
            if self.permissions is not None:
                state["threads_error"] = "T3 Code threads are temporarily unavailable."
        else:
            shared = {} if shell is None else {"shell": shell}
            pending = self.executor.submit(self.approvals.list_pending, **shared)
            threads = (self.executor.submit(self.permissions.list_threads, **shared)
                       if self.permissions is not None else None)
            read("approvals", pending.result)
            if threads is not None:
                read("threads", threads.result)
        read("usage", usage.result)
        if self.permissions is not None and hasattr(self.permissions, "list_catalog"):
            read("catalog", self.permissions.list_catalog)
        if not shell_issue and "usage_error" not in state and hasattr(self.usage, "active_usage"):
            try:
                shared = {} if shell is None else {"shell": shell}
                active = self.usage.active_usage(state["usage"], **shared)
                if active is not None:
                    state["active_usage"] = active
            except Exception as exc:
                LOG.warning("active_usage unavailable (%s)", type(exc).__name__)
        state["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        return state

    def invalidate(self):
        with self.lock:
            self.revision += 1
            self.cached = None

    def handle(self, method, path, bearer, body=None, *, before_write=None):
        """Dispatch a request after transport parsing and before response encoding."""
        if route_method(path) != method:
            return error(HTTPStatus.NOT_FOUND, "Unknown endpoint.")
        if not isinstance(bearer, str) or not HEX.fullmatch(bearer):
            return error(HTTPStatus.UNAUTHORIZED, "Watch pairing required.")
        if path == "/v1/pair":
            token = (body or {}).get("token")
            if not isinstance(token, str) or not self.credentials.can_pair(bearer, token):
                return error(HTTPStatus.UNAUTHORIZED, "Pairing code expired or already used.")
            operation = lambda: self.pair(bearer, token)
        else:
            write = method == "POST"
            chat = not write and path != "/v1/state"
            standard_pairing = write or chat
            if not self.credentials.authorized(bearer, write=standard_pairing):
                if standard_pairing and self.credentials.authorized(bearer, touch=False):
                    if chat:
                        return error(HTTPStatus.FORBIDDEN, "Messages require a standard pairing.", "chat_pairing_required")
                    return error(HTTPStatus.FORBIDDEN, "This watch has read-only access.", "watch_read_only")
                return error(HTTPStatus.UNAUTHORIZED, "Watch pairing required.")
            if not write:
                if chat:
                    return self.thread_messages(_message_thread_id(path))
                return HTTPStatus.OK, self.state()
            operation = {
                "/v1/approvals/decision": self.decision,
                "/v1/threads/permissions": self.set_permissions,
                "/v1/threads/model": self.set_model,
            }[path]
        if before_write is not None:
            rejection = before_write()
            if rejection is not None:
                return rejection
        return operation() if path == "/v1/pair" else operation(body or {})

    def pair(self, bootstrap, token):
        if not self.credentials.pair(bootstrap, token):
            return error(HTTPStatus.UNAUTHORIZED, "Pairing code expired or already used.")
        return HTTPStatus.OK, {"ok": True}

    def thread_messages(self, thread_id):
        if self.messages is None:
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "Thread messages are unavailable.")
        try:
            return HTTPStatus.OK, self.messages.read(thread_id)
        except UnknownThread:
            return error(HTTPStatus.NOT_FOUND, "This thread is no longer available.", "thread_unavailable")
        except Exception as exc:
            LOG.warning("T3 thread messages unavailable (%s)", type(exc).__name__)
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "T3 Code messages are temporarily unavailable.")

    def decision(self, body):
        request_id, decision = body.get("id"), body.get("decision")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 512 or decision not in ("approve", "deny"):
            return error(HTTPStatus.BAD_REQUEST, "Invalid approval decision.")
        try:
            self.approvals.decide(request_id, decision)
        except StaleApproval:
            return error(HTTPStatus.CONFLICT, "This request is no longer pending.", "approval_stale")
        except UnsupportedDecision:
            return error(HTTPStatus.CONFLICT, "This decision is unavailable for the current request.", "approval_unsupported")
        except Exception as exc:
            LOG.warning("T3 decision unavailable (%s)", type(exc).__name__)
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "T3 Code could not confirm this decision. Refresh the request.")
        finally:
            self.invalidate()
        LOG.info("T3 Code acknowledged an explicit %s from a paired watch", decision)
        return HTTPStatus.OK, {"ok": True}

    def set_permissions(self, body):
        thread_id, mode = body.get("id"), body.get("mode")
        if (not isinstance(thread_id, str) or not 1 <= len(thread_id) <= 200
                or mode not in ("approval-required", "auto-accept-edits", "full-access")):
            return error(HTTPStatus.BAD_REQUEST, "Invalid permission update.")
        if self.permissions is None:
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "Thread permissions are unavailable.")
        try:
            self.permissions.set_mode(thread_id, mode)
        except InvalidPermissionMode:
            return error(HTTPStatus.BAD_REQUEST, "Invalid permission update.")
        except UnknownThread:
            return error(HTTPStatus.CONFLICT, "This thread is no longer available.")
        except Exception as exc:
            LOG.warning("T3 permission update unavailable (%s)", type(exc).__name__)
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "T3 Code could not update permissions. Refresh the thread list.")
        finally:
            self.invalidate()
        LOG.info("T3 Code updated thread permissions from a paired watch")
        return HTTPStatus.OK, {"ok": True}

    def set_model(self, body):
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
            return error(HTTPStatus.BAD_REQUEST, "Invalid model update.")
        if self.permissions is None:
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "Thread model switching is unavailable.")
        try:
            self.permissions.set_model(thread_id, provider_id, model_id, option_id, option_value)
        except InvalidModelSelection:
            return error(HTTPStatus.BAD_REQUEST, "Invalid model selection.")
        except UnknownThread:
            return error(HTTPStatus.CONFLICT, "This thread is no longer available.")
        except Exception as exc:
            LOG.warning("T3 model switch unavailable (%s)", type(exc).__name__)
            return error(HTTPStatus.SERVICE_UNAVAILABLE, "T3 Code could not switch models. Refresh the thread list.")
        finally:
            self.invalidate()
        LOG.info("T3 Code switched thread model from a paired watch")
        return HTTPStatus.OK, {"ok": True}

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)


def interrupt_connection(connection):
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, tls, bridge, *, connection_deadline=CONNECTION_DEADLINE):
        self.tls = tls
        self.bridge = bridge
        self.connection_deadline = connection_deadline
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
        deadline = None
        try:
            request.settimeout(min(8, self.connection_deadline))
            connection = self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            # Shutting down the socket also interrupts buffered HTTP header reads.
            deadline = threading.Timer(self.connection_deadline, interrupt_connection, args=(connection,))
            deadline.daemon = True
            deadline.start()
            connection.do_handshake()
            self.finish_request(connection, address)
        except (TimeoutError, ConnectionError, ssl.SSLError):
            pass
        except Exception as exc:
            LOG.error("HTTPS request failed (%s)", type(exc).__name__)
        finally:
            if deadline is not None:
                deadline.cancel()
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
        return headers[0][7:]

    def body(self):
        lengths = self.headers.get_all("Content-Length", [])
        size = int(lengths[0]) if len(lengths) == 1 else 0
        if not 0 < size <= MAX_REQUEST or self.headers.get("Transfer-Encoding") is not None:
            raise ValueError()
        if self.headers.get_content_type() != "application/json":
            raise ValueError()
        body = json.loads(self.rfile.read(size).decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError()
        return body

    def do_GET(self):
        self.respond(*self.server.bridge.handle("GET", self.path, self.bearer()))

    def do_POST(self):
        try:
            body = self.body()
        except (ValueError, RecursionError):
            self.respond(*error(HTTPStatus.BAD_REQUEST, "Invalid request."))
            return
        self.respond(*self.server.bridge.handle("POST", self.path, self.bearer(), body))


def serve(address, bridge, remote=None):
    cert, key = tls_files(bridge.credentials.directory)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    with Server(address, tls, bridge) as server:
        if remote is not None:
            from .relay import Relay

            Relay(bridge, remote).start()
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
