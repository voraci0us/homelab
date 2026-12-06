#!/usr/bin/env python3
"""HLS prefetching reverse proxy for the lucy edge (stdlib only).

Sits between Caddy and Jellyfin on linus.  For HLS segment requests it serves from an
in-memory cache and, after every segment (or media playlist) it sees, fetches the next few
segments from linus in the background, in order and at most two at a time.  A WAN hiccup
between lucy and linus then lands on a background fetch instead of on a request the player
is waiting for.  Everything that is not an HLS segment/playlist is passed straight through.

Env: UPSTREAM_HOST (linus) UPSTREAM_PORT (30831) LISTEN_HOST (127.0.0.1) LISTEN_PORT (8099)
     PREFETCH_AHEAD (6) CACHE_MB (384) TTL_S (900)
"""
import http.client, os, queue, re, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit, parse_qsl, urlencode

UP = (os.environ.get("UPSTREAM_HOST", "linus"), int(os.environ.get("UPSTREAM_PORT", "30831")))
LISTEN = (os.environ.get("LISTEN_HOST", "127.0.0.1"), int(os.environ.get("LISTEN_PORT", "8099")))
AHEAD = int(os.environ.get("PREFETCH_AHEAD", "6"))
MAX_BYTES = int(os.environ.get("CACHE_MB", "384")) * 1024 * 1024
TTL = int(os.environ.get("TTL_S", "900"))
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length"}
AUTH_PARAMS = {"api_key", "apikey", "x-emby-token"}
SEGMENT = re.compile(r"^/videos/[^/]+/hls1?/", re.I)
PLAYLIST = re.compile(r"^/videos/[^/]+/(main|master)\.m3u8$", re.I)

lock = threading.Lock()
cache = {}        # key -> entry dict
playlists = {}    # playlist id -> {"keys": [...], "urls": {key: target}, "ts": t}
segindex = {}     # key -> (playlist id, idx)
jobs = queue.Queue()
stats = {"hit": 0, "wait": 0, "miss": 0, "prefetched": 0, "errors": 0}
tl = threading.local()


def norm_key(target, hdrs):
    """cache key: path + query without auth params (sorted) + the caller's auth token, so a
    cached segment is only ever served to the session that asked for it."""
    u = urlsplit(target)
    pairs = parse_qsl(u.query, keep_blank_values=True)
    q = sorted((k, v) for k, v in pairs if k.lower() not in AUTH_PARAMS)
    tok = next((v for k, v in pairs if k.lower() in AUTH_PARAMS), None)
    if tok is None:
        low = {k.lower(): v for k, v in hdrs.items()}
        tok = low.get("x-emby-token") or low.get("x-emby-authorization") or low.get("authorization") or ""
    return u.path + "?" + urlencode(q) + "|" + tok


