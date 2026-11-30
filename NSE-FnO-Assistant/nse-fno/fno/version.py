"""App version and its release date. BOTH are shown in the app (beside the navigation tabs) and returned by /api/fno/status.
Change them together on every change: `python tools/bump_version.py patch` (or minor / major) does it with today's date (IST)."""
APP_VERSION = "0.4.0"
APP_VERSION_DATE = "2026-11-29"      # release date, YYYY-MM-DD
