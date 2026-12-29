from pydantic_settings import BaseSettings, SettingsConfigDict

from app.constants import INTERNAL_ADMIN_CLIENT_NAME, MCP_AGENT_CLIENT_NAME, MCP_AGENT_WRITER_CLIENT_NAME


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    env: str = "development"
    database_url: str = "sqlite:///./genpay.db"
    secret_key: str = "change-me"
    webhook_signing_secret: str = "change-me"
    internal_api_key: str = "change-me"
    # Key for the mcp-agent ApiClient. Must differ from internal_api_key: keys
    # are looked up by hash, so two clients can't share one.
    mcp_agent_api_key: str = "change-me-mcp"
    # Off by default. When off, the mcp-agent-writer client is not seeded (an
    # existing one is deactivated) and no MCP key can write anything. When on,
    # mcp-agent-writer (key MCP_AGENT_WRITER_API_KEY) may call exactly
    # POST /purchase and POST /purchases/{id}/refund, plus GETs.
    enable_mcp_writes: bool = False
    mcp_agent_writer_api_key: str = "change-me-mcp-writer"

    # Revenue split, in basis points (1% = 100 bps) so the default 70/20/10 split
    # is exact integer math with no floating-point representation error. Override
    # via env vars (ARCHIVE_SHARE_BPS etc.) to change the split without a deploy.
    archive_share_bps: int = 7000
    transcriptionist_share_bps: int = 2000
    platform_share_bps: int = 1000

    def api_keys_in_use(self) -> dict[str, tuple[str, str]]:
        """ApiClient name -> (setting name, key). The writer's key only counts while writes are on."""
        keys = {
            INTERNAL_ADMIN_CLIENT_NAME: ("internal_api_key", self.internal_api_key),
            MCP_AGENT_CLIENT_NAME: ("mcp_agent_api_key", self.mcp_agent_api_key),
        }
        if self.enable_mcp_writes:
            keys[MCP_AGENT_WRITER_CLIENT_NAME] = ("mcp_agent_writer_api_key", self.mcp_agent_writer_api_key)
        return keys


settings = Settings()

# The dev defaults above: public knowledge, so never protection for anything real.
PUBLIC_DEFAULT_SECRETS = frozenset(
    Settings.model_fields[name].default
    for name in (
        "secret_key",
        "webhook_signing_secret",
        "internal_api_key",
        "mcp_agent_api_key",
        "mcp_agent_writer_api_key",
    )
)
