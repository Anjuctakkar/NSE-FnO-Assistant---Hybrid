import datetime as dt
import gzip
import hashlib
import io
import json
import os
import tempfile
import zipfile
from pathlib import Path

try:
    from .test_scanner import MKT, build_market
    from .test_server import call, start
except ImportError:
    from test_scanner import MKT, build_market
    from test_server import call, start

from fno import bhavcopy_export as ex
from fno import service
from fno.bhavcopy import CANONICAL, BhavcopyStore
from fno.summary import SummaryIndex

_CACHE: dict = {}


def market():
    """A stored market of ~140 days and 6 optionable stocks, with summaries built for all days."""
    if "m" not in _CACHE:
        ctx = build_market(6)
        SummaryIndex(ctx.store, MKT).build()
        _CACHE["m"] = ctx
    return _CACHE["m"]


def empty_ctx():
    return service.Context(tempfile.mkdtemp())


def temp_files():
    return {p for p in Path(tempfile.gettempdir()).glob("fno-export-*")}


# ---------------------------------------------------------------- plan
def test_plan_describes_each_kind_and_refuses_what_cannot_be_exported():
    ctx = market()
    days = ctx.store.dates()
    p = ex.plan(ctx.store, "backup", days[10], days[19], [])
    assert p["days"] == 10 and p["first"] == days[10].isoformat() and p["filename"].endswith(f"{days[10]}_{days[19]}.zip") and p["bytes_estimate"] > 0
    assert ex.plan(ctx.store, "backup", None, None, [])["days"] == len(days)                       # no range: everything stored
    assert ex.plan(ctx.store, "backup", None, None, ["AAA"])["notes"][0].startswith("A backup always holds every stock")
    c = ex.plan(ctx.store, "csv", days[0], days[4], ["AAA", "BBB"])
    assert c["filename"].startswith("bhavcopy-rows-AAA-BBB-") and c["content_type"].startswith("text/csv")
    for bad, msg in ((("nonsense", None, None, []), "kind must be"), (("backup", days[5], days[2], []), "after the end date"),
                     (("csv", None, None, []), "limited to 20 days"), (("csv", dt.date(2001, 1, 1), dt.date(2001, 2, 1), []), "No stored days between")):
        try:
            ex.plan(ctx.store, *bad)
        except ValueError as e:
            assert msg in str(e), (bad, str(e))
        else:
            raise AssertionError(f"expected a refusal: {bad}")
    try:
        ex.plan(empty_ctx().store, "backup", None, None, [])
    except ValueError as e:
        assert "No bhavcopy is stored yet" in str(e)


def test_plan_for_summaries_leaves_out_days_without_one():
    ctx = market()
    days = ctx.store.dates()
    victim = SummaryIndex(ctx.store, MKT).path_for(days[3])
    saved = victim.read_bytes()
    victim.unlink()
    try:
        p = ex.plan(ctx.store, "summary", days[0], days[6], [])
        assert p["days"] == 6 and any("1 of 7 days have no summary" in n for n in p["notes"])
    finally:
        victim.write_bytes(saved)
    own = empty_ctx()
    own.store.path_for(days[0]).parent.mkdir(parents=True, exist_ok=True)
    own.store.path_for(days[0]).write_bytes(ctx.store.path_for(days[0]).read_bytes())
    try:
        ex.plan(own.store, "summary", None, None, [])
    except ValueError as e:
        assert "No stock summaries have been built" in str(e)


# ---------------------------------------------------------------- backup and restore
def test_a_backup_restores_into_an_empty_store_byte_for_byte():
    ctx = market()
    days = ctx.store.dates()[20:50]
    f = ex.build(ctx.store, "backup", days[0], days[-1], [], "9.9.9")
    try:
        data = Path(f.path).read_bytes()
        assert f.size == len(data) and f.days == 30 and f.filename.endswith(".zip")
    finally:
        f.cleanup()
    assert not os.path.exists(f.path)                                                              # the temporary file is gone
    z = zipfile.ZipFile(io.BytesIO(data))
    manifest = json.loads(z.read("manifest.json"))
    assert manifest["kind"] == ex.MANIFEST_KIND and manifest["version"] == 1 and manifest["days"] == 30 and manifest["app_version"] == "9.9.9"
    assert manifest["columns"] == CANONICAL and len(manifest["files"]) == 30 and set(z.namelist()) == {"manifest.json"} | {e["name"] for e in manifest["files"]}
    assert all(hashlib.sha256(z.read(e["name"])).hexdigest() == e["sha256"] for e in manifest["files"])
    fresh = empty_ctx()
    r = service.import_bhavcopy(fresh, "backup.zip", data)
    assert r["restored"]["restored"] == 30 and r["restored"]["overwritten"] == 0 and r["imported"]["date"] == days[-1].isoformat()
    assert "restored 30 days from a backup" in r["imported"]["message"] and fresh.store.dates() == days
    for d in (days[0], days[13], days[-1]):
        assert fresh.store.path_for(d).read_bytes() == ctx.store.path_for(d).read_bytes() and fresh.store.read_day(d) == ctx.store.read_day(d)
    again = service.import_bhavcopy(fresh, "backup.zip", data)                                     # restoring twice replaces, never duplicates
    assert again["restored"]["overwritten"] == 30 and "30 replaced" in again["imported"]["message"] and fresh.store.dates() == days


