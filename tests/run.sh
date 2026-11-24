#!/bin/sh
# End-to-end tests against the Fleet running on this hub: they sign in with throwaway admin accounts,
# use the real pages, and start real agents here and on one other device. Run on the hub:
#
#   tests/run.sh                 every free test
#   tests/run.sh agents sleep    just these
#   tests/run.sh --paid          also brain_paid, which talks to Claude (uses some of the hub's plan)
#
# FLEET_TEST_REMOTE is the other device (default e4; it must be in `fleet devices` and reachable with
# `ssh NAME`). After each test, cleanup.py removes whatever it made, even if it failed halfway.
set -u
cd "$(dirname "$0")"
REMOTE=${FLEET_TEST_REMOTE:-e4}
HUB=$(hostname)
# The multi-user test's seat: by default the first device in config.toml that has an owner.
first_seat() { python3 -c 'import tomllib,os,sys; p=os.path.expanduser("~/.config/fleet/config.toml")
d=[x for x in (tomllib.load(open(p,"rb")).get("devices",[]) if os.path.exists(p) else []) if x.get("owner")]
print(d[0][sys.argv[1]] if d else "")' "$1"; }
SEAT=${FLEET_TEST_SEAT:-$(first_seat name)}; SEAT_USER=${FLEET_TEST_SEAT_USER:-$(first_seat owner)}
FREE="agents sleep terminal speed_and_rename projects project_field files private multiuser"
paid=""; tests=""
for a in "$@"; do [ "$a" = "--paid" ] && paid=brain_paid || tests="$tests $a"; done
[ -n "$tests" ] || tests="$FREE"
tests="$tests $paid"

# Folders the tests start agents in, on both machines; removed again at the end, with the Claude
# Code conversations agents had in them.
REMOTE_DIRS="fleet-test-a fleet-test-rn fleet-test-mf fleet-test-pf fleet-test-pf2 fleet-test-l fleet-test-mk fleet-test-files fleet-test-pv"
HUB_DIRS="fleet-test-mf-hub fleet-test-files fleet-test-pv fleet-test-pv-o"
dirs() { # create|remove
  if [ "$1" = create ]; then
    ssh "$REMOTE" "cd ~/.cache && mkdir -p $REMOTE_DIRS" && (cd ~/.cache && mkdir -p $HUB_DIRS)
    [ -z "$SEAT" ] || ssh "$SEAT" "mkdir -p ~/.cache/fleet-test-mu" 2>/dev/null || true  # the multi-user test's folder, as the seat user
  else
    ssh "$REMOTE" "cd ~/.cache && rm -rf $REMOTE_DIRS; cd ~/.claude/projects 2>/dev/null && rm -rf -- -home-*--cache-fleet-test-*"
    (cd ~/.cache && rm -rf $HUB_DIRS); (cd ~/.claude/projects 2>/dev/null && rm -rf -- -home-*--cache-fleet-test-*)
    [ -z "$SEAT" ] || ssh "$SEAT" "rm -rf ~/.cache/fleet-test-mu" 2>/dev/null || true
    # Fleet marks Claude agents' folders trusted in ~/.claude.json; drop the test folders' entries.
    ssh "$REMOTE" python3 - < untrust.py; python3 - < untrust.py
  fi
}
in_web() { docker exec -i -e FLEET_TEST_REMOTE="$REMOTE" -e FLEET_TEST_HUB="$HUB" -e FLEET_TEST_SEAT="$SEAT" \
  -e FLEET_TEST_SEAT_USER="$SEAT_USER" fleet-web python - < "$1"; }

dirs create
trap 'dirs remove' EXIT
failed=0
for t in $tests; do
  echo "== $t"
  out=$(in_web "$t.py" 2>&1)
  # Some run on the hub itself: the rule on a throwaway database, then real agents and their tokens.
  if [ "$t" = private ]; then
    data=$(mktemp -d)
    out="$out
$(FLEET_DATA_DIR=$data PYTHONPATH=../fleetd "$(PATH=$HOME/.local/bin:$PATH uv tool dir)/fleet/bin/python" private_logic.py 2>&1)
$(FLEET_TEST_REMOTE=$REMOTE FLEET_TEST_HUB=$HUB python3 private_host.py 2>&1)"
    rm -rf "$data"
  fi
  echo "$out" | grep -E "^(PASS|FAIL)"
  echo "$out" | grep -qE "^FAIL|Traceback" && { failed=$((failed + 1)); echo "$out" | grep -vE "^(PASS|FAIL)" | tail -5; }
  in_web cleanup.py
done
echo "== $([ $failed = 0 ] && echo "all passed" || echo "$failed test file(s) failed")"
exit $failed
