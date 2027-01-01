"""Fixed, tool-free transport for the isolated maintenance coder.

Run with -I -S, an empty working directory and no inherited environment.
Only the trusted transport sees the API key. Model output is data.
"""

import http.client
import json
import sys


def complete(connection, request):
    key = request.pop("key")
    if not key.isascii() or not key.isprintable():
        raise ValueError("Invalid API key format.")
    body = json.dumps({**request, "tools": [], "store": False, "max_output_tokens": 4096})
    connection.request("POST", "/v1/responses", body, {
        "Content-Type": "application/json", "Authorization": "Bearer " + key,
    })
    response = connection.getresponse()
    if response.status != 200:
        raise ValueError(f"Coding service returned HTTP {response.status}. Check model access and quota.")
    payload = json.loads(response.read(256 * 1024))
    if payload["status"] != "completed":
        raise ValueError("Incomplete coding response.")
    messages = [item for item in payload["output"] if item["type"] != "reasoning"]
    message, = messages
    part, = message["content"]
    if message["type"] != "message" or part["type"] != "output_text":
        raise ValueError("Expected one text-only coding response.")
    return part["text"]


if __name__ == "__main__":
    try:
        text = complete(http.client.HTTPSConnection("api.openai.com", timeout=90), json.load(sys.stdin))
        print(json.dumps({"type": "agent_message", "text": text}))
    except ValueError as exc:
        sys.exit(str(exc)[:160])
    except Exception:
        sys.exit("Coding request failed. Check connectivity and API access.")
