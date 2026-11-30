from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from .coding_tools import create_coding_tools
from .harness.agent_harness import AgentHarness
from .harness.env import NodeExecutionEnv
from .harness.session import InMemorySessionRepo, InMemorySessionStorage, JsonlSessionRepo, Session
from .harness.system_prompt import build_coding_system_prompt
from .harness.types import PromptTemplate, Skill
from .models import Models
from .types import AgentTool, ThinkingLevel


async def create_session(*, cwd: str | Path, sessions_root: str | Path | None = None) -> Session:
    """Create an in-memory session, or a new JSONL session below sessions_root.

    Relative sessions_root paths are resolved against cwd. JSONL writes are
    saved as the Harness emits completed messages; no separate save is needed.
    """
    if sessions_root is None:
        return await InMemorySessionRepo().create()
    absolute_cwd = await asyncio.to_thread(Path(cwd).resolve)
    env = NodeExecutionEnv(cwd=str(absolute_cwd))
    return await JsonlSessionRepo(fs=env, sessions_root=str(sessions_root)).create({"cwd": env.cwd})


async def open_session(path: str | Path) -> Session:
    """Open an explicit JSONL path without replaying tools or restoring secrets.

    Relative paths use the process working directory. Supply the returned
    Session and current model, tools and resources to create_harness to continue.
    """
    absolute = await asyncio.to_thread(Path(path).resolve)
    env = NodeExecutionEnv(cwd=str(absolute.parent))
    return await JsonlSessionRepo(fs=env, sessions_root=str(absolute.parent)).open({"path": str(absolute)})


def create_harness(
    *,
    api_key: str,
    base_url: str,
    model_id: str,
    context_window: int,
    max_tokens: int,
    cwd: str | Path,
    system_prompt: str = "You are a helpful assistant.",
    temperature: float | None = None,
    timeout_ms: float = 60_000,
    http_client: httpx.AsyncClient | None = None,
    session: Session | None = None,
    tools: Sequence[AgentTool | Mapping[str, Any]] | None = None,
    builtin_tools: bool = False,
    skills: Sequence[Skill | Mapping[str, Any]] | None = None,
    prompt_templates: Sequence[PromptTemplate | Mapping[str, Any]] | None = None,
    compaction_settings: Mapping[str, Any] | None = None,
    provider: str = "openai-compatible",
    thinking_level: ThinkingLevel = "off",
    coding_prompt: bool = False,
    stream_max_retries: int = 0,
    max_repeated_tool_failures: int = 0,
) -> AgentHarness:
    """Assemble the SDK with an explicit Session and loaded resources.

    Opt into read/write/edit/bash with builtin_tools=True. Skills and templates
    are invoked with Harness.skill and Harness.prompt_from_template; this
    function does not discover resources. coding_prompt opts into stable coding
    rules and a skill catalog appended to the supplied system prompt.
    """
    env = NodeExecutionEnv({"cwd": str(Path(cwd).resolve())})
    configured_tools = [*(create_coding_tools(env) if builtin_tools else []), *(tools or [])]
    names = [tool.name if isinstance(tool, AgentTool) else tool["name"] for tool in configured_tools]
    if len(names) != len(set(names)):
        raise ValueError("Tool names must be unique, including built-in tools")
    if coding_prompt:
        system_prompt = build_coding_system_prompt(system_prompt, configured_tools, list(skills or []))
    return AgentHarness(
        {
            "models": Models(
                api_key=api_key,
                http_client=http_client,
                temperature=temperature,
                timeout_ms=timeout_ms,
                stream_max_retries=stream_max_retries,
            ),
            "model": {
                "id": model_id,
                "api": "openai-completions",
                "provider": provider,
                "baseUrl": base_url,
                "contextWindow": context_window,
                "maxTokens": max_tokens,
            },
            "env": env,
            "session": session if session is not None else Session(InMemorySessionStorage()),
            "systemPrompt": system_prompt,
            "thinkingLevel": thinking_level,
            "tools": configured_tools,
            "compactionSettings": dict(compaction_settings or {}),
            "maxRepeatedToolFailures": max_repeated_tool_failures,
            "resources": {
                "skills": [dict(skill) if isinstance(skill, Mapping) else skill for skill in skills or []],
                "promptTemplates": [
                    dict(template) if isinstance(template, Mapping) else template for template in prompt_templates or []
                ],
            },
        }
    )
