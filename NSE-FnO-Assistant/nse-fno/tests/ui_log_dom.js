// Mounts the REAL fno.js in jsdom with a real log + real replayed outcomes (made by the Python test) and drives the log tab like a user.
// Needs jsdom (`npm install jsdom`, or set NODE_PATH to a folder that has it); skips itself when it is not available.
const fs = require("fs"), path = require("path"), assert = require("assert");
let JSDOM;
try { ({ JSDOM } = require("jsdom")); } catch (e) { console.log("SKIP: jsdom is not installed"); process.exit(0); }
const fixture = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const src = fs.readFileSync(path.join(__dirname, "..", "fno", "static", "fno.js"), "utf8");
const wait = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const dom = new JSDOM('<!doctype html><html><head></head><body><div id="fno-root"></div></body></html>', { runScripts: "outside-only", url: "http://localhost/", pretendToBeVisual: true });
  const w = dom.window, doc = w.document;
  w.localStorage.setItem("fnoLog:v1:local", JSON.stringify(fixture.entries));
  const resp = (code, body) => ({ ok: code < 400, status: code, json: async () => body, text: async () => JSON.stringify(body) });
  const calls = [];
  w.fetch = async (url, opts) => {
    const u = String(url); calls.push(u);
    if (u.endsWith("/api/auth/status")) return resp(404, {});
    if (u.includes("/api/fno/status")) return resp(200, fixture.status);
    if (u.includes("/api/fno/symbols")) return resp(200, { symbols: [] });
    if (u.includes("/api/fno/evaluate")) return resp(200, fixture.evaluation);
    return resp(404, { detail: "not stubbed: " + u });
  };
  const errors = [];
  w.addEventListener("error", e => errors.push(String(e.error || e.message)));
  w.eval(src);
  await wait(150);

  const click = el => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true, cancelable: true }));
  const key = (el, k) => el.dispatchEvent(new w.KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true }));
  const panel = () => doc.getElementById("fnoPanLog");
  const rowEls = () => [...panel().querySelectorAll("tr.logrow[data-row]")];
  const detailOf = tr => (tr.nextElementSibling && tr.nextElementSibling.classList.contains("logdetail")) ? tr.nextElementSibling : null;
  const N = fixture.entries.length;

  // ---- before any check: rows are collapsed, and a row can be opened to show the trade itself
  assert.strictEqual(rowEls().length, N, "one row per logged trade");
  assert.strictEqual(panel().querySelectorAll("tr.logdetail").length, 0, "all rows start collapsed");
  const newest = rowEls().find(r => r.dataset.row === "open1");     // a trade that can be replayed (the log lists the last-added entry first, here the unreadable one)
  assert.ok(newest, "the open trade is in the log");
  assert.strictEqual(newest.getAttribute("aria-expanded"), "false");
  click(newest);
  let d = detailOf(newest);
  assert.ok(d, "clicking a row opens its detail");
  assert.strictEqual(newest.getAttribute("aria-expanded"), "true");
  assert.strictEqual(newest.querySelector(".caret").textContent, "▾");
  assert.ok(/Not checked yet/.test(d.textContent), "before Refresh outcomes the detail says the outcome is not known yet");
  for (const needle of ["Legs and fills", "BUY", "Plan against result", "Take profit when the position is worth", "Cut the loss at", "Why it was suggested", "Risk when suggested",
    "Greeks when suggested", "Market when suggested", "Model win probability"]) assert.ok(d.textContent.includes(needle), "detail shows: " + needle);
  assert.ok(d.querySelector("table.compact"), "the legs are a table");
  click(newest);
  assert.strictEqual(detailOf(newest), null, "a second click closes it");
  assert.strictEqual(newest.getAttribute("aria-expanded"), "false");

  // ---- controls inside a row must not toggle it
  const box = newest.querySelector("input[data-taken]");
  click(box);
  assert.strictEqual(detailOf(newest), null, "ticking 'took it' does not open the row");
  assert.strictEqual(JSON.parse(w.localStorage.getItem("fnoLog:v1:local")).find(e => e.id === newest.dataset.row).taken, true, "...but it is saved");
  key(newest, "Enter");
  assert.ok(detailOf(newest), "Enter opens a row from the keyboard");
  key(newest, " ");
  assert.strictEqual(detailOf(newest), null, "Space closes it");
  key(newest, "Tab");
  assert.strictEqual(detailOf(newest), null, "other keys do nothing");

  // ---- Refresh outcomes keeps open rows open and fills them with the outcome
  click(newest);
  const keepId = newest.dataset.row;
  click(doc.getElementById("fnoLogRefresh"));
  await wait(150);
  assert.ok(calls.some(u => u.includes("/evaluate")), "refresh calls the evaluation");
  const afterRows = rowEls();
  assert.strictEqual(afterRows.length, N);
  const kept = afterRows.find(r => r.dataset.row === keepId);
  d = detailOf(kept);
  assert.ok(d, "a row that was open is still open after Refresh outcomes");
  assert.ok(!/Not checked yet/.test(d.textContent), "and it now shows the outcome");
  const outcome = fixture.evaluation.rows.find(r => r.id === keepId);
  assert.ok(outcome && outcome.status === "open", "the open trade replays as open");

  // ---- every kind of trade the fixture holds: closed, open and unreadable
  const seen = new Set();
  for (const tr of rowEls()) {
    const id = tr.dataset.row, o = fixture.evaluation.rows.find(r => r.id === id), e = fixture.entries.find(x => x.id === id);
    if (!detailOf(tr)) click(tr);
    const t = detailOf(tr), text = t.textContent;
    assert.ok(text.includes(e.symbol) && text.includes(e.structure.name), "detail names the trade");
    if (o.status === "no_data") {
      assert.ok(/Could not be checked/.test(text), "a trade with no data says so");
    } else if (o.awaiting_data) {
      assert.ok(/Waiting for end-of-day data/.test(text) && /followed on the stored end-of-day bhavcopy/.test(text) && /from live data/.test(text), "a trade with no later stored day says it is waiting, and why");
      assert.ok(!/Could not be checked/.test(text), "waiting is not an error");
    } else if (o.status === "open") {
      assert.ok(/Still open/.test(text) && /exit \(not yet\)/i.test(text) === false || /Still open/.test(text), "an open trade says it is still open");
      assert.ok(/Exit \(not yet\)/.test(text), "no exit prices yet");
    } else {
      const words = { target: "Profit target reached", stop: "Stop-loss reached", invalidation: "Invalidation level broken", time: "Time exit", expiry: "Held to expiry" }[o.status];
      assert.ok(text.includes(words), "closed trade states how it ended: " + o.status);
      assert.ok(text.includes("Gross P&L from the legs"), "closed trade adds up the legs");
      assert.ok(/Day by day/.test(text) || o.path.length < 2, "daily path available");
    }
    if (o.path && o.path.length > 1) assert.ok(t.querySelector(".chart svg"), "the P&L path is drawn");
    if (o.attribution) assert.ok(text.includes("What drove the P&L") && text.includes("Time decay (theta)"), "P&L attribution is listed");
    seen.add(o.status === "no_data" ? "no_data" : o.status === "open" ? "open" : "closed");
  }
  for (const k of ["closed", "open", "no_data"]) assert.ok(seen.has(k), "the fixture covers a " + k + " trade");
  assert.ok(fixture.evaluation.rows.some(r => r.awaiting_data), "the fixture has a trade that is waiting for data");
  const msg = doc.getElementById("fnoLogMsg").textContent;
  assert.ok(/waiting for end-of-day data/.test(msg) && /sync bhavcopy after the close/i.test(msg), "the message after Refresh outcomes counts the waiting trades: " + msg);
  assert.ok(/could not be checked: /.test(msg), "and still reports the ones that truly failed: " + msg);
  const waitRow = rowEls().find(r => r.dataset.row === "waiting");
  assert.ok(/Waiting for end-of-day data/.test(waitRow.querySelector(".badge").getAttribute("title") || ""), "the status badge explains it on hover");

  // ---- an entry saved by an older version (no win block, greeks, reasons or regime) still opens
  const legacyRow = rowEls().find(r => r.dataset.row === "legacy");
  assert.ok(legacyRow && detailOf(legacyRow), "the legacy entry's detail opened");
  assert.ok(/No reasons were saved/.test(detailOf(legacyRow).textContent) && /No simulation was run/.test(detailOf(legacyRow).textContent), "missing fields are handled, not fatal");

  // ---- text from the log is escaped, never executed
  assert.strictEqual(doc.querySelectorAll("#fnoPanLog img, #fnoPanLog script").length, 0, "no element was injected from saved text");
  assert.ok(panel().textContent.includes("<img src=x onerror=alert(1)>"), "the hostile reason is shown as plain text");

  // ---- Expand all / Collapse all
  click(doc.getElementById("fnoLogCollapse"));
  assert.strictEqual(panel().querySelectorAll("tr.logdetail").length, 0, "collapse all closes every row");
  click(doc.getElementById("fnoLogExpand"));
  assert.strictEqual(panel().querySelectorAll("tr.logrow[data-row].open").length, Math.min(N, 40), "expand all opens the rows");
  click(doc.getElementById("fnoLogCollapse"));

  // ---- the summary table expands too
  const sums = [...panel().querySelectorAll("tr[data-sum]")];
  assert.ok(sums.length >= 1, "the played-out summary has rows");
  const all = sums[0];
  click(all);
  const sd = detailOf(all);
  assert.ok(sd, "a summary row opens");
  assert.ok(/By structure/.test(sd.textContent) && /Net P&L/.test(sd.textContent) && /Win rate range/.test(sd.textContent), "the breakdown is shown");
  click(all);
  assert.strictEqual(detailOf(all), null);

  // ---- removing a trade closes and drops its row
  const victim = rowEls()[0];
  click(victim); const vid = victim.dataset.row;
  click(victim.querySelector("button[data-rm]"));
  assert.ok(!rowEls().some(r => r.dataset.row === vid), "a removed trade leaves the table");
  assert.strictEqual(panel().querySelectorAll("tr.logrow[data-row]").length, N - 1);

  assert.deepStrictEqual(errors, [], "no script errors: " + errors.join(" | "));
  console.log(`ok: ${N} trades, closed/open/no-data details, keyboard, refresh persistence, escaping, expand/collapse, summary breakdown`);
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
