// Mounts the real fno.js in jsdom and walks the "ideas built on end-of-day data while Breeze can give a live quote" story. Skips without jsdom.
const fs = require("fs"), path = require("path"), assert = require("assert");
let JSDOM;
try { ({ JSDOM } = require("jsdom")); } catch (e) { console.log("SKIP: jsdom is not installed"); process.exit(0); }
const fx = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const src = fs.readFileSync(path.join(__dirname, "..", "fno", "static", "fno.js"), "utf8");
const wait = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const dom = new JSDOM('<!doctype html><html><head></head><body><div id="fno-root"></div></body></html>', { runScripts: "outside-only", url: "http://localhost/", pretendToBeVisual: true });
  const w = dom.window, doc = w.document, errors = [], suggestBodies = [];
  w.addEventListener("error", e => errors.push(String(e.error || e.message)));
  let next = fx.hybrid;                                                    // what a LIVE /suggest answers with (an end-of-day request always gets fx.eod)
  const resp = (code, body) => ({ ok: code < 400, status: code, json: async () => body, text: async () => JSON.stringify(body) });
  w.fetch = async (url, opts) => {
    const u = String(url);
    if (u.endsWith("/api/auth/status")) return resp(404, {});
    if (u.includes("/api/fno/status")) return resp(200, fx.status);
    if (u.includes("/api/fno/symbols")) return resp(200, { symbols: ["TEST"] });
    if (u.includes("/api/fno/expiries")) return resp(200, { expiries: [fx.eod.expiry] });
    if (u.includes("/api/fno/live/quote")) return resp(200, fx.quote);
    if (u.includes("/api/fno/suggest")) { const b = JSON.parse(opts.body); suggestBodies.push(b); return resp(200, b.source === "breeze-live" ? next : fx.eod); }
    return resp(404, { detail: "not stubbed: " + u });
  };
  w.eval(src);
  await wait(150);
  const click = el => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true, cancelable: true }));
  const pan = () => doc.getElementById("fnoPanSug");
  const run = async () => { click(doc.getElementById("fnoRunSug")); await wait(200); };

  // ---- one stock, end-of-day source: the ideas say they are end-of-day and that no live price is part of them
  click(doc.getElementById("fnoModeOne"));
  doc.getElementById("fnoSym").value = "TEST";
  doc.getElementById("fnoAsof").value = fx.eod.asof;
  await run();
  let b = pan().querySelector("#fnoFresh");
  assert.ok(b, "end-of-day ideas carry a freshness banner");
  assert.ok(/use end-of-day data from/.test(b.textContent) && /days? ago/.test(b.textContent), "it says how old the data is: " + b.textContent);
  assert.ok(/No live price is part of them/.test(b.textContent), "and that no live price is used");
  assert.ok(b.querySelector("#fnoGoLive"), "with a button to switch to live data");
  assert.ok(b.classList.contains("bad"), "an old file is flagged");

  // ---- fetch a live quote: the banner now compares it with the price the ideas were built on
  doc.getElementById("fnoLiveRefresh").click();
  await wait(200);
  b = pan().querySelector("#fnoFresh");
  const price = fx.quote.ltp.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  assert.ok(b.textContent.includes(price), `the live price ${price} is named in the banner: ` + b.textContent);
  assert.ok(/not part of them/.test(b.textContent), "and declared not part of the ideas");
  assert.ok(/\+1\.4% against the/.test(b.textContent), "with how far it has moved from the price the ideas used: " + b.textContent);
  const quoteMsg = doc.getElementById("fnoLiveQuote").textContent;
  assert.ok(/do not use it/.test(quoteMsg) && !/5-minute/.test(quoteMsg), "the quote note is honest: " + quoteMsg);

  // ---- one click to live: the source switches, the request carries no historical date, and the end-of-day banner goes
  click(b.querySelector("#fnoGoLive"));
  await wait(300);
  assert.strictEqual(doc.getElementById("fnoSource").value, "breeze-live", "the source switched to hybrid");
  const liveReq = suggestBodies[suggestBodies.length - 1];
  assert.strictEqual(liveReq.source, "breeze-live"); assert.ok(!liveReq.asof, "a live request has no historical date"); assert.strictEqual(liveReq.symbol, "TEST");
  assert.ok(!pan().querySelector("#fnoFresh"), "live ideas have no end-of-day banner");
  assert.ok(!/5-minute/.test(pan().textContent), "hybrid ideas do not claim to use 5-minute bars");
  assert.ok(/SMA20\/50 days/.test(pan().textContent), "the trend is described on daily candles");
  assert.ok(/live IV against the stored history/.test(pan().textContent), "IV rank is described as live IV against the stored history");

  // ---- the live-only fallback (nothing stored) really is 5-minute: that label stays
  next = fx.live5;
  await run();
  assert.ok(/5-minute bars/.test(pan().textContent), "live-only mode still says 5-minute bars");

  // ---- the same banner for a whole-market scan on end-of-day data
  doc.getElementById("fnoSource").value = "bhavcopy"; doc.getElementById("fnoSource").dispatchEvent(new w.Event("change"));
  click(doc.getElementById("fnoModeMkt"));
  await wait(250);                                                          // the expiry list loads after the mode switch
  fx.scanResult.asof = fx.eod.asof;
  w.fetch = (orig => async (url, opts) => String(url).includes("/api/fno/scan") ? resp(200, fx.scanResult) : orig(url, opts))(w.fetch);
  await run();
  const sb = doc.getElementById("fnoPanSug").querySelector("#fnoFresh") || doc.querySelector("#fnoFresh");
  assert.ok(sb && /This scan uses end-of-day data from/.test(sb.textContent) && sb.querySelector("#fnoGoLive"),
    "a scan on end-of-day data carries the banner too. message: " + doc.getElementById("fnoMsg").textContent.slice(0, 200) + " | panel: " + doc.getElementById("fnoPanSug").textContent.slice(0, 300) +
    " | errors: " + errors.join(" | "));

  assert.deepStrictEqual(errors, [], "no script errors: " + errors.join(" | "));
  console.log("ok: freshness banner, live-quote comparison, one-click live switch, truthful bar labels, scan banner");
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