def _backup_bytes(days_slice=slice(0, 3)):
    ctx = market()
    days = ctx.store.dates()[days_slice]
    f = ex.build(ctx.store, "backup", days[0], days[-1], [], "t")
    try:
        return Path(f.path).read_bytes()
    finally:
        f.cleanup()


def _rewrite(data, edit):
    """Rebuild the zip with `edit(name, blob, manifest) -> (name, blob)` applied, keeping the manifest's own hashes unless the edit changes them."""
    src = zipfile.ZipFile(io.BytesIO(data))
    manifest = json.loads(src.read("manifest.json"))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n in src.namelist():
            if n == "manifest.json":
                continue
            nn, blob = edit(n, src.read(n), manifest)
            z.writestr(nn, blob)
        z.writestr("manifest.json", json.dumps(manifest))
    return out.getvalue()


def test_a_damaged_or_unsafe_backup_is_refused_and_nothing_is_written():
    good = _backup_bytes()
    first = json.loads(zipfile.ZipFile(io.BytesIO(good)).read("manifest.json"))["files"][0]["name"]
    tampered = _rewrite(good, lambda n, b, m: (n, b[:-8] + b"\x00" * 8 if n == first else b))
    wrong_header = _rewrite(good, lambda n, b, m: (n, gzip.compress(b"a,b,c\n2024-01-01,x,y\n")) if n == first else (n, b))

    def other_date(n, b, m):                                                     # a valid file for one day presented as another day
        return n, b
    bad_name = json.loads(zipfile.ZipFile(io.BytesIO(good)).read("manifest.json"))
    cases = {"checksum": tampered, "expected columns": None}
    fresh = empty_ctx()
    for label, blob in (("checksum", tampered),):
        try:
            service.import_bhavcopy(fresh, "x.zip", blob)
        except service.ServiceError as e:
            assert "could not be restored" in str(e) and "damaged" in str(e), str(e)
        else:
            raise AssertionError(label)
    assert fresh.store.dates() == []                                             # not one day was written
    # a manifest whose hashes were recomputed over a file with the wrong columns is still refused
    def fix_hash(n, b, m):
        if n == first:
            b = gzip.compress(b"a,b,c\n2024-01-01,x,y\n")
            for e in m["files"]:
                if e["name"] == n:
                    e["sha256"] = hashlib.sha256(b).hexdigest()
        return n, b
    try:
        service.import_bhavcopy(fresh, "x.zip", _rewrite(good, fix_hash))
    except service.ServiceError as e:
        assert "expected columns" in str(e)
    else:
        raise AssertionError("wrong columns")
    assert fresh.store.dates() == []
    # traversal and odd names
    for evil in ("../evil.csv.gz", "fo/../../evil.csv.gz", "fo/2024-13-45.csv.gz", "/etc/passwd"):
        def rename(n, b, m, evil=evil):
            if n == first:
                for e in m["files"]:
                    if e["name"] == n:
                        e["name"] = evil
                return evil, b
            return n, b
        try:
            service.import_bhavcopy(fresh, "x.zip", _rewrite(good, rename))
        except service.ServiceError as e:
            assert "could not be restored" in str(e)
        else:
            raise AssertionError(f"accepted {evil}")
    assert fresh.store.dates() == [] and not list(Path(fresh.store.root).glob("*.tmp"))


