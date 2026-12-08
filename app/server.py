"""Web server + daily scheduler. Standard library only.

    python -m app.server            # serves on :8080 and collects daily
Env: PORT (8080), COLLECT_HOUR (6, local time), COLLECT_ON_START (0/1),
     DISABLE_SCHEDULER (0/1), DATA_DIR, REQUEST_DELAY.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import collector, metrics

STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger("server")

_cache = {}
_cache_lock = threading.Lock()
CACHE_SECONDS = 300


def cached_summary(days):
    with _cache_lock:
        hit = _cache.get(days)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    body = json.dumps(metrics.summary(days)).encode()
    with _cache_lock:
        _cache[days] = (time.time(), body)
    return body


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC), **kw)

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/summary":
            raw = parse_qs(url.query).get("days", ["30"])[0]
            days = 0 if raw == "all" else max(1, min(int(raw) if raw.isdigit() else 30, 1100))
            try:
                body = cached_summary(days)
            except Exception:
                log.exception("summary failed")
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        super().do_GET()


def scheduler():
    hour = int(os.environ.get("COLLECT_HOUR", "6"))
    if os.environ.get("COLLECT_ON_START") == "1":
        _collect()
    while True:
        now = datetime.now(collector.LOCAL_TZ)
        nxt = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        log.info("next collection at %s", nxt.isoformat())
        time.sleep((nxt - now).total_seconds())
        _collect()


def _collect():
    try:
        collector.daily()
        with _cache_lock:
            _cache.clear()
    except collector.CollectorBusy:
        log.warning("skipping scheduled collection: another collector (e.g. a backfill) is running")
    except Exception:
        log.exception("scheduled collection failed")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        threading.Thread(target=scheduler, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    log.info("serving on :%d", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
