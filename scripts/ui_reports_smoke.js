// Optional headless UI smoke test for the cache-report panel (jsdom).
//
//   npm install jsdom@24
//   node scripts/ui_reports_smoke.js http://127.0.0.1:8000
//
// Drives the report buttons in the rendered page: generate + hold a report,
// release it, check the saved-copies line, toggle report mode, clear cache and
// verify the epoch, and confirm the retransmit flow still completes.
let JSDOM;
let VirtualConsole;
try {
  ({ JSDOM, VirtualConsole } = require("jsdom"));
} catch (err) {
  console.error("jsdom not installed; run `npm install jsdom@24` first");
  process.exit(2);
}

const BASE = process.argv[2] || "http://127.0.0.1:8000";
let failures = 0;

function assert(cond, label) {
  if (cond) {
    console.log(`[PASS] ${label}`);
  } else {
    console.error(`[FAIL] ${label}`);
    failures += 1;
  }
}

async function main() {
  const payload = Buffer.from("cache report panel keeps retransmits lean\n".repeat(40));
  const fd = new FormData();
  fd.append("file", new Blob([payload]), "report-ui.txt");
  fd.append("cache_cap", "64");
  fd.append("piece_size", "128");
  const created = await fetch(BASE + "/api/session", { method: "POST", body: fd });
  assert(created.status === 201, "session created over multipart");

  const html = await (await fetch(BASE + "/")).text();
  const vc = new VirtualConsole();
  vc.on("jsdomError", (e) => console.error("jsdomError", e.message));
  const dom = new JSDOM(html, {
    url: BASE + "/",
    runScripts: "dangerously",
    resources: "usable",
    virtualConsole: vc,
    beforeParse(window) {
      window.fetch = (input, init) => {
        const url = typeof input === "string" ? input : input.url;
        return fetch(url.startsWith("http") ? url : BASE + url, init);
      };
    },
  });
  await new Promise((resolve) => {
    if (dom.window.document.readyState === "complete") resolve();
    else dom.window.addEventListener("load", resolve);
  });
  await new Promise((r) => setTimeout(r, 300));

  const doc = dom.window.document;
  const $ = (sel) => doc.querySelector(sel);
  const text = (sel) => ($(sel) ? $(sel).textContent.trim() : "<missing>");

  assert(!$("#reports-card").hidden, "reports card visible with session");
  assert(/启用/.test(text("#metric-report-mode")), "report mode shows enabled");
  assert(/0 份/.test(text("#metric-report-held")), "no held reports initially");
  assert(/本次补送跳过片号：—/.test(text("#skip-notice")), "skip line starts empty");

  async function click(selector) {
    const node = doc.querySelector(selector);
    if (!node) throw new Error("missing " + selector);
    node.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));
    await new Promise((r) => setTimeout(r, 220));
  }

  const seqInput = $("#dispatch-seq");
  async function dispatchSeq(link, seq) {
    seqInput.value = String(seq);
    await click(`button[data-link="${link}"][data-op="dispatch"]`);
  }

  // Cache #2/#3 out of order.
  await dispatchSeq("A", 2);
  await click('button[data-link="A"][data-op="arrive"]');
  await dispatchSeq("A", 3);
  await click('button[data-link="A"][data-op="arrive"]');

  await click('button[data-report-action="generate"]');
  assert(/1 份/.test(text("#metric-report-held")), "generated report is held (1)");
  assert(/#2 #3/.test($("#held-report-table tbody").textContent), "held table lists cached #2 #3");
  assert($("#held-report-table tbody button[data-release-id]"), "per-report release button present");

  await click('button[data-report-action="release"]');
  assert(/0 份/.test(text("#metric-report-held")), "held report released");
  assert(/#1/.test(text("#latest-report-tag")), "sender shows latest report #1");

  await click('button[data-action="cut-a"]');
  await click('button[data-action="retransmit-both"]');
  assert(/#2 #3/.test(text("#skip-notice")), "skip line lists #2 #3: " + text("#skip-notice"));

  await click('button[data-report-action="toggle_mode"]');
  assert(/停用/.test(text("#metric-report-mode")), "mode toggled to disabled");
  await click('button[data-report-action="toggle_mode"]');
  assert(/启用/.test(text("#metric-report-mode")), "mode toggled back to enabled");

  await click('button[data-report-action="clear_cache"]');
  assert(/^1$/.test(text("#metric-cache-epoch")), "cache epoch became 1");
  assert(/清空 1 次/.test(text("#metric-cache-epoch-sub")), "clear count shows 1");

  // Finish the drill through the UI.
  await click('button[data-report-action="generate"]');
  await click('button[data-report-action="release_all"]');
  await click('button[data-action="retransmit-both"]');
  await click('button[data-action="arrive-all-up"]');
  await new Promise((r) => setTimeout(r, 300));
  assert(text("#metric-complete").includes("已拼出"), "file complete after report-driven drill");

  const dl = await fetch(BASE + "/download");
  const bytes = Buffer.from(await dl.arrayBuffer());
  assert(bytes.equals(payload), "downloaded bytes match uploaded file");

  dom.window.close();
  if (failures) {
    console.error(`${failures} UI check(s) failed`);
    process.exit(1);
  }
  console.log("UI reports smoke test done");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
