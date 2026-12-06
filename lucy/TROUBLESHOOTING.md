# Jellyfin stream freezes via lucy: investigation log

Status: **OPEN.** Playback is currently smooth, but the underlying cause of the intermittent slowness is
not fixed. Latest conclusion: **the slow hop is `linus`'s Tailscale side** (see "Where we left off").
This file separates what was *measured* from what is only *hypothesized*, so a later session doesn't
re-litigate settled points.

Date of investigation: 2026-12-05 (UTC). Test titles: *Psycho (1960)*, *The Birds (1963)*; phone client, off the LAN.

## Where we left off (read this first)

**State of the world (nothing half-applied):**
- lucy: Caddy (HTTP/1.1, h2, h3 all still enabled) -> `linus:30831` (NodePort); Caddy JSON access log at
  `/var/log/caddy/access.log`; **path-health probe** timer writing one JSON line / 10 s to
  `/var/log/lucy-probe/probe.log`. Playbook in this dir is the source of truth; PR #2 carries it.
- Jellyfin: Internet bitrate limit 10 Mbit/s; Known proxies = `10.42.0.1` (restarted); throttle transcodes ON;
  hardware decode h264+hevc ON (4K HEVC startup CPU 1500% -> ~25%).
- linus Service patched live with `externalTrafficPolicy: Local` (not needed; Flux will revert).
  Nothing was changed on linus's NixOS side (builds only; `/tmp/nixbuild` is an empty dir).

**Isolation result (latest):** tailnet `tailscale ping` x10 each (avg RTT):
lucy<->workstation ~18-20 ms (clean) | workstation->lucy 18 ms | **workstation->linus 294 ms** |
**lucy->linus 204 ms**. Raw ICMP lucy->linus public IP is a steady ~9 ms. So: every pair involving linus is
slow through the tunnel, others are fine, and the underlay to linus is fine -> **fault is in linus's
tailscaled / host networking**, not lucy, not the ISP path. (Earlier H5 "ISP queueing" and H1 "transcode CPU"
are refuted; H6 "HTTP/3 phone cancels" is deferred, not disproven.)

**Blocked: upgrading Tailscale on linus.** linus runs 1.90.9 (nixos-25.11), lucy 1.106.4, nixos-unstable has
1.104.7. But linus's NixOS config **does not currently build**: `sops-install-secrets` go-modules needs
`go >= 1.26.0` and nixos-25.11 has go 1.25.8 (sops-nix is imported from a floating source). So *any*
`nixos-rebuild` fails, regardless of Tailscale. Fixing means pinning sops-nix to a revision compatible with
Go 1.25 (touches live secrets handling: needs care and a rollback plan; generation 27 is current).
Also: linus's checkout `/home/voraci0us/homelab/nixos/configuration.nix` has **63 uncommitted lines** (sysctls,
SSH known_hosts, symlink activation script, litestream for the k3s DB) that are live but not in git. Do not
`git pull`/overwrite it. Rebuilding from git as-is would silently drop litestream.

**Suggested next steps, cheapest first (do before touching NixOS):**
1. On linus, look at the daemon directly (read-only): `journalctl -u tailscaled --since -1h` (warnings about
   UDP GRO / rx-udp-gro-forwarding, DERP, "wg: ..."), `tailscale netcheck`, `ethtool -k eno1 | grep -i gro`,
   tailscaled CPU (process is likely `.tailscaled-wrapped`), `ip -s link show tailscale0` (216 TX drops seen),
   `ip link show tailscale0` txqueuelen.
2. Check whether the slowness tracks time/load on linus (probe log vs Grafana/`sar`), e.g. k3s/flannel,
   Immich, the vulnhunting VM, litestream I/O.
3. Decide on the Tailscale upgrade path: (a) pin sops-nix to an older rev and rebuild with a
   tailscale-from-unstable override; (b) wait for nixos-25.11 to ship a newer Tailscale; (c) run a
   separate newer tailscaled outside NixOS (hacky). Always `nixos-rebuild build` + `nix store diff-closures`
   first, activate detached via `systemd-run` (SSH to linus goes over the tailnet; a `tailscaled` restart
   drops the session), and warn the user (streams drop for seconds).
4. Re-run `tsping.sh`-style 10-ping comparison (workstation/lucy <-> linus) before/after any change.

**Other open items:** Grafana monitoring is down (see logging section; fix traces destination or disable
`applicationObservability`, pin chart); pin NodePort 30831 in `fluxcd/jellyfin/helmrelease.yaml`; rotate the
Tailscale auth key and the linus password (both in git-ignored `secrets/`; note `.gitignore` itself is
untracked, so commit it); commit linus's config drift to a branch; update stale memory notes.

## Architecture under test

```
phone --TLS--> lucy:443 (Caddy) --HTTP over Tailscale--> linus:30831 (k3s NodePort) --> Jellyfin pod
                                                          linus: 24 cores, AMD Radeon 890M iGPU (VAAPI via Mesa radeonsi), home ISP uplink
```

- `X-Forwarded-For` is the *only* channel carrying the real client IP. TCP
  peer address is used by Jellyfin solely to decide whether to trust that header.