def test_only_this_apps_backups_are_treated_as_backups():
    fresh = empty_ctx()
    assert ex.restore(fresh.store, b"not a zip at all") is None and ex.restore(fresh.store, b"") is None
    plain = io.BytesIO()
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("some_bhavcopy.csv", "a,b\n1,2\n")
    assert ex.restore(fresh.store, plain.getvalue()) is None                                    # a raw NSE-style zip goes to the normal importer
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("manifest.json", json.dumps({"kind": "something-else"}))
    assert ex.restore(fresh.store, other.getvalue()) is None
    newer = io.BytesIO()
    with zipfile.ZipFile(newer, "w") as z:
        z.writestr("manifest.json", json.dumps({"kind": ex.MANIFEST_KIND, "version": 99, "files": []}))
    try:
        ex.restore(fresh.store, newer.getvalue())
    except ValueError as e:
        assert "version 99" in str(e)
    else:
        raise AssertionError("an unknown version must be refused")
    empty = io.BytesIO()
    with zipfile.ZipFile(empty, "w") as z:
        z.writestr("manifest.json", json.dumps({"kind": ex.MANIFEST_KIND, "version": 1, "files": []}))
    try:
        ex.restore(fresh.store, empty.getvalue())
    except ValueError as e:
        assert "lists no files" in str(e)


# ---------------------------------------------------------------- csv and summary
def test_csv_export_matches_the_stored_rows_and_filters_by_stock():
    ctx = market()
    days = ctx.store.dates()[30:35]
    f = ex.build(ctx.store, "csv", days[0], days[-1], [], "t")
    try:
        lines = Path(f.path).read_text(encoding="utf-8").splitlines()
    finally:
        f.cleanup()
    expected = sum(len(ctx.store.read_day(d)) for d in days)
    assert lines[0].split(",") == CANONICAL and len(lines) - 1 == expected == f.rows
    one = ex.build(ctx.store, "csv", None, None, ["BBB"], "t")                                   # a stock filter lifts the day limit
    try:
        rows = [ln.split(",") for ln in Path(one.path).read_text(encoding="utf-8").splitlines()[1:]]
    finally:
        one.cleanup()
    assert one.days == len(ctx.store.dates()) and rows and {r[1] for r in rows} == {"BBB"} and len(rows) == one.rows
    assert len(rows) == sum(1 for d in ctx.store.dates() for r in ctx.store.read_day(d) if r["symbol"] == "BBB")
    assert one.filename.startswith("bhavcopy-rows-BBB-")


def test_csv_export_stops_cleanly_at_the_row_limit_and_leaves_no_temp_file():
    ctx = market()
    days = ctx.store.dates()
    before = temp_files()
    saved, ex.MAX_CSV_ROWS = ex.MAX_CSV_ROWS, 50
    try:
        try:
            ex.build(ctx.store, "csv", days[0], days[3], [], "t")
        except ValueError as e:
            assert "exceed 50 rows" in str(e)
        else:
            raise AssertionError("expected the limit to apply")
    finally:
        ex.MAX_CSV_ROWS = saved
    assert temp_files() == before


def test_summary_export_is_one_row_per_stock_per_day():
    ctx = market()
    days = ctx.store.dates()[60:70]
    f = ex.build(ctx.store, "summary", days[0], days[-1], [], "t")
    try:
        lines = Path(f.path).read_text(encoding="utf-8").splitlines()
    finally:
        f.cleanup()
    head = lines[0].split(",")
    assert head[:2] == ["date", "symbol"] and "atm_iv" in head and "put_oi" in head and len(lines) - 1 == f.rows
    per_day = {}
    for ln in lines[1:]:
        per_day.setdefault(ln.split(",")[0], set()).add(ln.split(",")[1])
    assert sorted(per_day) == [d.isoformat() for d in days] and all(len(v) >= 6 for v in per_day.values())
    one = ex.build(ctx.store, "summary", days[0], days[-1], ["CCC"], "t")
    try:
        assert {ln.split(",")[1] for ln in Path(one.path).read_text(encoding="utf-8").splitlines()[1:]} == {"CCC"} and one.rows == 10
    finally:
        one.cleanup()


# ---------------------------------------------------------------- service input handling
def test_the_service_parses_symbols_dates_and_kind_strictly():
    ctx = market()
    days = ctx.store.dates()
    p = service.export_plan(ctx, {"kind": "CSV", "from": days[0].isoformat(), "to": days[2].isoformat(), "symbols": "aaa, bbb  aaa"})
    assert p["kind"] == "csv" and p["symbols"] == ["AAA", "BBB"] and p["days"] == 3
    assert service.export_plan(ctx, {})["kind"] == "backup"                                       # the default is the full backup
    for bad in ({"kind": "pdf"}, {"from": "yesterday"}, {"symbols": "AA;DROP TABLE"}, {"symbols": ",".join(f"S{i}" for i in range(101)), "kind": "csv"}):
        try:
            service.export_plan(ctx, bad)
        except service.ServiceError:
            pass
        else:
            raise AssertionError(f"accepted {bad}")


