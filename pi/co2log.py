#!/usr/bin/env python3
"""co2log: keeps a long-term record of the ESP32 CO2 sensor and serves graphs.

One process does two jobs:
  1. Holds an encrypted native-API connection to the sensor (auto-reconnects)
     and pulls readings from the sensor's RAM buffer into SQLite.
  2. Serves the graph page and a small read-only JSON/CSV API.

How readings get here: the sensor numbers every reading (seq 0, 1, 2… since
boot) and keeps the last 24 h in RAM. co2log remembers which boot and seq it
has stored up to, and asks for "everything after that" through the sensor's
get_history action: on connect, about a second after each new reading, and
every POLL_SECONDS as a fallback. Outages shorter than 24 h therefore leave no
gap, and nothing is stored twice. Only a sensor reboot loses what it hadn't
handed over yet.

Config comes from the environment (see deploy/co2log.service):
  CO2_HOST   sensor address, e.g. 192.168.4.4
  CO2_KEY    the sensor's api_encryption_key (base64)
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from aiohttp import web
from aioesphomeapi import APIClient, ReconnectLogic, SensorInfo

log = logging.getLogger("co2log")
STATIC = Path(__file__).resolve().parent / "static"

SENSOR_NAMES = ("co2", "temperature")

# Range name -> (seconds, bucket seconds). Buckets keep every range around
# 300-750 points, so a year of 30 s readings still draws quickly.
RANGES = {
    "6h": (6 * 3600, 60),
    "24h": (86400, 120),
    "7d": (7 * 86400, 900),
    "30d": (30 * 86400, 3600),
    "1y": (365 * 86400, 12 * 3600),
}

POLL_SECONDS = 60     # fallback pull interval while connected
BATCH = 100           # readings per get_history call (sensor caps at 200)
SETUP_TIMEOUT = 120   # seconds allowed for the post-handshake setup
MAX_FAILED_FETCHES = 3  # consecutive failures before forcing a fresh connection

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    sensor TEXT    NOT NULL,
    ts     INTEGER NOT NULL,   -- unix seconds, UTC
    value  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS readings_sensor_ts ON readings (sensor, ts);
-- Where we are in the sensor's buffer: boot id and the next seq to fetch
CREATE TABLE IF NOT EXISTS cursor (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    boot INTEGER NOT NULL,
    next INTEGER NOT NULL
);
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def cursor_pos(self) -> tuple[int | None, int]:
        row = self.db.execute("SELECT boot, next FROM cursor WHERE id=1").fetchone()
        return (row[0], row[1]) if row else (None, 0)

    def add_batch(self, rows: list[tuple[str, int, float]], boot: int, next_seq: int):
        """Store readings and move the cursor in one transaction (exactly once)."""
        with self.db:
            self.db.executemany("INSERT INTO readings VALUES (?, ?, ?)", rows)
            self.db.execute(
                "INSERT INTO cursor (id, boot, next) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET boot=excluded.boot, next=excluded.next",
                (boot, next_seq),
            )

    def latest(self, sensor: str):
        return self.db.execute(
            "SELECT ts, value FROM readings WHERE sensor=? ORDER BY ts DESC LIMIT 1", (sensor,)
        ).fetchone()

    def first_ts(self):
        row = self.db.execute("SELECT MIN(ts) FROM readings").fetchone()
        return row[0] if row else None

    def buckets(self, sensor: str, since: int, bucket: int):
        return self.db.execute(
            """SELECT (ts / ?) * ? AS b, AVG(value), MIN(value), MAX(value), COUNT(*)
               FROM readings WHERE sensor=? AND ts >= ?
               GROUP BY b ORDER BY b""",
            (bucket, bucket, sensor, since),
        ).fetchall()

    def raw(self, since: int):
        return self.db.execute(
            "SELECT ts, sensor, value FROM readings WHERE ts >= ? ORDER BY ts", (since,)
        )


class Collector:
    """Pulls buffered readings from the sensor's get_history action."""

    def __init__(self, host: str, key: str, store: Store):
        self.store = store
        self.client = APIClient(host, 6053, None, noise_psk=key)
        self.action = None
        self.temp_key: int | None = None
        self.connected = False
        self.failed_fetches = 0
        self.lock = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()
        self.bg: set[asyncio.Task] = set()
        self.reconnect = ReconnectLogic(
            client=self.client,
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
            on_connect_error=self._on_error,
            name="co2sensor",
            zeroconf_wake=False,   # fixed IP; the Pi has no mDNS listener
        )

    async def start(self):
        await self.reconnect.start()

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        await self.reconnect.stop()
        await self.client.disconnect()

    def _spawn(self, coro):
        t = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    async def _on_connect(self):
        # If setup fails or stalls (a slow WiFi link can do this), ReconnectLogic
        # still counts the connection as up and never retries, so co2log would sit
        # idle forever. Drop the connection instead; ReconnectLogic then redials.
        try:
            await asyncio.wait_for(self._setup(), SETUP_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            log.warning("setup after connect failed (%s); reconnecting", _describe(e))
            self._force_reconnect()

    def _force_reconnect(self):
        self.connected = False
        # Run outside the current callback: ReconnectLogic holds its lock during
        # on_connect and takes it again to process the disconnect.
        t = asyncio.get_running_loop().create_task(self.client.disconnect(force=True))
        self.bg.add(t)      # keep a reference; not in self.tasks, which disconnect cancels
        t.add_done_callback(self.bg.discard)

    async def _setup(self):
        _, entities, services = await self.client.device_info_and_list_entities()
        self.action = next((s for s in services if s.name == "get_history"), None)
        if self.action is None:
            log.error("sensor firmware has no get_history action; flash co2sensor.yaml")
            return
        self.temp_key = next((e.key for e in entities if isinstance(e, SensorInfo)
                              and e.object_id == "sensor_temperature"), None)
        self.connected = True
        self.failed_fetches = 0
        log.info("connected to sensor")
        # The sensor buffers a reading when the temperature arrives; pull just after.
        self.client.subscribe_states(self._on_state)
        # As tasks, so a disconnect cancels them and releases the fetch lock
        self._spawn(self.fetch())
        self._spawn(self._poll_loop())

    async def _on_disconnect(self, expected: bool):
        self.connected = False
        for t in self.tasks:
            t.cancel()
        log.warning("sensor disconnected (expected=%s); will reconnect", expected)

    async def _on_error(self, err: Exception):
        self.connected = False
        log.warning("cannot reach sensor: %s", err)

    def _on_state(self, state):
        if state.key == self.temp_key:
            self._spawn(self._fetch_soon())

    async def _fetch_soon(self):
        await asyncio.sleep(1)
        await self.fetch()

    async def _poll_loop(self):
        while True:
            await asyncio.sleep(POLL_SECONDS)
            await self.fetch()

    async def _call(self, after: int) -> dict:
        resp = await self.client.execute_service(
            self.action, {"after_seq": after, "max_count": BATCH}, return_response=True)
        if resp is None or not resp.success:
            raise RuntimeError(f"get_history failed: {getattr(resp, 'error_message', 'no response')}")
        return json.loads(resp.response_data)

    async def fetch(self):
        """Pull everything the Pi hasn't stored yet. Safe to call any time."""
        if not self.connected or self.action is None:
            return
        async with self.lock:
            try:
                await self._fetch()
                self.failed_fetches = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # keep the service alive; next poll retries
                self.failed_fetches += 1
                log.warning("fetch failed (%d in a row): %s", self.failed_fetches, _describe(e))
                if self.failed_fetches >= MAX_FAILED_FETCHES and self.connected:
                    log.warning("connection looks stuck; reconnecting")
                    self._force_reconnect()

    async def _fetch(self):
        boot, next_seq = self.store.cursor_pos()
        after = next_seq - 1 if boot is not None else -1
        stored = 0
        while True:
            data = await self._call(after)
            now = int(time.time())
            if data["boot"] != boot:
                if boot is not None:
                    log.warning("sensor restarted; anything it hadn't handed over is lost")
                if after != -1:
                    boot, after = data["boot"], -1
                    continue
                boot = data["boot"]
            if data["oldest"] > after + 1 and after != -1:
                log.warning("sensor buffer overran; %d readings lost", data["oldest"] - after - 1)
            rows, last = [], after
            for seq, up, co2, temp10 in data["r"]:
                ts = now - (data["up"] - up)
                rows.append(("co2", ts, float(co2)))
                if temp10 is not None:
                    rows.append(("temperature", ts, temp10 / 10))
                last = seq
            if data["r"]:
                self.store.add_batch(rows, boot, last + 1)
                stored += len(data["r"])
                after = last
            elif self.store.cursor_pos()[0] != boot:
                self.store.add_batch([], boot, 0)    # remember the new boot
            if len(data["r"]) < BATCH:
                break
        if stored > 1:
            log.info("caught up %d buffered readings", stored)


def _describe(e: BaseException) -> str:
    """Exception text, falling back to its type (TimeoutError has no message)."""
    return str(e) or type(e).__name__


def make_app(store: Store, sensor: tuple[str, str] | None) -> web.Application:
    """sensor is (host, key), or None to serve stored history only."""
    app = web.Application()
    collector: Collector | None = None

    async def index(_):
        return web.FileResponse(STATIC / "index.html",
                                headers={"Cache-Control": "no-cache"})

    async def latest(_):
        out = {"connected": bool(collector and collector.connected)}
        for name in SENSOR_NAMES:
            row = store.latest(name)
            out[name] = {"ts": row[0], "value": row[1]} if row else None
        out["since"] = store.first_ts()
        return web.json_response(out)

    async def series(req):
        rng = req.query.get("range", "24h")
        if rng not in RANGES and rng != "all":
            raise web.HTTPBadRequest(text="range must be one of " + ", ".join([*RANGES, "all"]))
        now = int(time.time())
        if rng == "all":
            first = store.first_ts() or now
            span = max(now - first, 3600)
            bucket = max(60, span // 600)
        else:
            span, bucket = RANGES[rng]
        since = now - span
        out = {"range": rng, "from": since, "to": now, "bucket": bucket}
        for name in SENSOR_NAMES:
            out[name] = [
                {"t": b, "avg": round(a, 1), "min": lo, "max": hi, "n": n}
                for b, a, lo, hi, n in store.buckets(name, since, bucket)
            ]
        return web.json_response(out)

    async def export(req):
        rng = req.query.get("range", "all")
        span = RANGES[rng][0] if rng in RANGES else None
        since = int(time.time()) - span if span else 0
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time_utc", "unix", "sensor", "value"])
        for ts, sensor, value in store.raw(since):
            w.writerow([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)), ts, sensor, value])
        return web.Response(
            text=buf.getvalue(), content_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="co2-{rng}.csv"'},
        )

    app.router.add_get("/", index)
    app.router.add_get("/api/latest", latest)
    app.router.add_get("/api/series", series)
    app.router.add_get("/api/export.csv", export)

    async def lifecycle(app):
        nonlocal collector
        if sensor:
            # APIClient needs a running event loop, so it's built here, not in main()
            collector = Collector(*sensor, store)
            await collector.start()
        yield
        if collector:
            await collector.stop()

    app.cleanup_ctx.append(lifecycle)
    return app


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=7780)
    p.add_argument("--db", default="co2.db")
    p.add_argument("--no-collect", action="store_true", help="serve the page only")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    store = Store(args.db)
    sensor = None
    if not args.no_collect:
        host, key = os.environ.get("CO2_HOST"), os.environ.get("CO2_KEY")
        if not host or not key:
            raise SystemExit("CO2_HOST and CO2_KEY must be set (or pass --no-collect)")
        sensor = (host, key)
    web.run_app(make_app(store, sensor), host=args.host, port=args.port,
                print=None, access_log=None)


if __name__ == "__main__":
    main()
