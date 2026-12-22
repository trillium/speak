"""Who may talk to the desk: this machine, and devices of the same tailnet user.

A tailnet peer is accepted only when `tailscale whois` says its owner is the
same user as this node's. Loopback is this machine. Everything else is refused.
"""

import ipaddress
import json
import subprocess
import time

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_TS6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def _tailscale(args):
    r = subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError("tailscale %s rc=%d" % (args[0], r.returncode))
    return json.loads(r.stdout)


def tailscale_owner(ip):
    return _tailscale(["whois", "--json", ip]).get("Node", {}).get("User")


def tailscale_self():
    st = _tailscale(["status", "--json"])
    return st["Self"]["UserID"], st["Self"].get("DNSName", "").rstrip(".")


def tailscale_ip():
    r = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
    if r.returncode != 0 or not r.stdout.split():
        raise RuntimeError("tailscale ip rc=%d" % r.returncode)
    return r.stdout.split()[0]


class Gate:
    def __init__(self, owner_of=tailscale_owner, self_user=None, ttl=60, clock=time.monotonic):
        self._owner_of = owner_of
        self._self_user = self_user
        self._ttl = ttl
        self._clock = clock
        self._cache = {}

    def identify(self, self_user):
        """Set this node's owner once Tailscale reports it."""
        self._self_user = self_user
        self._cache = {}  # refusals made without an owner no longer hold

    def allows(self, peer_ip):
        try:
            ip = ipaddress.ip_address(peer_ip)
        except ValueError:
            return False
        if ip.is_loopback:
            return True
        if ip not in _CGNAT and ip not in _TS6:
            return False
        hit = self._cache.get(peer_ip)
        now = self._clock()
        if hit and now - hit[0] < self._ttl:
            return hit[1]
        try:
            ok = self._self_user is not None and self._owner_of(peer_ip) == self._self_user
        except Exception:
            ok = False  # unknown owner is a refusal; not cached so it retries
            return ok
        self._cache[peer_ip] = (now, ok)
        return ok
