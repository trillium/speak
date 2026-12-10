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
from voicedesk.desk import Desk, Dropped  # noqa: E402
from voicedesk.gate import Gate  # noqa: E402

SECRET = "the quarterly figures are in the blue folder"


def until(cond, limit=5.0):
    """Poll cond; fail the test instead of hanging when it never holds."""
    end = time.time() + limit
    while not cond():
        if time.time() > end:
            raise AssertionError("condition not reached in %ss" % limit)
        time.sleep(0.02)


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
    def test_turns_queue_in_arrival_order(self):
        desk, _, _ = make_desk()
        first = desk.begin("s1", "claude", "one")
        got = []

        def second(name, text):
            t = desk.begin(name, name, text)
            got.append(t.speaker)
            desk.reply("r", t.id)
            desk.wait(t)

        th2 = threading.Thread(target=second, args=("pi", "two"))
        th2.start()
        time.sleep(0.2)
        th3 = threading.Thread(target=second, args=("codex", "three"))
        th3.start()
        time.sleep(0.2)
        self.assertEqual(desk.state()["queued"], 2)
        self.assertEqual(got, [])  # nothing speaks over the open turn
        desk.reply("done", first.id)
        desk.wait(first)
        th2.join(5)
        th3.join(5)
        self.assertEqual(got, ["pi", "codex"])

    def test_queued_turn_gives_up_on_timeout_hangup_and_cancel(self):
        desk, _, _ = make_desk()
        desk.begin("s1", "claude", "one")
        with self.assertRaises(Dropped) as c:
            desk.begin("s2", "pi", "two", timeout=0.05)
        self.assertEqual(c.exception.reason, "timeout")
        with self.assertRaises(Dropped) as c:
            desk.begin("s2", "pi", "two", gone=lambda: True)
        self.assertEqual(c.exception.reason, "cancelled")
        out = []

        def queued():
            try:
                desk.begin("s3", "pi", "x")
            except Dropped as d:
                out.append(d.reason)

        th = threading.Thread(target=queued)
        th.start()
        until(lambda: desk.state()["queued"] == 1)
        self.assertTrue(desk.cancel("s3"))
        th.join(5)
        self.assertEqual(out, ["cancelled"])
        self.assertEqual(desk.state()["queued"], 0)

    def test_turn_ids_differ_across_desk_restarts(self):
        a, _, _ = make_desk()
        b, _, _ = make_desk()
        self.assertNotEqual(a.begin("s", "c", "x").id, b.begin("s", "c", "x").id)

    def test_answer_becomes_bead_and_closes_when_delivered(self):
        desk, bd, _ = make_desk()
        t = desk.begin("sess-9", "claude", "agent says this")
        self.assertEqual(bd.calls, [])  # nothing written before the PWA can speak
        desk.spoken(t.id)
        threading.Timer(0.1, desk.reply, args=("go ahead", t.id)).start()
        self.assertEqual(desk.wait(t), ("replied", "go ahead"))
        time.sleep(0.3)
        self.assertEqual([c[0][1] for c in bd.calls], ["create", "close"])
        argv, kw = bd.calls[0]
        self.assertEqual(argv[argv.index("--description") + 1], "go ahead")
        labels = argv[argv.index("--labels") + 1].split(",")
        self.assertEqual(sorted(labels), sorted(
            ["voice-reply", "speaker:claude", "session:sess-9", "zone:voice"]))
        self.assertEqual(json.loads(argv[argv.index("--metadata") + 1]), {"zone": "voice"})
        self.assertEqual(kw["env"]["BEADS_DIR"], "/s/inbox/.beads")
        self.assertEqual(bd.calls[1][0][2], "speak-abc")
        self.assertEqual(desk.state()["state"], "idle")

    def test_reply_text_never_logged(self):
        desk, _, logs = make_desk()
        t = desk.begin("s1", "claude", SECRET)
        desk.reply(SECRET, t.id)
        desk.wait(t)
        desk.reply(SECRET)  # nobody waiting
        self.assertFalse([l for l in logs if "quarterly" in l or "blue folder" in l])
        self.assertTrue(logs)

    def test_bead_failure_does_not_fail_turn(self):
        desk, _, _ = make_desk(rc=1)
        t = desk.begin("s1", "claude", "hi")
        desk.reply("ok", t.id)
        self.assertEqual(desk.wait(t), ("replied", "ok"))

    def test_cancel_releases_waiter_and_writes_no_bead(self):
        desk, bd, _ = make_desk()
        t = desk.begin("s1", "claude", "hi")
        threading.Timer(0.1, desk.cancel, args=("s1",)).start()
        self.assertEqual(desk.wait(t)[0], "cancelled")
        self.assertEqual(bd.calls, [])

    def test_cancel_other_session_is_ignored(self):
        desk, _, _ = make_desk()
        desk.begin("s1", "claude", "hi")
        self.assertFalse(desk.cancel("s2"))

    def test_timeout_and_hangup_free_the_slot(self):
        desk, _, _ = make_desk()
        t = desk.begin("s1", "claude", "hi", timeout=0.05)
        self.assertEqual(desk.wait(t)[0], "timeout")
        t = desk.begin("s1", "claude", "hi")
        self.assertEqual(desk.wait(t, gone=lambda: True)[0], "cancelled")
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


