
#!/usr/bin/env python3

"""
Interactive Ollama chat through ollama-mcp-bridge.

All configured MCP tools are available to the model.
The bridge handles tool execution and feeds the results
back to Ollama automatically.

Usage:
    pip install httpx

    python mcp_chat.py

    python mcp_chat.py --model gemma4:e4b

    python mcp_chat.py --think

    python mcp_chat.py --media receipt.jpg

    python mcp_chat.py --media voice.wav
"""

import argparse
import base64
import os
import sys

import httpx


def parse_args():
    parser = argparse.ArgumentParser(
        description="Interactive chat with Ollama and MCP tools"
    )

    parser.add_argument(
        "--url",
        default=os.getenv("MCP_BRIDGE_URL", "http://ollama-mcp-bridge:11434"),
        help="MCP bridge URL",
    )

    parser.add_argument(
        "--model",
        default=os.getenv("MODEL", "gemma4:e4b"),
        help="Ollama model",
    )

    parser.add_argument(
        "--num-ctx",
        type=int,
        default=8192,
        help="Context window size",
    )

    parser.add_argument(
        "--temperature",
        type=float,
        default=0.1,
        help="Model temperature",
    )

    parser.add_argument(
        "--think",
        action="store_true",
        help="Enable model thinking",
    )

    parser.add_argument(
        "--media",
        action="append",
        default=[],
        metavar="FILE",
        help="Attach an image or audio file (can be repeated)",
    )

    return parser.parse_args()


def encode_media(paths):
    images = []

    for path in paths:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Media file not found: {path}")

        with open(path, "rb") as f:
            images.append(base64.b64encode(f.read()).decode("utf-8"))

    return images


def main():
    args = parse_args()

    print(f"Bridge: {args.url}")
    print(f"Model:  {args.model}")
    print("Checking bridge...")

    try:
        with httpx.Client(timeout=600.0) as client:
            health = client.get(f"{args.url.rstrip('/')}/health")
            health.raise_for_status()
            print("Bridge is reachable.")

            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a helpful assistant. "
                        "You can use the available MCP tools when useful. "
                        "Use tools when they help answer the user's question. "
                        "Explain what you did and summarize the results."
                    ),
                }
            ]

            print("\nInteractive chat started.")
            print("Commands: /exit, /quit, /clear")
            print("Type your message and press Enter.\n")

            while True:
                try:
                    prompt = input("You: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nGoodbye.")
                    break

                if not prompt:
                    continue

                if prompt.lower() in ("/exit", "/quit"):
                    print("Goodbye.")
                    break

                if prompt.lower() == "/clear":
                    messages = messages[:1]
                    print("Conversation cleared.\n")
                    continue

                user_message = {
                    "role": "user",
                    "content": prompt,
                }

                # Attach optional image/audio files to this message.
                if args.media:
                    try:
                        user_message["images"] = encode_media(args.media)
                    except OSError as exc:
                        print(f"Media error: {exc}")
                        continue

                messages.append(user_message)

                payload = {
                    "model": args.model,
                    "messages": messages,
                    "think": args.think,
                    "stream": False,
                    "keep_alive": "30m",
                    "options": {
                        "temperature": args.temperature,
                        "num_ctx": args.num_ctx,
                    },
                }

                # Only attach media to the first message.
                # Subsequent turns are ordinary text chat.
                args.media = []

                try:
                    response = client.post(
                        f"{args.url.rstrip('/')}/api/chat",
                        json=payload,
                    )
                    response.raise_for_status()

                    result = response.json()
                    assistant_message = result.get("message", {})
                    answer = assistant_message.get("content", "")

                    messages.append(assistant_message)

                    print("\nAssistant:")
                    print(answer or "(No text response)")

                    if result.get("done_reason"):
                        print(f"\n[done_reason: {result['done_reason']}]")

                    print()

                except httpx.HTTPStatusError as exc:
                    messages.pop()
                    print(
                        f"\nHTTP error {exc.response.status_code}: "
                        f"{exc.response.text}\n"
                    )

                except httpx.RequestError as exc:
                    messages.pop()
                    print(f"\nConnection error: {exc}\n")

    except httpx.RequestError as exc:
        print(f"Cannot connect to bridge: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
