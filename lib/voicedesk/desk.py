"""One turn at a time: speak a summary, wait for the spoken answer.

States: idle -> speaking (summary being played) -> listening (reply window
open) -> idle. Reply text is held in memory and in the bead; it is never
logged.
"""

import itertools
import threading
import time


class Busy(Exception):
    pass


class Turn:
    def __init__(self, tid, session, speaker, text):
        self.id = tid
        self.session = session
        self.speaker = speaker
        self.text = text
        self.summary = None
        self.state = "speaking"
        self.reply = None
        self.outcome = None  # replied | cancelled
        self.bead = None


class Desk:
    def __init__(self, summarize, beads, log, clock=time.monotonic):
        self._summarize = summarize
        self._beads = beads
        self._log = log
        self._clock = clock
        self._cv = threading.Condition()
        self._ids = itertools.count(1)
        self._turn = None
        self._rev = 0

    def _bump(self):
        self._rev += 1
        self._cv.notify_all()

    def begin(self, session, speaker, text):
        """Claim the single slot. Raises Busy while another turn is open."""
        with self._cv:
            if self._turn is not None:
                raise Busy()
            t = Turn("t%d" % next(self._ids), session, speaker, text)
            self._turn = t
            self._bump()
        self._log("turn %s start session=%s speaker=%s chars=%d",
                  t.id, session, speaker, len(text))
        # Summarising and the bead write happen outside the lock: the model
        # can take seconds and /state, /cancel must keep answering.
        summary, source = self._summarize(text)
        bead = self._beads.create(speaker, session, text)
        with self._cv:
            t.summary = summary
            t.bead = bead
            self._bump()
        self._log("turn %s summary source=%s words=%d bead=%s",
                  t.id, source, len(summary.split()), bead or "none")
        return t

    def spoken(self, tid):
        """The surface finished speaking: open the reply window."""
        with self._cv:
            t = self._turn
            if t is None or t.id != tid or t.state != "speaking":
                return False
            t.state = "listening"
            self._bump()
            return True

    def reply(self, text, tid=None):
        """Deliver an answer to the open turn, or keep it as an open bead when
        nobody is waiting."""
        with self._cv:
            t = self._turn
            if t is not None and (tid is None or t.id == tid) and t.outcome is None:
                t.reply = text
                t.outcome = "replied"
                self._bump()
                delivered = True
            else:
                delivered = False
        if delivered:
            self._log("turn %s replied chars=%d", t.id, len(text))
            self._beads.close(t.bead)
            return True
        self._beads.create("you", "unclaimed", text)
        self._log("reply with nobody waiting chars=%d", len(text))
        return False

    def cancel(self, session=None):
        with self._cv:
            t = self._turn
            if t is None or t.outcome is not None:
                return False
            if session and t.session != session:
                return False
            t.outcome = "cancelled"
            self._bump()
        self._log("turn %s cancelled", t.id)
        return True

    def wait(self, turn, timeout, gone=lambda: False):
        """Block until the turn is answered, cancelled, timed out, or the
        caller hung up (gone() true). Frees the slot either way."""
        deadline = self._clock() + timeout
        with self._cv:
            while turn.outcome is None:
                if gone():
                    turn.outcome = "cancelled"
                    break
                left = deadline - self._clock()
                if left <= 0:
                    turn.outcome = "timeout"
                    break
                self._cv.wait(min(left, 1.0))
            outcome, reply = turn.outcome, turn.reply
            if self._turn is turn:
                self._turn = None
            self._bump()
        self._log("turn %s end outcome=%s", turn.id, outcome)
        return outcome, reply

    def state(self, since=None, wait=0):
        """Snapshot; with since, block up to wait seconds for a newer one."""
        with self._cv:
            if since is not None and wait > 0:
                end = self._clock() + wait
                while self._rev <= since and self._clock() < end:
                    self._cv.wait(min(end - self._clock(), 1.0))
            t = self._turn
            snap = {"rev": self._rev, "state": "idle", "turn": None}
            if t is not None:
                snap["state"] = t.state
                snap["turn"] = {"id": t.id, "session": t.session,
                                "speaker": t.speaker, "summary": t.summary}
            return snap
