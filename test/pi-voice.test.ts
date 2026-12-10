// Intent: the pi voice extension: on settle post the
// last reply to the desk and wait; an answer arrives as a user message; typing
// posts /cancel; opt-in per pane with /voice-on and /voice-off.
import { test } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import extension, { lastAssistantText, savedOptIn } from "../pi/voice.ts";

type Req = { path: string; body: any };

async function standInDesk() {
	const reqs: Req[] = [];
	let release: ((o: object) => void) | null = null;
	let onTurn: (() => void) | null = null;
	const server = http.createServer((req, res) => {
		let raw = "";
		req.on("data", (d) => (raw += d));
		req.on("end", () => {
			const body = JSON.parse(raw || "{}");
			reqs.push({ path: req.url!, body });
			const send = (o: object) => { res.writeHead(200, { "Content-Type": "application/json" }); res.end(JSON.stringify(o)); };
			if (req.url === "/turn") {
				release = send;
				res.on("close", () => { if (!res.writableEnded) release = null; });
				onTurn?.();
			} else send({ cancelled: 1 });
		});
	});
	await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
	const url = `http://127.0.0.1:${(server.address() as any).port}`;
	return {
		url, reqs,
		turnArrived: () => new Promise<void>((r) => (reqs.some((q) => q.path === "/turn") ? r() : (onTurn = r))),
		answer: (o: object) => release!(o),
		close: () => { server.closeAllConnections(); server.close(); },
	};
}

function harness(url: string, entries: any[], idle = true, mode = "tui") {
	const handlers: Record<string, Function> = {};
	const commands: Record<string, any> = {};
	const sent: any[] = [];
	const notes: string[] = [];
	const pi: any = {
		on: (e: string, h: Function) => (handlers[e] = h),
		registerCommand: (n: string, c: any) => (commands[n] = c),
		sendUserMessage: (t: string, o?: any) => sent.push({ t, o }),
		appendEntry: (customType: string, data: any) => entries.push({ type: "custom", customType, data }),
	};
	const ctx: any = {
		mode,
		isIdle: () => idle,
		ui: { notify: (m: string) => notes.push(m) },
		sessionManager: { getBranch: () => entries, getSessionId: () => "sess-1", getCwd: () => "/work/robots" },
	};
	extension(pi, { url });
	return {
		sent, notes,
		cmd: (n: string) => commands[n].handler("", ctx),
		settle: (aborted = false) => handlers.agent_settled({ type: "agent_settled", aborted }, ctx),
		input: (source: string) => handlers.input({ type: "input", text: "hi", source }, ctx),
		start: () => handlers.session_start({ type: "session_start", reason: "resume" }, ctx),
		shutdown: () => handlers.session_shutdown({}, ctx),
	};
}

const reply = (text: string) => [
	{ type: "message", message: { role: "user", content: "do it" } },
	{ type: "message", message: { role: "assistant", content: [{ type: "thinking", thinking: "x" }, { type: "text", text }] } },
];
const tick = () => new Promise((r) => setTimeout(r, 30));

test("lastAssistantText skips tool-call-only messages and joins text blocks", () => {
	const entries = [
		...reply("First part"),
		{ type: "message", message: { role: "assistant", content: [{ type: "toolCall", name: "bash" }] } },
		{ type: "message", message: { role: "toolResult", content: [{ type: "text", text: "ls output" }] } },
	];
	assert.equal(lastAssistantText(entries), "First part");
	assert.equal(lastAssistantText([{ type: "message", message: { role: "user", content: "q" } }]), "");
});

test("off by default: settling posts nothing", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."));
	await h.settle();
	await tick();
	assert.deepEqual(desk.reqs, []);
	desk.close();
});

test("on settle the reply is posted to /turn and the answer arrives as a user message", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("I finished the refactor."));
	await h.cmd("voice-on");
	await h.settle(); // returns at once: the long-poll is not awaited
	await desk.turnArrived();
	assert.deepEqual(desk.reqs[0], {
		path: "/turn",
		body: { session: "sess-1", agent: "pi", speaker: "robots", cwd: "/work/robots", text: "I finished the refactor." },
	});
	desk.answer({ status: "replied", text: "now add the tests" });
	await tick();
	assert.deepEqual(h.sent, [{ t: "now add the tests", o: undefined }]);
	desk.close();
});

for (const status of ["cancelled", "timeout"]) {
	test(`a ${status} answer sends nothing`, async () => {
		const desk = await standInDesk();
		const h = harness(desk.url, reply("Done."));
		await h.cmd("voice-on");
		await h.settle();
		await desk.turnArrived();
		desk.answer({ status, text: "must not be sent" });
		await tick();
		assert.deepEqual(h.sent, []);
		desk.close();
	});
}

