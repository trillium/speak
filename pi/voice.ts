/**
 * Voice desk bridge for pi. Load with `pi -e /path/to/speak/pi/voice.ts`
 * (or copy it into ~/.pi/agent/extensions/). Off until /voice-on in a pane.
 *
 * When the agent settles, the last assistant reply goes to the desk's
 * POST /turn; the long-poll runs in the background so the pane stays usable.
 * A spoken answer arrives as a user message, as if typed. Typing in the pane
 * posts /cancel and drops the wait. The opt-in is saved in the session, so
 * /reload and --continue keep it; a new or forked session starts off.
 */
import http from "node:http";
import { basename } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export const DEFAULT_URL = "http://127.0.0.1:8765";

/**
 * Text of the newest assistant message in the current run, or "". The search
 * stops at the newest user message: a run that failed without text must not
 * resend the previous run's reply.
 */
export function lastAssistantText(entries: any[]): string {
	for (let i = entries.length - 1; i >= 0; i--) {
		const m = entries[i]?.type === "message" ? entries[i].message : null;
		if (m?.role === "user") return "";
		if (m?.role !== "assistant") continue;
		const c = m.content;
		const text = typeof c === "string"
			? c
			: (Array.isArray(c) ? c : []).filter((b: any) => b?.type === "text").map((b: any) => b.text).join("\n");
		// A tool-call-only message carries no words; keep looking back.
		if (text.trim()) return text.trim();
	}
	return "";
}

const CANCEL_TIMEOUT_MS = 2000;

export const ENTRY_TYPE = "voice-desk";

/**
 * The saved opt-in: the newest voice-desk marker on the branch that was written
 * by this session. A fork copies its parent's entries, so markers carry the
 * session id and a forked or new session starts off.
 */
export function savedOptIn(entries: any[], sessionId: string): boolean {
	for (let i = entries.length - 1; i >= 0; i--) {
		const e = entries[i];
		if (e?.type === "custom" && e.customType === ENTRY_TYPE && e.data?.session === sessionId) return e.data.on === true;
	}
	return false;
}

export default function (pi: ExtensionAPI, opts: { url?: string } = {}) {
	const base = () => (opts.url ?? process.env.VOICE_DESK_URL ?? DEFAULT_URL).replace(/\/+$/, "");
	let enabled = false;
	let pending: { abort: AbortController; session: string } | null = null;

	// node:http, not fetch: pi installs a global fetch dispatcher whose header
	// timeout is 5 minutes by default, but the desk sends no headers until the
	// turn ends and waits up to 30.
	const post = (path: string, body: object, signal?: AbortSignal, timeoutMs?: number) =>
		new Promise<{ status: number; json: any }>((resolve, reject) => {
			const payload = JSON.stringify(body);
			const req = http.request(base() + path, {
				method: "POST",
				headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) },
				signal,
			}, (res) => {
				let raw = "";
				res.setEncoding("utf8");
				res.on("data", (d) => (raw += d));
				res.on("end", () => {
					try { resolve({ status: res.statusCode ?? 0, json: JSON.parse(raw || "{}") }); } catch (e) { reject(e); }
				});
				res.on("error", reject);
			});
			if (timeoutMs) { // socket idle time; only /cancel sets it
				req.setTimeout(timeoutMs, () => req.destroy(new Error("desk timed out")));
			}
			req.on("error", reject);
			req.end(payload);
		});

	// Aborting the poll hangs up, which the desk reads as cancelled; /cancel
	// also clears the open window and any turns this session still has queued.
	async function cancelPending() {
		const p = pending;
		if (!p) return;
		pending = null;
		p.abort.abort();
		await post("/cancel", { session: p.session }, undefined, CANCEL_TIMEOUT_MS).catch(() => {});
	}

	async function wait(text: string, ctx: any) {
		const session = ctx.sessionManager.getSessionId();
		const mine = { abort: new AbortController(), session };
		pending = mine;
		try {
			const r = await post("/turn", {
				session,
				agent: "pi",
				speaker: basename(ctx.sessionManager.getCwd?.() ?? "") || "pi",
				cwd: ctx.sessionManager.getCwd?.(),
				text,
			}, mine.abort.signal);
			const out = r.json;
			if (pending !== mine) return;
			pending = null;
			if (r.status !== 200) throw new Error(out?.error ?? `desk answered ${r.status}`);
			if (out.status === "replied" && typeof out.text === "string" && out.text.trim()) {
				// Not idle means the pane moved on without the cancel being seen; queue behind it.
				pi.sendUserMessage(out.text, ctx.isIdle() ? undefined : { deliverAs: "followUp" });
			}
		} catch (e: any) {
			if (pending !== mine) return;
			pending = null;
			try { ctx.ui.notify(`voice desk: ${e?.message ?? e}`, "warning"); } catch {}
		}
	}

	pi.registerCommand("voice-on", {
		description: "Send each settled reply to the voice desk and take its spoken answer",
		handler: async (_args, ctx) => {
			enabled = true;
			pi.appendEntry(ENTRY_TYPE, { on: true, session: ctx.sessionManager.getSessionId() });
			ctx.ui.notify(`voice on (${base()})`, "info");
		},
	});
	pi.registerCommand("voice-off", {
		description: "Stop talking to the voice desk in this pane",
		handler: async (_args, ctx) => {
			enabled = false;
			pi.appendEntry(ENTRY_TYPE, { on: false, session: ctx.sessionManager.getSessionId() });
			await cancelPending();
			ctx.ui.notify("voice off", "info");
		},
	});

	// The marker lives in the session, so /reload and --continue keep the choice
	// while a new session starts off.
	// Headless modes (print, json, rpc) are not covered, so they never restore it.
	pi.on("session_start", async (_event, ctx) => {
		enabled = ctx.mode === "tui" && savedOptIn(ctx.sessionManager.getBranch(), ctx.sessionManager.getSessionId());
	});

	pi.on("agent_settled", async (event, ctx) => {
		if (!enabled || event.aborted) return;
		const text = lastAssistantText(ctx.sessionManager.getBranch());
		if (!text) return;
		await cancelPending(); // a newer reply replaces an unanswered one
		void wait(text, ctx);
	});

	pi.on("input", async (event) => {
		// Our own sendUserMessage arrives with source "extension"; only typing cancels.
		if (event.source !== "extension") await cancelPending();
		return { action: "continue" as const };
	});

	pi.on("session_shutdown", async () => {
		await cancelPending();
	});
}
