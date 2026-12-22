"""Wait for Tailscale, which can come up after the desk does at login."""

from . import gate as gatemod


def lookup(want_ip):
    """(owner, DNS name, IPv4 or None). Raises until Tailscale can say all of it."""
    user, dns = gatemod.tailscale_self()
    # An owner of 0 names nobody, and a gate holding it refuses every peer.
    if not user:
        raise RuntimeError("no owner yet")
    return user, dns, gatemod.tailscale_ip() if want_ip else None


def join(want_ip, attach, stop, log, retry_s):
    """Retry until attach(owner, dns, ip) succeeds or stop is set. An attach
    that fails (the address is not up on the interface yet) is retried too."""
    waiting = False
    while not stop.is_set():
        try:
            attach(*lookup(want_ip))
            return
        except Exception as e:
            if not waiting:
                log("tailscale not ready (%s: %s): loopback only until it is",
                    type(e).__name__, e)
                waiting = True
        stop.wait(retry_s)
