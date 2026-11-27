import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { Miniflare } from "miniflare";

// Run the deployed module and Durable Object, using the same wrangler.toml config.
const config = readFileSync(new URL("./wrangler.toml", import.meta.url), "utf8");
const name = /^name = "([^"]+)"$/m.exec(config)[1];
const date = /^compatibility_date = "([\d-]+)"$/m.exec(config)[1];
const scriptPath = fileURLToPath(new URL("./worker.mjs", import.meta.url));
const script = readFileSync(scriptPath, "utf8");

function setup(t) {
  const watch = randomBytes(32).toString("hex");
  const host = randomBytes(32).toString("hex");
  const worker = new Miniflare({
    enableDevRegistry: false,
    workers: [
      {
        config: {
          name,
          compatibilityDate: date,
          manifest: {
            mainModule: "worker.mjs",
            modulesRoot: dirname(scriptPath),
            modules: {
              "worker.mjs": { type: "esm", contents: script },
            },
          },
          env: {
            WATCH_CLIENT_ACCESS: { type: "text", value: watch },
            WATCH_HOST_ACCESS: { type: "text", value: host },
            WATCH_RELAY: {
              type: "durable-object",
              worker: name,
              exportName: "WatchRelay",
            },
          },
          exports: {
            WatchRelay: { type: "durable-object", storage: "sqlite" },
          },
        },
      },
    ],
  });
  t.after(() => worker.dispose());
  return {
    fetch(path, init) {
      return worker.dispatchFetch("http://relay.test" + path, init);
    },
    rpc(body, key = watch, type = "application/octet-stream") {
      const headers = { "Content-Type": type };
      if (key) headers.Authorization = "Bearer " + key;
      return worker.dispatchFetch("http://relay.test/v1/rpc", { method: "POST", headers, body });
    },
    upgrade(key = host) {
      return worker.dispatchFetch("http://relay.test/host", {
        headers: { Upgrade: "websocket", Authorization: "Bearer " + key },
      });
    },
    watch,
    host,
  };
}

function next(socket, type) {
  return new Promise((resolve) => socket.addEventListener(type, resolve, { once: true }));
}

test("the real Worker separates watch and host authentication and validates routes", { timeout: 10_000 }, async (t) => {
  const { fetch, rpc, upgrade, watch, host } = setup(t);
  const request = Buffer.alloc(512, 0x11);

  const missingAuth = await rpc(request, "");
  assert.equal(missingAuth.status, 404);
  assert.equal(missingAuth.headers.get("Cache-Control"), "no-store");
  assert.equal(missingAuth.headers.get("X-Content-Type-Options"), "nosniff");

  assert.equal((await rpc(request, host)).status, 404);
  assert.equal((await upgrade(watch)).status, 404);

  assert.equal((await fetch("/v1/rpc", { method: "GET", headers: { Authorization: "Bearer " + watch } })).status, 404);
  assert.equal((await fetch("/host", { method: "POST", headers: { Authorization: "Bearer " + host } })).status, 404);
  assert.equal((await fetch("/host", { method: "GET", headers: { Authorization: "Bearer " + host } })).status, 404);
  assert.equal((await fetch("/unknown", { method: "GET", headers: { Authorization: "Bearer " + watch } })).status, 404);

  assert.equal((await rpc(request, watch, "application/json")).status, 415);
  assert.equal((await rpc(Buffer.alloc(28))).status, 400);
  assert.equal((await rpc(Buffer.alloc(4097))).status, 400);
  assert.equal((await rpc(request)).status, 503);
});

test("the Durable Object forwards opaque bytes to the authenticated host", { timeout: 10_000 }, async (t) => {
  const { rpc, upgrade } = setup(t);
  const connected = await upgrade();
  assert.equal(connected.status, 101);
  const socket = connected.webSocket;
  socket.accept();

  const request = Buffer.alloc(496, 0xa6);
  const reply = Buffer.alloc(48, 0x39);
  const incoming = next(socket, "message");
  const response = rpc(request);
  const frame = JSON.parse((await incoming).data);
  assert.deepEqual(Buffer.from(frame.request, "base64"), request);
  socket.send("not json");
  socket.send(JSON.stringify({ id: "00000000-0000-0000-0000-000000000000", response: reply.toString("base64") }));
  socket.send(JSON.stringify({ id: frame.id, response: reply.toString("base64") }));

  const result = await response;
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("Cache-Control"), "no-store");
  assert.equal(result.headers.get("X-Content-Type-Options"), "nosniff");
  assert.equal(result.headers.get("Content-Type"), "application/octet-stream");
  assert.deepEqual(Buffer.from(await result.arrayBuffer()), reply);

  const badIncoming = next(socket, "message");
  const badResponse = rpc(Buffer.alloc(29, 0x42));
  const badFrame = JSON.parse((await badIncoming).data);
  socket.send(JSON.stringify({ id: badFrame.id, response: "short" }));
  assert.equal((await badResponse).status, 502);

  socket.close(1000, "test complete");
});

test("a disconnected or replaced host releases pending watch requests", { timeout: 10_000 }, async (t) => {
  const { rpc, upgrade } = setup(t);
  const first = await upgrade();
  assert.equal(first.status, 101);
  const firstSocket = first.webSocket;
  firstSocket.accept();

  const pendingClose = next(firstSocket, "message");
  const releasedOnClose = rpc(Buffer.alloc(512, 0x27));
  await pendingClose;
  firstSocket.close(1000, "test complete");
  assert.equal((await releasedOnClose).status, 503);

  const second = await upgrade();
  assert.equal(second.status, 101);
  const secondSocket = second.webSocket;
  secondSocket.accept();

  const pendingReplace = next(secondSocket, "message");
  const releasedOnReplace = rpc(Buffer.alloc(4096, 0x55));
  await pendingReplace;

  const third = await upgrade();
  assert.equal(third.status, 101);
  const thirdSocket = third.webSocket;
  thirdSocket.accept();
  assert.equal((await releasedOnReplace).status, 503);

  const thirdIncoming = next(thirdSocket, "message");
  const thirdRpc = rpc(Buffer.alloc(64, 0x77));
  const thirdFrame = JSON.parse((await thirdIncoming).data);
  const thirdReply = Buffer.alloc(48, 0x88);
  thirdSocket.send(JSON.stringify({ id: thirdFrame.id, response: thirdReply.toString("base64") }));
  assert.equal((await thirdRpc).status, 200);

  secondSocket.close(1000, "ack");
  thirdSocket.close(1000, "test complete");
});
