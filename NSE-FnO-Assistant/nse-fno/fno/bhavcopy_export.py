"""
Export (and restore) the stored bhavcopy.

Why it exists: on a host with an ephemeral disk (Render without a persistent disk) the stored days vanish at every deploy or restart. A backup taken
from the app can be imported back. It is also how the data gets into Excel or another tool.

Three kinds:
    backup   a zip of the stored per-day files (canonical gzip CSVs) plus manifest.json (version, date range, size and SHA-256 of every file).
             Restoring is the existing "Import file" button: a zip with that manifest is recognised and every file is checked before anything is written.
    csv      the stored contract rows as one plain CSV (date, symbol, inst, expiry, strike, kind, price, oi, volume, under, lot). Every contract of
             every stock is ~tens of thousands of rows a day, so without a stock filter the range is limited; with one it is not.
    summary  one row per stock per day (spot, ATM IV, call/put OI, volumes, futures): small enough for a whole year, but only for days whose
             summary has been built (the market scan builds them).

Every export is built in a temporary file first, so an error ("too many rows") is reported cleanly instead of in the middle of a download.
Only data this app stored (public NSE end-of-day files) is exported. Nothing about credentials or settings is included.
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .bhavcopy import CANONICAL, BhavcopyStore

KINDS = ("backup", "csv", "summary")
MANIFEST_KIND = "fno-bhavcopy-backup"
BACKUP_VERSION = 1
MAX_CSV_ROWS = 2_000_000
MAX_UNFILTERED_CSV_DAYS = 20
MAX_RESTORE_FILES = 800
MAX_MEMBER_BYTES = 80 * 1024 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_MEMBER = re.compile(r"fo/(\d{4}-\d{2}-\d{2})\.csv\.gz")
_CONTENT_TYPES = {"backup": "application/zip", "csv": "text/csv; charset=utf-8", "summary": "text/csv; charset=utf-8"}


@dataclass
class ExportFile:
    path: str
    filename: str
    content_type: str
    size: int
    kind: str
    days: int
    rows: Optional[int] = None

    def cleanup(self) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass


# ---------------------------------------------------------------------------------------------- planning
def _summary_path(store: BhavcopyStore, d: dt.date) -> Path:
    return store.root.parent / "summary" / f"{d.isoformat()}.csv.gz"


def plan(store: BhavcopyStore, kind: str, start: Optional[dt.date], end: Optional[dt.date], symbols: list[str]) -> dict[str, Any]:
    """What an export would contain, and why it would be refused. Raises ValueError with a message the user can act on."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}.")
    if start and end and start > end:
        raise ValueError("The start date is after the end date.")
    stored = store.dates()
    if not stored:
        raise ValueError("No bhavcopy is stored yet: sync or import some first.")
    days = [d for d in stored if (start is None or d >= start) and (end is None or d <= end)]
    if not days:
        raise ValueError(f"No stored days between {start or stored[0]} and {end or stored[-1]} (stored: {stored[0]} to {stored[-1]}).")
    notes: list[str] = []
    estimate: Optional[int] = None
    if kind == "backup":
        estimate = sum(store.path_for(d).stat().st_size for d in days)
        if symbols:
            notes.append("A backup always holds every stock, so the stock filter is ignored.")
    elif kind == "csv":
        if not symbols and len(days) > MAX_UNFILTERED_CSV_DAYS:
            raise ValueError(f"A CSV of every contract is tens of thousands of rows a day, so it is limited to {MAX_UNFILTERED_CSV_DAYS} days without a stock filter "
                             f"({len(days)} selected). Narrow the dates, name the stocks, or choose Backup for everything.")
    else:
        have = [d for d in days if _summary_path(store, d).exists()]
        if not have:
            raise ValueError("No stock summaries have been built for those days yet. Run the market scan once (it builds them), then export again.")
        if len(have) < len(days):
            notes.append(f"{len(days) - len(have)} of {len(days)} days have no summary yet and are left out.")
        days = have
    first, last = days[0].isoformat(), days[-1].isoformat()
    tag = ("-" + "-".join(symbols[:3]) + ("-etc" if len(symbols) > 3 else "")) if symbols and kind != "backup" else ""
    name = {"backup": f"bhavcopy-backup-{first}_{last}.zip", "csv": f"bhavcopy-rows{tag}-{first}_{last}.csv",
            "summary": f"bhavcopy-stock-summary{tag}-{first}_{last}.csv"}[kind]
    return {"kind": kind, "days": len(days), "first": first, "last": last, "symbols": symbols, "bytes_estimate": estimate, "filename": name,
            "content_type": _CONTENT_TYPES[kind], "notes": notes, "stored_days": len(stored)}


# ---------------------------------------------------------------------------------------------- building
def _days_for(store: BhavcopyStore, p: dict[str, Any]) -> list[dt.date]:
    first, last = dt.date.fromisoformat(p["first"]), dt.date.fromisoformat(p["last"])
    days = [d for d in store.dates() if first <= d <= last]
    return [d for d in days if _summary_path(store, d).exists()] if p["kind"] == "summary" else days


