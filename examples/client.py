"""Minimal Python client for the private inference gateway.

Uses only httpx so it works without the OpenAI SDK.

Environment:
  GATEWAY_URL  default http://127.0.0.1:8080
  GATEWAY_KEY  required bearer key
  GATEWAY_MODEL default chat
  GATEWAY_EMBEDDINGS_MODEL default embeddings
"""

from __future__ import annotations

import json
import os
import sys

import httpx


def main() -> int:
    base_url = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080").rstrip("/")
    api_key = os.environ.get("GATEWAY_KEY")
    model = os.environ.get("GATEWAY_MODEL", "chat")
    embeddings_model = os.environ.get("GATEWAY_EMBEDDINGS_MODEL", "embeddings")
    if not api_key:
        print("GATEWAY_KEY is required", file=sys.stderr)
        return 2
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Hello from examples/client.py"}],
    }
    with httpx.Client(timeout=60.0) as client:
        response = client.post(f"{base_url}/v1/chat/completions", headers=headers, json=payload)
        response.raise_for_status()
        print("Non-streaming response:")
        print(json.dumps(response.json(), indent=2))

        print("\nStreaming response:")
        stream_payload = {**payload, "stream": True}
        with client.stream(
            "POST",
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json=stream_payload,
        ) as stream:
            stream.raise_for_status()
            for line in stream.iter_lines():
                if line.startswith("data: "):
                    data = line[6:]
                    if data == "[DONE]":
                        print("[DONE]")
                        break
                    print(data)

        print("\nEmbeddings response:")
        embeddings_payload = {
            "model": embeddings_model,
            "input": ["first document", "second document"],
        }
        embeddings_response = client.post(
            f"{base_url}/v1/embeddings", headers=headers, json=embeddings_payload
        )
        embeddings_response.raise_for_status()
        print(json.dumps(embeddings_response.json(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())