class BeadStoreTests(unittest.TestCase):
    def test_default_writes_through_the_inbox_wrapper(self):
        cfg = config.load("/nonexistent.json")["inbox"]
        bd = FakeBd()
        BeadStore(cfg, run=bd).create("claude", "s", "text")
        argv, kw = bd.calls[0]
        self.assertEqual(argv[0], os.path.expanduser("~/.local/bin/inbox"))
        self.assertTrue(os.path.isabs(argv[0]))
        # The wrapper picks the store; the desk must not override it.
        self.assertEqual(kw["env"].get("BEADS_DIR"), os.environ.get("BEADS_DIR"))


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

    def test_config_can_clear_default_extra_body(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"summary": {"extra_body": {}}}, f)
        cfg = config.load(f.name)
        os.unlink(f.name)
        self.assertEqual(cfg["summary"]["extra_body"], {})
        seen = {}

        def post(url, body, headers, timeout):
            seen.update(body)
            return {"choices": [{"message": {"content": "ok"}}]}

        summary.summarize("t", cfg["summary"], post)
        self.assertNotIn("chat_template_kwargs", seen)

    def test_haiku_provider_ignores_a_non_claude_model_name(self):
        import unittest.mock as m
        for model, flagged in (("qwen3.5-4b", False), ("claude-haiku-4-5", True)):
            with m.patch.object(summary.subprocess, "run") as run:
                run.return_value.stdout = "sum"
                summary.summarize("t", dict(self.CFG, provider="haiku", model=model))
            cmd = run.call_args[0][0]
            self.assertEqual("--model" in cmd, flagged)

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
        until(lambda: self.req("GET", "/state")[1]["state"] == "speaking")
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

    def test_cancel_releases_waiting_turn(self):
        result = {}
        t = threading.Thread(target=lambda: result.update(
            r=self.req("POST", "/turn", {"session": "s1", "text": "one"})))
        t.start()
        until(lambda: self.req("GET", "/state")[1]["state"] != "idle")
        self.assertEqual(self.req("POST", "/cancel", {"session": "s1"})[1], {"cancelled": True})
        t.join(5)
        self.assertEqual(result["r"], (200, {"status": "cancelled"}))

    def test_cancelled_queued_turn_answers_cancelled(self):
        first = threading.Thread(target=lambda: self.req("POST", "/turn", {"session": "a", "text": "t"}))
        first.start()
        until(lambda: self.req("GET", "/state")[1]["state"] != "idle")
        out = {}
        q = threading.Thread(target=lambda: out.update(
            r=self.req("POST", "/turn", {"session": "b", "text": "t"})))
        q.start()
        until(lambda: self.req("GET", "/state")[1]["queued"] == 1)
        self.req("POST", "/cancel", {"session": "b"})
        q.join(5)
        self.assertEqual(out["r"], (200, {"status": "cancelled"}))
        self.req("POST", "/cancel", {"session": "a"})
        first.join(5)

    def test_second_agent_is_queued_then_spoken_after_first(self):
        results = {}

        def post(name):
            results[name] = self.req("POST", "/turn", {"session": name, "speaker": name, "text": "t"})

        a = threading.Thread(target=post, args=("a",))
        a.start()
        until(lambda: self.req("GET", "/state")[1]["state"] != "idle")
        b = threading.Thread(target=post, args=("b",))
        b.start()
        until(lambda: self.req("GET", "/state")[1]["queued"] == 1)
        st = self.req("GET", "/state")[1]
        self.assertEqual(st["turn"]["speaker"], "a")
        self.req("POST", "/reply", {"text": "to a"})
        a.join(5)
        until(lambda: (self.req("GET", "/state")[1]["turn"] or {}).get("speaker") == "b")
        self.req("POST", "/reply", {"text": "to b"})
        b.join(5)
        self.assertEqual(results["a"][1]["text"], "to a")
        self.assertEqual(results["b"][1]["text"], "to b")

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
        # Preflight-free cross-site form post that merely mentions JSON.
        self.assertEqual(self.req("POST", "/reply", {"text": "x"},
                                  ctype="text/plain; x=application/json")[0], 415)
        self.assertEqual(self.desk.state()["state"], "idle")

    def test_cross_origin_refused_same_origin_allowed(self):
        def with_origin(origin):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", "/state", headers={"Origin": origin})
            return c.getresponse().status

        self.assertEqual(with_origin("https://evil.example.com"), 403)
        self.assertEqual(with_origin("http://127.0.0.1:%d" % self.port), 200)

    def test_serves_installable_pwa(self):
        code, html = self.req("GET", "/")
        self.assertEqual(code, 200)
        code, man = self.req("GET", "/manifest.webmanifest", ctype="x")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(man)["display"], "standalone")
        self.assertTrue(self.req("GET", "/icon.png")[1].startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
