import os
from dataclasses import dataclass

DEFAULT_API_URL = "http://127.0.0.1:8000"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class McpConfig:
    api_url: str
    api_key: str
    timeout_seconds: float = 10.0
    # Write tools (prepare/confirm purchase, refund). Off unless
    # GENPAY_MCP_ENABLE_WRITES is true; then both fields below are set.
    enable_writes: bool = False
    writer_api_key: str | None = None
    token_secret: str | None = None


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"", "0", "false", "no", "off"}


def load_config(env: dict[str, str] | None = None) -> McpConfig:
    """Read the server's settings from the environment, failing fast on a missing key."""
    source = os.environ if env is None else env
    api_key = source.get("GENPAY_MCP_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "GENPAY_MCP_API_KEY is not set: the MCP server needs the mcp-agent client's API key "
            "(MCP_AGENT_API_KEY on the API side; 'change-me-mcp' in dev)."
        )
    raw_timeout = source.get("GENPAY_MCP_TIMEOUT_SECONDS", "10")
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = 0.0
    if timeout <= 0:
        raise ConfigError(
            f"GENPAY_MCP_TIMEOUT_SECONDS must be a positive number of seconds, got {raw_timeout!r}."
        )

    raw_flag = source.get("GENPAY_MCP_ENABLE_WRITES", "").strip().lower()
    if raw_flag not in _TRUE | _FALSE:
        raise ConfigError(f"GENPAY_MCP_ENABLE_WRITES must be true or false, got {raw_flag!r}.")
    enable_writes = raw_flag in _TRUE
    writer_api_key = token_secret = None
    if enable_writes:
        writer_api_key = source.get("GENPAY_MCP_WRITER_API_KEY", "").strip()
        token_secret = source.get("GENPAY_MCP_TOKEN_SECRET", "").strip()
        if not writer_api_key:
            raise ConfigError(
                "GENPAY_MCP_ENABLE_WRITES is on but GENPAY_MCP_WRITER_API_KEY is not set: the write tools "
                "need the mcp-agent-writer client's key (MCP_AGENT_WRITER_API_KEY on the API side, with "
                "ENABLE_MCP_WRITES on there too)."
            )
        if writer_api_key == api_key:
            raise ConfigError("GENPAY_MCP_WRITER_API_KEY must differ from GENPAY_MCP_API_KEY.")
        if len(token_secret) < 32:
            raise ConfigError(
                "GENPAY_MCP_ENABLE_WRITES is on but GENPAY_MCP_TOKEN_SECRET is missing or shorter than "
                "32 characters: it signs the confirm tokens prepare_purchase hands out."
            )
    return McpConfig(
        api_url=source.get("GENPAY_API_URL", DEFAULT_API_URL).rstrip("/"),
        api_key=api_key,
        timeout_seconds=timeout,
        enable_writes=enable_writes,
        writer_api_key=writer_api_key,
        token_secret=token_secret,
    )
