"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "index.js"), "utf8");
const initialDetails = {
  relay_origin: "http://relay.test",
  session_id: "session/one",
  generation: "generation 1",
  terminal_ticket: "terminal-ticket",
  dashboard_ticket: "dashboard-ticket-1",
};
const refreshedDetails = {
  ...initialDetails,
  generation: "generation 2",
  terminal_ticket: "unused-terminal-ticket",
  dashboard_ticket: "dashboard-ticket-2",
};

/** Provide a JSON response shaped like the local app's ticket response. */
class MockResponse {
  /** Keep the payload and status for this response. */
  constructor(body, ok = true) {
    this.body = body;
    this.ok = ok;
  }

  /** Return the configured JSON payload. */
  async json() {
    return this.body;
  }
}

/** Resolve a pending mock request when a test chooses. */
class Deferred {
  /** Create a request the test can leave in flight. */
  constructor() {
    this.promise = new Promise((resolve, reject) => {
      this.captureResolve(resolve);
      this.captureReject(reject);
    });
  }

  /** Save the promise's resolve function. */
  captureResolve(resolve) {
    this.resolve = resolve;
  }

  /** Save the promise's reject function. */
  captureReject(reject) {
    this.reject = reject;
  }
}

/** Record browser interactions while evaluating the client in a VM. */
function createHarness(fetchImpl) {
  const elements = new Map();
  const sockets = [];
  const terminals = [];
  const observers = [];
  const historyCalls = [];

  /** Model the DOM properties and events used by the client. */
  class MockElement {
    /** Initialize the element's attributes and event handlers. */
    constructor(id) {
      this.id = id;
      this.disabled = id !== "connect";
      this.hidden = id === "dashboard";
      this.dataset = {state: "caution"};
      this.handlers = {};
    }

    /** Store an event callback registered by the client. */
    addEventListener(name, handler) {
      this.handlers[name] = handler;
    }

    /** Remove a DOM attribute from this mock element. */
    removeAttribute(name) {
      delete this[name];
    }

    /** Fire the element's registered click handler. */
    click() {
      return this.handlers.click();
    }
  }

  /** Model the terminal methods and callbacks used by the client. */
  class MockTerminal {
    /** Record the dimensions and output for this terminal. */
    constructor(options) {
      this.cols = options.cols;
      this.rows = options.rows;
      this.writes = [];
      this.resizeCalls = [];
      terminals.push(this);
    }

    /** Attach the terminal to its container. */
    open(element) {
      this.element = element;
    }

    /** Save the terminal input callback. */
    onData(handler) {
      this.dataHandler = handler;
    }

    /** Save the terminal resize callback. */
    onResize(handler) {
      this.resizeHandler = handler;
    }

    /** Update dimensions and notify the client of the resize. */
    resize(cols, rows) {
      this.cols = cols;
      this.rows = rows;
      this.resizeCalls.push({cols, rows});
      this.resizeHandler({cols, rows});
    }

    /** Record a focus request. */
    focus() {
      this.focused = true;
    }

    /** Record text written to the terminal. */
    write(data) {
      this.writes.push(data);
    }
  }

  /** Model an openable websocket and its event lifecycle. */
  class MockWebSocket {
    static OPEN = 1;

    /** Create a socket that the test controls. */
    constructor(url, protocols) {
      this.url = String(url);
      this.protocols = protocols;
      this.readyState = 0;
      this.sent = [];
      sockets.push(this);
    }

    /** Record data sent through this socket. */
    send(data) {
      this.sent.push(data);
    }

    /** Open the socket and fire its event handler. */
    open() {
      this.readyState = MockWebSocket.OPEN;
      this.onopen();
    }

    /** Deliver data through the socket's message handler. */
    message(data) {
      this.onmessage({data});
    }

    /** Close the socket and fire its close event. */
    close() {
      this.readyState = 3;
      this.fireClose({code: 1000});
    }

    /** Fire a close event without changing the socket state. */
    fireClose(event = {}) {
      this.onclose(event);
    }
  }

  /** Capture the client callback for terminal container changes. */
  class MockResizeObserver {
    /** Save the handler that receives a synthetic resize. */
    constructor(handler) {
      this.handler = handler;
      observers.push(this);
    }

    /** Record the element observed by the client. */
    observe(element) {
      this.element = element;
    }

    /** Deliver a container resize to the client. */
    trigger(entry) {
      this.handler([entry]);
    }
  }

  /** Return the stable mock element for an ID. */
  function getElementById(id) {
    if (!elements.has(id)) elements.set(id, new MockElement(id));
    return elements.get(id);
  }

  /** Record removal of the URL fragment from browser history. */
  function replaceState(state, title, url) {
    historyCalls.push([state, title, url]);
  }

  const window = {
    location: {hash: "#bootstrap=bootstrap%20secret", pathname: "/trace", search: "?view=local"},
    history: {replaceState},
    Terminal: MockTerminal,
  };
  const context = {
    window,
    document: {getElementById},
    fetch: fetchImpl,
    URL,
    URLSearchParams,
    WebSocket: MockWebSocket,
    ResizeObserver: MockResizeObserver,
    encodeURIComponent,
    JSON,
    Error,
  };

  vm.runInNewContext(source, context, {filename: "index.js"});
  return {elements, historyCalls, observers, sockets, terminals};
}

