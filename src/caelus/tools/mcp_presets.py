"""Built-in 1-click external MCP server preset catalog (Playwright, Filesystem, GitHub)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class McpServerPreset:
    """Declarative template for a ready-to-connect external MCP server."""

    preset_id: str
    title: str
    description: str
    command: str
    args: list[str]
    required_env: list[str]
    category: str
    requires_workspace: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


MCP_PRESETS: Dict[str, McpServerPreset] = {
    "playwright": McpServerPreset(
        preset_id="playwright",
        title="Playwright",
        description="Browser automation, visual inspection, and live UI verification via Playwright MCP.",
        command="npx",
        args=["-y", "@playwright/mcp@0.0.28"],
        required_env=[],
        category="browser",
        requires_workspace=False,
    ),
    "filesystem": McpServerPreset(
        preset_id="filesystem",
        title="Filesystem",
        description="Scoped local workspace read/write/search access via official filesystem MCP server.",
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem@2025.3.28", "{workspace_root}"],
        required_env=[],
        category="files",
        requires_workspace=True,
    ),
    "github": McpServerPreset(
        preset_id="github",
        title="GitHub",
        description="Repositories, issues, pull requests, and code search via official GitHub MCP server.",
        command="npx",
        args=["-y", "@modelcontextprotocol/server-github@2025.4.8"],
        required_env=["GITHUB_PERSONAL_ACCESS_TOKEN"],
        category="developer",
        requires_workspace=False,
    ),
}


def _clone_preset(preset: McpServerPreset) -> McpServerPreset:
    return McpServerPreset(
        preset_id=preset.preset_id,
        title=preset.title,
        description=preset.description,
        command=preset.command,
        args=list(preset.args),
        required_env=list(preset.required_env),
        category=preset.category,
        requires_workspace=preset.requires_workspace,
    )


def list_mcp_presets() -> List[McpServerPreset]:
    """Returns copies of all built-in MCP server presets in catalog order."""
    return [_clone_preset(preset) for preset in MCP_PRESETS.values()]


def get_mcp_preset(preset_id: str) -> McpServerPreset:
    """Fetches a built-in MCP preset by ID (case-insensitive) or raises KeyError."""
    key = str(preset_id or "").strip().lower()
    if key not in MCP_PRESETS:
        raise KeyError(f"Unknown MCP preset '{preset_id}'. Available: {sorted(MCP_PRESETS)}.")
    return _clone_preset(MCP_PRESETS[key])


def build_mcp_server_entry(
    preset_id: str,
    workspace_root: str | Path | None = None,
    env_overrides: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Builds a JSON-serializable MCP server config entry with missing-env diagnostics."""
    preset = get_mcp_preset(preset_id)
    ws_str = str(workspace_root).strip() if workspace_root is not None else ""
    if preset.requires_workspace:
        if not ws_str:
            raise ValueError(f"MCP preset '{preset.preset_id}' requires 'workspace_root'.")
        try:
            resolved_ws = Path(ws_str).resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"Invalid workspace_root '{ws_str}': {exc}") from exc
        if not resolved_ws.is_dir():
            raise ValueError(f"workspace_root must be an existing directory: '{resolved_ws}'.")
        if resolved_ws == resolved_ws.parent:
            raise ValueError(f"workspace_root cannot be a filesystem root: '{resolved_ws}'.")
        ws_str = str(resolved_ws)
        if ws_str.startswith("-"):
            raise ValueError(f"workspace_root must not start with '-': '{ws_str}'.")

    args = [
        arg.replace("{workspace_root}", ws_str) if preset.requires_workspace else arg
        for arg in preset.args
    ]
    allowed_env = set(preset.required_env)
    env: Dict[str, str] = {}
    if env_overrides:
        for key, value in env_overrides.items():
            key_str = str(key)
            if key_str not in allowed_env:
                raise ValueError(
                    f"Environment key '{key_str}' is not allowed for preset '{preset.preset_id}'."
                )
            if value is not None:
                env[key_str] = str(value)
    missing_env = [key for key in preset.required_env if not env.get(key, "").strip()]

    return {
        "name": preset.preset_id,
        "command": preset.command,
        "args": args,
        "env": env,
        "missing_env": missing_env,
    }
