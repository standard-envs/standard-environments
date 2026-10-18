// Replays the CAPTURED text of trace_workflow.out.txt (sections 2 and 5) line by line. Replay, not a live run.
const { chromium } = require("../../.tools/pw/node_modules/playwright");
const { pathToFileURL } = require("url");
const path = require("path");
(async () => {
  const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe" });
  const ctx = await b.newContext({ viewport: { width: 1250, height: 900 }, recordVideo: { dir: path.join(__dirname, "vid"), size: { width: 1250, height: 900 } } });
  const p = await ctx.newPage();
  await p.goto(pathToFileURL(path.join(__dirname, "wf_2_5.html")).href);
  await p.evaluate(() => { document.querySelectorAll(".l").forEach(e => e.style.visibility = "hidden"); });
  const n = await p.evaluate(() => document.querySelectorAll(".l").length);
  await p.waitForTimeout(800);
  for (let i = 0; i < n; i++) {
    await p.evaluate((i) => { const l = document.querySelectorAll(".l"); l[i].style.visibility = "visible"; l[i].classList.add("hl"); if (i) l[i-1].classList.remove("hl"); window.scrollTo(0, document.body.scrollHeight); }, i);
    await p.waitForTimeout(/DIES|stale|released|TERMINATE/.test(await p.evaluate((i)=>document.querySelectorAll(".l")[i].textContent, i)) ? 1500 : 420);
  }
  await p.waitForTimeout(2500);
  await ctx.close(); await b.close();
})();