/** Return a fetch mock that serves ticket responses in request order. */
function createFetch(detailsQueue, requests, refusedUrl) {
  let refused = false;

  /** Record a request and return the next ticket or cookie response. */
  async function fetchRequest(url, init) {
    const requestUrl = String(url);
    requests.push({url: requestUrl, init});
    if (requestUrl === refusedUrl && !refused) {
      refused = true;
      return new MockResponse({}, false);
    }
    if (requestUrl.startsWith("/tickets")) {
      const details = detailsQueue.shift();
      if (!details) throw new Error("Unexpected ticket request");
      return new MockResponse(details);
    }
    return new MockResponse({});
  }

  return fetchRequest;
}

/** Verify ticket exchange, websocket readiness, terminal I/O, and close UI. */
async function testConnectFlow() {
  const requests = [];
  const harness = createHarness(createFetch([initialDetails], requests));
  const {elements, historyCalls, observers, sockets, terminals} = harness;

  await elements.get("connect").click();

  assert.deepEqual(historyCalls, [[null, "", "/trace?view=local"]]);
  assert.equal(requests[0].url, "/tickets");
  assert.equal(requests[0].init.method, "POST");
  assert.equal(requests[0].init.credentials, "same-origin");
  assert.equal(requests[0].init.headers["X-Trace-Studio-Bootstrap"], "bootstrap secret");
  assert.equal(requests[1].url, "http://relay.test/dashboard-cookie/session%2Fone/generation%201");
  assert.equal(requests[1].init.credentials, "include");
  assert.deepEqual(JSON.parse(requests[1].init.body), {ticket: "dashboard-ticket-1"});
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].url, "ws://relay.test/terminal/session%2Fone/generation%201");

  sockets[0].open();
  assert.deepEqual(sockets[0].sent, [
    "terminal-ticket",
    JSON.stringify({type: "resize", cols: 70, rows: 24}),
    JSON.stringify({type: "refresh"}),
  ]);
  assert.equal(elements.get("dashboard").src, "http://relay.test/dashboard/session%2Fone/generation%201/");
  assert.equal(elements.get("dashboard").hidden, false);
  assert.equal(elements.get("refresh-dashboard").disabled, false);
  assert.equal(elements.get("connection-status").textContent, "Terminal socket open");
  assert.equal(elements.get("connection-status").dataset.state, "pass");
  assert.equal(terminals[0].focused, true);

  sockets[0].message("terminal output");
  sockets[0].message(17);
  terminals[0].dataHandler("pwd\n");
  terminals[0].resizeHandler({cols: 91, rows: 27});
  observers[0].trigger({contentRect: {width: 900}});
  assert.deepEqual(terminals[0].writes, ["terminal output"]);
  assert.ok(sockets[0].sent.includes(JSON.stringify({type: "input", data: "pwd\n"})));
  assert.ok(sockets[0].sent.includes(JSON.stringify({type: "resize", cols: 91, rows: 27})));
  assert.deepEqual(terminals[0].resizeCalls, [{cols: 100, rows: 24}]);

  sockets[0].close();
  assert.equal(elements.get("dashboard").hidden, true);
  assert.equal(elements.get("dashboard").src, undefined);
  assert.equal(elements.get("connect").disabled, false);
  assert.equal(elements.get("disconnect").disabled, true);
  assert.equal(elements.get("refresh-dashboard").disabled, true);
  assert.equal(elements.get("connection-status").textContent, "Disconnected");
}

/** Verify dashboard ticket refresh leaves the terminal socket connected. */
async function testRefreshPreservesSocket() {
  const requests = [];
  const harness = createHarness(createFetch([initialDetails, refreshedDetails], requests));
  const {elements, sockets} = harness;

  await elements.get("connect").click();
  sockets[0].open();
  const sentBeforeRefresh = sockets[0].sent.length;
  await elements.get("refresh-dashboard").click();

  assert.equal(requests[2].url, "/tickets?purpose=dashboard");
  assert.equal(requests[2].init.headers["X-Trace-Studio-Bootstrap"], "bootstrap secret");
  assert.equal(requests[3].url, "http://relay.test/dashboard-cookie/session%2Fone/generation%202");
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].readyState, 1);
  assert.equal(sockets[0].sent.length, sentBeforeRefresh);
  assert.equal(elements.get("dashboard").src, "http://relay.test/dashboard/session%2Fone/generation%202/");
  assert.equal(elements.get("refresh-dashboard").disabled, false);
  assert.equal(elements.get("connection-status").dataset.state, "pass");
}

