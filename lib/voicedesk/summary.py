"""Turn an agent reply into a short spoken update with a configured model."""

import json
import os
import re
import subprocess
import urllib.request

_THINK = re.compile(r"<think>.*?</think>", re.S)
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def truncate_words(text, max_words):
    words = text.split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]) + "."


def _openai(text, cfg, post):
    s = cfg
    prompt = s["prompt"].format(max_words=s["max_words"])
    body = {
        "model": s["model"],
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": text},
        ],
        "max_tokens": 200,
        "temperature": 0.2,
        "stream": False,
    }
    body.update(s.get("extra_body") or {})
    headers = {"Content-Type": "application/json"}
    if s.get("api_key_env"):
        key = os.environ.get(s["api_key_env"], "")
        if key:
            headers["Authorization"] = "Bearer " + key
    url = s["base_url"].rstrip("/") + "/chat/completions"
    data = post(url, body, headers, s["timeout_s"])
    out = data["choices"][0]["message"]["content"]
    return _THINK.sub("", out).strip()


def _http_post(url, body, headers, timeout):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _haiku(text, cfg, _post):
    cmd = [os.path.join(ROOT, "bin", "summarize"),
           "--max-words", str(cfg["max_words"])]
    # model defaults to the local Qwen name; only a Claude model id is
    # meant for claude -p, otherwise bin/summarize's own default applies.
    if str(cfg.get("model", "")).startswith("claude"):
        cmd += ["--model", cfg["model"]]
    r = subprocess.run(cmd, input=text, capture_output=True, text=True,
                       timeout=cfg["timeout_s"] + 30)
    return r.stdout.strip()


def summarize(text, cfg, post=_http_post):
    """Return (spoken_text, source). Never raises: any failure of the
    configured model degrades to a word-truncated reply so a turn is not lost."""
    provider = cfg.get("provider", "openai")
    try:
        if provider == "openai":
            out = _openai(text, cfg, post)
        elif provider == "haiku":
            out = _haiku(text, cfg, post)
        elif provider == "whole":
            out = text.strip()
        else:
            raise ValueError("unknown summary provider " + str(provider))
        if out:
            return out, provider
    except Exception as e:  # reason only: the reply text must not reach logs
        return truncate_words(text, cfg["max_words"]), "fallback:" + type(e).__name__
    return truncate_words(text, cfg["max_words"]), "fallback:empty"
