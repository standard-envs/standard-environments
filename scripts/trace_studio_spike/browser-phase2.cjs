"use strict";

/** Run the exact synthetic browser fixture only when invoked by its host controller. */
async function main() {
// Manual synthetic fixture only; never navigate to or authenticate against the real dev app.
const fs = require('node:fs');
const { performance } = require('node:perf_hooks');
const path = require('node:path');
const appOrigin = 'https://dev.standardenvs.com';
const relay = new URL(process.env.TRACE_SPIKE_RELAY_ORIGIN);
const bootstrap = process.env.TRACE_SPIKE_BOOTSTRAP_TOKEN;
const session = process.env.TRACE_SPIKE_SESSION;
const worktree = process.env.STA279_WORKTREE;
const assetRoot = process.env.STA279_ASSET_ROOT;
const chromiumPath = process.env.STA279_CHROMIUM_EXECUTABLE;
if (process.env.STA279_AUTHORIZED_SYNTHETIC_LAUNCH !== '1' || worktree !== path.resolve(__dirname, '../..') || !path.isAbsolute(assetRoot) || !path.isAbsolute(chromiumPath) || !path.isAbsolute(process.env.STA279_PLAYWRIGHT_MODULE)) throw new Error('Explicit authorized synthetic launch and installed browser paths are required');
if (relay.protocol !== 'https:' || !(relay.hostname.startsWith(session + '-') && /^[a-z0-9.-]+\.run\.app$/.test(relay.hostname)) || relay.href !== relay.origin + '/' || !/^sta279-[a-z0-9-]+$/.test(session) || !bootstrap) throw new Error('Invalid synthetic fixture settings');
const { chromium } = require(process.env.STA279_PLAYWRIGHT_MODULE);
const auth = { Origin: appOrigin, 'X-Trace-Studio-Bootstrap': bootstrap };
const proof = (name, result) => console.log(JSON.stringify({ step: name, ...result }));
/** Send only fixed synthetic authority operations to the owned relay. */
function request(path) {
  if (!['/synthetic-tickets', '/synthetic-tickets?purpose=dashboard', '/synthetic-revoke'].includes(path)) throw new Error('Synthetic control route refused');
  return fetch(new URL(path, relay), { method: 'POST', headers: auth, redirect: 'error', signal: AbortSignal.timeout(310000) });
}
/** Bound an event wait with one deadline. */
function deadline(promise, ms) {
  let timer;
  return Promise.race([promise, new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('event deadline')), ms); })]).finally(() => clearTimeout(timer));
}
/** Observe only the next matching terminal frame. */
function waitFrame(socket, expected) {
  let handler;
  const pending = new Promise((resolve) => {
    handler = ({ payload }) => {
      if (typeof payload === 'string' && payload.includes(expected)) resolve(performance.now());
    };
    socket.on('framereceived', handler);
  });
  return deadline(pending, 10000).finally(() => socket.off('framereceived', handler));
}
/** Wait for the exact owned terminal WebSocket. */
function socketAfter(page) {
  return page.waitForEvent('websocket', { predicate: ws => ws.url() === `wss://${relay.host}/terminal/${session}/1`, timeout: 310000 });
}
/** Find the exact scoped dashboard after its heading appears. */
async function dashboardFrame(page) {
  await page.frameLocator('#dashboard').getByRole('heading', {name:'Trace to Skill', exact:true}).waitFor({timeout:20000});
  return page.frames().find(frame => frame.url() === relay.origin + `/dashboard/${session}/1/`);
}
/** Attach both fixture panes and wait for any retained echo. */
async function open(page, retained) {
  const observed = socketAfter(page);
  await page.locator('#connect').click();
  const ws = await observed;
  const redraw = retained ? waitFrame(ws, retained) : undefined;
  await page.getByText('Terminal socket open', {exact:true}).waitFor({timeout:10000});
  if (redraw) await redraw;
  return ws;
}
/** Measure browser input until its matching real socket frame. */
async function measureEcho(page, socket, marker) {
  const textarea = page.locator('#terminal .xterm-helper-textarea');
  await textarea.focus();
  const arrival = waitFrame(socket, marker);
  const started = performance.now();
  await page.keyboard.insertText(marker);
  return (await arrival) - started;
}
/** Exercise only synthetic echo, dashboard and authority boundaries. */
async function run() {
  let browser;
  let stage = 'launch';
  try {
    browser = await chromium.launch({ executablePath: chromiumPath, headless:true, chromiumSandbox:true, args: ['--disable-background-networking','--disable-component-update','--disable-default-apps','--disable-extensions','--disable-sync','--no-first-run'] });
    const context = await browser.newContext({serviceWorkers:'block', viewport:{width:1440,height:1080}});
    const sources = new Map([
      ['/', [fs.readFileSync(`${worktree}/scripts/trace_studio_spike/index.html`, 'utf8').replaceAll('Trace Studio local spike','Synthetic hosted Trace Studio harness (not dev app)'), 'text/html']],
      ['/index.js', [fs.readFileSync(`${worktree}/scripts/trace_studio_spike/index.js`), 'text/javascript']],
      ['/xterm.js', [fs.readFileSync(`${assetRoot}/xterm/xterm.js`), 'text/javascript']],
      ['/xterm.css', [fs.readFileSync(`${assetRoot}/xterm/xterm.css`), 'text/css']],
    ]);
    await context.route('**/*', async route => {
      const url = new URL(route.request().url());
      const method = route.request().method();
      if (url.origin === relay.origin) {
        const prefix = `/dashboard/${session}/1/`;
        const dashboardPath = url.pathname.startsWith(prefix) ? url.pathname.slice(prefix.length) : null;
        const read = method === 'GET' && ['', 'app.js', 'style.css', 'api/state', 'api/session', 'api/graph'].includes(dashboardPath);
        const write = method === 'POST' && dashboardPath === 'api/spike-write';
        const cookie = ['POST', 'OPTIONS'].includes(method) && url.pathname === `/dashboard-cookie/${session}/1`;
        if (!url.search && (read || write || cookie)) return route.continue();
        return route.abort('blockedbyclient');
      }
      if (url.origin !== appOrigin) return route.abort('blockedbyclient');
      if (method === 'POST' && url.pathname === '/tickets' && ['', '?purpose=dashboard'].includes(url.search)) {
        if (route.request().headers()['x-trace-studio-bootstrap'] !== bootstrap) return route.fulfill({status:403,body:''});
        const res = await request('/synthetic-tickets' + url.search);
        return route.fulfill({status:res.status,contentType:'application/json',body:await res.text(),headers:{'cache-control':'no-store'}});
      }
      const source = method === 'GET' && !url.search && sources.get(url.pathname);
      if (!source) return route.fulfill({status:404,body:''});
      return route.fulfill({status:200,body:source[0],contentType:source[1],headers:{'cache-control':'no-store','content-security-policy':`default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' ${relay.origin} wss://${relay.host}; frame-src ${relay.origin}; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'`}});
    });
    // Leave WebSockets to the real browser so Origin and subprotocol are genuine. CSP permits only the owned relay.
    const page = await context.newPage();
    page.setDefaultTimeout(310000);
    stage = 'synthetic app navigation';
    await page.goto(appOrigin + '/#bootstrap=' + encodeURIComponent(bootstrap), {waitUntil:'domcontentloaded'});
    await page.locator('#terminal .xterm-helper-textarea').waitFor({state:'attached',timeout:10000});
    stage = 'launcher admission and first terminal connection';
    const start = performance.now();
    let ws = await open(page);
    const firstConnection = performance.now();
    proof('first_browser_connection', {elapsed_ms:firstConnection-start});
    stage = 'cross-site cookie and dashboard read';
    let frame = await dashboardFrame(page);
    if (!frame) throw new Error('dashboard missing');
    const read = await frame.evaluate(async () => (await fetch('api/state')).status);
    if (read !== 200) throw new Error('dashboard denied');
    proof('real_cross_site_cookie_and_read', {status:read, browser_default_cookie_policy:true});
    stage = 'dashboard review-token write';
    const result = await frame.evaluate(async () => {
      const body = JSON.stringify({value:'synthetic echo fixture'});
      const missing = await fetch('api/spike-write',{method:'POST',headers:{'Content-Type':'application/json'},body});
      const sessionResponse = await fetch('api/session');
      const token = (await sessionResponse.json()).token;
      const accepted = await fetch('api/spike-write',{method:'POST',headers:{'Content-Type':'application/json','X-Review-Token':token},body});
      return {missing:missing.status,accepted:accepted.status};
    });
    if (result.missing !== 403 || result.accepted !== 200) throw new Error('write boundary failed');
    proof('dashboard_write_boundary',result);
    stage = 'echo samples';
    const times = [];
    // 100 different single characters make an old redraw distinguishable from the new echo.
    for (let i=0;i<100;i++) times.push(await measureEcho(page,ws,String.fromCharCode(0x0100+i)));
    const sorted = times.toSorted((a,b)=>a-b);
    proof('warm_single_character_browser_input_to_frame_echo',{n:times.length,p50_ms:sorted[49],p95_ms:sorted[94],max_ms:sorted[99],under_150_ms:sorted[94]<150});
    stage = 'manual disconnect reconnect';
    const retained = '\u017f';
    await measureEcho(page,ws,retained);
    const close = ws.waitForEvent('close',{timeout:10000});
    await page.locator('#disconnect').click();
    await close;
    ws = await open(page, retained);
    frame = await dashboardFrame(page);
    if (!frame) throw new Error('dashboard missing after reconnect');
    proof('manual_reconnect',{both_panes:true,previous_echo_redrawn:true});
    stage = 'provider timeout';
    const timeoutStarted=performance.now();
    await ws.waitForEvent('close',{timeout:310000});
    const timeoutClosed=performance.now();
    proof('provider_socket_close',{elapsed_since_manual_reconnect_ms:timeoutClosed-timeoutStarted,elapsed_since_first_connection_ms:timeoutClosed-firstConnection});
    ws = await open(page, retained);
    frame = await dashboardFrame(page);
    if (!frame) throw new Error('dashboard missing after timeout');
    await measureEcho(page,ws,'\u0180');
    proof('timeout_reconnect',{both_panes:true,echo_restored:true,previous_echo_redrawn:true,reattach_ms:performance.now()-timeoutClosed});
    stage = 'revocation';
    const revokedClose=ws.waitForEvent('close',{timeout:10000});
    const revokeStart=performance.now();
    const revoke=await request('/synthetic-revoke');
    if (revoke.status!==200) throw new Error('revocation refused');
    await revokedClose;
    const fresh=await request('/synthetic-tickets');
    if(fresh.status!==403) throw new Error('ended authority not refused');
    proof('revocation',{close_ms:performance.now()-revokeStart,fresh_tickets_status:fresh.status});
    return true;
  } catch (_) {
    proof('failed',{stage});
    return false;
  } finally {
    try { if (browser) await browser.close(); } finally {
      // End the generation even if closing Chromium fails.
      try { await request('/synthetic-revoke'); } catch (_) {}
    }
  }
}
return run();
}

if (require.main === module) {
  main().then(ok => { process.exitCode = ok ? 0 : 1; }, () => {
    console.log(JSON.stringify({step: 'failed', stage: 'fixture setup'}));
    process.exitCode = 1;
  });
}

