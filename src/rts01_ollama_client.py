"""Local-only HTTP bridge for the optional Ollama work provider."""

from __future__ import annotations

import http.client
import json
import re
import sys

_SCHEMA = {
    "type": "object",
    "properties": {
        "changes": {
            "type": "array",
            "minItems": 1,
            "maxItems": 16,
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["changes"],
    "additionalProperties": False,
}


def post(port: int, endpoint: str, payload: dict, limit: int) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=280)
    try:
        connection.request("POST", endpoint, json.dumps(payload).encode("utf-8"),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("request failed")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("response too large")
        parsed = json.loads(body)
        if not isinstance(parsed, dict):
            raise ValueError("invalid response")
        return parsed
    finally:
        connection.close()


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return 1
        request = json.loads(raw)
        model, port = request["model"], request["port"]
        if (not isinstance(model, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}", model)
                or "cloud" in model.lower() or type(port) is not int or not 1 <= port <= 65535):
            return 1
        metadata = post(port, "/api/show", {"model": model}, 4 * 1024 * 1024)
        if metadata.get("remote_model") or metadata.get("remote_host"):
            return 1
        prompt = (
            "Return a JSON object matching the provided schema. Edit only the supplied files. "
            "For each changed file return its complete UTF-8 content. Preserve unrelated code.\n"
            + request["goal"] + "\nFiles:\n" + json.dumps(request["files"], ensure_ascii=False)
        )
        response = post(port, "/api/generate", {
            "model": model, "prompt": prompt, "stream": False, "format": _SCHEMA,
            "options": {"temperature": 0, "num_ctx": 16384, "num_predict": 4096},
        }, 1024 * 1024)
        if response.get("done") is not True or not isinstance(response.get("response"), str):
            return 1
        sys.stdout.buffer.write(response["response"].encode("utf-8"))
        return 0
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, http.client.HTTPException):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