# ---------------------------------------------------------------- over HTTP
def test_the_standalone_server_streams_a_backup_download_and_reports_problems_as_json():
    ctx = market()
    srv, base, _ = start(ctx)
    before = temp_files()
    try:
        days = ctx.store.dates()
        q = f"?kind=backup&from={days[0]}&to={days[4]}"
        code, h, body = call(base + "/api/fno/bhavcopy/export/plan" + q)
        plan = json.loads(body)
        assert code == 200 and plan["days"] == 5 and plan["filename"].endswith(".zip")
        code, h, body = call(base + "/api/fno/bhavcopy/export" + q)
        assert code == 200 and h["Content-Type"] == "application/zip" and int(h["Content-Length"]) == len(body)
        assert h["Content-Disposition"] == f'attachment; filename="{plan["filename"]}"' and h["Cache-Control"] == "no-store"
        assert len(zipfile.ZipFile(io.BytesIO(body)).namelist()) == 6                              # 5 days and the manifest
        code, h, body = call(base + "/api/fno/bhavcopy/export?kind=csv")                           # every contract of every day: refused with a reason
        assert code == 400 and "limited to 20 days" in json.loads(body)["detail"] and "json" in h["Content-Type"]
        code, h, body = call(base + "/api/fno/bhavcopy/export?kind=csv&symbols=AAA&from=2024-07-12&to=2024-07-30")
        assert code == 200 and h["Content-Type"].startswith("text/csv") and body.decode().splitlines()[0].split(",") == CANONICAL
    finally:
        srv.shutdown()
    assert temp_files() == before                                                                   # every temporary export was deleted


def test_the_standalone_server_restores_a_backup_through_the_import_endpoint():
    data = _backup_bytes(slice(5, 9))
    fresh = empty_ctx()
    srv, base, _ = start(fresh)
    try:
        code, h, body = call(base + "/api/fno/bhavcopy/import?name=backup.zip", raw=data, headers={"Content-Type": "application/octet-stream"}, method="POST")
        out = json.loads(body)
        assert code == 200 and out["restored"]["restored"] == 4 and out["bhavcopy"]["days"] == 4
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- hosted (FastAPI) router
def test_the_hosted_router_serves_plan_and_download_and_deletes_the_temp_file():
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
    except ImportError:
        print("  (fastapi is not installed: the hosted-router export test was skipped)")
        return
    from fno.api import Backend, build_router
    ctx = market()
    app = FastAPI()
    app.include_router(build_router(Backend(ctx), lambda: None, lambda: None))
    client = TestClient(app)
    before = temp_files()
    days = ctx.store.dates()
    q = f"?kind=backup&from={days[0]}&to={days[2]}"
    plan = client.get("/api/fno/bhavcopy/export/plan" + q)
    assert plan.status_code == 200 and plan.json()["days"] == 3
    r = client.get("/api/fno/bhavcopy/export" + q)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip" and plan.json()["filename"] in r.headers["content-disposition"]
    assert len(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == 4 and r.headers["cache-control"] == "no-store"
    bad = client.get("/api/fno/bhavcopy/export?kind=csv")
    assert bad.status_code == 400 and "limited to 20 days" in bad.json()["detail"]
    assert temp_files() == before


def test_the_hosted_import_route_accepts_an_upload_and_restores_a_backup():
    """Regression: with postponed annotations FastAPI could not see `Request` and every upload to /bhavcopy/import answered 422."""
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
    except ImportError:
        print("  (fastapi is not installed: the hosted-router import test was skipped)")
        return
    from fno.api import Backend, build_router
    fresh = empty_ctx()
    app = FastAPI()
    app.include_router(build_router(Backend(fresh), lambda: None, lambda: None))
    client = TestClient(app)
    r = client.post("/api/fno/bhavcopy/import?name=backup.zip", content=_backup_bytes(slice(0, 4)), headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 200 and r.json()["restored"]["restored"] == 4 and fresh.store.coverage()["days"] == 4
    bad = client.post("/api/fno/bhavcopy/import?name=x.csv", content=b"not,a,bhavcopy\n1,2,3\n", headers={"Content-Type": "application/octet-stream"})
    assert bad.status_code == 400 and "could not be imported" in bad.json()["detail"]
