"""Voice desk tests. Intents come from the captain's brief for the desk:
one turn at a time, POST /turn long-poll answered from the PWA, every reply an
inbox bead in zone voice, reply text never logged, summary model is config,
tailnet-only same-user gate. No network beyond loopback; bd and the model are
stubbed.

Run:  python3 -m unittest discover -s test -v
"""

import http.client
import json
import os
import pathlib
import sys
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from voicedesk import config, server, summary  # noqa: E402
from voicedesk.beads import BeadStore  # noqa: E402
from voicedesk.desk import Busy, Desk  # noqa: E402
from voicedesk.gate import Gate  # noqa: E402

SECRET = "the quarterly figures are in the blue folder"


class Proc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout = rc, out


class FakeBd:
    def __init__(self, rc=0):
        self.calls, self.rc = [], rc

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return Proc(self.rc, "speak-abc\n" if argv[1] == "create" else "")


BEAD_CFG = {"enabled": True, "store": "/s/inbox/.beads", "zone": "voice", "bd": "bd"}


def make_desk(rc=0, summarize=None):
    logs = []
    bd = FakeBd(rc)
    log = lambda fmt, *a: logs.append(fmt % a if a else fmt)
    desk = Desk(summarize or (lambda t: ("short", "stub")),
                BeadStore(BEAD_CFG, run=bd, log=log), log)
    return desk, bd, logs


class DeskTests(unittest.TestCase):
    def test_one_turn_at_a_time(self):
        desk, _, _ = make_desk()
        desk.begin("s1", "claude", "hello")
        with self.assertRaises(Busy):
            desk.begin("s2", "pi", "other")

    def test_reply_reaches_waiting_poll_and_closes_bead(self):
        desk, bd, _ = make_desk()
        t = desk.begin("s1", "claude", "hello")
        desk.spoken(t.id)
        threading.Timer(0.1, desk.reply, args=("go ahead", t.id)).start()
        self.assertEqual(desk.wait(t, 5), ("replied", "go ahead"))
        verbs = [c[0][1] for c in bd.calls]
        self.assertEqual(verbs, ["create", "close"])
        self.assertEqual(bd.calls[1][0][2], "speak-abc")
        self.assertEqual(desk.state()["state"], "idle")

    def test_bead_is_zone_voice_and_labelled(self):
        desk, bd, _ = make_desk()
        desk.begin("sess-9", "claude", "hello")
        argv, kw = bd.calls[0]
        labels = argv[argv.index("--labels") + 1].split(",")
        self.assertEqual(sorted(labels), sorted(
            ["voice-reply", "speaker:claude", "session:sess-9", "zone:voice"]))
        self.assertEqual(json.loads(argv[argv.index("--metadata") + 1]), {"zone": "voice"})
        self.assertEqual(kw["env"]["BEADS_DIR"], "/s/inbox/.beads")

    def test_reply_text_never_logged(self):
        desk, _, logs = make_desk()
        t = desk.begin("s1", "claude", SECRET)
        desk.reply(SECRET, t.id)
        desk.wait(t, 1)
        desk.reply(SECRET)  # nobody waiting
        self.assertFalse([l for l in logs if "quarterly" in l or "blue folder" in l])
        self.assertTrue(logs)

    def test_bead_failure_does_not_fail_turn(self):
        desk, _, _ = make_desk(rc=1)
        t = desk.begin("s1", "claude", "hi")
        desk.reply("ok", t.id)
        self.assertEqual(desk.wait(t, 1), ("replied", "ok"))

    def test_cancel_releases_waiter_and_leaves_bead_open(self):
        desk, bd, _ = make_desk()
        t = desk.begin("s1", "claude", "hi")
        threading.Timer(0.1, desk.cancel, args=("s1",)).start()
        self.assertEqual(desk.wait(t, 5)[0], "cancelled")
        self.assertEqual([c[0][1] for c in bd.calls], ["create"])

    def test_cancel_other_session_is_ignored(self):
        desk, _, _ = make_desk()
        desk.begin("s1", "claude", "hi")
        self.assertFalse(desk.cancel("s2"))

    def test_timeout_and_hangup_free_the_slot(self):
        desk, _, _ = make_desk()
        t = desk.begin("s1", "claude", "hi")
        self.assertEqual(desk.wait(t, 0.05)[0], "timeout")
        t = desk.begin("s1", "claude", "hi")
        self.assertEqual(desk.wait(t, 5, gone=lambda: True)[0], "cancelled")
        desk.begin("s1", "claude", "again")  # slot is free

    def test_reply_with_nobody_waiting_keeps_open_bead(self):
        desk, bd, _ = make_desk()
        self.assertFalse(desk.reply("typed while idle"))
        self.assertEqual([c[0][1] for c in bd.calls], ["create"])

    def test_state_progresses_speaking_listening_idle(self):
        desk, _, _ = make_desk()
        self.assertEqual(desk.state()["state"], "idle")
        t = desk.begin("s1", "claude", "hi")
        self.assertEqual(desk.state()["state"], "speaking")
        self.assertEqual(desk.state()["turn"]["summary"], "short")
        desk.spoken(t.id)
        self.assertEqual(desk.state()["state"], "listening")