/** Verify disconnect and reconnect replace only the terminal socket. */
async function testDisconnectReconnect() {
  const requests = [];
  const harness = createHarness(createFetch([initialDetails, refreshedDetails], requests));
  const {elements, sockets} = harness;

  await elements.get("connect").click();
  sockets[0].open();
  elements.get("disconnect").click();
  assert.equal(sockets[0].readyState, 3);
  assert.equal(elements.get("dashboard").hidden, true);

  await elements.get("connect").click();
  sockets[1].open();
  sockets[0].fireClose();
  assert.equal(sockets.length, 2);
  assert.equal(sockets[1].readyState, 1);
  assert.equal(elements.get("dashboard").src, "http://relay.test/dashboard/session%2Fone/generation%202/");
  assert.equal(elements.get("connection-status").textContent, "Terminal socket open");
  assert.equal(elements.get("connect").disabled, true);
  assert.equal(elements.get("disconnect").disabled, false);
}

/** Show an actionable status when another tab owns the terminal. */
async function testOccupiedTabClose() {
  const requests = [];
  const {elements, sockets} = createHarness(
    createFetch([initialDetails], requests),
  );

  await elements.get("connect").click();
  sockets[0].open();
  sockets[0].fireClose({code: 4409});

  assert.equal(
    elements.get("connection-status").textContent,
    "This session is already open in another tab. Close that tab and reconnect.",
  );
  assert.equal(elements.get("connection-status").dataset.state, "fail");
  assert.equal(elements.get("dashboard").hidden, true);
  assert.equal(elements.get("dashboard").src, undefined);
  assert.equal(elements.get("connect").disabled, false);
  assert.equal(elements.get("disconnect").disabled, true);
  assert.equal(elements.get("refresh-dashboard").disabled, true);
}

/** Verify a late ticket response cannot create a socket after disconnect. */
async function testStaleTicketResponse() {
  const pending = new Deferred();
  const requests = [];

  /** Hold the ticket response so disconnect can invalidate the attempt. */
  async function fetchRequest(url, init) {
    requests.push({url: String(url), init});
    return pending.promise;
  }

  const harness = createHarness(fetchRequest);
  const connecting = harness.elements.get("connect").click();
  harness.elements.get("disconnect").click();
  pending.resolve(new MockResponse(initialDetails));
  await connecting;

  assert.equal(requests.length, 1);
  assert.equal(harness.sockets.length, 0);
  assert.equal(harness.elements.get("dashboard").hidden, true);
  assert.equal(harness.elements.get("connection-status").textContent, "Disconnected");
  assert.equal(harness.elements.get("connect").disabled, false);
}

/** Verify a refused connection request resets controls and allows retry. */
async function testConnectFailureRecovery(refusedUrl, expectedMessage) {
  const requests = [];
  const harness = createHarness(
    createFetch([initialDetails, refreshedDetails], requests, refusedUrl),
  );
  const {elements, sockets} = harness;

  await elements.get("connect").click();

  assert.equal(elements.get("connection-status").textContent, expectedMessage);
  assert.equal(elements.get("connection-status").dataset.state, "fail");
  assert.equal(elements.get("connect").disabled, false);
  assert.equal(elements.get("disconnect").disabled, true);
  assert.equal(elements.get("refresh-dashboard").disabled, true);
  assert.equal(elements.get("dashboard").hidden, true);
  assert.equal(sockets.length, 0);

  await elements.get("connect").click();
  assert.equal(sockets.length, 1);
  sockets[0].open();
  assert.equal(elements.get("connection-status").textContent, "Terminal socket open");
  assert.equal(elements.get("refresh-dashboard").disabled, false);
}

