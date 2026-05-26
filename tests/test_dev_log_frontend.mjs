import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

class FakeElement {
  constructor(id) {
    this.id = id;
    this.dataset = {};
    this.listeners = {};
    this.opened = false;
    this.closed = false;
    this.scrollTop = 0;
    this._innerHTML = "";
    this._textContent = "";
    this._classes = new Set();
    this.classList = {
      add: (...names) => names.forEach((name) => this._classes.add(name)),
      remove: (...names) => names.forEach((name) => this._classes.delete(name)),
      contains: (name) => this._classes.has(name),
    };
  }

  addEventListener(type, handler) {
    this.listeners[type] = handler;
  }

  showModal() {
    this.opened = true;
  }

  close() {
    this.closed = true;
  }

  set innerHTML(value) {
    this._innerHTML = String(value);
    this.scrollHeight = this._innerHTML.length;
  }

  get innerHTML() {
    return this._innerHTML;
  }

  set textContent(value) {
    this._textContent = String(value);
  }

  get textContent() {
    return this._textContent;
  }
}

function jsonResponse(data) {
  return {
    async json() {
      return JSON.parse(JSON.stringify(data));
    },
  };
}

async function waitFor(predicate) {
  for (let index = 0; index < 30; index += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  throw new Error("Timed out waiting for frontend app state");
}

test("message rows show token counts and no dev-log controls", async () => {
  const elements = new Map(
    [
      "#status",
      "#history",
      "#transcript",
      "#mic",
      "#new-dialogue",
      "#token-total",
      "#token-detail",
    ].map((selector) => [selector, new FakeElement(selector)])
  );

  const fetchCalls = [];

  async function fetchMock(url, options = {}) {
    const href = String(url);
    fetchCalls.push({ url: href, method: options.method || "GET" });
    if (href === "/api/conversations") {
      return jsonResponse([
        {
          id: "conv_existing",
          title: "Frontend Existing Dialogue",
          title_status: "ready",
          total_tokens: 17,
        },
      ]);
    }
    if (href === "/api/conversations/conv_existing") {
      return jsonResponse({
        id: "conv_existing",
        title: "Frontend Existing Dialogue",
        title_status: "ready",
        messages: [
          {
            id: "msg_existing_user",
            role: "user",
            text: "hello from frontend test",
            input_tokens: 12,
            output_tokens: 0,
            total_tokens: 12,
          },
          {
            id: "msg_existing_assistant",
            role: "assistant",
            text: "hi from grok",
            input_tokens: 0,
            output_tokens: 34,
            total_tokens: 34,
          },
        ],
        usage: { input_tokens: 12, output_tokens: 34, total_tokens: 46 },
      });
    }
    throw new Error(`Unexpected fetch ${href}`);
  }

  const context = {
    console,
    document: {
      querySelector(selector) {
        return elements.get(selector) || null;
      },
    },
    window: {},
    fetch: fetchMock,
    confirm: () => true,
    setTimeout,
    clearTimeout,
    Float32Array,
    Int16Array,
    Uint8Array,
    ArrayBuffer,
    DataView,
    Math,
    Promise,
    navigator: { mediaDevices: { getUserMedia: async () => { throw new Error("not used"); } } },
    WebSocket: class {},
    AudioContext: class {},
  };
  context.globalThis = context;

  const appCode = await readFile(new URL("../static/app.js", import.meta.url), "utf8");
  vm.runInNewContext(appCode, context, { filename: "static/app.js" });

  await waitFor(() => fetchCalls.some((call) => call.url === "/api/conversations/conv_existing"));
  const transcriptHtml = elements.get("#transcript").innerHTML;
  assert.match(transcriptHtml, /data-message-id="msg_existing_user"/);
  assert.doesNotMatch(transcriptHtml, /You[\s\S]*In 12 \/ Out 0/);
  assert.match(transcriptHtml, /In 0 \/ Out 34/);
  assert.doesNotMatch(transcriptHtml, /~/);
  assert.doesNotMatch(transcriptHtml, /message-debug|Dev log/);
  assert.equal(
    fetchCalls.some((call) => call.url.includes("/debug")),
    false
  );
  assert.equal(elements.get("#token-detail").textContent, "In 12 / Out 34");
});
