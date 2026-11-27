# co2log: long-term CO2 history on the Pi

The ESP32 keeps the last 24 h of readings in a RAM ring buffer (`history.h`), each
numbered (seq 0, 1, 2… since boot). The Pi holds an encrypted native-API connection
(ESPHome's own protocol, key = `api_encryption_key` in `secrets.yaml`) and calls the
sensor's `get_history` action for everything after the last seq it stored: on connect,
about a second after each new reading, and every 60 s. The stored position (boot id +
next seq) is saved in the same transaction as the readings, so nothing is stored twice.

```
ESP32 (192.168.4.4:6053, 24 h RAM buffer) ──get_history over encrypted API──▶ Pi: co2log ──▶ /var/lib/co2log/co2.db
                                                                          └──▶ https://pi.local:8445 (via Caddy)
```

- **Page:** https://pi.local:8445 (also linked from the Pi home page). `?r=7d` etc. picks the range.
- **API:** `api/latest`, `api/series?range=6h|24h|7d|30d|1y|all` (bucketed avg/min/max),
  `api/export.csv?range=…` (every raw reading).
- **Deploy / update:** `./pi/deploy.sh` (re-runnable; reads the key from `secrets.yaml`).
- **Logs:** `ssh pi sudo journalctl -u co2log -f`
- **Run locally:** `CO2_HOST=192.168.4.4 CO2_KEY=… python pi/co2log.py --db co2.db`
  (or `--no-collect` to just serve an existing database).

## Notes

- If the Pi or the WiFi is down for less than 24 h, the Pi catches up when it's back.
  Longer outages, or a sensor reboot/power cut, lose what the sensor hadn't handed over
  (RAM doesn't survive a restart); the graphs show the gap.
- Storage: about 2 × 2,880 rows a day, roughly 50 MB a year. Raw readings are kept forever.
- The sensor's IP is fixed in `/etc/co2log/co2log.env` (set by `deploy.sh`, `SENSOR=` to change).
  The ESP32 sets 192.168.4.4 itself (`manual_ip`); reserve that address on the router
  so DHCP never gives it to another device.
- The pi-home project owns the Caddyfile and `apps.toml`; both carry a CO2 entry there too,
  so a pi-home redeploy keeps this app.
- Air-quality bands (800 / 1200 / 2000 ppm) are `BANDS` in `static/index.html` and
  `substitutions` in `co2sensor.yaml`; change both together.