/** Verify a refused refresh leaves the terminal usable and allows retry. */
async function testRefreshFailureRecovery(refusedUrl, expectedMessage) {
  const requests = [];
  const harness = createHarness(
    createFetch(
      [initialDetails, refreshedDetails, refreshedDetails],
      requests,
      refusedUrl,
    ),
  );
  const {elements, sockets} = harness;

  await elements.get("connect").click();
  sockets[0].open();
  const originalDashboard = elements.get("dashboard").src;

  await elements.get("refresh-dashboard").click();

  assert.equal(elements.get("connection-status").textContent, expectedMessage);
  assert.equal(elements.get("connection-status").dataset.state, "fail");
  assert.equal(elements.get("connect").disabled, true);
  assert.equal(elements.get("disconnect").disabled, false);
  assert.equal(elements.get("refresh-dashboard").disabled, false);
  assert.equal(elements.get("dashboard").src, originalDashboard);
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].readyState, 1);

  await elements.get("refresh-dashboard").click();
  assert.equal(elements.get("dashboard").src, "http://relay.test/dashboard/session%2Fone/generation%202/");
  assert.equal(elements.get("connection-status").textContent, "Terminal socket open");
  assert.equal(elements.get("refresh-dashboard").disabled, false);
  assert.equal(sockets[0].readyState, 1);
}

/** Verify a late refresh rejection cannot replace a socket-close status. */
async function testRefreshRejectionAfterSocketClose() {
  const pendingCookie = new Deferred();
  const cookieRequestStarted = new Deferred();
  const requests = [];
  let cookieCount = 0;

  /** Hold the refresh cookie exchange until after the terminal closes. */
  async function fetchRequest(url, init) {
    const requestUrl = String(url);
    requests.push({url: requestUrl, init});
    if (requestUrl.startsWith("/tickets")) {
      return new MockResponse(
        requestUrl === "/tickets" ? initialDetails : refreshedDetails,
      );
    }
    cookieCount += 1;
    if (cookieCount === 1) return new MockResponse({});
    cookieRequestStarted.resolve();
    return pendingCookie.promise;
  }

  const {elements, sockets} = createHarness(fetchRequest);
  await elements.get("connect").click();
  sockets[0].open();
  const refreshing = elements.get("refresh-dashboard").click();
  await cookieRequestStarted.promise;

  sockets[0].close();
  pendingCookie.reject(new Error("Dashboard authorization refused"));
  await refreshing;

  assert.equal(elements.get("connection-status").textContent, "Disconnected");
  assert.equal(elements.get("connection-status").dataset.state, "caution");
  assert.equal(elements.get("dashboard").hidden, true);
  assert.equal(elements.get("connect").disabled, false);
  assert.equal(elements.get("disconnect").disabled, true);
  assert.equal(elements.get("refresh-dashboard").disabled, true);
}

test("connect authenticates and handles terminal readiness", testConnectFlow);
test("dashboard refresh preserves the live terminal socket", testRefreshPreservesSocket);
test("disconnect and reconnect use a fresh socket", testDisconnectReconnect);
test("occupied terminal shows an actionable status", testOccupiedTabClose);
test("stale ticket response cannot reconnect after disconnect", testStaleTicketResponse);
test(
  "ticket refusal on connect resets controls and allows retry",
  /** Recover after the initial ticket request is refused. */
  () => testConnectFailureRecovery("/tickets", "Ticket request refused"),
);
test(
  "cookie refusal on connect resets controls and allows retry",
  /** Recover after the first dashboard ticket exchange is refused. */
  () => testConnectFailureRecovery(
    "http://relay.test/dashboard-cookie/session%2Fone/generation%201",
    "Dashboard authorization refused",
  ),
);
test(
  "ticket refusal on refresh preserves the live socket and allows retry",
  /** Keep the terminal connected when refresh fails to obtain a ticket. */
  () => testRefreshFailureRecovery("/tickets?purpose=dashboard", "Ticket request refused"),
);
test(
  "cookie refusal on refresh preserves the live socket and allows retry",
  /** Keep the terminal connected when the refresh exchange is refused. */
  () => testRefreshFailureRecovery(
    "http://relay.test/dashboard-cookie/session%2Fone/generation%202",
    "Dashboard authorization refused",
  ),
);
test(
  "late refresh rejection after socket close preserves Disconnected",
  testRefreshRejectionAfterSocketClose,
);


/** Require cloud browser authority in the upgrade rather than its first data frame. */
async function testCloudSubprotocolAuthority() {
  const details = {
    ...initialDetails, relay_origin: "https://synthetic-123.us-east1.run.app",
    terminal_auth: "subprotocol",
  };
  const {elements, sockets} = createHarness(createFetch([details], []));
  await elements.get("connect").click();
  assert.deepEqual(Array.from(sockets[0].protocols ?? []), ["trace-studio", "terminal-ticket"]);
  sockets[0].open();
  assert.deepEqual(sockets[0].sent, [
    JSON.stringify({type: "resize", cols: 70, rows: 24}),
    JSON.stringify({type: "refresh"}),
  ]);
}

test("cloud upgrade carries one-use authority in its subprotocol", testCloudSubprotocolAuthority);