def build(store: BhavcopyStore, kind: str, start: Optional[dt.date], end: Optional[dt.date], symbols: list[str], app_version: str = "") -> ExportFile:
    """Write the export to a temporary file and return it. The caller sends it and then calls cleanup()."""
    p = plan(store, kind, start, end, symbols)
    days = _days_for(store, p)
    fd, tmp = tempfile.mkstemp(prefix="fno-export-", suffix=".zip" if kind == "backup" else ".csv")
    os.close(fd)
    rows: Optional[int] = None
    try:
        if kind == "backup":
            _write_backup(store, days, tmp, app_version)
        else:
            rows = _write_csv(store, kind, days, set(symbols), tmp)
        return ExportFile(tmp, p["filename"], p["content_type"], os.path.getsize(tmp), kind, len(days), rows)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_backup(store: BhavcopyStore, days: list[dt.date], path: str, app_version: str) -> None:
    files = []
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as z:      # the day files are already gzip: no point compressing twice
        for d in days:
            blob = store.path_for(d).read_bytes()
            name = f"fo/{d.isoformat()}.csv.gz"
            z.writestr(name, blob)
            files.append({"name": name, "date": d.isoformat(), "bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()})
        manifest = {"kind": MANIFEST_KIND, "version": BACKUP_VERSION, "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    "app_version": app_version, "days": len(days), "first": days[0].isoformat(), "last": days[-1].isoformat(),
                    "columns": CANONICAL, "files": files,
                    "how_to_restore": "In the app, Settings, Import file, and choose this zip. Every file is checked against its SHA-256 before anything is written."}
        z.writestr("manifest.json", json.dumps(manifest, indent=1))


def _write_csv(store: BhavcopyStore, kind: str, days: list[dt.date], symbols: set[str], path: str) -> int:
    rows = 0
    header_line: Optional[str] = None
    with open(path, "w", newline="", encoding="utf-8") as out:
        for d in days:
            src = store.path_for(d) if kind == "csv" else _summary_path(store, d)
            with gzip.open(src, "rt", newline="", encoding="utf-8") as f:
                head = f.readline()
                if header_line is None:
                    header_line = head if head.endswith("\n") else head + "\n"
                    out.write(header_line)
                elif head.strip() != header_line.strip():
                    raise ValueError(f"{src.name} has a different layout from the other days: rebuild the stock summaries and export again.")
                for line in f:
                    if symbols and line.split(",", 2)[1] not in symbols:            # the symbol is the second column in both layouts
                        continue
                    out.write(line if line.endswith("\n") else line + "\n")
                    rows += 1
                    if rows > MAX_CSV_ROWS:
                        raise ValueError(f"The export would exceed {MAX_CSV_ROWS:,} rows. Narrow the dates or name fewer stocks, or choose Backup.")
    return rows


# ---------------------------------------------------------------------------------------------- restoring
def _peek(blob: bytes, day: dt.date) -> None:
    """The member must be a canonical day file for `day`: right header, and its first row is that day."""
    try:
        with io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(blob)), encoding="utf-8", newline="") as f:
            header = f.readline().strip().split(",")
            first = f.readline()
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        raise ValueError(f"fo/{day}.csv.gz is not a readable gzip file ({exc.__class__.__name__}).") from exc
    if header != CANONICAL:
        raise ValueError(f"fo/{day}.csv.gz does not have the expected columns.")
    if first.strip() and not first.startswith(day.isoformat() + ","):
        raise ValueError(f"fo/{day}.csv.gz holds rows for another date.")


def restore(store: BhavcopyStore, data: bytes) -> Optional[dict[str, Any]]:
    """If `data` is a backup made by this app, check it completely and write its days into the store; return what was restored. Returns None when
    `data` is not a backup (a raw NSE zip, a CSV), so the normal importer handles it. Raises ValueError for a backup that is damaged or unsafe; in
    that case nothing is written: every member is verified first (size, SHA-256, columns, date), then the files are written."""
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return None
    z = zipfile.ZipFile(io.BytesIO(data))
    if "manifest.json" not in z.namelist():
        return None
    if z.getinfo("manifest.json").file_size > MAX_MANIFEST_BYTES:
        raise ValueError("The backup's manifest is unreasonably large.")
    try:
        manifest = json.loads(z.read("manifest.json"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(manifest, dict) or manifest.get("kind") != MANIFEST_KIND:
        return None
    if manifest.get("version") != BACKUP_VERSION:
        raise ValueError(f"This backup is version {manifest.get('version')!r}; this app reads version {BACKUP_VERSION}.")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("The backup lists no files.")
    if len(entries) > MAX_RESTORE_FILES:
        raise ValueError(f"The backup lists more than {MAX_RESTORE_FILES} files.")
    plan_: list[tuple[dt.date, str]] = []
    seen: set[str] = set()
    for ent in entries:
        name = ent.get("name") if isinstance(ent, dict) else None
        m = _MEMBER.fullmatch(name or "")
        if not m or name in seen:
            raise ValueError(f"Unexpected or repeated file name in the backup: {str(name)[:60]!r}.")
        seen.add(name)
        try:
            day = dt.date.fromisoformat(m.group(1))
            info = z.getinfo(name)
        except (ValueError, KeyError):
            raise ValueError(f"The backup does not contain {name}.") from None
        if info.file_size > MAX_MEMBER_BYTES:
            raise ValueError(f"{name} is unreasonably large.")
        blob = z.read(name)
        if hashlib.sha256(blob).hexdigest() != ent.get("sha256"):
            raise ValueError(f"{name} is damaged: its checksum does not match the manifest.")
        _peek(blob, day)
        plan_.append((day, name))
    overwritten = 0
    for day, name in plan_:                                             # second pass: only now is anything written
        target = store.path_for(day)
        overwritten += target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(z.read(name))
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    days = sorted(d for d, _ in plan_)
    return {"restored": len(days), "overwritten": overwritten, "first": days[0].isoformat(), "last": days[-1].isoformat(),
            "backup_created": manifest.get("created"), "backup_app_version": manifest.get("app_version")}
