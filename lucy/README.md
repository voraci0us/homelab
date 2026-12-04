# lucy

VPS (45.32.84.105, Ubuntu 26.10) that exposes Jellyfin publicly instead of
cloudflared. Traffic path:

    client -> DNS (A record) -> lucy:443 (Caddy, Let's Encrypt TLS)
           -> Tailscale -> linus:8096 (Jellyfin LoadBalancer in k3s)

Roles: `base` (apt upgrades, ufw, optional SSH hardening), `tailscale`, `caddy`.

## Run

    # 1. Generate a reusable-or-one-off auth key at https://login.tailscale.com/admin/settings/keys
    export TAILSCALE_AUTHKEY=tskey-auth-...
    # 2. Set acme_email in group_vars/edge.yml (optional), then:
    cd lucy
    ansible-galaxy collection install community.general   # if not already installed
    ansible-playbook site.yml

The playbook is idempotent; re-runs don't need the auth key once lucy is on the tailnet.

## Cutover checklist

1. Run the playbook. Check `tailscale status` on lucy shows `linus`, and
   `curl -s http://linus:8096/health` on lucy returns `Healthy`.
2. There's no useful pre-DNS HTTPS test: Caddy gets its cert via ACME HTTP-01, which needs DNS pointing here first.
3. Point `jellyfin.voraci0.us` at 45.32.84.105 as **DNS only** (grey cloud) in
   Cloudflare. If left proxied, Cloudflare will still sit in the path.
4. Caddy fetches the cert on first request. Check `journalctl -u caddy`.
5. Remove the cloudflared tunnel once happy.

## Jellyfin settings

- Dashboard -> Networking -> **Known proxies**: add lucy's tailscale IP
  (`tailscale ip -4` on lucy) so Jellyfin trusts `X-Forwarded-For` and logs real client IPs.
- Set the "Published server URI" / base URL as needed for `https://jellyfin.voraci0.us`.

## Notes

- The k3s Jellyfin Service is `LoadBalancer` on 8096 and linus has its firewall
  disabled, so it's reachable on linus's tailnet address as-is.
- Recommended Tailscale ACL: tag lucy (`tag:edge`, set `tailscale_tags`) and only
  allow it to reach `linus:8096`, so a compromised VPS can't roam the tailnet.
- `ssh_disable_password_auth` is off by default to avoid locking you out;
  enable it once key login works.
