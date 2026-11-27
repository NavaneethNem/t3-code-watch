"""Local client for T3 Code's orchestration v2 API."""

import asyncio
import ipaddress
import json
import os
import uuid
from pathlib import Path

import aiohttp


class T3Error(RuntimeError):
    """T3 rejected a request or could not be reached."""

    def __init__(self, message, *, status=None, tag=None):
        super().__init__(message)
        self.status = status
        self.tag = tag


class T3Client:
    def __init__(self, token, runtime_path=None, *, timeout=15):
        if not token or not token.isascii() or any(char.isspace() for char in token):
            raise ValueError("A scoped T3 bearer token is required.")
        base_dir = Path(os.environ.get("T3CODE_HOME", Path.home() / ".t3"))
        self._token = token
        self._runtime_path = Path(runtime_path or base_dir / "userdata" / "server-runtime.json")
        self._timeout = timeout

    def _origin(self):
        try:
            runtime = json.loads(self._runtime_path.read_text(encoding="utf-8"))
            host = runtime["host"]
            port = runtime["port"]
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("Invalid port")
            if host == "localhost":
                host = "127.0.0.1"
            address = ipaddress.ip_address(host)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise T3Error("T3 Code's local server information is unavailable.") from error

        # A server bound to every interface still accepts its loopback address.
        # Keep the host bearer credential off the network.
        if address.is_unspecified:
            address = ipaddress.ip_address("::1" if address.version == 6 else "127.0.0.1")
        if not address.is_loopback:
            raise T3Error("T3 Code must listen on a loopback interface.")
        address_text = f"[{address}]" if address.version == 6 else str(address)
        return f"http://{address_text}:{port}"

    def _session(self):
        trace = aiohttp.TraceConfig()

        async def reject_redirect(*_):
            raise T3Error("T3 Code redirected a local API request.")

        trace.on_request_redirect.append(reject_redirect)
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._timeout),
            headers={
                "Authorization": f"Bearer {self._token}",
                "X-T3-Orchestration-Protocol": "2",
            },
            trace_configs=[trace],
        )

    def get(self, path):
        if not path.startswith("/api/"):
            raise ValueError("A local T3 API path is required.")
        return asyncio.run(self._get(path))

    async def _get(self, path):
        try:
            async with self._session() as session:
                async with session.get(self._origin() + path, allow_redirects=False) as response:
                    if response.status != 200:
                        raise T3Error(f"T3 Code returned HTTP {response.status}.", status=response.status)
                    return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            raise T3Error("Could not read the T3 Code API.") from error

    def rpc(self, method, payload):
        return asyncio.run(self._rpc(method, payload))

    async def _rpc(self, method, payload):
        request_id = uuid.uuid4().hex
        request = {
            "_tag": "Request",
            "id": request_id,
            "tag": method,
            "payload": payload,
            "headers": [],
        }
        try:
            async with asyncio.timeout(self._timeout), self._session() as session:
                async with session.ws_connect(
                    self._origin() + "/ws?orchestrationProtocol=2", max_msg_size=16 * 1024 * 1024,
                ) as socket:
                    await socket.send_json(request)
                    async for message in socket:
                        if message.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                            continue
                        decoded = json.loads(message.data)
                        responses = decoded if isinstance(decoded, list) else [decoded]
                        for response in responses:
                            if not isinstance(response, dict):
                                continue
                            tag = response.get("_tag")
                            if tag == "Exit" and response.get("requestId") == request_id:
                                return self._exit_value(response["exit"])
                            if tag == "Defect":
                                raise T3Error("T3 Code encountered an RPC error.")
        except aiohttp.WSServerHandshakeError as error:
            raise T3Error(f"T3 Code returned HTTP {error.status}.", status=error.status) from error
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            raise T3Error("Could not reach the T3 Code RPC server.") from error
        raise T3Error("T3 Code closed the connection before replying.")

    @staticmethod
    def _exit_value(exit_message):
        if exit_message.get("_tag") == "Success":
            return exit_message.get("value")
        for cause in exit_message.get("cause", []):
            error = cause.get("error")
            if isinstance(error, dict):
                raise T3Error(
                    error.get("detail") or error.get("message") or "T3 Code rejected the request.",
                    tag=error.get("_tag"),
                )
        raise T3Error("T3 Code could not complete the request.")

    def dispatch(self, command):
        return self.rpc("orchestration.dispatchCommand", command)
