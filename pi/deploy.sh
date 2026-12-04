#!/usr/bin/env bash
# Install or update co2log on the Pi. Safe to re-run.
#   ./pi/deploy.sh            (uses the "pi" host from ~/.ssh/config)
#   PI_HOST=other ./pi/deploy.sh
set -euo pipefail
PI_HOST=${PI_HOST:-pi}
SENSOR=${SENSOR:-192.168.4.4}
HERE="$(cd "$(dirname "$0")" && pwd)"
SECRETS="$HERE/../secrets.yaml"

KEY=$(sed -nE 's/^api_encryption_key:[[:space:]]*"?([^"]+)"?[[:space:]]*$/\1/p' "$SECRETS")
[ -n "$KEY" ] || { echo "api_encryption_key missing from secrets.yaml" >&2; exit 1; }

STAGE=/tmp/co2log-deploy
ssh "$PI_HOST" "rm -rf $STAGE && mkdir -p $STAGE/static"
scp -q "$HERE/co2log.py" "$HERE/requirements.txt" "$HERE/deploy/co2log.service" "$HERE/deploy/co2log.caddy" "$PI_HOST:$STAGE/"
# Deploy a copy of index.html that logs the commit being deployed to the browser console.
PAGE=$(mktemp)
trap 'rm -f "$PAGE"' EXIT
python3 - "$HERE/static/index.html" "$PAGE" "$HERE" <<'PY'
import json, subprocess, sys
def git(*args):
    try:
        out = subprocess.run(["git", *args], cwd=sys.argv[3], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return out or "unknown"
line = json.dumps(f"build {git('rev-parse', '--short', 'HEAD')} — {git('log', '-1', '--pretty=%s')}").replace("<", "\\u003c")
html = open(sys.argv[1]).read()
assert html.count("</head>") == 1
open(sys.argv[2], "w").write(html.replace("</head>", f"<script>console.log({line});</script>\n</head>"))
PY
scp -q "$PAGE" "$PI_HOST:$STAGE/static/index.html"

# The key goes over stdin so it never appears in a command line or temp file
printf 'CO2_HOST=%s\nCO2_KEY=%s\n' "$SENSOR" "$KEY" | ssh "$PI_HOST" "sudo install -d -m 750 -o root -g root /etc/co2log && sudo tee /etc/co2log/co2log.env >/dev/null"

ssh "$PI_HOST" "set -e
  id co2log >/dev/null 2>&1 || sudo useradd --system --home-dir /var/lib/co2log --shell /usr/sbin/nologin co2log
  sudo chgrp co2log /etc/co2log /etc/co2log/co2log.env && sudo chmod 640 /etc/co2log/co2log.env
  sudo install -d -m 700 -o co2log -g co2log /var/lib/co2log
  sudo install -d -m 755 /opt/co2log /opt/co2log/static
  sudo install -m 644 $STAGE/co2log.py $STAGE/requirements.txt /opt/co2log/
  sudo install -m 644 $STAGE/static/index.html /opt/co2log/static/
  [ -x /opt/co2log/venv/bin/python ] || sudo python3 -m venv /opt/co2log/venv
  sudo /opt/co2log/venv/bin/pip install -q --disable-pip-version-check -r /opt/co2log/requirements.txt
  sudo install -m 644 $STAGE/co2log.service /etc/systemd/system/co2log.service
  sudo install -m 640 -o root -g caddy $STAGE/co2log.caddy /etc/caddy/co2log.caddy
  grep -q '^import /etc/caddy/co2log.caddy' /etc/caddy/Caddyfile || \
    printf '\n# CO2 sensor history on :8445 (managed by the co2sensor project)\nimport /etc/caddy/co2log.caddy\n' | sudo tee -a /etc/caddy/Caddyfile >/dev/null
  sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || \
    { echo 'Caddy config invalid; not reloading' >&2; exit 1; }
  sudo systemctl daemon-reload
  sudo systemctl enable --quiet co2log.service
  sudo systemctl restart co2log.service
  sudo systemctl reload caddy
  rm -rf $STAGE
  sleep 3; systemctl is-active co2log.service"
echo "co2log deployed: https://pi.local:8445"
