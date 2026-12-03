"""OpenAI-compatible client for the ASU endpoint. Settings come from .env:

    ASU_LLM_BASE_URL   e.g. https://.../v1
    ASU_LLM_API_KEY
    ASU_LLM_MODEL
"""

import json
import os
import re
import time

from dotenv import load_dotenv

from . import REPO

load_dotenv(REPO / ".env")

_client = None
_json_mode = True


def available():
    return all(os.getenv(k) for k in ("ASU_LLM_BASE_URL", "ASU_LLM_API_KEY", "ASU_LLM_MODEL"))


def _get_client():
    global _client
    if _client is None:
        from openai import OpenAI

        _client = OpenAI(base_url=os.environ["ASU_LLM_BASE_URL"], api_key=os.environ["ASU_LLM_API_KEY"],
                         timeout=600, max_retries=1)
    return _client


def _extract_json(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fenced:
        text = fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def chat_json(system, user, retries=3, reasoning_effort=None):
    """Send one request and return the parsed JSON object from the reply."""
    global _json_mode
    last_error = None
    for attempt in range(retries):
        kwargs = dict(
            model=os.environ["ASU_LLM_MODEL"],
            temperature=0,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        if _json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            reply = _get_client().chat.completions.create(**kwargs)
            return _extract_json(reply.choices[0].message.content)
        except Exception as err:  # noqa: BLE001 - endpoint errors vary by gateway
            last_error = err
            # Not every gateway accepts response_format; retry without it.
            if _json_mode and "response_format" in str(err):
                _json_mode = False
                continue
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"LLM request failed after {retries} attempts: {last_error}")


def batches(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]
