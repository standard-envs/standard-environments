"use strict";

const byId = (id) => document.getElementById(id);
const connectButton = byId("connect");
const disconnectButton = byId("disconnect");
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

function disconnected(message) {
  clearDashboard();
  status.textContent = message;
  connectButton.disabled = false;
  disconnectButton.disabled = true;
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
  status.textContent = "Connecting";
  terminal.reset();
  try {
    const issued = await fetch("/tickets", {method: "POST", credentials: "same-origin"});
    if (!issued.ok) throw new Error("Ticket request refused");
    const details = await issued.json();
    if (current !== attempt) return;
    const key = "/" + encodeURIComponent(details.session_id) + "/" + encodeURIComponent(details.generation);
    const relay = new URL(details.relay_origin);
    const cookie = await fetch(new URL("/dashboard-cookie" + key, relay), {
      method: "POST",
      credentials: "include",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ticket: details.dashboard_ticket}),
    });
    if (!cookie.ok) throw new Error("Dashboard authorization refused");
    if (current !== attempt) return;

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
      status.textContent = "Terminal socket open";
      dashboard.src = new URL("/dashboard" + key + "/", relay).href;
      dashboard.hidden = false;
      terminal.focus();
    };
    connection.onmessage = ({data}) => {
      if (current === attempt && typeof data === "string") terminal.write(data);
    };
    connection.onclose = () => {
      if (current === attempt) disconnected("Disconnected");
    };
  } catch (error) {
    if (current === attempt) disconnected(error.message);
  }
}

connectButton.addEventListener("click", connect);
disconnectButton.addEventListener("click", () => {
  attempt += 1;
  socket?.close();
  socket = undefined;
  disconnected("Disconnected");
});
