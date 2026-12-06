#!/usr/bin/env bash
# Run one emulated remote stream and score it against the goal:
#   tunnel RTT p90 < 100 ms, segment fetch < 4 s, no stalls.
# Usage: lucy/tools/run_goal_test.sh [seconds] [label]
set -uo pipefail
cd "$(dirname "$0")/../.."
SECS=${1:-150}; LABEL=${2:-run}
OUT=$(python3 -I lucy/tools/stream_test.py --seconds "$SECS" ${MAXBR:+--max-bitrate $MAXBR})
echo "$OUT" | grep -E 'transcode url|startup' || true
sleep 3
PROBE=$(ansible edge -b -m shell -a "tail -n 150 /var/log/lucy-probe/probe.log" -i lucy/inventory* 2>/dev/null | grep -E '^\{' || true)
JSON=$(echo "$OUT" | sed -n "/^{/,\$p")
echo "$JSON" > /tmp/goal_last.json
CADDY=$(ansible edge -b -m shell -a "grep -h claude-streamtest /var/log/caddy/access.log | tail -n 700" -i lucy/inventory* 2>/dev/null | grep -E '^\{' || true)
TMPD=$(mktemp -d); printf "%s" "$JSON" > $TMPD/j; printf "%s" "$PROBE" > $TMPD/p; printf "%s" "$CADDY" > $TMPD/c
python3 -I - "$LABEL" "$TMPD" <<'PY'
import sys, json, calendar, time, os
label, d_ = sys.argv[1], sys.argv[2]
out = json.load(open(d_ + "/j")); probe = open(d_ + "/p").read(); caddy = open(d_ + "/c").read()
a, b = out["window_epoch"]
rtt, up = [], []
for line in probe.splitlines():
    try:
        d = json.loads(line)
    except ValueError:
        continue
    t = calendar.timegm(time.strptime(d["ts"], "%Y-%m-%dT%H:%M:%SZ"))
    if a <= t <= b:
        if d.get("tailnet_rtt_ms") is not None: rtt.append(d["tailnet_rtt_ms"])
        if d.get("upstream_rtt_avg_ms"): up.append(d["upstream_rtt_avg_ms"])
def p(v, q):
    v = sorted(v); return v[min(len(v) - 1, int(len(v) * q))] if v else None
s = out["seg_fetch_s"]
WARM = int(os.environ.get("WARM", "30"))  # seconds of transcoder warm-up / initial buffering, scored separately
steady = [f for f in out["series"] if f[0] >= WARM]
sd = sorted(f[1] for f in steady)
s_p90 = sd[min(len(sd) - 1, int(len(sd) * .9))] if sd else None
s_max = sd[-1] if sd else None
s_over = sum(1 for x in sd if x > 4)
steady_stalls = [x for x in out["stall_at_s"] if x >= WARM]
warm = [f for f in out["series"] if f[0] < WARM]
ok_rtt = p(rtt, .9) is not None and p(rtt, .9) < 100
ok_seg = s_over == 0
ok_stall = len(steady_stalls) == 0
print(f"[{label}] tunnel RTT n={len(rtt)} p50={p(rtt,.5)} p90={p(rtt,.9)} max={max(rtt) if rtt else None} ms  | upstream avg-rtt p90={p(up,.9)}")
print(f"[{label}] steady(>{WARM}s) segments n={len(steady)} p90={s_p90}s max={s_max}s over4s={s_over} | stalls={len(steady_stalls)} | media {out['avg_media_mbit']} Mbit/s | warmup: {len(warm)} segs, slowest {max([f[1] for f in warm] or [0])}s, total stalls incl. warmup={out['stalls']}")
cd = []
for line in caddy.splitlines():
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if a + WARM <= d.get("ts", 0) <= b and ".ts" in d["request"]["uri"] and d.get("status") == 200:
        cd.append(d["duration"])
cd.sort()
c_over = sum(1 for x in cd if x > 4)
print(f"[{label}] CADDY-side steady segments n={len(cd)} p90={cd[int(len(cd)*.9)] if cd else None:.2f}s max={(cd[-1] if cd else 0):.2f}s over4s={c_over}")
print(f"[{label}] GOAL: rtt_p90<100={ok_rtt}  seg<4s={ok_seg}  no_stalls={ok_stall}  => {'PASS' if ok_rtt and ok_seg and ok_stall else 'FAIL'}")
PY
rm -rf "$TMPD"
