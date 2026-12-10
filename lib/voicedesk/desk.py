"""One turn at a time: speak a summary, wait for the spoken answer.

States: idle -> speaking (summary being played) -> listening (reply window
open) -> idle. Agents that finish while a turn is open queue in arrival order
and are spoken one after another. Reply text is held in memory and written to
the inbox bead; it is never logged.
"""

import collections
import secrets
import threading
import time


class Dropped(Exception):
    """A queued turn never got the slot; reason is cancelled or timeout."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Turn:
    def __init__(self, tid, session, speaker, text, deadline):
        self.id = tid
        self.session = session
        self.speaker = speaker
        self.text = text
        self.deadline = deadline
        self.summary = None
        self.state = "speaking"
        self.reply = None
        self.outcome = None  # replied | cancelled | timeout


class Desk:
    def __init__(self, summarize, beads, log, clock=time.monotonic):
        self._summarize = summarize
        self._beads = beads
        self._log = log
        self._clock = clock
        self._cv = threading.Condition()
        # A fresh prefix per process: an open PWA remembers the last turn id it
        # spoke, and ids restarting at 1 after a desk restart would be skipped.
        self._prefix = secrets.token_hex(3)
        self._seq = 0
        self._turn = None
        self._queue = collections.deque()  # waiting tickets, oldest first
        self._rev = 0

    def _bump(self):
        self._rev += 1
        self._cv.notify_all()

    def begin(self, session, speaker, text, timeout=1800, gone=lambda: False):
        """Wait for the single slot in arrival order, then claim it. Returns
        the Turn, or raises Dropped("cancelled") when the caller hung up or was
        cancelled while queued, Dropped("timeout") when it ran out of time."""
        deadline = self._clock() + timeout
        ticket = {"session": session, "cancelled": False}
        with self._cv:
            self._queue.append(ticket)
            self._bump()
            while not (self._turn is None and self._queue[0] is ticket):
                reason = ("cancelled" if ticket["cancelled"] or gone()
                          else "timeout" if self._clock() >= deadline else None)
                if reason:
                    self._queue.remove(ticket)
                    self._bump()
                    raise Dropped(reason)
                self._cv.wait(1.0)
            self._queue.popleft()
            self._seq += 1
            t = Turn("%s-%d" % (self._prefix, self._seq), session, speaker, text, deadline)
            self._turn = t
            self._bump()
        self._log("turn %s start session=%s speaker=%s chars=%d",
                  t.id, session, speaker, len(text))
        # Summarising happens outside the lock: the model can take seconds and
        # /state and /cancel must keep answering.
        summary, source = self._summarize(text)
        with self._cv:
            t.summary = summary
            self._bump()
        self._log("turn %s summary source=%s words=%d", t.id, source, len(summary.split()))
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
        """Deliver an answer to the open turn. Every answer becomes a bead:
        closed once delivered, left open when nobody was waiting."""
        with self._cv:
            t = self._turn
            if t is not None and (tid is None or t.id == tid) and t.outcome is None:
                t.reply = text
                t.outcome = "replied"
                self._bump()
                speaker, session = t.speaker, t.session
                delivered = True
            else:
                speaker, session = "you", "unclaimed"
                delivered = False
        bead = self._beads.create(speaker, session, text)
        if delivered:
            self._log("turn %s replied chars=%d bead=%s", t.id, len(text), bead or "none")
            self._beads.close(bead)
        else:
            self._log("reply with nobody waiting chars=%d bead=%s", len(text), bead or "none")
        return delivered

    def cancel(self, session=None):
        """Close the open turn (and any queued turns) of a session; with no
        session, close the open turn only."""
        hit = False
        with self._cv:
            t = self._turn
            if t is not None and t.outcome is None and (not session or t.session == session):
                t.outcome = "cancelled"
                hit = True
                self._log("turn %s cancelled", t.id)
            if session:
                for q in self._queue:
                    if q["session"] == session and not q["cancelled"]:
                        q["cancelled"] = True
                        hit = True
            if hit:
                self._bump()
        return hit

    def wait(self, turn, gone=lambda: False):
        """Block until the turn is answered, cancelled, timed out, or the
        caller hung up (gone() true). Frees the slot either way."""
        with self._cv:
            while turn.outcome is None:
                if gone():
                    turn.outcome = "cancelled"
                    break
                left = turn.deadline - self._clock()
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
            snap = {"rev": self._rev, "state": "idle", "turn": None,
                    "queued": len(self._queue)}
            if t is not None:
                snap["state"] = t.state
                snap["turn"] = {"id": t.id, "session": t.session,
                                "speaker": t.speaker, "summary": t.summary}
            return snap