class SummaryTests(unittest.TestCase):
    CFG = dict(config.DEFAULTS["summary"])

    def test_model_and_endpoint_come_from_config(self):
        seen = {}

        def post(url, body, headers, timeout):
            seen.update(url=url, model=body["model"], think=body["chat_template_kwargs"])
            return {"choices": [{"message": {"content": "<think>x</think> Done."}}]}

        cfg = dict(self.CFG, model="other-9b", base_url="http://h:1/v1/")
        self.assertEqual(summary.summarize("long text", cfg, post), ("Done.", "openai"))
        self.assertEqual(seen["url"], "http://h:1/v1/chat/completions")
        self.assertEqual(seen["model"], "other-9b")
        self.assertEqual(seen["think"], {"enable_thinking": False})

    def test_default_is_local_qwen(self):
        self.assertEqual(config.DEFAULTS["summary"]["model"], "qwen3.5-4b")
        self.assertTrue(config.DEFAULTS["summary"]["base_url"].startswith("http://127.0.0.1"))

    def test_dead_endpoint_falls_back_to_truncated_reply(self):
        def post(*a):
            raise OSError("refused")

        text = " ".join("w%d" % i for i in range(100))
        out, src = summary.summarize(text, dict(self.CFG, max_words=5), post)
        self.assertEqual(out, "w0 w1 w2 w3 w4.")
        self.assertTrue(src.startswith("fallback"))

    def test_config_file_overrides_summary_model(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"summary": {"model": "m2"}}, f)
        cfg = config.load(f.name)
        os.unlink(f.name)
        self.assertEqual(cfg["summary"]["model"], "m2")
        self.assertEqual(cfg["summary"]["provider"], "openai")


