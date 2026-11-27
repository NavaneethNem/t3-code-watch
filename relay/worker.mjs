import { DurableObject } from "cloudflare:workers";

const MAX_PACKET = 4096;
const MAX_RESPONSE = 1_400_128;
const MAX_PENDING = 12;
const RPC_TIMEOUT_MS = 16_000;
const HEADERS = { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" };
const encoder = new TextEncoder();

function equal(value, secret) {
  if (typeof secret !== "string" || !/^[0-9a-f]{64}$/.test(secret) || !/^Bearer [0-9a-f]{64}$/.test(value)) return false;
  return crypto.subtle.timingSafeEqual(encoder.encode(value), encoder.encode("Bearer " + secret));
}

function status(code) {
  return new Response(null, { status: code, headers: HEADERS });
}

async function readPacket(request) {
  const stream = request.body?.getReader();
  if (!stream) return null;
  const bytes = new Uint8Array(MAX_PACKET);
  let used = 0;
  for (;;) {
    const { done, value } = await stream.read();
    if (done) break;
    if (used + value.length > bytes.length) {
      await stream.cancel();
      return null;
    }
    bytes.set(value, used);
    used += value.length;
  }
  return used >= 29 ? bytes.subarray(0, used) : null;
}

export default {
  fetch(request, env) {
    const path = new URL(request.url).pathname;
    const auth = request.headers.get("Authorization");
    if (path === "/host" && request.method === "GET" && request.headers.get("Upgrade") === "websocket") {
      if (!equal(auth, env.WATCH_HOST_ACCESS)) return status(404);
    } else if (path === "/v1/rpc" && request.method === "POST") {
      if (!equal(auth, env.WATCH_CLIENT_ACCESS)) return status(404);
      if (request.headers.get("Content-Type") !== "application/octet-stream") return status(415);
    } else {
      return status(404);
    }
    return env.WATCH_RELAY.get(env.WATCH_RELAY.idFromName("watch")).fetch(request);
  },
};

export class WatchRelay extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.pending = new Map();
    this.ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  async fetch(request) {
    const path = new URL(request.url).pathname;
    if (path === "/host") {
      const pair = new WebSocketPair();
      this.ctx.acceptWebSocket(pair[1], ["host"]);
      for (const socket of this.ctx.getWebSockets("host")) {
        if (socket !== pair[1]) socket.close(1000, "Replaced");
      }
      return new Response(null, { status: 101, webSocket: pair[0] });
    }
    if (this.pending.size >= MAX_PENDING) return status(503);
    const packet = await readPacket(request);
    if (!packet) return status(400);
    const host = this.ctx.getWebSockets("host").find((socket) => socket.readyState === WebSocket.OPEN);
    if (!host || this.pending.size >= MAX_PENDING) return status(503);
    const id = crypto.randomUUID();
    return new Promise((resolve) => {
      const timer = setTimeout(() => this.finish(id, status(504)), RPC_TIMEOUT_MS);
      this.pending.set(id, { host, resolve, timer });
      try {
        host.send(JSON.stringify({ id, request: btoa(String.fromCharCode(...packet)) }));
      } catch {
        this.finish(id, status(503));
      }
    });
  }

  finish(id, response) {
    const item = this.pending.get(id);
    if (!item) return;
    this.pending.delete(id);
    clearTimeout(item.timer);
    item.resolve(response);
  }

  webSocketMessage(socket, message) {
    if (typeof message !== "string" || message.length > MAX_RESPONSE) return;
    try {
      const { id, response } = JSON.parse(message);
      if (this.pending.get(id)?.host !== socket) return;
      if (typeof response !== "string" || response.length < 40) return this.finish(id, status(502));
      const body = Uint8Array.from(atob(response), (char) => char.charCodeAt(0));
      this.finish(id, new Response(body, {
        headers: { ...HEADERS, "Content-Type": "application/octet-stream" },
      }));
    } catch {
      // Malformed frames cannot satisfy a pending request.
    }
  }

  webSocketClose(socket) {
    for (const [id, item] of this.pending) {
      if (item.host === socket) this.finish(id, status(503));
    }
  }

  webSocketError(socket) {
    this.webSocketClose(socket);
  }
}
