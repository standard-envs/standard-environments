const { chromium } = require("../../.tools/pw/node_modules/playwright");
const { pathToFileURL } = require("url");
const path = require("path");
(async () => {
  const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe" });
  for (const [f, w] of [["rows", 1500], ["wf_2_5", 1250]]) {
    const p = await b.newPage({ viewport: { width: w, height: 800 } });
    await p.goto(pathToFileURL(path.join(__dirname, f + ".html")).href);
    const h = await p.evaluate(() => document.body.scrollHeight);
    await p.setViewportSize({ width: w, height: h + 4 });
    await p.screenshot({ path: path.join(__dirname, f + ".png") });
  }
  await b.close();
})();
