"""Every reply becomes an inbox bead in zone voice via the bd CLI."""

import os
import subprocess


class BeadStore:
    def __init__(self, cfg, run=subprocess.run, log=None):
        self.cfg = cfg
        self.run = run
        self.log = log or (lambda *a: None)

    def _bd(self, args):
        # With no store configured the command is the store's own generated
        # wrapper, which loads the shared Dolt host settings and picks the
        # store itself; plain bd would be refused by the server.
        store = self.cfg.get("store")
        env = dict(os.environ)
        if store:
            env["BEADS_DIR"] = store
        return self.run([os.path.expanduser(self.cfg["bd"]), *args], env=env,
                        cwd=(os.path.dirname(store) or None) if store else None,
                        capture_output=True, text=True, timeout=30)

    def create(self, speaker, session, text):
        """Return the bead id or None. A bead failure never fails a turn."""
        if not self.cfg.get("enabled"):
            return None
        zone = self.cfg["zone"]
        args = ["create", f"Voice reply to {speaker}",
                "--description", text, "--silent", "-t", "task",
                "--labels", ",".join([
                    "voice-reply", f"speaker:{speaker}", f"session:{session}",
                    f"zone:{zone}"]),
                "--metadata", '{"zone":"%s"}' % zone]
        try:
            r = self._bd(args)
        except Exception as e:
            self.log("bead create failed: %s", type(e).__name__)
            return None
        if r.returncode != 0 or not r.stdout.strip():
            self.log("bead create failed: rc=%s", r.returncode)
            return None
        return r.stdout.strip().splitlines()[-1].strip()

    def close(self, bead_id):
        if not bead_id:
            return False
        try:
            r = self._bd(["close", bead_id, "--reason", "delivered to the waiting session"])
        except Exception as e:
            self.log("bead close failed: %s", type(e).__name__)
            return False
        return r.returncode == 0
