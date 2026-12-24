#!/usr/bin/env python3
"""Create an isolated ShibaClaw configuration for the mock provider."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--mock-host", default="127.0.0.1")
    parser.add_argument("--mock-port", type=int, required=True)
    args = parser.parse_args()
    app = args.home / ".shibaclaw"
    app.mkdir(parents=True, exist_ok=True)
    config = {
        "agents": {
            "defaults": {
                "workspace": str(app / "workspace"),
                "model": "vllm/mock-model",
                "provider": "vllm",
                "maxTokens": 1024,
            }
        },
        "providers": {
            "vllm": {
                "apiBase": f"http://{args.mock_host}:{args.mock_port}/v1",
                "enabled": True,
            }
        },
    }
    (app / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
