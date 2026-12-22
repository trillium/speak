# speak

Local text-to-speech CLI powered by [Kokoro](https://github.com/hexgrad/kokoro) (with Piper as a fallback engine, and [Deepgram](https://developers.deepgram.com/docs/text-to-speech) cloud TTS as an optional alternate engine). A background daemon keeps the model loaded so subsequent calls are fast.

## Quick start

```bash
speak "Hello world"
echo "piped text" | speak
```

The daemon starts automatically on first use. It shuts down after 5 minutes of inactivity.

## Requirements

- **uv** (Python package runner)
- **ffmpeg** (`ffplay` command for audio output)
- **jq** (for hook scripts)
- Kokoro model files in `~/.local/share/speak/kokoro/`:
  - `kokoro-v1.0.onnx`
  - `voices-v1.0.bin`

## Options

| Flag | Description |
|------|-------------|
| `--engine ENGINE` | TTS engine: `kokoro` (default), `piper`, or `deepgram` (see [Engines](#engines)) |
| `--voice NAME` | Voice name (default: `af_heart` for kokoro, `en_US-ryan-high` for piper, `aura-2-thalia-en` for deepgram) |
| `--speed FLOAT` | Speech speed (default: `1.26`) |
| `--save FILE` | Save to WAV file instead of playing |
| `--voices` | List available voices |
| `--daemon` | Show daemon status / start it |
| `--stop` | Stop the daemon |
| `--enqueue` | Queue text and return immediately (non-blocking) |
| `--queue` | Show playback queue status |
| `--skip` | Skip the currently playing queued item |
| `--clear` | Clear all pending items in the queue |
| `--replay` | Replay the last queued item |
| `--stats` | Show daemon stats (uptime, cache, queue totals) |
| `--caller NAME` | Caller identity (plays a unique tone per caller) |

## Engines

| Engine | Where it runs | Default voice | Playback | Notes |
|--------|---------------|---------------|----------|-------|
| `kokoro` (default) | local, in the daemon | `af_heart` | daemon queue | |
| `piper` | local, one process per call | `en_US-ryan-high` | `ffplay` pipe | |
| `deepgram` | Deepgram cloud API | `aura-2-thalia-en` | daemon queue (same as kokoro) | needs an API key; sends your text to Deepgram |

Engine precedence: `--engine` flag, then the `SPEAK_ENGINE` env var, then
`"engine"` in the daemon settings file (`~/.local/share/speak/settings.json`),
then `kokoro`. Nothing sets the setting by default, so the default stays Kokoro.

### Deepgram engine

```bash
speak --engine deepgram "Hello from Deepgram"
speak --engine deepgram --voice aura-2-andromeda-en --speed 1.1 "Another voice"
speak --engine deepgram --save out.wav "Saved to a WAV file"
speak --engine deepgram --voices        # common voices (any aura-*/flux-* name works)
```

`--voice`, `--speed`, `--save`, `--caller` and the queue commands (`--skip`,
`--pause`, `--replay`, ...) work the same as with Kokoro. Playback goes through
the daemon's queue and audio stream; Deepgram voices bypass the Kokoro
per-caller voice pool.

**API key.** Not shipped or committed; configure one of:

1. `DEEPGRAM_API_KEY` in the environment, or
2. `DEEPGRAM_API_KEY=<key>` in `~/.config/deepgram-voice/env` (plain `KEY=VALUE`
   lines, `export` prefix and quotes optional; the file is parsed, not sourced).
   `chmod 600` it.

The environment variable wins. The daemon (launchd) does not inherit your shell
environment, so use the config file if you run the daemon under launchd. With
no key, `speak --engine deepgram ...` fails loudly (non-zero exit) instead of
staying silent. The key is only sent in the `Authorization: Token <key>` header
to `api.deepgram.com` and is never logged, echoed, or written to state/history.

**Request.** `POST https://api.deepgram.com/v1/speak?model=<voice>&encoding=linear16&sample_rate=24000&container=none&speed=<n>`
with body `{"text": "..."}`; raw 24 kHz PCM comes back and feeds the same
playback/save path as Kokoro. Voice names must match `^(aura|flux)(-[a-z0-9]+)+$`
and are validated before use. Long clauses are split to stay under Deepgram's
per-request character limit.

Optional configuration:

| Setting | Env var | Settings key (`settings.json`) | Default |
|---------|---------|-------------------------------|---------|
| API version (`v1`/`v2`) | `SPEAK_DEEPGRAM_API_VERSION` | `deepgram_api_version` | `v1` |
| Default voice | | `deepgram_voice` | `aura-2-thalia-en` |
| Stop sending `speed` | `DEEPGRAM_SPEED=off` | | send it (clamped 0.7–1.5) |

## Playback modes

### Queue (fire-and-forget) — the only mode

Every `speak` invocation enqueues and returns immediately; `--enqueue` is the
default (and accepted explicitly for compatibility). The daemon synthesizes and
plays items sequentially through a persistent audio stream. No overlap — items
play one at a time in FIFO order, with backpressure-based pacing for gapless
playback.

```bash
speak "First thing to say"              # enqueues and returns
speak --enqueue "Second thing to say"   # same; plays after the first
echo "summary of results" | speak
```

> The legacy synchronous `--stream` mode (blocking playback piped straight to
> `ffplay`) was retired. `--save` still writes a WAV directly, and the
> daemon-less `speak_kokoro_direct` fallback + the piper engine still use
> `ffplay`. (The Deepgram engine uses the daemon queue like Kokoro; its `--save`
> writes a WAV directly, and it has the same daemon-less `ffplay` fallback.)

Manage the queue:

```bash
speak --queue    # show what's playing and what's pending
speak --skip     # skip the current item, advance to next
speak --clear    # drop all pending items (current keeps playing)
speak --replay   # replay the last completed item
```

`--skip` + `--clear` together stops everything:

```bash
speak --clear && speak --skip
```

## Caller identification

When multiple agents or tools use speak, each caller gets a distinct audio identity:

```bash
speak --enqueue --caller myproject "Status update"
```

If `--caller` is not specified, it auto-detects from the git repo name (or falls back to the current directory basename). Set `SPEAK_CALLER=name` to override globally.

Each caller gets:
- **Unique tone** — 1-3 beeps from a pentatonic scale, derived from the caller name hash
- **Distinct voice** — configurable per-caller in the daemon's `CALLER_VOICES` dict
- **Volume normalization** — per-voice gain adjustment
- **Start/end tones** — caller tone plays before and after each message
- **Silence gaps** — 1-second gap between different callers, separator chime between same-caller items

Default voice assignments:

| Caller | Voice | Gain |
|--------|-------|------|
| `speak` | `af_heart` | 1.0 |
| `happy` | `am_adam` | 1.0 |
| `ops` | `af_nova` | 1.5 |

## Text processing pipeline

Two tools process text before it reaches the TTS engine:

### `bin/summarize`

Standalone LLM summarizer. Reads text from stdin, outputs a brief summary to stdout. Uses `claude -p` with Haiku by default. If text is already short enough, passes it through unchanged.

```bash
echo "long verbose text..." | summarize
echo "long verbose text..." | summarize --max-words 20
echo "long verbose text..." | summarize --model claude-haiku-4-5-20251001
```

Swap the LLM backend by editing this one file — no other tooling changes needed.

### `bin/speak-summarize`

Pronunciation fixes and phrase rewrites for TTS. Reads text from stdin, applies transforms from `config/rewrites.json`, writes to stdout. No LLM calls — pure text transformation.

```bash
echo "The API daemon handles async requests" | speak-summarize
# → "The eh pee eye day-mon handles eh-sink requests"
```

### `config/rewrites.json`

Two sections:

**`pronunciation`** — word-level substitutions to fix TTS mispronunciations:
```json
{
  "daemon": "day-mon",
  "API": "eh pee eye",
  "async": "eh-sink",
  "JSON": "jason",
  "startup": "start-up"
}
```

**`phrase_rewrites`** — strip AI filler phrases or map them to better alternatives:
```json
{
  "You're absolutely right": "",
  "I'd be happy to": "I'll",
  "Fantastic!": ""
}
```

## Claude Code hooks

Hook scripts in `.claude/hooks/` integrate with Claude Code lifecycle events. Configured in `~/.claude/settings.json`:

### Setup

The hooks are registered globally in `~/.claude/settings.json` under the `hooks` key. They fire asynchronously (never block Claude) on these events:

| Event | What it does |
|-------|-------------|
| **Stop** | Summarizes Claude's response with Haiku, applies pronunciation/phrase rewrites, speaks the summary |
| **Notification** | Speaks the notification message (permission prompts, idle alerts) with rewrites applied |
| **SubagentStop** | Summarizes subagent output and speaks it |

### Pipeline

```
Claude finishes → hook receives JSON on stdin
  → extract last_assistant_message
  → bin/summarize (LLM → 1-2 sentence summary)
  → bin/speak-summarize (pronunciation + phrase rewrites)
  → speak --enqueue --caller claude
```

### Testing hooks manually

```bash
echo '{"hook_event_name":"Stop","stop_hook_active":false,"last_assistant_message":"I refactored the auth module and added tests.","session_id":"test","cwd":"/tmp","permission_mode":"default","transcript_path":"/dev/null"}' | .claude/hooks/speak-hook.sh
```

### Notes

- Hooks are snapshotted at session startup — restart Claude Code after changing `settings.json`
- Stop hooks check `stop_hook_active` to prevent infinite loops
- All hooks run with `async: true` so they never block Claude

## Voice desk

`bin/voice-desk` is a small HTTP service that relays an agent's reply to a
spoken surface and carries the spoken answer back. The first surface is a
rudimentary live-voice progressive web app served by the desk itself (open the
desk's address on your phone, then Add to Home Screen, then tap Start). It
speaks with the browser's speech synthesis and listens with the browser's
speech recognition, or takes a typed reply.

```bash
bin/voice-desk                      # listens on 127.0.0.1 and this node's tailnet IPv4, port 8765
curl -s -X POST localhost:8765/turn -H 'Content-Type: application/json' \
  -d '{"session":"s1","speaker":"claude","text":"I finished the refactor."}'
# long-polls until you answer in the PWA: {"status":"replied","text":"..."}
```

| Route | Who | What |
|-------|-----|------|
| `POST /turn` `{session, agent, speaker, cwd, text, timeout?}` | agent hook | Queue behind any open turn, then summarize, speak (announced with the speaker's name), open a reply window, long-poll. Returns `{"status":"replied","text":...}`, `cancelled` or `timeout`. |
| `POST /cancel` `{session?}` | agent hook | Close the open window and drop that session's queued turns (they answer `cancelled`). |
| `GET /state[?since=REV&wait=SECONDS]` | anyone allowed | `idle`, `speaking` or `listening`, the open turn and `queued` (how many turns wait); with `since` it blocks until something changes. |
| `POST /spoken` `{turn}`, `POST /reply` `{text, turn?}` | PWA | Speech finished; the answer. A reply with nobody waiting is kept as an open bead. |

One turn runs at a time; later turns queue in arrival order. A hook that hangs up frees its place.

**Access.** Loopback is this machine. A tailnet peer is accepted only when
`tailscale whois` shows the same tailnet user as this node; everything else is
refused with 403, as are a foreign `Host` header and any request whose `Origin` is not the desk's own; a POST whose `Content-Type` is not exactly `application/json` gets 415. Listening is bound only to the
addresses in `listen`.

**Late Tailscale.** At login the desk can start before Tailscale is ready.
Loopback is served at once; the desk then asks Tailscale every
`tailnet_retry_s` seconds (5) until it has this node's owner and address,
reads the DNS name with them, and binds the tailnet address without a restart.
The log says once that it is waiting and once when the address is bound.

**Summary model (configuration).** `~/.config/voice-desk/config.json`
(`VOICE_DESK_CONFIG` overrides the path) is merged over the defaults in
`lib/voicedesk/config.py`. The default is a local Qwen3.5-4B behind an
OpenAI-style endpoint on this machine:

```json
{"summary": {"provider": "openai", "model": "qwen3.5-4b",
             "base_url": "http://127.0.0.1:8080/v1", "max_words": 40}}
```

Switch to another local model or any OpenAI-style endpoint by changing
`model`, `base_url` and (for a hosted one) `api_key_env`. The default
`extra_body` (`chat_template_kwargs`, which turns off Qwen thinking) is
replaced whole by whatever the file sets; use `"extra_body": {}` for an
endpoint that rejects unknown arguments. Use `"provider": "haiku"` for
`bin/summarize` (`model` is passed on only when it is a `claude-*` id), or
`"whole"` to speak the reply unchanged. Restart the desk after editing. If the model is unreachable the turn
still proceeds with the reply cut to `max_words`.

**Inbox beads.** Every answer becomes a bead with labels `voice-reply`,
`speaker:<agent>`, `session:<id>`, `zone:voice` and metadata
`{"zone":"voice"}`, holding the answer's text. It is written through the
inbox store's generated wrapper (`inbox.bd`, default `~/.local/bin/inbox`),
which loads the shared Dolt host settings and picks the store; set
`inbox.store` and `"bd": "bd"` to write to another beads database. The bead is
closed once the answer reaches the waiting session and left open when nobody
was waiting. A failing write never fails a turn. Reply text is never written to
the desk's log.

### pi extension

`pi/voice.ts` connects a pi pane to the desk. Load it with
`pi -e /path/to/speak/pi/voice.ts` (or copy it to `~/.pi/agent/extensions/`),
then type `/voice-on` in a pane; `/voice-off` turns it off. It is off in every
new session until then; the choice is saved in the session, so `/reload` and
`pi --continue` keep it until `/voice-off`. It needs the
interactive pi; headless modes are not covered.

When the agent settles, the extension posts its last reply to the desk's
`POST /turn` in the background, so the pane stays usable. A spoken answer is
injected with `pi.sendUserMessage`, so it arrives as if typed. Typing in the
pane, `/voice-off` or quitting posts `/cancel` and drops the wait. An aborted
run (Escape) is not sent. The desk address is `VOICE_DESK_URL` (default
`http://127.0.0.1:8765`); an unreachable desk shows one warning in the pane.

## Voices

Kokoro voice naming convention:

| Prefix | Meaning |
|--------|---------|
| `af_` | American female |
| `am_` | American male |
| `bf_` | British female |
| `bm_` | British male |

Some voices: `af_heart`, `af_sarah`, `af_bella`, `af_nova`, `af_sky`, `am_adam`, `am_michael`, `am_eric`, `am_liam`, `am_onyx`, `am_puck`.

```bash
speak --voice am_adam "Hello in a male voice"
speak --speed 1.3 "A bit faster"
speak --voices   # list all available voices
```

## Architecture

```
speak (bash)  →  speak-client (python)  →  speak-daemon (python, Unix socket)
                      │                          │
                      │ streams PCM              │ Kokoro model (loaded once)
                      ↓                          │ Two-tier audio cache
                 ffplay (pipe)                   │ PlaybackQueue (for --enqueue)
                                                 ↓
                                            ffplay (persistent, daemon-owned)
```

- **speak** — CLI entry point, parses flags, manages daemon lifecycle, auto-detects caller
- **speak-client** — connects to daemon over Unix socket (`/tmp/speak-$USER.sock`), sends JSON request, receives length-prefixed PCM chunks
- **speak-daemon** — loads Kokoro model once, serves TTS requests, manages audio cache and playback queue
- **summarize** — LLM summarizer (claude -p with Haiku), swappable backend
- **speak-summarize** — pronunciation and phrase rewrites from `config/rewrites.json`

### Audio cache

Two-tier disk cache in `/tmp/speak-cache-$USER/` (3-day TTL):

1. **Clause cache** — keyed by full clause text, highest quality
2. **Word cache** — keyed by per-word phonemes, enables fast assembly of novel clauses from previously-heard words. Background synthesis upgrades assembled results to clause cache.

### State events

The daemon publishes state to `/tmp/speak-$USER.state.json` on every change (enqueued, playing, item_done, skipped, cleared, idle). External tools (Talon, Hammerspoon, etc.) can watch this file.

```json
{"event": "playing", "playing": {"id": 2, "caller": "claude", "voice": "af_heart", "text": "..."}, "pending": 0, "queue": [], "timestamp": 1771632606.5}
```

### Daemon management

```bash
speak --daemon   # check status or start
speak --stop     # stop the daemon
```

The daemon auto-starts when you run `speak` and auto-stops after 5 minutes idle (unless the playback queue is active).

### Logging

The daemon logs to `/tmp/speak-$USER.sock.log`. Queued items produce per-clause timing data:

- **SYN** = full synthesis, **HIT** = cache hit, **ASM** = assembled from word cache
- **synth** = synthesis time (ms)
- **write** = time writing PCM to ffplay (high values mean backpressure — we're ahead of playback)
- **audio** = seconds of audio produced
- **speed** = speed value used

## Repo layout notes

A few directories in this repo are not part of the TTS system itself:

- **`witness/`** and **`mayor/rig/`** — embedded agent-workspace directories with
  their own `.claude` setups. Tooling scratch, not shipped code.
- **`refinery/`** — scratch space for the pronunciation-rewrites pipeline.
- **`launchd/`** — holds the daemon plist (`com.speak.daemon.plist`), which
  `bin/speak` installs to `~/Library/LaunchAgents` on first daemon start.
- **`bin/sleep`** — a local build artifact compiled from `bin/sleep.ts`
  (gitignored; rebuilt on demand).

## Socket protocol

Length-prefixed messages over Unix socket. Each message is `[4-byte big-endian length][payload]`. A zero-length message signals end of stream.

**Enqueue request:**
```json
{"enqueue": true, "text": "hello", "voice": "af_heart", "speed": 1.0, "caller": "myproject"}
```
Response: `{"ok": true, "position": 1}` (length-prefixed + zero terminator).

An optional `"engine": "deepgram"` field (with an `aura-*` `voice`) selects the Deepgram engine; absent means Kokoro. A bad engine/voice or a missing Deepgram API key is rejected at enqueue with `{"ok": false, "error": ...}`.

**Command request:**
```json
{"command": "queue_status"}
{"command": "skip"}
{"command": "clear"}
{"command": "replay"}
{"command": "stats"}
```
Response: JSON result (length-prefixed + zero terminator).

## Tests

```bash
python3 -m unittest discover -s test -v
node --test test/pi-voice.test.ts   # pi extension (Node 22.18, 23.6 or newer)
```

Covers the voice desk (`test/test_voicedesk.py`: queueing, gate, origin and
content-type checks, beads, summary configuration, late Tailscale start) and the Deepgram engine (voice/API-key/URL validation, request shape,
`--engine`/settings wiring in `bin/speak`, daemon render path) with the network
stubbed; no API key or live call is needed.