class GateTests(unittest.TestCase):
    def test_loopback_and_same_user_tailnet_only(self):
        owners = {"100.64.0.5": 7, "100.64.0.6": 8}
        g = Gate(owner_of=owners.__getitem__, self_user=7)
        self.assertTrue(g.allows("127.0.0.1"))
        self.assertTrue(g.allows("100.64.0.5"))
        self.assertFalse(g.allows("100.64.0.6"))   # other user's device
        # Even if whois claimed our user, a non-tailnet address is refused.
        anyone = Gate(owner_of=lambda ip: 7, self_user=7)
        self.assertFalse(anyone.allows("192.168.1.9"))
        self.assertFalse(anyone.allows("8.8.8.8"))

    def test_unknown_owner_is_refused(self):
        def boom(ip):
            raise RuntimeError("whois failed")

        self.assertFalse(Gate(owner_of=boom, self_user=7).allows("100.64.0.5"))
        self.assertFalse(Gate(owner_of=lambda ip: 7, self_user=None).allows("100.64.0.5"))


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        log = lambda fmt, *a: self.logs.append(fmt % a if a else fmt)
        self.bd = FakeBd()
        self.desk = Desk(lambda t: ("A short update.", "stub"),
                         BeadStore(BEAD_CFG, run=self.bd, log=log), log)
        cfg = dict(config.DEFAULTS, port=0)
        self.allow = True
        gate = type("G", (), {"allows": lambda s, ip: self.allow})()
        handler = server.make_handler(self.desk, gate, cfg, log)
        self.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()

    def req(self, method, path, body=None, ctype="application/json", host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": ctype}
        if host:
            h["Host"] = host
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        raw = r.read()
        return r.status, (json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw)

    def test_scripted_turn_spoken_then_pwa_reply_returns_to_longpoll(self):
        result = {}
        t = threading.Thread(target=lambda: result.update(
            r=self.req("POST", "/turn", {"session": "s1", "speaker": "claude", "text": SECRET})))
        t.start()
        deadline = time.time() + 5
        while self.req("GET", "/state")[1]["state"] != "speaking" and time.time() < deadline:
            time.sleep(0.02)
        st = self.req("GET", "/state")[1]
        self.assertEqual((st["state"], st["turn"]["summary"]), ("speaking", "A short update."))
        self.assertEqual(self.req("POST", "/spoken", {"turn": st["turn"]["id"]})[1], {"ok": True})
        self.assertEqual(self.req("GET", "/state")[1]["state"], "listening")
        self.assertEqual(self.req("POST", "/reply", {"text": "yes please", "turn": st["turn"]["id"]})[1],
                         {"delivered": True})
        t.join(5)
        self.assertEqual(result["r"], (200, {"status": "replied", "text": "yes please"}))
        self.assertEqual(self.req("GET", "/state")[1]["state"], "idle")
        self.assertEqual([c[0][1] for c in self.bd.calls], ["create", "close"])

    def test_second_turn_gets_409_and_cancel_releases_first(self):
        result = {}
        t = threading.Thread(target=lambda: result.update(
            r=self.req("POST", "/turn", {"session": "s1", "text": "one"})))
        t.start()
        while self.req("GET", "/state")[1]["state"] == "idle":
            time.sleep(0.02)
        self.assertEqual(self.req("POST", "/turn", {"session": "s2", "text": "two"}), (409, {"error": "busy"}))
        self.assertEqual(self.req("POST", "/cancel", {"session": "s1"})[1], {"cancelled": True})
        t.join(5)
        self.assertEqual(result["r"], (200, {"status": "cancelled"}))

    def test_state_longpoll_wakes_on_change(self):
        rev = self.req("GET", "/state")[1]["rev"]
        threading.Timer(0.2, self.desk.begin, args=("s", "c", "x")).start()
        t0 = time.time()
        st = self.req("GET", "/state?since=%d&wait=10" % rev)[1]
        self.assertGreater(st["rev"], rev)
        self.assertLess(time.time() - t0, 5)

    def test_refused_peer_gets_403(self):
        self.allow = False
        self.assertEqual(self.req("GET", "/state")[0], 403)
        self.assertEqual(self.req("POST", "/turn", {"text": "x"})[0], 403)
        self.assertEqual(self.desk.state()["state"], "idle")

    def test_foreign_host_header_and_form_posts_refused(self):
        self.assertEqual(self.req("GET", "/state", host="evil.example.com")[0], 403)
        self.assertEqual(self.req("POST", "/turn", {"text": "x"}, ctype="text/plain")[0], 415)

    def test_serves_installable_pwa(self):
        code, html = self.req("GET", "/")
        self.assertEqual(code, 200)
        code, man = self.req("GET", "/manifest.webmanifest", ctype="x")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(man)["display"], "standalone")
        self.assertTrue(self.req("GET", "/icon.png")[1].startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