- Jellyfin `Known proxies` must contain the TCP peer address Jellyfin sees.

## Fixed (settled; do not revisit)

| # | Problem | Evidence | Fix |
|---|---------|----------|-----|
| 1 | Phone requested effectively unlimited bitrate; Jellyfin transcoded to ~69.8 Mbit/s | ffmpeg args `-b:v 69833639` | Set *Internet streaming bitrate limit* = 10 Mbit/s |
| 2 | The limit was ignored: Jellyfin thought every client was on the LAN | log: `RemoteIP: 10.42.0.x, IsInLocalNetwork: True` | See below |

Root cause of #2: k3s `svclb` (port 8096) masquerades the source IP to a
changing pod IP (`.126`, `.181`), so Known proxies could never match. Switching
Caddy to the Service **NodePort** gives a stable peer of `10.42.0.1` (CNI bridge
address). Adding `10.42.0.1` to Known proxies **and restarting Jellyfin**
(the list is read at startup) fixed it.

Verified after fix:
- log: `RemoteIP: <real phone IP>, IsInLocalNetwork: False`
- ffmpeg now `-b:v 9360000` (~9.4 Mbit/s)

Note: `externalTrafficPolicy: Local` was patched live while debugging. It was
**not** needed (the client IP never depended on TCP source preservation) and Flux
will revert it. Do not commit it.

## Open problem

Playback still freezes at the capped ~9.4 Mbit/s.

## Measurements (facts)

All times 2026-12-05 UTC. "idle" = no playback and ffmpeg not running unless noted.

| Measurement | Result | ffmpeg running? |
|---|---|---|
| lucy -> phone (TCP rtt, port 443) | 10-30 ms, stable | yes (streaming) |
| linus -> lucy tailnet TCP rtt (`ss -ti`) | 150-350 ms, mdev 200-400 ms, hundreds of retransmits, delivery 0.1-1.5 Mbit/s | yes |
| tailscale ping lucy -> linus | 153-753 ms | yes |
| raw ICMP linus -> lucy public IP | min 260 / avg 497 / max 716 ms | yes (~670% CPU) |
| ICMP linus -> LAN gateway | 0.6 ms | yes |
| ICMP linus -> 1.1.1.1 | avg 16 ms | yes |
| raw ICMP linus -> lucy public IP | avg 14 ms (12-18) | later, ffmpeg winding down |
| ICMP lucy -> linus public IP | 9 ms | same |
| 20 MB burst linus -> lucy (tailnet) | 190-300 Mbit/s | yes |
| **10 s saturating upload linus -> lucy, ping during** | avg 22 ms, **max 78 ms** (idle avg 21 ms) | **no** |
| linus load average | 7-11 (24 cores) | yes |
| ffmpeg CPU | 670-760% | yes |
| ffmpeg output | ~3.7 MB segments about once per second (~6x realtime, unthrottled) | yes |
| eno1 TX during pause | ~5 Mbit/s | yes |

## Hypotheses

### Disproven
- **"Home uplink is saturated / bufferbloated."** (I said this earlier; retracted.)
  A full-rate 10 s upload produced only +1 ms average and 78 ms max latency, and a
  burst reached ~300 Mbit/s. Capacity is not the limit.
- **"Lucy or Caddy is the bottleneck."** lucy->phone RTT is healthy, lucy load ~0.6.
- **"Tailscale fell back to a DERP relay."** Always `direct`.
- **"Jellyfin was transcoding at a huge bitrate."** True before fix #1; no longer.

### Open (ranked)
1. **H1: the transcode load degrades linus's network path.** All bad latency
   readings coincide with ffmpeg at ~700% CPU; good readings occurred with it
   idle/off. LAN ping stayed 0.6 ms, so it is not a total stall, but WAN/Tailscale
   path was hit. Mechanism unknown (CPU/softirq contention, tailscaled scheduling,
   iGPU/memory-bandwidth contention).
2. **H2: coincidence / transient ISP or peering congestion** that happened to
   overlap. Weak because it recurred across several minutes, but not excluded:
   we never ran a controlled on/off test.
3. **H3: the transcode shouldn't need ~7 cores.** A 1960 B&W 1080p file at 9.4 Mbit/s
   on VAAPI should be light. High CPU suggests software decode or CPU-side
   filtering (the command also initializes Vulkan). Possibly a *symptom* feeding H1.
4. **H4: client/segment pattern** (many short HTTP requests, Tailscale MTU 1280)
   behaves differently from my synthetic single-stream test. Not yet tested.

## Change log during investigation

| When (UTC) | Change | By |
|---|---|---|
| 2026-12-05 | Internet streaming bitrate limit -> 10 Mbit/s | user |
| 2026-12-05 | Caddy upstream `linus:8096` -> `linus:30831`; Known proxies -> `10.42.0.1`; Jellyfin restarted | user + assistant |
| 2026-12-05 | **"Throttle transcodes" enabled** in Jellyfin (this is Step 3, applied *before* Steps 1-2) | user |

