"use strict";

const bootstrapToken = new URLSearchParams(window.location.hash.slice(1)).get("bootstrap");
if (window.location.hash) {
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
}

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

function send(message) {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
}

function sendResize(size) {
  send({type: "resize", cols: size.cols, rows: size.rows});
}

function clearDashboard() {
  dashboard.hidden = true;
  dashboard.removeAttribute("src");
}

function setStatus(message, state) {
  status.textContent = message;
  status.dataset.state = state;
}

function disconnected(message, state = "caution") {
  clearDashboard();
  setStatus(message, state);
  connectButton.disabled = false;
  disconnectButton.disabled = true;
  refreshDashboardButton.disabled = true;
}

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

function showDashboard(url, current) {
  if (current !== attempt || !url) return;
  dashboard.src = url;
  dashboard.hidden = false;
}

terminal.onData((data) => send({type: "input", data}));
terminal.onResize(sendResize);
new ResizeObserver(([entry]) => {
  const columns = Math.floor(entry.contentRect.width / 9);
  if (columns > 0) terminal.resize(columns, terminal.rows);
}).observe(byId("terminal"));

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
    const connection = new WebSocket(terminalUrl);
    socket = connection;
    connection.onopen = () => {
      if (current !== attempt) {
        connection.close();
        return;
      }
      connection.send(details.terminal_ticket);
      sendResize(terminal);
      send({type: "refresh"});
      setStatus("Terminal socket open", "pass");
      refreshDashboardButton.disabled = false;
      showDashboard(dashboardUrl, current);
      terminal.focus();
    };
    connection.onmessage = ({data}) => {
      if (current === attempt && typeof data === "string") terminal.write(data);
    };
    connection.onclose = () => {
      if (current === attempt) disconnected("Disconnected");
    };
  } catch (error) {
    if (current === attempt) disconnected(error.message, "fail");
  }
}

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
    if (current === attempt) setStatus(error.message, "fail");
  } finally {
    if (current === attempt && socket?.readyState === WebSocket.OPEN) {
      refreshDashboardButton.disabled = false;
    }
  }
}

connectButton.addEventListener("click", connect);
disconnectButton.addEventListener("click", () => {
  attempt += 1;
  socket?.close();
  socket = undefined;
  disconnected("Disconnected");
});
refreshDashboardButton.addEventListener("click", refreshDashboard);
