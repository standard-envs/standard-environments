"use strict";

const bootstrapToken = new URLSearchParams(window.location.hash.slice(1)).get("bootstrap");
if (window.location.hash) {
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
}

/** Find a page element by its ID. */
const byId = (id) => document.getElementById(id);
const connectButton = byId("connect");
const disconnectButton = byId("disconnect");
const refreshDashboardButton = byId("refresh-dashboard");
const status = byId("connection-status");
const dashboard = byId("dashboard");
const terminal = new window.Terminal({cols: 70, rows: 24, convertEol: true});
terminal.open(byId("terminal"));

let socket;
let attempt = 0;

/** Send a JSON message through the open terminal socket. */
function send(message) {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
}

/** Send the terminal's current dimensions to the relay. */
function sendResize(size) {
  send({type: "resize", cols: size.cols, rows: size.rows});
}

/** Hide the dashboard and clear its authorized URL. */
function clearDashboard() {
  dashboard.hidden = true;
  dashboard.removeAttribute("src");
}

/** Set the visible connection message and state color. */
function setStatus(message, state) {
  status.textContent = message;
  status.dataset.state = state;
}

/** Restore the page controls after the connection ends. */
function disconnected(message, state = "caution") {
  clearDashboard();
  setStatus(message, state);
  connectButton.disabled = false;
  disconnectButton.disabled = true;
  refreshDashboardButton.disabled = true;
}

/** Request a terminal or dashboard ticket from the local app. */
async function requestTicket(purpose) {
  const path = purpose ? `/tickets?purpose=${encodeURIComponent(purpose)}` : "/tickets";
  const issued = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: {"X-Trace-Studio-Bootstrap": bootstrapToken ?? ""},
  });
  if (!issued.ok) throw new Error("Ticket request refused");
  return issued.json();
}

/** Exchange a dashboard ticket for a cookie scoped to this session. */
async function exchangeDashboardTicket(details, current) {
  const relay = new URL(details.relay_origin);
  const key = "/" + encodeURIComponent(details.session_id) + "/" + encodeURIComponent(details.generation);
  const cookie = await fetch(new URL("/dashboard-cookie" + key, relay), {
    method: "POST",
    credentials: "include",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ticket: details.dashboard_ticket}),
  });
  if (!cookie.ok) throw new Error("Dashboard authorization refused");
  if (current !== attempt) return null;
  return new URL("/dashboard" + key + "/", relay).href;
}

/** Show a dashboard URL while its connection attempt is current. */
function showDashboard(url, current) {
  if (current !== attempt || !url) return;
  dashboard.src = url;
  dashboard.hidden = false;
}

/** Forward terminal keystrokes to the relay. */
function handleTerminalData(data) {
  send({type: "input", data});
}

terminal.onData(handleTerminalData);
terminal.onResize(sendResize);
/** Resize the terminal to fit its container. */
function handleTerminalContainerResize([entry]) {
  const columns = Math.floor(entry.contentRect.width / 9);
  if (columns > 0) terminal.resize(columns, terminal.rows);
}

new ResizeObserver(handleTerminalContainerResize).observe(byId("terminal"));

/** Request a session and attach its terminal and dashboard. */
async function connect() {
  const current = ++attempt;
  connectButton.disabled = true;
  disconnectButton.disabled = false;
  setStatus("Connecting", "caution");
  try {
    const details = await requestTicket();
    if (current !== attempt) return;
    const dashboardUrl = await exchangeDashboardTicket(details, current);
    if (current !== attempt) return;

    const relay = new URL(details.relay_origin);
    const key = "/" + encodeURIComponent(details.session_id) + "/" + encodeURIComponent(details.generation);
    const terminalUrl = new URL("/terminal" + key, relay);
    terminalUrl.protocol = relay.protocol === "https:" ? "wss:" : "ws:";
    const upgradeAuth = details.terminal_auth === "subprotocol";
    const connection = upgradeAuth
      ? new WebSocket(terminalUrl, ["trace-studio", details.terminal_ticket])
      : new WebSocket(terminalUrl);
    socket = connection;
    /** Initialize the terminal when its socket opens. */
    function handleOpen() {
      if (current !== attempt) {
        connection.close();
        return;
      }
      if (!upgradeAuth) connection.send(details.terminal_ticket);
      sendResize(terminal);
      send({type: "refresh"});
      setStatus("Terminal socket open", "pass");
      refreshDashboardButton.disabled = false;
      showDashboard(dashboardUrl, current);
      terminal.focus();
    }

    /** Write current socket output into the terminal. */
    function handleMessage({data}) {
      if (current === attempt && typeof data === "string") terminal.write(data);
    }

    /** Clear the connected UI when the current socket closes. */
    function handleClose(event) {
      if (current !== attempt) return;
      if (event.code === 4409) {
        disconnected(
          "This session is already open in another tab. Close that tab and reconnect.",
          "fail",
        );
        return;
      }
      disconnected("Disconnected");
    }

    connection.onopen = handleOpen;
    connection.onmessage = handleMessage;
    connection.onclose = handleClose;
  } catch (error) {
    if (current === attempt) disconnected(error.message, "fail");
  }
}

/** Refresh dashboard authorization without replacing the terminal socket. */
async function refreshDashboard() {
  const current = attempt;
  if (socket?.readyState !== WebSocket.OPEN) return;
  refreshDashboardButton.disabled = true;
  try {
    const details = await requestTicket("dashboard");
    if (current !== attempt || socket?.readyState !== WebSocket.OPEN) return;
    const dashboardUrl = await exchangeDashboardTicket(details, current);
    if (current !== attempt || socket?.readyState !== WebSocket.OPEN) return;
    showDashboard(dashboardUrl, current);
    setStatus("Terminal socket open", "pass");
  } catch (error) {
    if (current === attempt && socket?.readyState === WebSocket.OPEN) {
      setStatus(error.message, "fail");
    }
  } finally {
    if (current === attempt && socket?.readyState === WebSocket.OPEN) {
      refreshDashboardButton.disabled = false;
    }
  }
}

/** Invalidate pending work and close the current socket. */
function disconnect() {
  attempt += 1;
  socket?.close();
  socket = undefined;
  disconnected("Disconnected");
}

connectButton.addEventListener("click", connect);
disconnectButton.addEventListener("click", disconnect);
refreshDashboardButton.addEventListener("click", refreshDashboard);
