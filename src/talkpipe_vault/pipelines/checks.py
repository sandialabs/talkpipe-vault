"""Checks a tool can run before a pipeline does (talkpipe's ``declare_check``).

The ChatterLang Composer puts a caution mark on a step that declares one
and runs it when the mark is clicked: is the vault there and indexed, does
the chat model answer. Each takes the parameters the step would run with
and returns a sentence about what answered, or raises ``CheckFailed`` with
a reason the user can act on. Nothing here runs by itself.
"""

from __future__ import annotations

from typing import Any

from talkpipe.pipe.check import CheckFailed

from .config import get_chat_model, get_chat_source
from .vault_paths import check_searchable, resolve_vault_paths

#: The parameters a vault check's result depends on.
VAULT_PARAMS = ("vault_path",)
CHAT_PARAMS = ("vault_path", "chat_model", "chat_source")


def check_vault(params: dict[str, Any]) -> str:
    """The vault or folders named by ``vault_path`` exist and are indexed."""
    try:
        paths = resolve_vault_paths(params["vault_path"])
        check_searchable(paths)
    except ValueError as exc:
        raise CheckFailed(str(exc)) from None
    if len(paths) == 1:
        return f"{paths[0]} can be searched"
    return f"{len(paths)} indexes can be searched"


def _chat(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": params.get("chat_source") or get_chat_source(),
        "model": params.get("chat_model") or get_chat_model(),
    }


def check_vault_and_chat(params: dict[str, Any]) -> str:
    """``check_vault``, then the chat model answers (one very small request)."""
    from talkpipe.llm.config import check_prompt_model

    return f"{check_vault(params)}; {check_prompt_model(_chat(params))}"


def check_vault_and_agent(params: dict[str, Any]) -> str:
    """``check_vault``, then the agent's model answers one short prompt."""
    from talkpipe_agents.declared import check_agent_model

    return f"{check_vault(params)}; {check_agent_model(_chat(params))}"


def check_chat(params: dict[str, Any]) -> str:
    """The chat model answers (one very small request)."""
    from talkpipe.llm.config import check_prompt_model

    return str(check_prompt_model(_chat(params)))