test("typed input posts /cancel with the session", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."));
	await h.cmd("voice-on");
	await h.settle();
	await desk.turnArrived();
	await h.input("interactive");
	await tick();
	assert.deepEqual(desk.reqs.at(-1), { path: "/cancel", body: { session: "sess-1" } });
	desk.close();
});

test("the extension's own sendUserMessage (source extension) does not cancel", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."));
	await h.cmd("voice-on");
	await h.settle();
	await desk.turnArrived();
	await h.input("extension");
	await tick();
	assert.equal(desk.reqs.filter((q) => q.path === "/cancel").length, 0);
	desk.close();
});

test("/voice-off cancels the open wait and stops later posts", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."));
	await h.cmd("voice-on");
	await h.settle();
	await desk.turnArrived();
	await h.cmd("voice-off");
	await tick();
	assert.equal(desk.reqs.filter((q) => q.path === "/cancel").length, 1);
	const n = desk.reqs.length;
	await h.settle();
	await tick();
	assert.equal(desk.reqs.length, n);
	desk.close();
});

test("session shutdown posts /cancel for the open wait", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."));
	await h.cmd("voice-on");
	await h.settle();
	await desk.turnArrived();
	await h.shutdown();
	await tick();
	assert.deepEqual(desk.reqs.at(-1), { path: "/cancel", body: { session: "sess-1" } });
	desk.close();
});

test("a run that failed without text does not resend the previous run's reply", async () => {
	const desk = await standInDesk();
	const entries = [
		...reply("Old reply."),
		{ type: "message", message: { role: "user", content: "next" } },
		{ type: "message", message: { role: "assistant", content: [], stopReason: "error" } },
	];
	const h = harness(desk.url, entries);
	await h.cmd("voice-on");
	await h.settle();
	await tick();
	assert.deepEqual(desk.reqs, []);
	assert.equal(lastAssistantText(entries), "");
	desk.close();
});

test("typing never waits long on a desk that does not answer /cancel", async () => {
	const hung = http.createServer(() => {});
	await new Promise<void>((r) => hung.listen(0, "127.0.0.1", r));
	const h = harness(`http://127.0.0.1:${(hung.address() as any).port}`, reply("Done."));
	await h.cmd("voice-on");
	await h.settle(); // /turn hangs on this desk
	await tick();
	const t = Date.now();
	await h.input("interactive");
	assert.ok(Date.now() - t < 4000, "input handler waited on the desk");
	hung.closeAllConnections(); hung.close();
});

test("an aborted run (Escape) is not sent to the desk", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."));
	await h.cmd("voice-on");
	await h.settle(true);
	await tick();
	assert.deepEqual(desk.reqs, []);
	desk.close();
});

test("an answer that lands while the pane is busy is queued as a follow-up", async () => {
	const desk = await standInDesk();
	const h = harness(desk.url, reply("Done."), false);
	await h.cmd("voice-on");
	await h.settle();
	await desk.turnArrived();
	desk.answer({ status: "replied", text: "go on" });
	await tick();
	assert.deepEqual(h.sent, [{ t: "go on", o: { deliverAs: "followUp" } }]);
	desk.close();
});

test("an unreachable desk is reported once and does not throw", async () => {
	const h = harness("http://127.0.0.1:1", reply("Done."));
	await h.cmd("voice-on");
	await h.settle();
	await tick();
	assert.equal(h.notes.filter((n) => n.startsWith("voice desk:")).length, 1);
});

test("voice-on is kept in the session: a reload restores it, voice-off restores off", async () => {
	const desk = await standInDesk();
	const entries = reply("Done.");
	const first = harness(desk.url, entries);
	await first.cmd("voice-on");
	assert.equal(savedOptIn(entries, "sess-1"), true);
	// A reload builds a new extension instance over the same session entries.
	const reloaded = harness(desk.url, entries);
	await reloaded.start();
	await reloaded.settle();
	await desk.turnArrived();
	await reloaded.cmd("voice-off");
	assert.equal(savedOptIn(entries, "sess-1"), false);
	const again = harness(desk.url, entries);
	await again.start();
	const n = desk.reqs.length;
	await again.settle();
	await tick();
	assert.equal(desk.reqs.length, n);
	desk.close();
});

test("a forked session inherits the entries but not the opt-in", () => {
	const parent = [{ type: "custom", customType: "voice-desk", data: { on: true, session: "parent" } }];
	assert.equal(savedOptIn(parent, "parent"), true);
	assert.equal(savedOptIn(parent, "fork"), false);
});

test("a headless session_start does not restore a saved voice-on", async () => {
	const desk = await standInDesk();
	const entries = [...reply("Done."), { type: "custom", customType: "voice-desk", data: { on: true, session: "sess-1" } }];
	for (const mode of ["print", "json", "rpc"]) {
		const h = harness(desk.url, entries, true, mode);
		await h.start();
		await h.settle();
	}
	await tick();
	assert.deepEqual(desk.reqs, []);
	desk.close();
});