def upstream(method, target, headers, body=None):
    for attempt in (0, 1):
        conn = getattr(tl, "conn", None)
        if conn is None:
            conn = tl.conn = http.client.HTTPConnection(*UP, timeout=60)
        try:
            conn.request(method, target, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            return r.status, [(k, v) for k, v in r.getheaders()], data
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            tl.conn = None
            if attempt:
                raise


def fwd_headers(h):
    return {k: v for k, v in h.items() if k.lower() not in HOP}


def evict():
    now = time.time()
    with lock:
        for k in [k for k, e in cache.items() if e["state"] == "ready" and now - e["ts"] > TTL]:
            del cache[k]
        total = sum(len(e["body"]) for e in cache.values() if e["state"] == "ready")
        for k, e in sorted(((k, e) for k, e in cache.items() if e["state"] == "ready"), key=lambda x: x[1]["ts"]):
            if total <= MAX_BYTES:
                break
            total -= len(e["body"])
            del cache[k]
        for k in [k for k, (pid, _) in segindex.items() if pid not in playlists]:
            del segindex[k]
        for pid in [p for p, v in playlists.items() if now - v["ts"] > TTL]:
            del playlists[pid]


def fill(key, target, headers):
    """fetch `target` into the (already registered, loading) entry for `key`."""
    e = cache[key]
    t0 = time.time()
    try:
        st, hd, body = upstream("GET", target, headers)
        e["fetch_s"] = time.time() - t0
        if st == 200:
            e.update(status=st, headers=hd, body=body, ts=time.time(), state="ready")
        else:
            e["state"] = "error"
            with lock:
                cache.pop(key, None)
    except Exception:
        stats["errors"] += 1
        e["state"] = "error"
        with lock:
            cache.pop(key, None)
    finally:
        e["ev"].set()
    return e


def worker():
    while True:
        key, target, headers = jobs.get()
        try:
            e = cache.get(key)
            if e and e["state"] == "loading" and not e.get("started"):
                e["started"] = True
                fill(key, target, headers)
                if e["state"] == "ready":
                    stats["prefetched"] += 1
                    evict()
        except Exception:
            pass


def schedule(key, headers, auth_q):
    """queue the next AHEAD segments after `key` (if it belongs to a known playlist)."""
    loc = segindex.get(key)
    if not loc:
        return
    pid, idx = loc
    pl = playlists.get(pid)
    if not pl:
        return
    for j in range(idx + 1, min(idx + 1 + AHEAD, len(pl["keys"]))):
        nk = pl["keys"][j]
        with lock:
            if nk in cache:
                continue
            cache[nk] = {"state": "loading", "ev": threading.Event(), "ts": time.time()}
        target = pl["urls"][nk]
        if auth_q and not any(k.lower() in AUTH_PARAMS for k, _ in parse_qsl(urlsplit(target).query)):
            target += ("&" if "?" in target else "?") + auth_q
        jobs.put((nk, target, headers))


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hlscache"

    def log_message(self, *a):
        pass

    def reply(self, st, hd, body, tag=None):
        self.send_response(st)
        for k, v in hd:
            if k.lower() not in HOP:
                self.send_header(k, v)
        if tag:
            self.send_header("X-Hlscache", tag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self):
        target = self.path
        u = urlsplit(target)
        hdrs = fwd_headers(self.headers)
        body = None
        if self.command in ("POST", "PUT", "PATCH"):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.command == "GET" and PLAYLIST.match(u.path):
            st, hd, data = upstream("GET", target, hdrs)
            if st == 200 and u.path.lower().endswith("main.m3u8"):
                self.index_playlist(target, data.decode("utf-8", "replace"), hdrs)
            return self.reply(st, hd, data, "playlist")
        if self.command == "GET" and SEGMENT.match(u.path):
            return self.segment(target, hdrs)
        try:
            st, hd, data = upstream(self.command, target, hdrs, body)
        except Exception:
            return self.reply(502, [], b"upstream error")
        return self.reply(st, hd, data, "pass")

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = handle_any

    def index_playlist(self, target, text, hdrs):
        pid = norm_key(target, hdrs)
        keys, urls = [], {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            t = urljoin(target, line)
            k = norm_key(t, hdrs)
            keys.append(k)
            urls[k] = t
        with lock:
            playlists[pid] = {"keys": keys, "urls": urls, "ts": time.time()}
            for i, k in enumerate(keys):
                segindex[k] = (pid, i)

    def segment(self, target, hdrs):
        t_req = time.time()
        key = norm_key(target, hdrs)
        auth_q = urlencode([(k, v) for k, v in parse_qsl(urlsplit(target).query) if k.lower() in AUTH_PARAMS][:1])
        with lock:
            e = cache.get(key)
            mine = e is None
            if mine:
                e = cache[key] = {"state": "loading", "ev": threading.Event(), "ts": time.time(), "started": True}
        if mine:
            stats["miss"] += 1
            fill(key, target, hdrs)
            tag = "miss"
        elif e["state"] == "ready":
            stats["hit"] += 1
            tag = "hit"
        else:
            stats["wait"] += 1
            e["ev"].wait(90)
            tag = "wait"
        if e.get("state") != "ready":  # failed prefetch/miss: go direct
            try:
                st, hd, data = upstream("GET", target, hdrs)
            except Exception:
                return self.reply(502, [], b"upstream error")
            return self.reply(st, hd, data, "direct")
        e["ts"] = time.time()
        if os.environ.get("HLSCACHE_LOG"):
            print(f"seg {key.split('?')[0][-14:]} {tag} waited={time.time()-t_req:.2f}s upstream_fetch={e.get('fetch_s', 0):.2f}s queue={jobs.qsize()}", flush=True)
        self.reply(e["status"], e["headers"], e["body"], tag)
        schedule(key, hdrs, auth_q)


if __name__ == "__main__":
    for _ in range(int(os.environ.get("WORKERS", "1"))):
        threading.Thread(target=worker, daemon=True).start()
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer(LISTEN, H)
    print(f"hlscache {LISTEN} -> {UP} ahead={AHEAD}", flush=True)

    def report():
        while True:
            time.sleep(60)
            print("stats", stats, "cached", len(cache), flush=True)
    threading.Thread(target=report, daemon=True).start()
    srv.serve_forever()
