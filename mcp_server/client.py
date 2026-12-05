from typing import Any

import httpx2
from mcp.server.mcpserver.exceptions import ToolError

API_KEY_HEADER = "X-API-Key"


# Status -> (message prefix, fallback when the API sent no detail).
_PREFIXED_ERRORS = {
    400: ("GenPay refused the request", "bad request"),
    403: ("GenPay refused this request", "forbidden"),
    422: ("GenPay rejected the request", "invalid input"),
}


class StillProcessing(ToolError):
    """The API answered 409: a request with this Idempotency-Key is in flight."""


class GenPayClient:
    """
    Sends requests to the GenPay API and turns failures into ToolErrors whose
    text the model can act on. ToolError is the only exception type whose
    message the MCP SDK passes to the model; anything else shows up as a bare
    "Error executing tool". The API key never appears in an error.

    Takes an injected httpx2.Client: a real one pointed at GENPAY_API_URL in
    production, FastAPI's TestClient (an httpx2.Client) in tests. The read
    tools use one built with the mcp-agent key; the write tools, when enabled,
    use a second one built with the mcp-agent-writer key.
    """

    def __init__(self, http: httpx2.Client, api_key: str, key_env_var: str = "GENPAY_MCP_API_KEY") -> None:
        self._http = http
        self._api_key = api_key
        self._key_env_var = key_env_var

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        return self._send("GET", path, params=clean)

    def post(self, path: str, json: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
        return self._send("POST", path, json=json, headers=headers)

    def _send(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        try:
            response = self._http.request(
                method,
                path,
                params=params,
                json=json,
                headers={**(headers or {}), API_KEY_HEADER: self._api_key},
            )
        except httpx2.TimeoutException as exc:
            raise ToolError("GenPay API timed out; try again shortly.") from exc
        except httpx2.TransportError as exc:
            raise ToolError(
                "Could not reach the GenPay API; check GENPAY_API_URL and that the API is running."
            ) from exc

        status = response.status_code
        if status == 401:
            raise ToolError(f"GenPay rejected the MCP server's API key; check {self._key_env_var}.")
        if status == 404:
            raise ToolError(_detail(response) or "Not found")
        if status == 409:
            raise StillProcessing(_detail(response) or "Conflict")
        if status in _PREFIXED_ERRORS:
            prefix, fallback = _PREFIXED_ERRORS[status]
            raise ToolError(f"{prefix}: {_detail(response) or fallback}")
        if status >= 400:
            raise ToolError(f"GenPay API returned HTTP {status}.")
        try:
            return response.json()
        except ValueError as exc:
            raise ToolError(
                "GenPay API returned a response that isn't JSON; check GENPAY_API_URL points at the API."
            ) from exc


def _detail(response: httpx2.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) else (str(detail) if detail else None)
