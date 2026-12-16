"""Small newline-delimited MCP stdio adapter. The controller owns every tool and permission."""

import json
import socket
import sys
from typing import Any


def forward(path: str, request: dict[str, Any]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(35)
        sock.connect(path)
        sock.sendall(json.dumps(request).encode() + b"\n")
        return dict(json.loads(sock.makefile("rb").readline(2**21)))


def main(path: str) -> None:
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        method = request.get("method")
        if method == "initialize":
            response["result"] = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-swarm", "version": "1.0"},
            }
        elif method == "ping":
            response["result"] = {}
        elif method in ("tools/list", "tools/call"):
            response["result"] = forward(path, request)
        else:
            response["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
