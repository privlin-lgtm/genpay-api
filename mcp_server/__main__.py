"""
Run the GenPay MCP server.

    python -m mcp_server                # stateless streamable HTTP on 127.0.0.1:8001/mcp
    python -m mcp_server --stdio        # stdio, for a local client that spawns the process
"""

import argparse
import ipaddress

import httpx2
import uvicorn

from mcp_server.client import GenPayClient
from mcp_server.config import load_config
from mcp_server.server import WriteAccess, build_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m mcp_server", description=__doc__)
    parser.add_argument("--stdio", action="store_true", help="serve over stdio instead of HTTP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback --host; the MCP endpoint has no auth of its own yet",
    )
    args = parser.parse_args()
    if not args.stdio and not _is_loopback(args.host) and not args.allow_remote:
        parser.error(
            f"--host {args.host} exposes the ledger to the network with no MCP-level auth; "
            "keep the default 127.0.0.1, or pass --allow-remote behind your own auth proxy."
        )

    config = load_config()
    http = httpx2.Client(base_url=config.api_url, timeout=config.timeout_seconds)
    writes = None
    if config.enable_writes:
        assert config.writer_api_key and config.token_secret  # load_config guarantees both
        writes = WriteAccess(
            client=GenPayClient(http, config.writer_api_key, key_env_var="GENPAY_MCP_WRITER_API_KEY"),
            token_secret=config.token_secret,
        )
    server = build_server(GenPayClient(http, config.api_key), writes)

    if args.stdio:
        server.run("stdio")
        return
    # Stateless: no session kept between requests, so any instance can serve any call.
    app = server.streamable_http_app(stateless_http=True, json_response=True, host=args.host)
    uvicorn.run(app, host=args.host, port=args.port)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


if __name__ == "__main__":
    main()
