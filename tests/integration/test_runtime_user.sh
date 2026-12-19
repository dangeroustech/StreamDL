#!/usr/bin/env bash
# Check the credentials of StreamDL after the entrypoint drops privileges.
set -euo pipefail

image=${1:?expected image name}
config=${2:?expected path to an empty channel config}

check_user() (
  expected=$1
  shift
  container=$(docker run -d --network none \
    --mount "type=bind,src=$config,dst=/app/config/config.yml,readonly" \
    "$@" "$image")
  trap 'docker rm -f "$container" >/dev/null' EXIT

  docker exec -i "$container" /app/.venv/bin/python - "$expected" <<'PY'
import sys
import time
import urllib.request
from pathlib import Path

for _ in range(60):
    try:
        with urllib.request.urlopen("http://localhost:8080/health", timeout=1):
            break
    except OSError:
        time.sleep(0.25)
else:
    raise SystemExit("StreamDL did not become healthy")

# tini's direct child must be the unprivileged Python process.
pid = Path("/proc/1/task/1/children").read_text().split()[0]
proc = Path("/proc") / pid
assert b"-m\0streamdl\0" in (proc / "cmdline").read_bytes()
status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
uid, gid, *groups = map(int, sys.argv[1].split(","))
assert list(map(int, status["Uid"].split())) == [uid] * 4, status["Uid"]
assert list(map(int, status["Gid"].split())) == [gid] * 4, status["Gid"]
actual = set(map(int, status["Groups"].split()))
assert actual == set(groups), f"expected supplementary groups {groups}, got {actual}"
assert int(status["CapEff"], 16) == 0
for directory in ("/app/dl", "/app/out", "/app/data", "/home/streamdl/.cache"):
    st = Path(directory).stat()
    assert (st.st_uid, st.st_gid) == (uid, gid), directory
print(f"PASS: StreamDL runs as {uid}:{gid} with supplementary groups {groups}")
PY

  # The installed status command must work without root or a published port.
  IFS=, read -r uid gid _ <<< "$expected"
  docker exec --user "$uid:$gid" "$container" cat /app/justfile | \
    cmp - "$(dirname "${BASH_SOURCE[0]}")/../../justfile"
  snapshot=$(docker exec --user "$uid:$gid" "$container" status --once)
  if [[ -z "$snapshot" || "$snapshot" == *$'\033'* ]]; then
    echo "Expected a plain-text status snapshot, got: $snapshot" >&2
    exit 1
  fi
  echo "PASS: status --once as $uid:$gid"
)

check_user 1000,1000
check_user 14567,14568,44,45678 -e PUID=14567 -e PGID=14568 -e STREAMDL_CONFIG= \
  --group-add 0 --group-add 44 --group-add 14568 --group-add 45678