Caveat: because throttling was enabled before a clean Step 1 capture, we have no
throttle-OFF correlation data. The throttle-OFF evidence is the ad-hoc measurements in the
table above (ffmpeg ~700% CPU, unthrottled ~6x realtime). Compare the next capture to those,
and if the freeze is gone, a later A/B (toggle throttle off, same title, same capture) is
needed to confirm causation rather than assume it.

## Data-quality notes (read before trusting any CPU number)

- `ps -o %cpu` and the first `top -b -n1` sample report CPU **averaged over the
  process lifetime**, not current usage. The first throttle-ON capture (60 s, CSV column
  `ffmpeg_cpu_pct`) is therefore **not usable** for judging throttling: the smooth
  569 -> 417 decline is what a lifetime average does as a process ages, whether it is busy or idle.
- The earlier "~7-8 cores" claim *is* supported independently: `top` TIME+ went
  11:57 -> 45:26 CPU-minutes between 00:19:01 and 00:23:16 UTC (33.5 CPU-min / 4.25 min = ~7.9 cores).
- Use instantaneous CPU from `/proc/<pid>/stat` utime+stime deltas (capture2.sh) from now on.
- Observation from the first throttle-ON run, independent of the CPU column: ICMP rtt linus -> lucy
  was still erratic (16 ms to 1.5 s, plus timeouts) while the user reported playback **fine** after a
  slow start. So either high ICMP latency does not itself cause freezes, or the client buffer masks it.
  Do not assume latency spikes == freezes; correlate against the user's reported freeze times.

## Result: throttle ON, healthy playback (capture2.sh, 45 s, instantaneous CPU)

User-reported state: slow start, then smooth playback throughout the capture.

- **Throttling works:** ffmpeg instantaneous CPU is ~0% most seconds with bursts of 530-870%
  (previously sustained ~7-8 cores). avg 212%, max 866%.
- ICMP rtt linus -> lucy still poor during playback: avg 559 ms, max 1750 ms, 4 timeouts
  (first capture: avg 650 ms, max 1609 ms, 13 timeouts in 47 samples).
- rtt by ffmpeg state: idle (<50% CPU) n=30 avg **457 ms**; busy (>=300%) n=9 avg **862 ms**.
- rtt by uplink: <10 Mbit/s n=11 avg 404 ms; >=20 Mbit/s n=16 avg 690 ms.
- Pearson: corr(rtt, ffmpeg cpu)=0.37, corr(rtt, tx)=0.22 (n=41). Weak.
- Idle (no playback) baseline remains 14-20 ms.

### Hypothesis status after this run
- **H1 (transcode CPU load causes the bad latency): weakened.** Latency is ~450 ms even with
  ffmpeg idle; CPU adds some, but is not the baseline cause.
- New leading candidate **H5: active streaming itself (bursty segment delivery) induces upstream
  queueing on the ISP link**, independent of ffmpeg. Unresolved tension: the earlier 10 s synthetic
  upload showed max 78 ms, so a steady saturating flow did NOT reproduce it. Burstiness, flow count,
  or the Tailscale path may matter.
- **User impact:** playback smooth despite poor ICMP; ICMP rtt does not by itself predict freezes.
- **Causation of the fix is unproven.** Bitrate cap + throttle + (earlier) proxy fix were all
  applied; no clean A/B isolates which one stopped the freezes.

### Updated next steps
1. If freezes recur: note clock time, run `capture2.sh 60`, line up spikes with the freeze.
2. Optional A/B for causation: throttle OFF -> replay same title -> capture2; throttle ON -> repeat.
3. To explain H5: during playback, compare `ping` via the tailnet vs. raw to a third host
   (e.g. 1.1.1.1) at the same instant. If 1.1.1.1 is also slow, it is the home uplink queue
   (consider SQM/fq_codel on the router); if only lucy is slow, look at the Vultr/ISP route.
4. Do not tune further while playback is healthy; log and watch.

## Result: slow-start capture (The Birds, 4K HDR HEVC) and H3 confirmed

- Timeline (UTC): play pressed 00:36:34 -> ffmpeg start 00:36:39 -> picture ~00:36:55 (~20 s).
- During startup: ffmpeg **1400-1740% CPU** (14-17 cores), load 9.5, uplink only 0-3 Mbit/s,
  rtt to lucy 20-160 ms. Network is idle; the delay is the transcoder spin-up on linus.
- Client chose 720p at 3.2 Mbit/s (under the 10 Mbit/s cap).
- ffmpeg log: source `hevc (Main 10) yuv420p10le bt2020/smpte2084 3840x2160`;
  `Stream mapping: hevc (native) -> h264 (h264_vaapi)` = **software HEVC decode**; filter chain
  `scale=...,format=nv12,hwupload_vaapi` = software scale then upload for the final encode only.
- **Cause (H3 confirmed):** `encoding.xml` has `HardwareDecodingCodecs = [h264]` only. The
  10-bit HEVC/VP9 toggles are *allowances that apply only if plain HEVC/VP9 are also ticked*.
  HEVC therefore decodes on the CPU.
