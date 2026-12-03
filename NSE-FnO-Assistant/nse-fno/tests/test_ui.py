import datetime as dt
import shutil
import subprocess
from pathlib import Path


def test_ui_helpers_in_node():
    """The UI's pure functions (escaping, rupee formatting, chart ticks, plain-English Greeks). Skipped without node."""
    node = shutil.which("node")
    if not node:
        print("   (node not installed: UI helper tests skipped)")
        return
    r = subprocess.run([node, str(Path(__file__).parent / "ui_helpers.js")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_ui_script_has_valid_syntax_and_no_cdn_dependencies():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    html = (Path(__file__).resolve().parent.parent / "fno" / "static" / "index.html").read_text(encoding="utf-8")
    for text in (js, html):
        assert "http://" not in text.replace("http://127.0.0.1", "") and "https://" not in text, "no external resources: the dashboard's CSP forbids them"
    assert "innerHTML" in js and "esc(" in js                    # dynamic text is escaped before it is inserted
    assert "end-of-day settlement data, not live or intraday quotes" in js
    assert "Latest bhavcopy settlement date" in js
    assert 'id="fnoSyncLatest"' in js and 'doSync({})' in js
    assert 'id="fnoBreezeApiKey"' in js and 'id="fnoBreezeApiSecret"' in js and 'id="fnoBreezeSessionToken"' in js
    assert 'id="fnoBreezeTest"' in js and 'post("/breeze/test"' in js
    assert 'id="fnoLiveRefresh"' in js and 'post("/live/quote"' in js
    assert "ICICI Breeze quote is fetched on demand" in js
    assert 'id="fnoAppVersion"' in js and 'textContent = appVersion ? `App version ${appVersion}`' in js
    assert "loaded NSE option data" in js and "no loaded NSE contracts" in js
    assert 'class="fno-toolbar"' in js
    assert 'src="/laxmi-logo-dark.png" alt="Laxmi Edge with AI"' in html
    assert 'id="fnoChatToggle"' in js and 'id="fnoChatPanel"' in js
    assert 'id="fnoChatMode"' in js and "App data only · no model" in js and "AI model" in js
    assert 'id="fnoChatProvider"' in js and 'id="fnoChatApiKey"' in js
    assert "function answerAppChat" in js and 'post("/chat"' in js
    assert 'localStorage.setItem("fnoChatApiKey"' not in js
    assert 'value="breeze-live"' in js and "Breeze-live evaluates one stock" in js
    assert "strategy inputs remain bhavcopy-based." not in js
    node = shutil.which("node")
    if node:
        r = subprocess.run([node, "--check", str(Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js")], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_ui_has_the_live_market_scan_and_win_probability_controls():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert 'id="fnoLiveN"' in js and 'post("/live-scan/start"' in js and "/live-scan/status?id=" in js and 'post("/live-scan/cancel"' in js
    assert "async function runLiveScan" in js and "function liveStrip" in js and "function winBlock" in js
    assert "win probability" in js and '"win", "regime"' in js           # shown on the card and kept in the user's log
    assert "Breeze-live supports one stock at a time" not in js


def test_ui_has_the_hybrid_controls_refresh_and_auto_refresh():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert "Hybrid: live Breeze + bhavcopy EOD" in js and "(5-minute)</option>" not in js
    assert "async function liveJob" in js and "async function refreshLive" in js and "function autoTick" in js and "function setAuto" in js
    assert 'id="fnoRefreshLive"' in js and 'id="fnoAutoLive"' in js and "market_session" in js and "refresh: true" in js
    assert "live_chg_pct" in js and "re-ranked on today's moves" in js


def test_ui_shows_the_version_with_its_release_date():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert "app_version_date" in js and "S.status.app_version +" in js


def test_ui_updates_the_page_header_version_when_the_host_page_has_one():
    root = Path(__file__).resolve().parent.parent / "fno" / "static"
    js = (root / "fno.js").read_text(encoding="utf-8")
    html = (root / "index.html").read_text(encoding="utf-8")
    assert 'getElementById("shellVersion")' in js and 'id="shellVersion"' in html and "__APP_VERSION__" in html


def test_ui_shows_the_symbol_diagnosis_steps_and_the_end_of_day_fallback_banner():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert "result.steps" in js and "symbol_ok" in js and "live_fallback" in js and "this is end-of-day data" in js


def test_ui_explains_failures_by_reason_and_no_longer_claims_five_calls_per_stock():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert "quote_failed_summary" in js and "Why stocks could not be priced live" in js and "st.app_version" in js
    assert "about 5 calls each" not in js and "prices every eligible stock first" in js


def test_ui_offers_the_scan_scope_and_websocket_choices_and_shows_where_prices_came_from():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert 'id="fnoLiveScope"' in js and 'value="top_traded" selected' in js and 'value="whole_market"' in js and 'id="fnoLiveWs"' in js
    assert 'scope: val("#fnoLiveScope")' in js and "use_ws: $(\"#fnoLiveWs\").checked" in js and "r.price_source" in js and "by websocket" in js


def test_ui_has_the_export_card_with_a_pre_check_and_a_restore_message():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    assert 'id="fnoExportWrap"' in js and 'id="fnoExpKind"' in js and 'value="backup"' in js and 'value="csv"' in js and 'value="summary"' in js
    assert 'api("/bhavcopy/export/plan?"' in js and 'API + "/bhavcopy/export?"' in js and "async function doExport" in js          # checked before the download starts
    assert "r.restored" in js and "Restored <b>" in js and "Take a backup before you redeploy" in js


def _jsdom_node_path():
    """Where node can find jsdom: FNO_JSDOM_PATH, NODE_PATH, a node_modules next to the project, or the usual scratch folder. None = not installed."""
    import os
    for cand in [os.environ.get("FNO_JSDOM_PATH"), os.environ.get("NODE_PATH"), str(Path(__file__).resolve().parent.parent / "node_modules"), "/tmp/jsd/node_modules"]:
        if cand and (Path(cand) / "jsdom").exists():
            return cand
    return None


def test_the_log_tab_expands_each_row_into_the_full_trade_in_a_real_dom():
    """Runs the real fno.js in jsdom against real suggestions replayed by the real evaluation code. Skipped without node or jsdom."""
    import json
    import os
    import tempfile
    node = shutil.which("node")
    jsd = _jsdom_node_path()
    if not node or not jsd:
        print("   (node or jsdom not available: the log DOM test was skipped; `npm install jsdom` to enable it)")
        return
    try:
        from .test_service import seeded_ctx
    except ImportError:
        from test_service import seeded_ctx
    from fno import service
    ctx, _ = seeded_ctx()
    dates = ctx.store.dates()
    keys = ["id", "symbol", "asof", "structure", "exit_plan", "score", "reasons", "risk", "greeks", "pop", "win", "regime", "dte", "warnings", "source", "kind", "spot"]
    entries, seen = [], set()
    for d in list(reversed(dates[-6:-1])) + list(reversed(dates[:-25][::3])):      # the newest days are still open; the older ones finish
        r = service.run_suggest(ctx, {"symbol": "TEST", "source": "bhavcopy", "asof": d.isoformat(), "min_score": 0, "allow_futures": False})
        for s in r["suggestions"][:1]:
            if (s["asof"], s["structure"]["name"]) not in seen:
                seen.add((s["asof"], s["structure"]["name"]))
                entries.append({**{k: s.get(k) for k in keys}, "logged_at": "2026-11-20T10:00:00", "taken": False})
        if len(entries) >= 9:
            break
    assert len(entries) >= 3
    base = next(e for e in entries if e["asof"] == max(x["asof"] for x in entries))                     # the newest suggestion, given a plan that cannot trigger before the data ends
    still_open = dict(base, id="open1", exit_plan=dict(base["exit_plan"], profit_target=1e9, stop_loss=-1e9, exit_dte=-1, invalidation=None))
    hostile = dict(entries[0], id="hostile", reasons=["<img src=x onerror=alert(1)>"] + list(entries[0]["reasons"]), asof=(dt.date.fromisoformat(entries[0]["asof"]) - dt.timedelta(days=1)).isoformat())
    legacy = {k: v for k, v in dict(entries[1], id="legacy").items() if k not in ("win", "greeks", "reasons", "warnings", "regime", "source", "kind", "spot")}   # saved by an older version
    legacy["risk"] = {k: v for k, v in legacy["risk"].items() if k != "score_parts"}
    waiting = dict(base, id="waiting", source="breeze-live", asof=dates[-1].isoformat())                  # suggested from live data on the last day the store knows
    ghost = dict(entries[-1], id="ghost", symbol="GHOST")
    entries = [hostile] + entries + [legacy, still_open, waiting, ghost]
    evaluation = service.run_evaluate(ctx, {"entries": entries})
    kinds = {r["status"] for r in evaluation["rows"]}
    assert "no_data" in kinds and "open" in kinds and kinds - {"no_data", "open"}, kinds                 # the fixture must hold closed, open and unreadable trades
    fixture = {"entries": entries, "evaluation": evaluation, "status": service.status(ctx)}
    path = os.path.join(tempfile.mkdtemp(), "fixture.json")
    Path(path).write_text(json.dumps(fixture), encoding="utf-8")
    env = dict(os.environ, NODE_PATH=jsd)
    r = subprocess.run([node, str(Path(__file__).parent / "ui_log_dom.js"), path], capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0, r.stdout + r.stderr


def test_ui_source_has_the_expandable_log_rows():
    js = (Path(__file__).resolve().parent.parent / "fno" / "static" / "fno.js").read_text(encoding="utf-8")
    for needle in ("function logDetail", "function summaryDetail", "function logLegs", "function logPath", 'aria-expanded', 'tr.logdetail', "Expand all", "Collapse all",
                   "Legs and fills", "Plan against result", "Model win probability", "What drove the P&amp;L", "Click a row to open the full trade"):
        assert needle in js, needle


def test_end_of_day_ideas_say_so_and_offer_live_data_in_a_real_dom():
    """Runs the real fno.js in jsdom: the freshness banner, the live-quote comparison, the one-click switch to hybrid, and truthful bar labels."""
    import copy
    import json
    import os
    import tempfile
    node = shutil.which("node")
    jsd = _jsdom_node_path()
    if not node or not jsd:
        print("   (node or jsdom not available: the ideas DOM test was skipped; `npm install jsdom` to enable it)")
        return
    try:
        from .test_service import seeded_ctx
    except ImportError:
        from test_service import seeded_ctx
    from fno import service
    ctx, _ = seeded_ctx()
    eod = service.run_suggest(ctx, {"symbol": "TEST", "source": "bhavcopy", "asof": "2024-07-10", "min_score": 0, "allow_futures": False})
    assert eod["suggestions"] and eod["bar_interval"] == "daily" and eod["source"] == "bhavcopy"
    hybrid = copy.deepcopy(eod)
    hybrid.update(source="breeze-live", bar_interval="daily")
    live5 = copy.deepcopy(eod)
    live5.update(source="breeze-live", bar_interval="5-minute")
    spot = eod["regime"]["spot"]
    scan = {"mode": "scan", "source": "bhavcopy", "asof": eod["asof"], "expiry": eod["expiry"], "ideas": [dict(s, scan={"rank": 1}) for s in eod["suggestions"][:1]], "data_notes": [],
            "issue": None, "note": "", "market": {}, "universe": 6, "eligible": 6, "skipped": {}, "top_shortlist": [], "config": {}}
    fixture = {"eod": eod, "hybrid": hybrid, "live5": live5, "scanResult": scan, "status": service.status(ctx),
               "quote": {"symbol": "TEST", "ltp": round(spot * 1.014, 2), "open": spot, "high": spot * 1.02, "low": spot * 0.99, "change": 5.0, "change_pct": 1.4, "timestamp": "now",
                         "provider": "ICICI Breeze"}}
    fixture["live5"]["note"] = ""
    path = os.path.join(tempfile.mkdtemp(), "ideas.json")
    Path(path).write_text(json.dumps(fixture), encoding="utf-8")
    r = subprocess.run([node, str(Path(__file__).parent / "ui_ideas_dom.js"), path], capture_output=True, text=True, timeout=120, env=dict(os.environ, NODE_PATH=jsd))
    assert r.returncode == 0, r.stdout + r.stderr


def test_run_suggest_reports_the_kind_of_bars_the_technicals_use():
    try:
        from .test_service import seeded_ctx
    except ImportError:
        from test_service import seeded_ctx
    from fno import service
    ctx, _ = seeded_ctx()
    assert service.run_suggest(ctx, {"symbol": "TEST", "source": "bhavcopy", "asof": "2024-07-10", "min_score": 0})["bar_interval"] == "daily"
