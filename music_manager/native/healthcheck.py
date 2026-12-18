"""Container readiness probe; no Django initialization or database credentials needed."""
import json
import os
import sys
from urllib.request import ProxyHandler, build_opener


def main():
    try:
        port = int(os.environ.get("HTTP_PORT", "8095"))
        url = f"http://127.0.0.1:{port}/healthz/"
        opener = build_opener(ProxyHandler({}))
        with opener.open(url, timeout=4) as response:
            if response.status != 200 or json.load(response) != {"status": "ready"}:
                raise ValueError("Readiness endpoint did not return ready")
    except (OSError, ValueError) as exc:
        print(f"Music Manager readiness: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