- **Proposed fix (user, in UI):** tick HEVC (and VP9) under Dashboard > Playback > Transcoding >
  Hardware decoding. Applies to new transcodes; no restart.
- Verified: GPU is **AMD Radeon 890M** (gfx1150, Mesa 25.0.7), not Intel. Bundled
  `/usr/lib/jellyfin-ffmpeg/vainfo` reports VLD decode for H264, HEVC Main/Main10, VP9 P0/P2, AV1;
  so hardware HEVC Main10 decode is supported and only the Jellyfin setting was missing.
  (Earlier text in this file/transcript that said "Intel" was an incorrect assumption.)
  Unverified: whether Psycho (earlier runs) was also a 4K HEVC source.
- Separate, deferred: `EnableTonemapping=false`, so HDR sources are relabelled as SDR on transcode
  (washed-out colors). Not related to freezing.
- **Verification plan:** replay a 4K HEVC title after the change; success = startup CPU and time
  clearly below the baseline above (~20 s, 1400-1740%), and ffmpeg log shows `hevc (vaapi)` or
  `-hwaccel vaapi` instead of `hevc (native)`.

## Result: HEVC hardware decode enabled (The Birds, same file as baseline)

Setting verified saved: `HardwareDecodingCodecs = [h264, hevc]` (00:40:09 UTC). Play pressed ~00:40:54,
ffmpeg started 00:40:57. capture2.sh, 30 s, instantaneous CPU:

