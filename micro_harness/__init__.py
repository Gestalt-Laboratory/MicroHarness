"""MicroHarness — lightweight, transparent, standalone agentic harness."""
from __future__ import annotations

__version__ = "1.0.0"

from micro_harness.engine import AgentConfig, AgentHarness, EndpointInfo
from micro_harness.mcp_client import MCPManager, MCPServerConfig
from micro_harness.prompts import PromptStore
from micro_harness.providers import AIProviderInfo, ProviderUserConfig, get_provider_catalog
from micro_harness.sessions import AgentSession, SessionStore

__all__ = [
    "AIProviderInfo",
    "AgentConfig",
    "AgentHarness",
    "AgentSession",
    "EndpointInfo",
    "MCPManager",
    "MCPServerConfig",
    "PromptStore",
    "ProviderUserConfig",
    "SessionStore",
    "get_provider_catalog",
]
