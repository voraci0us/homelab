#!/usr/bin/env python3
"""Emulate a remote Jellyfin HLS client and report goal metrics.

Goal being tested: during a remote stream, lucy's tunnel RTT p90 < 100 ms, Caddy segment
requests < 4 s, and no stalls.  This script measures the client-visible part (segment
fetch time, stalls); the tunnel RTT comes from lucy-probe.log for the printed window.

Usage: stream_test.py [--seconds 240] [--item ID] [--start-min 0] [--max-bitrate 20000000]
Env:   JELLYFIN_URL (default https://jellyfin.voraci0.us), JELLYFIN_KEY or secrets/jellyfin_teststream
"""
import argparse, json, os, sys, time, urllib.request, urllib.parse, uuid

ap = argparse.ArgumentParser()
ap.add_argument("--seconds", type=int, default=240)
ap.add_argument("--item", default="8f6ca543ad82f8c99b401245c1d76060")  # Twin Peaks S1E1
ap.add_argument("--user", default="DC93AA08-EF5B-4124-B975-09EA8099D85F")
ap.add_argument("--start-min", type=float, default=0)
ap.add_argument("--max-bitrate", type=int, default=20000000)  # ask for more than the server cap
ap.add_argument("--buffer", type=float, default=30.0, help="seconds of read-ahead (hls.js default 30)")
a = ap.parse_args()

base = os.environ.get("JELLYFIN_URL", "https://jellyfin.voraci0.us").rstrip("/")
key = os.environ.get("JELLYFIN_KEY") or open(os.path.join(os.path.dirname(__file__), "../../secrets/jellyfin_teststream")).read().strip()
dev = "claude-streamtest-" + uuid.uuid4().hex[:6]


def req(url, data=None, method=None, headers=None, raw=False):
    h = {"User-Agent": "claude-streamtest"}
    h.update(headers or {})
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(r, timeout=60) as resp:
        body = resp.read()
    return body if raw else body.decode()


def with_key(u):
    return u + ("&" if "?" in u else "?") + "api_key=" + key


profile = {"DeviceProfile": {
    "MaxStreamingBitrate": a.max_bitrate, "DirectPlayProfiles": [],
    "TranscodingProfiles": [{"Container": "ts", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac",
                             "Protocol": "hls", "Context": "Streaming", "MaxAudioChannels": "2",
                             "MinSegments": "1", "BreakOnNonKeyFrames": True}],
    "CodecProfiles": [], "SubtitleProfiles": []}}
q = urllib.parse.urlencode({"UserId": a.user, "StartTimeTicks": int(a.start_min * 600_000_000),
                            "MaxStreamingBitrate": a.max_bitrate, "EnableTranscoding": "true",
                            "EnableDirectPlay": "false", "EnableDirectStream": "false", "DeviceId": dev})
pb = json.loads(req(with_key(f"{base}/Items/{a.item}/PlaybackInfo?{q}"), json.dumps(profile).encode(),
                    "POST", {"Content-Type": "application/json"}))
ms = pb["MediaSources"][0]
turl = ms.get("TranscodingUrl")
if not turl:
    sys.exit("no TranscodingUrl in PlaybackInfo: " + json.dumps(ms)[:300])
play_session = pb.get("PlaySessionId", "")
master_url = with_key(base + turl)
vb = [p for p in turl.split("&") if p.lower().startswith("videobitrate=")]
print(f"transcode url ok, server-chosen {vb}", flush=True)

t_wall0 = time.time()
master = req(master_url)
media_rel = [l for l in master.splitlines() if l and not l.startswith("#")][0]
media_url = urllib.parse.urljoin(master_url, media_rel)
if "api_key=" not in media_url:
    media_url = with_key(media_url)


def parse_media(txt):
    segs, dur = [], None
    for l in txt.splitlines():
        if l.startswith("#EXTINF:"):
            dur = float(l[8:].split(",")[0])
        elif l and not l.startswith("#") and dur is not None:
            segs.append((dur, l)); dur = None
    return segs


segs = parse_media(req(media_url))
print(f"playlist: {len(segs)} segments, first dur {segs[0][0]:.1f}s", flush=True)

# player model
buffered = 0.0          # seconds of media downloaded but not yet played
play_started = None     # wall time playback began
played_wall = None      # wall time of last buffer accounting
stalls, stall_total, stalling = [], 0.0, False
fetch = []              # (t_since_start, seconds, bytes, mbit)
t0 = time.time()
i = 0


def advance(now):
    """advance the playback clock to wall time `now`."""
    global buffered, played_wall, stall_total, stalling
    if play_started is None:
        return
    dt = now - played_wall
    played_wall = now
    if stalling:
        stall_total += dt
        return
    if dt >= buffered:
        stall_total += dt - buffered
        stalls.append(now - (dt - buffered) - t0)
        buffered = 0.0
        stalling = True
    else:
        buffered -= dt


while time.time() - t0 < a.seconds and i < len(segs):
    advance(time.time())
    if buffered >= a.buffer and not stalling:
        time.sleep(min(1.0, buffered - a.buffer + 0.05))
        continue
    dur, rel = segs[i]
    url = with_key(urllib.parse.urljoin(media_url, rel)) if "api_key=" not in rel else urllib.parse.urljoin(media_url, rel)
    s = time.time()
    try:
        body = req(url, raw=True)
    except Exception as e:
        print(f"segment {i} error {e}", flush=True)
        time.sleep(1)
        continue
    e = time.time()
    advance(e)
    fetch.append((s - t0, e - s, len(body), len(body) * 8 / max(e - s, 1e-6) / 1e6))
    buffered += dur
    if stalling:
        stalling = False           # resume once a segment arrives
    if play_started is None:
        play_started = e
        played_wall = e
        print(f"startup (first segment) {e - t_wall0:.1f}s", flush=True)
    i += 1
advance(time.time())
t_end = time.time()

try:  # tidy up the transcode
    req(with_key(f"{base}/Videos/ActiveEncodings?deviceId={dev}&playSessionId={play_session}"), method="DELETE")
except Exception:
    pass

d = sorted(f[1] for f in fetch)
pct = lambda p: d[min(len(d) - 1, int(len(d) * p))] if d else float("nan")
kb = sum(f[2] for f in fetch) * 8 / max(t_end - t0, 1) / 1e6
print(json.dumps({
    "window_utc": [time.strftime("%H:%M:%S", time.gmtime(t0)), time.strftime("%H:%M:%S", time.gmtime(t_end))],
    "window_epoch": [int(t0), int(t_end)],
    "segments": len(fetch), "avg_media_mbit": round(kb, 2),
    "seg_fetch_s": {"p50": round(pct(.5), 2), "p90": round(pct(.9), 2), "p99": round(pct(.99), 2), "max": round(d[-1], 2) if d else None},
    "segments_over_4s": sum(1 for x in d if x > 4),
    "series": [[round(f[0]), round(f[1], 1), round(f[2] / 1e6, 2)] for f in fetch],
    "seg_dur_s": segs[0][0],
    "stalls": len(stalls), "stall_seconds": round(stall_total, 1), "stall_at_s": [round(x) for x in stalls][:10],
}, indent=1))
