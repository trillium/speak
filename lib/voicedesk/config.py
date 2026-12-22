"""Desk configuration. One JSON file, deep-merged over DEFAULTS.

The summary model is configuration, not code: switching from the local
Qwen3.5-4B to another local model, any OpenAI-style endpoint or Haiku is an
edit to the "summary" block and a restart.
"""

import copy
import json
import os
import pathlib

CONFIG_PATH = pathlib.Path(os.environ.get(
    "VOICE_DESK_CONFIG",
    os.path.expanduser("~/.config/voice-desk/config.json"),
))

DEFAULTS = {
    # Loopback is the local machine; "tailscale" is this node's tailnet
    # address, bound once Tailscale is ready. Nothing else is ever bound.
    "listen": ["127.0.0.1", "tailscale"],
    "port": 8765,
    "tailnet_retry_s": 5,
    "turn_timeout_s": 1800,
    "max_body_bytes": 262144,
    "summary": {
        # "openai": any OpenAI-style /chat/completions endpoint (local servers
        # such as mlx_lm.server, llama.cpp or ollama's /v1).
        # "haiku": bin/summarize (claude -p). "whole": speak the reply as is.
        "provider": "openai",
        "model": "qwen3.5-4b",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key_env": "",
        "max_words": 40,
        "timeout_s": 20,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        "prompt": (
            "Rewrite the assistant reply below as a spoken update of at most "
            "{max_words} words, in plain sentences, past tense, concrete about "
            "what was done and what is being asked. No markdown, no file "
            "paths, hashes or code. Output only the spoken text."
        ),
    },
    # Where every reply becomes a bead. Zone "voice" keeps parlay's pi-inbox
    # worker, which claims zoneless inbox items, from acting on a reply.
    "inbox": {
        "enabled": True,
        # The store's generated wrapper (absolute: launchd's PATH lacks
        # ~/.local/bin) chooses the store. Set "store" and "bd": "bd" to
        # write to another beads database instead.
        "store": None,
        "zone": "voice",
        "bd": "~/.local/bin/inbox",
    },
}


def _merge(base, over):
    for k, v in over.items():
        # extra_body is replaced whole so a file can clear the default with {}.
        if isinstance(v, dict) and isinstance(base.get(k), dict) and k != "extra_body":
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path=None):
    """Defaults overlaid with the file at path. A missing file is fine; a
    corrupt one raises, so a typo is not silently ignored."""
    cfg = copy.deepcopy(DEFAULTS)
    p = pathlib.Path(path) if path else CONFIG_PATH
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return cfg
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{p}: top level must be an object")
    return _merge(cfg, data)