| | Before (SW decode) | After (HW decode) |
|---|---|---|
| ffmpeg CPU at startup | 1400-1740% | **16-28%** |
| load1 | 7-9.5 | 1.6 -> 0.7 |
| filter | `scale=...,format=nv12,hwupload_vaapi` | `scale_vaapi=w=1920:h=1080:format=nv12` |
| client output | 720p / 3.2 Mbit/s | 1080p (client's choice) |

- **Fix confirmed** by CPU drop and the GPU scale filter. The user reported the video started playing.
- **Correction to earlier reasoning:** `Stream mapping: hevc (native) -> h264 (h264_vaapi)` does NOT
  indicate software decode; ffmpeg prints `(native)` for VAAPI hwaccel decode too (and it is unchanged
  after the fix). The valid evidence was CPU use and the filter chain (software scale + hwupload vs
  `scale_vaapi`).
- **Startup time not precisely measured** (exact moment the picture appeared was not recorded).
  TODO: record it next run (stopwatch or user timestamp) to compare against the ~20 s baseline.
- ICMP rtt linus -> lucy still erratic during playback (53 ms to 1690 ms) with ffmpeg ~0-28% CPU.
  **H1 (CPU load -> latency) is refuted**; ffmpeg CPU is not the cause. H5 (active streaming queues on
  the uplink) remains open and unexplained. Uplink bursts reach 17-23 Mbit/s even with a 10 Mbit/s cap
  (segments are delivered faster than playback rate; client buffer absorbs it).

### Current status
- Fixed: transcode bitrate cap (10 Mbit/s), proxy trust (`10.42.0.1` + restart), throttling on,
  HEVC hardware decode on.
- Not proven: which change stopped the freezes (no A/B), and the cause of ICMP latency spikes (H5).
- Next, only if freezes recur: capture2.sh during the freeze, plus ping lucy vs 1.1.1.1 at the same
  instant to test H5.

## Evidence: live freeze at ~00:43-00:44 UTC (Caddy warnings on lucy)

(The live capture taken during the freeze was lost to a tool error; no CPU/ping data from that
moment.) What survived is lucy's Caddy journal:

- 15-17 warnings `aborting with incomplete response`, upstream `linus:30831`, first at 00:37:07,
  burst of one every ~4 s from 00:43:36 while the video was stuck.
- Error text: `reading: context canceled` and `writing: H3_REQUEST_CANCELLED`
  => **the phone cancelled its HTTP/3 requests** (about 25-40 ms after starting, once 2.1 s).
  Not an upstream/Jellyfin/linus failure. Jellyfin logged no errors and no new ffmpeg job.
- Requested URIs: `/videos/<id>/hls1/main/<n>.mp4`, proto `HTTP/3.0`, client iPhone Safari,
  `VideoCodec=hevc`. Same segment (38) retried 4 times; others spread over 0-4, 27-38, 54-79,
  327, 348 (some of that is probably seeking, which is normal).
- Not yet known: *why* the client cancels, and whether any bytes were flowing (no status/size
  in these warnings). Hence the access log below.

New hypothesis **H6: an HTTP/3 (QUIC) problem between the iPhone and lucy** (client-side cancel
loop on a mobile network). Cheap A/B: disable h3 in Caddy (`servers { protocols h1 h2 }`) so clients
use TCP/h2, replay, compare. Not yet done (needs user OK; one variable at a time).

## Logging added / plan (goal: understand problems from logs after the fact)

Done:
- Caddy per-request JSON access log on lucy: `/var/log/caddy/access.log`
  (status, size, duration, proto h2/h3, URI, client IP), rotated at 50 MiB, 10 files / 30 days.
  Caveat found: the playbook's `caddy validate` runs as root and would create the file root:root 0600,
  breaking the caddy service; the role now pre-creates it as caddy:caddy 0640. Also a failed handler
  is not re-run on the next play, so a failed reload needs a manual `systemctl reload caddy`.

**CORRECTION (earlier text here claimed Grafana Cloud was already receiving linus metrics/logs; that
was inferred from the config file and was wrong).** Checked live: HelmRelease
`grafana/grafana-k8s-monitoring` is `Ready=False / InstallFailed`, namespace has **no pods**, so
nothing is shipped. Cause: the chart range `>=3.0.0 <4.0.0` now resolves to 3.8.13, whose validation
requires a traces-capable destination for `applicationObservability`; the OTLP destination has
`traces.enabled: false`. Fix options (pending user decision): set `traces.enabled: true` on the OTLP
destination, or set `applicationObservability.enabled: false`; and pin the chart version.

Gaps / proposals (status as of 2026-12-05):
1. ~~lucy ships nothing to Grafana Cloud~~ DONE: `roles/alloy` (tag `alloy`) ships Caddy access log, probe
   log, journald and node metrics, labelled `host=lucy`. Token comes from `GRAFANA_CLOUD_TOKEN`
   (access policy `lucy-alloy`, scopes logs:write + metrics:write; kept in git-ignored `secrets/lucy_alloy`).
2. ~~Nobody records path health over time~~ DONE: probe role, now graphed.
3. ~~ffmpeg logs not in Loki~~ DONE: `ffmpeg-logs` sidecar in the Jellyfin pod tails `/config/log/FFmpeg.*.log`
   to stdout (`job="jellyfin/ffmpeg-logs"`, each line prefixed with the log file name).
4. DONE: Jellyfin `/metrics` (EnableMetrics=true in `/config/config/system.xml`, a PVC setting that is NOT in
   git; backup at `system.xml.bak-metrics`) scraped via pod annotations. Caddy returns 404 for `/metrics`
   because the endpoint is unauthenticated.
5. DONE: fail2ban on lucy bans clients requesting `/.git`, `/.svn`, `/.env*` (7 days, first hit).
6. DONE: dashboard "Jellyfin health" (uid `jellyfin-health`), source in `lucy/dashboards/jellyfin-health.json`.

## Monitoring roadmap: not collected yet (ranked)

What Jellyfin's built-in `/metrics` gives us: .NET runtime/process stats and HTTP request counts/latency.
It has NO sessions, direct-play vs transcode, or bitrate.

0. ~~SECURITY: Caddy logged `ApiKey=` (per-session token) in the URI~~ FIXED 2026-12-05 for new lines (Caddy log
   `format filter` redacts ApiKey/api_key/X-Emby-Token). **History is NOT cleaned:** older lines in
   `/var/log/caddy/access.log*` on lucy and in Grafana Cloud Loki (since 2026-12-05) still hold live-looking tokens.
   Sign out Jellyfin sessions (Dashboard > Devices) to invalidate them, and let Loki's 14 d retention age the rest.
1. **Alerts** (none exist): probe `tailnet_rtt_ms` > 300 ms for 2 min; Caddy 5xx > 0 over 5 min; ffmpeg speed < 1x for
   2 min; probe log silent for 2 min (lucy or Alloy down); Jellyfin pod restarts; `up{job="jellyfin"}` == 0.
2. **Playback / transcode visibility**: active sessions, direct-play vs transcode, bitrate, client. Either a
   Jellyfin Prometheus exporter polling the API with a read-only API key, or derive from ffmpeg + Caddy logs.
3. **linus `tailscaled`** (prime suspect for the freezes): `tailscale metrics` / `tailscale status` (direct vs relay,
   DERP region), tailscaled journal, its CPU and socket buffer drops. Ship via node-exporter textfile or Alloy.
4. **GPU** (Radeon 890M, VAAPI): utilisation, VRAM, encode engine load; the `scale_vaapi` errors are only visible in
   ffmpeg logs. Needs `amdgpu_top`/textfile exporter; node-exporter does not cover AMD GPU.
5. **Disk / ZFS**: pool health and capacity (`/tank/media`), config + cache PVC usage, transcode cache size.
6. **Jellyfin application log** (`/config/log/log_*.log`): pod stdout covers most of it; confirm nothing is missed,
   and check what the sidecar does when `/config/log` is empty on a fresh PVC.
7. ~~Upstream/edge timing~~ DONE: Caddy `servers { metrics }` scraped (`job="caddy"`): duration histogram, in-flight, upstream health.
8. **lucy health**: DONE for Alloy self-metrics, fail2ban counts, and `tailscale metrics print` (lucy side) via the textfile
   collector. Still missing: cert expiry (Caddy emits none by default), ufw drops.
9. **Retention**: Grafana Cloud free tier limits (logs 14 d, metrics 14 d, 50 GB logs/month). Check usage before adding
   high-volume sources; ffmpeg logs are about 20 MB per hour of heavy transcoding.

## KEY FINDING: the latency is inside the Tailscale tunnel, not the internet path

Source: new `lucy-probe` (roles/probe), first 8 samples ~00:51-00:52 UTC, taken with **no phone
connected** (`client_conns` = 0; two idle Caddy->Jellyfin upstream connections):

| lucy -> linus path | RTT |
|---|---|
| raw ICMP to linus's public IP | 9.1-9.6 ms (steady) |
| control ICMP to 1.1.1.1 | 1-2 ms |
| **tailnet (tailscale ping, path = direct)** | **201-1575 ms (erratic)** |
| TCP rtt of Caddy->Jellyfin upstream conns | 317-695 ms, retrans 10-11 |

- **H5 (ISP/uplink queueing) is refuted** for the lucy->linus direction: the underlay is healthy.
- Earlier "idle tailnet latency is fine (12-100 ms)" readings were therefore not always true: the
  tunnel is intermittently slow even when idle. (Earlier linus->lucy raw ICMP readings of 260-716 ms
  were a different direction/time; unexplained, and the probe now logs this continuously.)
- Checked, nothing found: no UDP rcvbuf/sndbuf errors on either end; tailscaled CPU low on lucy
  (2.3%, 1 vCPU, steal 0); no drops on lucy's tailscale0.
- Observed, unproven candidates:
  1. **Version skew:** lucy runs Tailscale 1.106.4, linus 1.90.9 (NixOS).
  2. linus `tailscale0` TX **dropped 216** packets (of ~1.97 M): small but non-zero.
  3. Both ends MTU 1280 (normal for Tailscale).
  4. linus tailscaled process could not be seen with `ps -C tailscaled` (NixOS wrapper name);
     its CPU was not measured.
- **Next experiment (one variable):** compare, at the same instants, plain ICMP *through* the tunnel
  (`ping 100.x` linus tailnet IP) vs disco `tailscale ping` vs raw, from both ends; then upgrade
  Tailscale on linus (NixOS `services.tailscale.package`/channel; user's host config) and compare the
  probe log before/after.
- H6 (HTTP/3 phone cancels) was **deferred**, not disproven: the tunnel problem exists with no client
  attached, so it is the bigger lead. Do the h3 A/B afterwards.

## Methodology rules for the next session

- Change **one variable at a time**; record before/after.
- Every latency number needs the **ffmpeg state** (running / not) recorded alongside it.
- Run pings from **both** ends; take samples at the *same moment* as CPU and the freeze.
- No conclusions from a single sample; use >= 20 pings, report min/avg/max/mdev.
- Don't restart Jellyfin or change cluster state without saying so first.

## Next steps (each has a pass/fail)

### Step 1: Correlation capture during real playback (no changes)
Start playback; for 90 s sample every second on linus: ffmpeg CPU, load, `eno1` TX,
and raw ping to lucy; on lucy the tailnet ping to linus. User notes the wall-clock time
of each freeze.
- **Pass H1 if** latency spikes line up with CPU/load spikes or with segment bursts.
- **Fail H1 / support H2 if** latency is bad while CPU is low, or CPU is high with latency fine.

### Step 2: Controlled A/B with a synthetic CPU load (no Jellyfin involved)
With playback stopped, run `ping` to lucy for 60 s with (a) idle, (b) a CPU burner
using ~7 cores (`stress-ng`/`yes` loops), (c) a burner pinned away from tailscaled's
cores. Record min/avg/max/mdev for each.
- **H1 confirmed if** (b) reproduces the spikes without ffmpeg.
- **H1 refuted if** (b) stays ~15-20 ms: then the cause is specific to ffmpeg/iGPU I/O, not CPU.

### Step 3: Reduce transcoder load (one change)
Enable Jellyfin *Dashboard > Playback > Transcoding > Throttle transcodes*, replay, repeat
Step 1 capture.
- **Pass if** ffmpeg CPU drops substantially and freezes disappear.
- If CPU stays high, move to Step 4.

### Step 4: Why is ffmpeg CPU-bound? (H3)
Read the full ffmpeg command and log from Jellyfin (decoder, filter chain, hwaccel
flags); check `intel_gpu_top` / `/dev/dri` access inside the pod; check whether decode
is software. Test with a different title to see if CPU scales with the file.
- **Pass if** we find software decode/filter and can move it to VAAPI.

### Step 5: Test direct play (bypass transcode entirely)
Pick a client/file combination that direct-plays, or enable remux-only. If the freeze
disappears, the problem is transcode load; if not, the problem is the delivery path.

### Step 6: Segment-pattern test (H4), only if 1-5 are inconclusive
Many parallel small HTTP fetches over the tailnet vs. my single-stream test.

## Cleanup / loose ends

- [ ] `lucy/group_vars/edge.yml`: `jellyfin_upstream: linus:30831` is **uncommitted**.
- [ ] NodePort 30831 is auto-assigned. If the Service is recreated the port changes and
      Caddy breaks. Pin `service.nodePort: 30831` in `fluxcd/jellyfin/helmrelease.yaml`.
- [ ] Live patch `externalTrafficPolicy: Local` on the Jellyfin Service: not committed,
      will be reverted by Flux (intended).
- [ ] Known proxies now lists only `10.42.0.1` (lucy's entry was replaced). Any LAN client
      reaching the NodePort also appears as `10.42.0.1` and could spoof `X-Forwarded-For`
      (low risk on a home network).
- [ ] lucy has ad-hoc diagnostic packages not in the playbook: `tcpdump`,
      `netcat-openbsd`, plus `/tmp/rx5003`. Add to the playbook or remove.
- [ ] Replace stale memory note "Jellyfin via Cloudflare buffers" with the current picture.
- [ ] Secrets used during the investigation lived in git-ignored `secrets/`
      (`tailscale`, `linus`). Revoke/rotate the Tailscale key; consider rotating the
      linus password since it was used over automated sessions.

## 2026-12-06: stable remote stream goal (tunnel RTT p90 < 100 ms, segments < 4 s, no stalls)

**Test tooling** (`lucy/tools/`): `stream_test.py` emulates a remote HLS client (PlaybackInfo → master.m3u8 → segments,
30 s read-ahead, counts stalls); `run_goal_test.sh [secs] [label]` runs it and scores it against the goal using
`lucy-probe.log` for the same window (first 30 s = transcoder warm-up, scored separately; `MAXBR=` asks for a lower
bitrate). Needs a Jellyfin API key in `secrets/jellyfin_teststream` (a row named `claude-stream-test` was inserted in
the `ApiKeys` table of `jellyfin.db`; delete that row to revoke it). Probe samples are ~11 s apart, so p90 over a 150 s
run is only ~14 samples: judge by repeats, not single runs.

**What we learned**
- Home uplink: ~23 Mbit/s, clean, no loss, no UDP policing (TCP and paced UDP both tested, with and without Tailscale).
- Latency rises with load on the *plain* WAN too (public-IP ping: 22/37/58/68/391 ms at 4/8/12/16/20 Mbit/s), so it is
  not Tailscale; the router answers ICMP itself, so raw pings to linus never see the upload queue.
- Jellyfin is not the bottleneck (ffmpeg 8x, segments served in <0.5 s from linus itself).
- Baseline (cap 6 Mbit/s, no shaping): tunnel RTT p50 523 / p90 1230 ms, 7 slow segments, 5 stalls.
- Shaping the tunnel (cake on `tailscale0`) is what helps; `rtt 25ms` mattered (default 100 ms was far worse); 8 Mbit/s
  is too tight for a 5-6 Mbit/s stream, 12-14 Mbit/s lets latency back in. cake on `eno1` and BBR did not help.

| setting (150 s runs) | RTT p50 / p90 (ms) | steady slow segs (>4 s) | steady stalls |
|---|---|---|---|
| no shaping, 6 Mbit/s cap | 523 / 1230 | 7 | 5 |
| cake 14M default rtt | 71 / 178-269 | 5-10 | 3-4 |
| cake 10M rtt 25ms, 5M cap (x3) | 21-41 / 132-155 | 1-2 | 0 |

**Correction / later findings (same day):**
- A stretch of terrible runs (p90 > 1 s even with the shaper at 7 Mbit/s) followed my BBR experiment and ended after a
  Jellyfin pod restart; I attributed it to BBR residue. **That attribution is doubtful**: on 2026-12-06 ~22:57 UTC the
  WAN itself degraded with no stream and almost no traffic from linus (1.1.1.1 ping avg 91 ms, max 2.8 s over 90 s,
  vs avg 9.5 ms idle earlier), so these episodes are most likely external (ISP / cross-traffic) and the pod restart just
  coincided with recovery. BBR is not used (reverted).
- Clean pod, cake 10M: tunnel RTT p90 28-68 ms in 5/5 runs, 0 steady stalls, but 1-2 runs in 5 had a segment of 4.6-8 s.
  11 Mbit/s was worse (p90 78-123 ms); 9 Mbit/s about equal to 10.
- **ECN helped, but did not settle it.** `net.ipv4.tcp_ecn=1` on lucy (lucy opens the connections to Jellyfin) makes cake on
  linus mark packets instead of dropping them (cake `marks` went 0 -> 1070, drops flat). The first 3 runs passed every
  criterion (RTT p90 37/38/45 ms, 0 segments over 4 s, 0 stalls) but the next 3 did not (p90 111/37/124 ms, 1-4
  segments over 4 s), so ECN + cake 10M passes roughly half the runs; run-to-run and time-of-day variance is large.
  Steady-state stalls were 0 in every run since the shaper went in. Persisted in `lucy/roles/base`
  (`/etc/sysctl.d/90-lucy-ecn.conf`, `ansible-playbook site.yml --tags sysctl`).

**Where the remaining spikes come from (diagnostic run with parallel pings):** the router is not the problem (LAN ping to
192.168.8.1 stayed at 1 ms for the whole run). Pings to 1.1.1.1 outside the tunnel (small, unshaped) still spiked to
100-280 ms (p99 184 ms), lined up with the slow segments, and did so even while the tunnel was sending only 3.5-5 Mbit/s,
well under the 10 Mbit/s cap. So the hiccups are in the modem/ISP path beyond the router and are independent of our
shaping; slow segments (4-5 s) are TCP recovering from them. Also tried and not clearly helpful:
`tcp_slow_start_after_idle=0` in the pod (RTT p90 45/56/63 ms but 0/2/1 segments over 4 s; reverted), BBR (worse), cake on
`eno1`. Only an upstream fix (SQM on the router, or ISP) can remove these hiccups.

**Final tuning sweep (clean pod, ECN on, 3 x 150 s each):**

| shaper / stream cap | RTT p90 (ms) | runs with a segment >4 s | steady stalls |
|---|---|---|---|
| 10M / 5M (x5, then 3 more) | 28-124 | 5 of 8 | 0 |
| 9M / 5M | 88, 29, 31 | 1 of 3 | 0 |
| 8M / 5M | 56, 41, 24 | 1 of 3 | 1 run |
| 8M / 4M | 51, 28, 54 | 1 of 3 | 0 |
| 7M / 4M | 50, 37, 52 | 2 of 3 | 0 |
| **8M / 4M, persisted (final)** | 91, 57, 30 | 2 of 3 (9.2 s and 6.5 s outliers) | 1 run |

RTT p90 < 100 ms held in nearly every run at <= 9M; a lone slow segment (4-9 s, from WAN hiccups beyond the router, see
above) still appears in roughly half of the runs. **Chosen and applied:** cake 8 Mbit/s on tailscale0 (NixOS) and
`RemoteClientBitrateLimit` 4 Mbit/s (Jellyfin `system.xml`, not in git; previous values 10M -> 6M -> 5M -> 4M, backups
on the volume). Idle WAN ping (no stream): avg 9.5 ms, max 161 ms over 3 min, vs p90 50 / p99 184 ms under a stream.

**HLS prefetch proxy (roles/hlscache; built 2026-12-06, now DISABLED, `hlscache_enabled: false`):** a small stdlib proxy on 127.0.0.1:8099 that Caddy
routes `/videos/*/hls1/*` and `main|master.m3u8` through (Caddy falls back to Jellyfin directly if it is down). It reads the media
playlist and fetches the next 6 segments from linus, one at a time, so a hiccup hits a background fetch instead of a
request the player waits for; the cache key includes the caller's token. Memory is capped (64 MB cache, 200 MB unit)
because lucy has 949 MB. Findings: with 2 workers each fetch took ~4-5 s (they split the shaper), so use 1 worker; the player
only benefits once its 30 s buffer is full, so judge with 300 s runs (`WARM=150 lucy/tools/run_goal_test.sh 300 label`).
Emulator on lucy, steady state: proxy 0.0 s per segment vs ~2.1 s direct. Through the public path from the workstation:
two 300 s runs passed every criterion (RTT p90 64/50 ms, max segment 3.6/3.7 s, 0 stalls); a third run during a WAN
degradation episode failed (RTT p90 264 ms, segments to 17 s) and nothing on our side can fix that. Only tested with the
emulator, not with real Jellyfin clients (TV apps, Range requests): to disable, remove the `@hls` block in
`roles/caddy/templates/Caddyfile.j2` and run `ansible-playbook site.yml --tags caddy`.

**Proxy A/B and conclusion (2026-12-06):** interleaved 300 s production-path runs, proxy on/off/on/off, healthy WAN at the
start of each (idle 1.1.1.1 ping avg 8.6-11.9 ms): all four passed every criterion with and without the proxy (RTT p90
76/56 ms on vs 48/53 ms off; max segment 3.4/3.2 s on vs 3.8/3.0 s off; 0 stalls). The proxy gave no measurable benefit
and was only tested with the emulator, so it is off (route removed from Caddy, service stopped). Runs that failed
(including 3 right after a "healthy" check) coincided with WAN degradation episodes: with no stream and ~20 kbit/s from
linus, 1.1.1.1 pings averaged 91 ms with a 2.8 s max. **Net status:** with the current setup (cake 8M on tailscale0,
4 Mbit/s remote cap, ECN on lucy) the goal holds whenever the WAN is healthy (all four A/B runs plus the earlier good
batches) and fails during external WAN degradation, which only router-side SQM or the ISP can improve.

**Applied (reversible):** remote bitrate cap 10 → 5 Mbit/s (`RemoteClientBitrateLimit` in `/config/config/system.xml`,
backup `system.xml.bak-before-6mbit` on the volume); NixOS `systemd.services.tailscale0-cake`
(`tc qdisc replace dev tailscale0 root cake bandwidth 10Mbit rtt 25ms besteffort`).

**Status: goal NOT reliably met** (cake 8M + 4 Mbit/s cap + ECN: roughly half of runs pass; RTT p90 28-124 ms, 0-4 segments
over 4 s per run, 0 steady stalls). Leading suspect for the rest is queueing/cross-traffic beyond linus. Next lever:
SQM on the GL.iNet Beryl AX (router password in `secrets/router` was rejected, so untested). Retest at different
times of day with `lucy/tools/run_goal_test.sh 150 label`.
