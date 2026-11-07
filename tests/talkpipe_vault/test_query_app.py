"""Unit tests for the vault query web app."""

import os
import re
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from talkpipe_vault.apps import folders as folder_mode
from talkpipe_vault.apps import (
    pipelines,
    query,
    user_settings,
    vault_store,
    vaults,
)
from talkpipe_vault.apps import results as result_views
from talkpipe_vault.apps import state as app_state
from talkpipe_vault.pipelines import (
    agent_search,
    retrieval_filter,
    vault_metadata,
    vault_search,
)
from talkpipe_vault.pipelines.config import get_whoosh_index_path
from talkpipe_vault.pipelines.vault_search import VaultTextSearch
from talkpipe_vault.tui.service import VaultService


def _wait_for_fulltext_job(timeout: float = 10.0) -> dict:
    """Block until the background full-text index build finishes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = vaults._fulltext_index_job_snapshot()
        if not snapshot["running"] and (snapshot["message"] or snapshot["error"]):
            return snapshot
        time.sleep(0.02)
    raise AssertionError("full-text index build did not finish in time")


class _FakeLanceTable:
    def __init__(self, rows):
        self.rows = rows

    def to_arrow(self):
        return self

    def to_pylist(self):
        return self.rows


class _FakeDocStore:
    def __init__(self, rows):
        self.rows = rows

    def _get_table(self):
        return _FakeLanceTable(self.rows), None

    def count(self):
        return len(self.rows)


@pytest.fixture(autouse=True)
def reset_app_state(tmp_path, monkeypatch):
    """Reset global query app state between tests."""
    from talkpipe_vault.apps import user_settings

    monkeypatch.setenv(user_settings.VAULT_HOME_ENV, str(tmp_path / "vault-home"))
    app_state._state.vault_path = str(tmp_path)
    app_state._state.search_pipeline = None
    app_state._state.chat_pipeline = None
    app_state._state.keyword_chat_pipeline = None
    app_state._state.keyword_search_pipeline = None
    app_state._state.shingled_chunks_count = 0
    app_state._state.keyword_search_enabled = False
    app_state._state.show_source_paths = False
    app_state._state.last_refresh_time = 0.0
    app_state._state.embedding_model = None
    app_state._state.embedding_source = None
    app_state._state.chat_model = None
    app_state._state.chat_source = None
    app_state._state.chunk_size = None
    app_state._state.shingle_size = None
    app_state._state.shingle_overlap = None
    app_state._state.rag_result_limit = None
    app_state._state.result_filter_script = None
    app_state._state.result_filter_active = False
    app_state._state.result_filter_strict = False
    app_state._state.result_filter_error = None
    app_state._state.filtered_search_pipeline = None
    app_state._state.filtered_keyword_search_pipeline = None
    app_state._state.agent_search_pipeline = None
    app_state._state.agent_chat_pipeline = None
    app_state._state.agent_search_extra_pipeline = None
    app_state._state.agent_chat_extra_pipeline = None
    app_state._state.agent_unavailable_reason = ""
    app_state._state.agent_search_iterations = None
    app_state._state.agent_search_result_count = None
    app_state._state.ask_running = None
    app_state._state.last_ask = None
    yield
    # The state is a module-level singleton shared with the TUI service tests,
    # whose own fixture starts from "no vault open". Setting up without also
    # tearing down left this file's last tmp_path as the open vault for
    # whatever ran next, so test_tui_service failed depending on file order.
    VaultService()._clear_vault()


def _agent_outcome(query_text):
    from talkpipe.search.abstract import SearchResult

    from talkpipe_vault.pipelines.agent_search import AgentSearchOutcome

    return AgentSearchOutcome(
        results=[
            SearchResult(
                score=0.9,
                doc_id="row-1",
                document={"title": "Notes.md", "content": f"About {query_text}"},
            )
        ],
        note="Agent judged it had enough to answer (covers the question): kept 1 chunk after 2 searches, ignored 3.",
        trace=["agent → vector_search(query='x')", "agent · keep c1 — on topic"],
    )


def test_search_page_offers_agent_option_only_when_pipeline_exists(monkeypatch):
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    assert 'name="use_agent"' not in client.get("/search").text

    app_state._state.agent_search_pipeline = _agent_outcome
    assert 'name="use_agent"' in client.get("/search").text


def test_search_post_uses_agent_and_shows_trace(monkeypatch):
    from talkpipe_vault.pipelines.agent_search import AgentSearchOutcome

    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    plain_calls = []

    def plain(query_text):
        plain_calls.append(query_text)
        return []

    app_state._state.search_pipeline = plain
    app_state._state.agent_search_pipeline = _agent_outcome
    client = TestClient(query.app)

    response = client.post("/search", data={"query": "podman", "use_agent": "1"})

    assert response.status_code == 200
    assert plain_calls == []
    assert "Notes.md" in response.text
    assert "About podman" in response.text
    assert "Agent judged it had enough" in response.text
    assert "Agent tool calls (2)" in response.text
    assert "keep c1" in response.text
    # The agent's selection is not the plain search's similarity top-10.
    assert "Chosen by the agent" in response.text
    assert "Ranked by vector similarity" not in response.text

    # An agent run that kept nothing points at the agent, not at the query.
    app_state._state.agent_search_pipeline = lambda q: AgentSearchOutcome(
        results=[], note="Agent hit the 8-iteration cap.", trace=["agent search"]
    )
    response = client.post("/search", data={"query": "podman", "use_agent": "1"})
    assert "The agent kept no chunks" in response.text
    assert "Use a broader phrase" not in response.text
    assert "stronger tool calling" in response.text

    # A run that failed is a provider problem, not one of the question or of
    # the model's tool calling: the tips point at the Settings page instead.
    app_state._state.agent_search_pipeline = lambda q: AgentSearchOutcome(
        results=[],
        note="The agent stopped with an error (connection refused); it kept nothing.",
        trace=["agent search", "agent search failed: connection refused"],
        error="connection refused",
    )
    response = client.post("/search", data={"query": "podman", "use_agent": "1"})
    assert "The agent could not run" in response.text
    assert "Fix the chat provider on the Settings page" in response.text
    assert "stronger tool calling" not in response.text
    assert "Rephrase the question" not in response.text

    # Unchecked, the plain pipeline runs and no trace is rendered.
    response = client.post("/search", data={"query": "podman"})
    assert plain_calls == ["podman"]
    assert "Agent tool calls" not in response.text


def _agent_chat_outcome(message):
    from talkpipe.search.abstract import SearchResult

    from talkpipe_vault.pipelines.agent_search import AgentChatOutcome

    return AgentChatOutcome(
        results=[
            SearchResult(
                score=0.9,
                doc_id="row-1",
                document={"title": "Notes.md", "content": f"About {message}"},
            )
        ],
        note="Agent judged it had enough to answer (covers the question): kept 1 chunk after 2 searches, ignored 3.",
        trace=["agent → vector_search(query='x')", "agent · keep c1 — on topic"],
        response=f"Agent answer about {message}.",
    )


def test_chat_page_offers_agent_option_only_when_pipeline_exists(monkeypatch):
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    assert 'id="use-agent"' not in client.get("/chat").text

    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    response = client.get("/chat")
    assert 'id="use-agent"' in response.text
    assert "Use Agent" in response.text


def test_chat_uses_agent_pipeline_when_requested(monkeypatch):
    """Checking Use Agent must answer from the agent's selection, and show it."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    plain_calls = []

    def plain(message):
        plain_calls.append(message)
        return "Plain answer."

    app_state._state.chat_pipeline = plain
    app_state._state.search_pipeline = lambda _message: []
    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    client = TestClient(query.app)

    response = client.post("/chat", data={"message": "podman", "use_agent": "on"})

    assert response.status_code == 200
    assert plain_calls == []
    assert "Agent answer about podman." in response.text
    # The kept chunks are the citations, and the run is inspectable.
    assert "Notes.md" in response.text
    assert "Agent judged it had enough" in response.text
    assert "keep c1" in response.text

    # Unchecked, the plain pipeline answers and no trace is embedded.
    response = client.post("/chat", data={"message": "podman"})
    assert plain_calls == ["podman"]
    assert "Plain answer." in response.text
    assert 'id="server-agent-trace"' not in response.text


def test_chat_agent_takes_precedence_over_the_keyword_boost(monkeypatch):
    """The agent already searches keywords as a tool; it must not run both."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.keyword_chat_pipeline = lambda _message: {
        "response": "Keyword-augmented answer.",
        "background": [],
        "keyword_hits": 2,
    }
    app_state._state.keyword_search_enabled = True
    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    client = TestClient(query.app)

    response = client.post(
        "/chat",
        data={"message": "podman", "use_agent": "on", "use_keyword_search": "on"},
    )

    assert "Agent answer about podman." in response.text
    assert "Keyword-augmented answer." not in response.text


def test_other_pages_answer_while_an_agent_ask_runs(monkeypatch):
    """A long Ask must not hold the server, and its answer survives leaving."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    started = threading.Event()
    release = threading.Event()

    def slow_agent(message):
        # The segment reports its trace lines through this callable.
        pipelines._agent_progress("agent → vector_search({'query': 'podman'})")
        started.set()
        assert release.wait(10)
        return _agent_chat_outcome(message)

    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.agent_chat_pipeline = slow_agent
    # One client, so every request shares one event loop, as under uvicorn.
    with TestClient(query.app) as client:
        posted = []
        ask = threading.Thread(
            target=lambda: posted.append(
                client.post("/chat", data={"message": "podman", "use_agent": "on"})
            ),
            daemon=True,
        )
        ask.start()
        assert started.wait(10)

        # Other requests are served meanwhile instead of hanging.
        other = []
        health = threading.Thread(
            target=lambda: other.append(client.get("/api/health")), daemon=True
        )
        health.start()
        health.join(5)
        assert other
        assert other[0].status_code == 200

        # Reopened mid-run, Ask waits for the question it was answering,
        # and shows the agent's latest step (issue #107).
        step = "agent → vector_search({'query': 'podman'})"
        assert client.get("/api/ask-status").json() == {
            "running": True,
            "agent_step": step,
        }
        page = client.get("/chat").text
        assert 'id="server-ask-running"' in page
        assert ">podman</textarea>" in page
        assert 'id="server-response"' not in page
        assert (
            '<span id="agent-step-text">agent → vector_search'
            "({&#39;query&#39;: &#39;podman&#39;})</span>"
        ) in page

        release.set()
        ask.join(10)
        assert "Agent answer about podman." in posted[0].text

        # Afterwards it shows that answer, with the options it was asked with.
        assert client.get("/api/ask-status").json() == {
            "running": False,
            "agent_step": "",
        }
        page = client.get("/chat").text
        assert 'id="server-ask-running"' not in page
        assert "Agent answer about podman." in page
        assert "keep c1" in page
        assert 'id="use-agent" name="use_agent" value="on" checked' in page


def test_agent_steps_reach_only_the_ask_that_runs_the_agent(scripted_model):
    """The real agent's trace lines, from the threads Strands runs its tools
    and hooks in, reach the run that asked for them, and nothing else."""
    from talkpipe.search.abstract import SearchResult
    from talkpipe_agents.testing import ScriptedJudge

    class Segment(agent_search.AgentVaultChat):
        def _bind_vault(self):
            pass

        @property
        def findings_judge(self):
            return ScriptedJudge(keep=lambda finding: (True, "on topic"))

        def vector_search(self, query):
            return [
                SearchResult(
                    score=0.5, doc_id="a", document={"content": "x", "title": "A.md"}
                )
            ]

        def answer(self, question, background):
            return "Agent answer."

    segment = Segment(
        vault_path="unused",
        chat_model="any",
        chat_source="scripted",
        progress=pipelines._agent_progress,
        max_iterations=4,
    )
    app_state._state.agent_chat_pipeline = segment.as_function(
        single_in=True, single_out=True
    )
    scripted_model.call("vector_search", query="podman", looking_for="what it is")
    scripted_model.call("enough_information", reason="covers it")
    scripted_model.say("done")

    steps: list[str] = []
    _response, _citations, trace, _note = result_views._answer_with_agent(
        app_state._state, "podman", progress=steps.append
    )
    assert steps == trace
    assert any(line.startswith("agent → vector_search") for line in steps)

    # A run that asks for no progress sends its lines nowhere else.
    scripted_model.call("vector_search", query="podman", looking_for="what it is")
    scripted_model.say("done")
    result_views._answer_with_agent(app_state._state, "podman")
    assert steps == trace


def test_chat_page_forgets_an_answer_from_another_vault(monkeypatch, tmp_path):
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.chat_pipeline = lambda _message: {
        "response": "Plain answer.",
        "background": [],
    }
    client = TestClient(query.app)
    client.post("/chat", data={"message": "podman"})
    assert "Plain answer." in client.get("/chat").text

    other_vault = tmp_path / "other"
    other_vault.mkdir()
    app_state._state.vault_path = str(other_vault)
    page = client.get("/chat").text
    assert "Plain answer." not in page
    assert ">podman</textarea>" not in page


def test_chat_falls_back_to_plain_pipeline_without_agent_pipeline(monkeypatch):
    """Requesting the agent must degrade gracefully — and say so."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.search_pipeline = lambda _message: []
    app_state._state.agent_chat_pipeline = None
    client = TestClient(query.app)

    response = client.post("/chat", data={"message": "podman", "use_agent": "on"})

    assert response.status_code == 200
    assert "Plain answer." in response.text
    assert "the agent is unavailable right now" in response.text


def test_chat_agent_answer_says_the_retrieval_filter_did_not_run(monkeypatch):
    """An active filter never sees the agent's own searches; say so (issue #22)."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    app_state._state.result_filter_active = True
    client = TestClient(query.app)

    response = client.post("/chat", data={"message": "podman", "use_agent": "on"})

    assert "does not apply to the agent&#39;s selection" in response.text
    assert "retrieval filter was applied" not in response.text


def test_search_agent_says_the_custom_transform_did_not_run(monkeypatch):
    """Both boxes checked: the ignored one must not be ignored silently."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.search_pipeline = lambda _query: []
    app_state._state.agent_search_pipeline = _agent_outcome
    app_state._state.result_filter_active = True
    app_state._state.filtered_search_pipeline = lambda _query: ([], None)
    client = TestClient(query.app)

    response = client.post(
        "/search", data={"query": "podman", "use_agent": "1", "apply_filter": "1"}
    )

    assert "Agent judged it had enough" in response.text
    assert "The custom transform does not apply to the agent&#39;s selection" in (
        response.text
    )


def test_refresh_agent_pipelines_builds_both_from_one_segment(monkeypatch):
    """Search and Ask share one AgentVaultChat, so the embedder is built once."""
    built = []

    class _FakeAgentChat:
        def __init__(self, **kwargs):
            built.append(kwargs)
            self.max_iterations = kwargs["max_iterations"]

        def with_max_iterations(self, max_iterations):
            clone = _FakeAgentChat.__new__(_FakeAgentChat)
            clone.max_iterations = max_iterations
            return clone

        def select_chunks(self, value):
            return value

        def as_function(self, **_kwargs):
            return lambda value: value

    monkeypatch.setattr(agent_search, "AgentVaultChat", _FakeAgentChat)
    app_state._state.agent_search_result_count = 3
    app_state._state.agent_search_iterations = 4

    pipelines._refresh_agent_pipelines("/tmp/vault")

    assert len(built) == 1
    assert built[0]["max_chunks"] == 3
    assert built[0]["max_iterations"] == 4
    assert app_state._state.agent_search_pipeline is not None
    assert app_state._state.agent_chat_pipeline is not None
    # Extra Effort is a copy of the same segment with twice the turns, not a
    # second segment with its own embedder.
    assert app_state._state.agent_search_extra_pipeline is not None
    assert app_state._state.agent_chat_extra_pipeline is not None
    assert app_state._state.agent_search_extra_pipeline.__self__.max_iterations == 8
    assert app_state._state.agent_unavailable_reason == ""


def test_refresh_agent_pipelines_clears_both_on_a_bad_model(monkeypatch):
    """A chat model that cannot be built hides the option on both pages."""

    def _boom(**_kwargs):
        raise RuntimeError("no such model")

    monkeypatch.setattr(agent_search, "AgentVaultChat", _boom)
    app_state._state.agent_search_pipeline = lambda _q: None
    app_state._state.agent_chat_pipeline = lambda _q: None
    app_state._state.agent_search_extra_pipeline = lambda _q: None
    app_state._state.agent_chat_extra_pipeline = lambda _q: None

    pipelines._refresh_agent_pipelines("/tmp/vault")

    assert app_state._state.agent_search_pipeline is None
    assert app_state._state.agent_chat_pipeline is None
    assert app_state._state.agent_search_extra_pipeline is None
    assert app_state._state.agent_chat_extra_pipeline is None
    # ...and the pages say why, instead of dropping the option without a word.
    assert app_state._state.agent_unavailable_reason == "no such model"
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)
    for page in ("/search", "/chat"):
        text = client.get(page).text
        assert "unavailable with the current chat model" in text
        assert "no such model" in text


def test_refresh_agent_pipelines_explains_eliza_plainly(monkeypatch):
    """eliza cannot run an agent; the pages say why in their own words, not
    with the agent library's advice to developers (pass source=, ...)."""

    def _boom(**_kwargs):
        raise ValueError("unknown agent model source 'eliza'; pass source=")

    monkeypatch.setattr(agent_search, "AgentVaultChat", _boom)
    monkeypatch.setattr(app_state._state, "chat_source", "eliza")

    pipelines._refresh_agent_pipelines("/tmp/vault")

    assert app_state._state.agent_chat_pipeline is None
    assert app_state._state.agent_unavailable_reason == pipelines.ELIZA_AGENT_REASON


def test_health_identifies_the_app_without_a_vault():
    """A second launch (or a desktop launcher) checks this to tell a running
    vault from anything else on the port; it must work before any vault is
    opened, so it cannot redirect to the vault manager like the pages do."""
    from talkpipe_vault import DIST_NAME, __version__

    client = TestClient(query.app)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"app": DIST_NAME, "version": __version__}


def test_keyword_search_page_is_disabled_without_whoosh():
    """Keyword search UI should be disabled when no Whoosh index is available."""
    client = TestClient(query.app)

    response = client.get("/keyword-search")

    assert response.status_code == 200
    assert 'id="search-input"' in response.text
    assert 'id="search-btn" disabled' in response.text
    assert "Keyword search is disabled." in response.text
    assert "Create Full-Text Index" in response.text


def test_refresh_pipelines_applies_result_limit_to_keyword_search(monkeypatch):
    """Keyword search must be built with the configured result count (issue #18)."""
    captured: dict[str, dict] = {}

    def _fake_segment(name):
        class _Fake:
            def __init__(self, **kwargs):
                captured[name] = kwargs

            def as_function(self, **_kwargs):
                return lambda *_a, **_k: []

        return _Fake

    monkeypatch.setattr(pipelines, "VaultSearch", _fake_segment("search"))
    monkeypatch.setattr(pipelines, "VaultChat", _fake_segment("chat"))
    monkeypatch.setattr(pipelines, "VaultTextSearch", _fake_segment("text_search"))
    monkeypatch.setattr(pipelines, "_keyword_search_enabled", lambda _vault_path: True)
    app_state._state.rag_result_limit = 3

    pipelines._refresh_pipelines(force=True)

    assert captured["text_search"]["limit"] == 3
    assert captured["chat"]["limit"] == 3


def test_default_rag_result_limit_is_eight():
    """Without a saved setting, Ask retrieves 8 chunks."""
    app_state._state.rag_result_limit = None

    assert app_state._effective_models(app_state._state)["rag_result_limit"] == 8


def test_refresh_pipelines_keyword_search_defaults_result_limit(monkeypatch):
    """Without a saved setting, keyword search uses the default result count."""
    captured: dict[str, dict] = {}

    def _fake_segment(name):
        class _Fake:
            def __init__(self, **kwargs):
                captured[name] = kwargs

            def as_function(self, **_kwargs):
                return lambda *_a, **_k: []

        return _Fake

    monkeypatch.setattr(pipelines, "VaultSearch", _fake_segment("search"))
    monkeypatch.setattr(pipelines, "VaultChat", _fake_segment("chat"))
    monkeypatch.setattr(pipelines, "VaultTextSearch", _fake_segment("text_search"))
    monkeypatch.setattr(pipelines, "_keyword_search_enabled", lambda _vault_path: True)
    app_state._state.rag_result_limit = None

    pipelines._refresh_pipelines(force=True)

    assert captured["text_search"]["limit"] == app_state.DEFAULT_RAG_RESULT_LIMIT


def test_keyword_search_probe_does_not_create_fulltext_dir(tmp_path):
    """Probing for keyword search must not leave an empty fulltext_vault/."""
    assert vault_store._keyword_search_enabled(str(tmp_path)) is False
    assert not (tmp_path / "fulltext_vault").exists()


def test_keyword_search_probe_detects_built_index(tmp_path):
    """The probe should still detect a real Whoosh index once one is built."""
    vault_store._build_whoosh_index(
        str(tmp_path),
        [
            {
                "doc_id": "row-1",
                "content": "probe detection text",
                "path": "/notes/a.txt",
                "filename": "a.txt",
            }
        ],
    )

    assert vault_store._keyword_search_enabled(str(tmp_path)) is True


def test_keyword_search_page_can_rebuild_existing_whoosh_index(monkeypatch):
    """Keyword search UI should expose index rebuild when Whoosh is available."""
    # The page refreshes the pipelines itself, so the index check decides.
    monkeypatch.setattr(pipelines, "_keyword_search_enabled", lambda _vault_path: True)
    app_state._state.keyword_search_enabled = True
    client = TestClient(query.app)

    response = client.get("/keyword-search")

    assert response.status_code == 200
    assert "Rebuild Full-Text Index" in response.text
    assert 'action="/keyword-search/create-index"' in response.text


def test_config_status_endpoint_returns_report(monkeypatch):
    """The config-status endpoint should return a rolled-up report as JSON."""
    from talkpipe_vault.pipelines import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "_ollama_tags",
        lambda url, timeout: (["mistral-small:latest"], None),
    )
    monkeypatch.setattr(
        diagnostics,
        "_functional_probe",
        lambda role, key, model, timeout: (True, 384),
    )
    client = TestClient(query.app)

    response = client.get("/api/config-status")

    assert response.status_code == 200
    body = response.json()
    assert body["overall"] in {"ok", "warn", "error", "unknown"}
    names = {check["name"] for check in body["checks"]}
    assert {"Embeddings provider", "Chat (Ask) provider"} <= names


def test_config_status_does_not_echo_filter_compile_error(monkeypatch):
    """The compiler's message (exception text) stays out of the JSON response;
    the status points at the filter editor's Validate button instead."""
    from talkpipe_vault.pipelines import diagnostics

    monkeypatch.setattr(
        diagnostics, "_ollama_tags", lambda url, timeout: (["m:latest"], None)
    )
    monkeypatch.setattr(
        diagnostics, "_functional_probe", lambda role, key, model, timeout: (True, 384)
    )
    monkeypatch.setattr(
        retrieval_filter, "load_script", lambda vault_path: "| bogusSegmentXYZ"
    )
    monkeypatch.setattr(
        retrieval_filter,
        "validate_script",
        lambda script: "Segment 'bogusSegmentXYZ' not found at /secret/site-packages",
    )
    client = TestClient(query.app)

    response = client.get("/api/config-status")

    assert response.status_code == 200
    body = response.text
    assert "bogusSegmentXYZ" not in body
    assert "/secret/site-packages" not in body
    assert "Validate" in body


def test_config_status_endpoint_skips_probe(monkeypatch):
    """?probe=0 should avoid live provider calls and report unknown for Ollama."""

    def _fail(*_args, **_kwargs):
        raise AssertionError("network probe should not run when probe=0")

    from talkpipe_vault.pipelines import diagnostics

    monkeypatch.setattr(diagnostics, "_ollama_tags", _fail)
    client = TestClient(query.app)

    response = client.get("/api/config-status?probe=0")

    assert response.status_code == 200
    chat = next(
        c for c in response.json()["checks"] if c["name"] == "Chat (Ask) provider"
    )
    assert chat["status"] == "unknown"


def test_config_status_endpoint_passes_download_flag(monkeypatch):
    """?download=1 (Re-test) must reach diagnostics as allow_download=True."""
    from talkpipe_vault.pipelines import diagnostics

    captured = {}

    def fake_collect(models, **kwargs):
        captured.update(kwargs)
        return {"overall": "ok", "checks": []}

    monkeypatch.setattr(diagnostics, "collect_config_status", fake_collect)
    client = TestClient(query.app)

    assert client.get("/api/config-status?download=1").status_code == 200
    assert captured["allow_download"] is True

    assert client.get("/api/config-status").status_code == 200
    assert captured["allow_download"] is False


def test_save_credentials_persists_and_applies(monkeypatch):
    """Posting credentials should store them and apply to the environment."""
    from talkpipe_vault.apps import credentials

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TALKPIPE_OLLAMA_SERVER_URL", raising=False)
    credentials._managed_env.clear()
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    client = TestClient(query.app)

    response = client.post(
        "/settings/credentials",
        data={
            "openai_api_key": "sk-ui-123456",
            "ollama_server_url": "http://ollama.example:11434",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert os.environ["OPENAI_API_KEY"] == "sk-ui-123456"
    assert os.environ["TALKPIPE_OLLAMA_SERVER_URL"] == "http://ollama.example:11434"
    assert credentials.load()["openai_api_key"] == "sk-ui-123456"
    credentials._managed_env.clear()


def test_save_credentials_blank_secret_keeps_saved_key(monkeypatch):
    """A blank secret field must not wipe an already-saved key."""
    from talkpipe_vault.apps import credentials

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    credentials._managed_env.clear()
    credentials.set_values({"openai_api_key": "sk-existing-9999"})
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    client = TestClient(query.app)

    client.post(
        "/settings/credentials",
        data={"openai_api_key": "", "ollama_server_url": ""},
        follow_redirects=False,
    )

    assert credentials.load()["openai_api_key"] == "sk-existing-9999"
    credentials._managed_env.clear()


def test_save_credentials_clear_checkbox_removes_key(monkeypatch):
    """The clear checkbox removes a saved secret even with a blank field."""
    from talkpipe_vault.apps import credentials

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    credentials._managed_env.clear()
    credentials.set_values({"openai_api_key": "sk-existing-9999"})
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    client = TestClient(query.app)

    client.post(
        "/settings/credentials",
        data={"openai_api_key": "", "clear_openai_api_key": "true"},
        follow_redirects=False,
    )

    assert "openai_api_key" not in credentials.load()
    assert "OPENAI_API_KEY" not in os.environ
    credentials._managed_env.clear()


def test_save_credentials_completes_bare_host_port(monkeypatch):
    """A bare host:port is stored with http://, as in the terminal interface."""
    from talkpipe_vault.apps import credentials

    monkeypatch.delenv("TALKPIPE_OLLAMA_SERVER_URL", raising=False)
    credentials._managed_env.clear()
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    client = TestClient(query.app)

    response = client.post(
        "/settings/credentials",
        data={"ollama_server_url": "ollama.example:11434"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert credentials.load()["ollama_server_url"] == "http://ollama.example:11434"
    assert os.environ["TALKPIPE_OLLAMA_SERVER_URL"] == "http://ollama.example:11434"
    assert "Added+http" in response.headers["location"]
    credentials._managed_env.clear()


def test_save_credentials_refuses_unusable_url(monkeypatch):
    """A URL with an unsupported scheme is refused at the field, not stored."""
    from talkpipe_vault.apps import credentials

    monkeypatch.delenv("TALKPIPE_OLLAMA_SERVER_URL", raising=False)
    credentials._managed_env.clear()
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    client = TestClient(query.app)

    response = client.post(
        "/settings/credentials",
        data={"ollama_server_url": "ftp://ollama.example:11434"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "error=" in location
    assert "Ollama+server+URL" in location
    assert "ollama_server_url" not in credentials.load()
    assert "TALKPIPE_OLLAMA_SERVER_URL" not in os.environ
    credentials._managed_env.clear()


def test_settings_page_shows_credentials_form_without_leaking_secret(monkeypatch):
    """The settings page should show the credentials form and never echo a key."""
    from talkpipe_vault.apps import credentials

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    credentials._managed_env.clear()
    credentials.set_values({"openai_api_key": "sk-topsecret-4242"})
    client = TestClient(query.app)

    response = client.get("/settings")

    assert response.status_code == 200
    assert "Connections &amp; credentials" in response.text
    assert 'action="/settings/credentials"' in response.text
    assert "sk-topsecret-4242" not in response.text  # secret never rendered
    assert "4242" in response.text  # but the masked hint is shown
    credentials._managed_env.clear()


def test_settings_page_shows_resolved_credentials_path(tmp_path):
    """The credentials panel should show the concrete file path, not a variable."""
    client = TestClient(query.app)

    response = client.get("/settings")

    assert response.status_code == 200
    expected = str(tmp_path / "vault-home" / "credentials.json")
    assert expected in response.text
    assert "$TALKPIPE_VAULT_HOME/credentials.json" not in response.text


def test_settings_page_shows_config_status_panel():
    """The settings page should host the configuration status panel."""
    client = TestClient(query.app)

    response = client.get("/settings")

    assert response.status_code == 200
    assert "Configuration status" in response.text
    assert 'id="config-status-body"' in response.text
    assert "/api/config-status" in response.text


def test_header_shows_chunk_count_without_full_text_index(monkeypatch):
    """Header should show the docs-table chunk count and no full-text stat."""
    rows = [
        {"id": "chunk-1", "document": {"content": "one"}},
        {"id": "chunk-2", "document": {"content": "two"}},
    ]
    monkeypatch.setattr(
        pipelines,
        "LanceDBDocumentStore",
        lambda **_: _FakeDocStore(rows),
    )
    monkeypatch.setattr(pipelines, "_keyword_search_enabled", lambda _vault_path: True)
    client = TestClient(query.app)

    response = client.get("/")

    assert response.status_code == 200
    assert "Chunks:" in response.text
    assert '<span class="vault-stat-value">2</span>' in response.text
    assert "Full-Text Index:" not in response.text
    assert "Shingled Chunks:" not in response.text


@pytest.mark.parametrize(("chunks", "says_empty"), [(0, True), (2, False)])
def test_home_and_search_say_when_the_named_vault_is_empty(
    monkeypatch, chunks, says_empty
):
    """A vault with no chunks (e.g. one a mistyped path created) says so,
    rather than looking like a working vault whose searches find nothing."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.shingled_chunks_count = chunks
    app_state._state.search_pipeline = lambda _query: []
    client = TestClient(query.app)

    empty = "holds no indexed documents yet"
    assert (empty in client.get("/").text) is says_empty
    searched = client.post("/search", data={"query": "hello"}).text
    assert (empty in searched) is says_empty
    assert ("Use a broader phrase" in searched) is not says_empty


def test_header_uses_existing_svg_logo_and_refresh_control():
    """Header should use packaged assets and expose a manual refresh action."""
    client = TestClient(query.app)

    response = client.get("/")

    assert response.status_code == 200
    assert 'src="/static/favicon.svg"' in response.text
    assert 'action="/refresh"' in response.text
    assert 'name="return_to" value="/"' in response.text


def test_init_pipelines_rejects_legacy_nested_vector_layout(tmp_path):
    """Legacy vector_vault layout should fail fast during query init."""
    (tmp_path / "vector_vault").mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match="Unsupported legacy vault layout"):
        pipelines.init_pipelines(str(tmp_path))


def test_refresh_redirects_back_to_current_page(monkeypatch):
    """Refresh should return to the page where the user triggered it."""
    called: dict[str, object] = {}
    monkeypatch.setattr(
        query,
        "_refresh_pipelines",
        lambda force=False: called.setdefault("force", force),
    )
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post(
        "/refresh", data={"return_to": "/keyword-search"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/keyword-search"
    assert called["force"] is True


@pytest.mark.parametrize(
    "evil",
    [
        "https://evil.example",
        "//evil.example",
        "/\\evil.example",
        "/not-a-page",
        "javascript:alert(1)",
    ],
)
def test_refresh_rejects_offsite_and_unknown_return_targets(monkeypatch, evil):
    """return_to is an allow-list of the app's own pages; anything else → home."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/refresh", data={"return_to": evil}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_chunk_content_error_does_not_echo_exception(monkeypatch):
    """A failure detail belongs in the server log, not the HTTP response."""
    app_state._state.vault_path = "/tmp/test-vault"

    def boom(vault_path, path, snippet):
        raise RuntimeError("secret detail /home/user/.credentials")

    monkeypatch.setattr(folder_mode, "_get_chunk_text_for_path_and_snippet", boom)
    client = TestClient(query.app)

    response = client.get("/chunk-content", params={"path": "x"})

    assert response.status_code == 500
    body = response.json()["error"]
    assert "secret detail" not in body
    assert ".credentials" not in body
    assert "server log" in body


def test_open_file_error_does_not_echo_exception(monkeypatch):
    app_state._state.vault_path = "/tmp/test-vault"

    def boom(vault_path, key):
        raise RuntimeError("secret detail /home/user/.credentials")

    monkeypatch.setattr(folder_mode, "_resolve_indexed_source_file", boom)
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": "x"})

    assert response.status_code == 500
    body = response.json()["error"]
    assert "secret detail" not in body
    assert "server log" in body


def test_source_file_error_does_not_echo_exception(monkeypatch):
    app_state._state.vault_path = "/tmp/test-vault"
    app_state._state.show_source_paths = True

    def boom(vault_path):
        raise RuntimeError("secret detail /home/user/.credentials")

    monkeypatch.setattr(query, "_indexed_source_paths", boom)
    client = TestClient(query.app)
    try:
        response = client.get("/source-file", params={"path": "x"})
    finally:
        app_state._state.show_source_paths = False

    assert response.status_code == 500
    body = response.json()["error"]
    assert "secret detail" not in body
    assert "server log" in body


def test_keyword_search_post_does_not_run_without_whoosh(monkeypatch):
    """Keyword search POST should not call the pipeline without a Whoosh index."""
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.keyword_search_pipeline = pytest.fail
    client = TestClient(query.app)

    response = client.post("/keyword-search", data={"query": "FastAPI"})

    assert response.status_code == 200
    assert "Keyword search is disabled because this vault has no Whoosh index." in (
        response.text
    )


def test_create_whoosh_index_route_builds_searchable_index(
    monkeypatch, capsys, tmp_path
):
    """Create-index endpoint should build a real, searchable Whoosh index.

    The index is built for real (not mocked) because talkpipe reserves the
    doc_id schema field; a mocked builder previously hid an incompatibility.
    """
    app_state._state.vault_path = str(tmp_path)
    monkeypatch.setattr(
        vaults,
        "_iter_lancedb_docs_for_whoosh",
        lambda _vault_path: [
            {
                "doc_id": "row-1",
                "content": "abc def",
                "path": "a.txt",
                "filename": "a.txt",
            }
        ],
    )
    monkeypatch.setattr(vaults, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(vaults, "_update_document_counts", lambda vault_path: None)

    client = TestClient(query.app)
    response = client.post("/keyword-search/create-index", follow_redirects=False)

    # The build runs in the background; the POST just redirects to the page,
    # which then polls for progress and reloads with the outcome.
    assert response.status_code == 303
    assert response.headers["location"] == "/keyword-search"

    snapshot = _wait_for_fulltext_job()
    assert snapshot["error"] is None
    assert snapshot["message"] == "Full-text index created with 1 document(s)."

    # The index exists, keeps the stable doc_id, and is searchable.
    from talkpipe.search.whoosh import WhooshFullTextIndex

    with WhooshFullTextIndex(get_whoosh_index_path(str(tmp_path))) as ix:
        hits = ix.text_search("abc")
        assert [hit.doc_id for hit in hits] == ["row-1"]
        assert hits[0].document["path"] == "a.txt"

    output = capsys.readouterr().out
    assert "Building full-text index: 1 document(s)" in output
    assert "Full-text index built: 1 document(s)" in output


def test_create_whoosh_index_route_replaces_existing_index(monkeypatch, tmp_path):
    """Rebuilding the index should replace prior contents, not append."""
    app_state._state.vault_path = str(tmp_path)
    documents = [
        {"doc_id": "old", "content": "stale text", "path": "old.txt", "filename": ""}
    ]
    monkeypatch.setattr(
        vaults, "_iter_lancedb_docs_for_whoosh", lambda _vault_path: documents
    )
    monkeypatch.setattr(vaults, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(vaults, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)
    client.post("/keyword-search/create-index", follow_redirects=False)
    _wait_for_fulltext_job()

    documents[:] = [
        {"doc_id": "new", "content": "fresh text", "path": "new.txt", "filename": ""}
    ]
    client.post("/keyword-search/create-index", follow_redirects=False)
    _wait_for_fulltext_job()

    from talkpipe.search.whoosh import WhooshFullTextIndex

    with WhooshFullTextIndex(get_whoosh_index_path(str(tmp_path))) as ix:
        assert ix.text_search("stale") == []
        assert [hit.doc_id for hit in ix.text_search("fresh")] == ["new"]


def test_iter_lancedb_docs_for_whoosh_preserves_source_path(monkeypatch):
    """Whoosh index documents should use LanceDB source paths, not row ids."""
    rows = [
        {
            "id": "row-uuid",
            "document": {
                "content": "indexed text",
                "source": "/original/source.pdf",
                "id": "/original/source.pdf",
                "title": "source.pdf",
            },
        }
    ]
    monkeypatch.setattr(
        vault_store,
        "LanceDBDocumentStore",
        lambda **_: _FakeDocStore(rows),
    )
    monkeypatch.setattr(
        vault_store, "ensure_supported_vault_layout", lambda _vault_path: None
    )

    documents = vault_store._iter_lancedb_docs_for_whoosh("/tmp/test-vault")

    assert documents == [
        {
            "doc_id": "row-uuid",
            "content": "indexed text",
            "path": "/original/source.pdf",
            "filename": "source.pdf",
        }
    ]


def test_keyword_search_results_hide_source_path_by_default(monkeypatch):
    """Keyword results should not show source paths unless explicitly enabled."""
    app_state._state.keyword_search_enabled = True
    app_state._state.keyword_search_pipeline = lambda _query: [
        {
            "doc_id": "row-uuid",
            "score": 1.0,
            "document": {
                "content": "indexed text",
                "path": "/original/source.pdf",
                "filename": "source.pdf",
            },
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/keyword-search", data={"query": "indexed"})

    assert response.status_code == 200
    assert "/original/source.pdf" not in response.text
    assert 'href="/source-file?path=' not in response.text


def test_keyword_search_results_display_source_path_as_server_link(monkeypatch):
    """Keyword results should show the indexed source path as a hyperlink."""
    app_state._state.show_source_paths = True
    app_state._state.keyword_search_enabled = True
    app_state._state.keyword_search_pipeline = lambda _query: [
        {
            "doc_id": "row-uuid",
            "score": 1.0,
            "document": {
                "content": "indexed text",
                "path": "/original/source.pdf",
                "filename": "source.pdf",
            },
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/keyword-search", data={"query": "indexed"})

    assert response.status_code == 200
    assert 'href="/source-file?path=' in response.text
    assert "/original/source.pdf" in response.text


def test_keyword_search_results_copy_button_targets_full_chunk(monkeypatch):
    """Keyword results should expose lookup metadata for full chunk copy."""
    app_state._state.keyword_search_enabled = True
    app_state._state.keyword_search_pipeline = lambda _query: [
        {
            "doc_id": "row-uuid",
            "score": 1.0,
            "document": {
                "content": "indexed text",
                "path": "/original/source.pdf",
                "filename": "source.pdf",
            },
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/keyword-search", data={"query": "indexed"})

    assert response.status_code == 200
    assert 'class="copy-snippet-btn"' in response.text
    assert 'data-path="row-uuid"' in response.text
    assert 'data-snippet="indexed text"' in response.text
    assert "Copy Chunk" in response.text


def test_process_keyword_results_keeps_multiple_hits_for_same_source_path():
    """Keyword search should show every matching indexed row from a source file."""
    raw_results = [
        {
            "doc_id": "chunk-1",
            "score": 2.0,
            "document": {
                "content": "first matching chunk",
                "path": "/original/source.pdf",
                "filename": "source.pdf",
            },
        },
        {
            "doc_id": "chunk-2",
            "score": 1.5,
            "document": {
                "content": "second matching chunk",
                "path": "/original/source.pdf",
                "filename": "source.pdf",
            },
        },
    ]

    results = result_views._process_keyword_results(raw_results)

    assert len(results) == 2
    assert [result["snippet"] for result in results] == [
        "first matching chunk",
        "second matching chunk",
    ]
    assert {result["path"] for result in results} == {"/original/source.pdf"}


def test_process_keyword_results_uses_source_path_for_flat_whoosh_hits():
    """Flat Whoosh hits should remain clickable when doc_id is absent."""
    raw_results = [
        {
            "score": 1.0,
            "content": "flat indexed chunk",
            "path": "/original/source.pdf",
            "filename": "source.pdf",
        }
    ]

    results = result_views._process_keyword_results(raw_results)

    assert results == [
        {
            "path": "/original/source.pdf",
            "lookup_path": "/original/source.pdf",
            "filename": "source.pdf",
            "snippet": "flat indexed chunk",
            "score": "1.0000",
        }
    ]


def test_process_semantic_results_keeps_multiple_hits_for_same_source_path():
    """Semantic search should show every matching chunk from a source file."""
    raw_results = [
        {
            "_distance": 0.1,
            "source": "/original/source.pdf",
            "title": "source.pdf",
            "content": "first semantic chunk",
        },
        {
            "_distance": 0.2,
            "source": "/original/source.pdf",
            "title": "source.pdf",
            "content": "second semantic chunk",
        },
    ]

    results = result_views._process_semantic_results(raw_results)

    assert len(results) == 2
    assert [result["snippet"] for result in results] == [
        "first semantic chunk",
        "second semantic chunk",
    ]
    assert [result["score"] for result in results] == ["0.9000", "0.8000"]
    assert {result["path"] for result in results} == {"/original/source.pdf"}


def test_process_semantic_results_hides_unavailable_zero_score():
    """Vector backends that report score=0.0 (e.g. model2vec) should not show a score.

    The real search pipeline yields ``SearchResult`` objects whose ``.score`` is 0.0 and
    whose document carries no distance, so displaying "Score: 0.0000" on every hit is
    misleading. Those results should come back with an empty score string.
    """
    raw_results = [
        SimpleNamespace(
            score=0.0,
            doc_id="row-uuid",
            document={
                "source": "/original/source.pdf",
                "title": "source.pdf",
                "content": "semantic result text",
            },
        )
    ]

    results = result_views._process_semantic_results(raw_results)

    assert len(results) == 1
    assert results[0]["snippet"] == "semantic result text"
    assert results[0]["score"] == ""


def test_semantic_search_omits_zero_score_badge(monkeypatch):
    """A zero/unavailable semantic score must not render a "Score:" badge in the page."""
    app_state._state.search_pipeline = lambda _query: [
        SimpleNamespace(
            score=0.0,
            doc_id="row-uuid",
            document={
                "source": "/original/source.pdf",
                "title": "source.pdf",
                "content": "semantic result text",
            },
        )
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/search", data={"query": "semantic"})

    assert response.status_code == 200
    assert "semantic result text" in response.text
    assert "Score: 0.0000" not in response.text
    assert "Score:" not in response.text


def test_semantic_search_page_shows_its_own_result_limit(monkeypatch):
    """The Search page shows DEFAULT_SEARCH_RESULT_LIMIT matches, not more.

    The count is the application's, not the vector store's default and not the
    configurable Ask/keyword count, so a page that renders more rows than the
    constant means the limit slipped out of this application's hands again.
    """
    app_state._state.rag_result_limit = 3
    app_state._state.search_pipeline = lambda _query: [
        {
            "_doc_id": f"row-{index}",
            "source": f"/docs/note-{index}.txt",
            "title": f"note-{index}.txt",
            "content": f"semantic result {index}",
        }
        for index in range(app_state.DEFAULT_SEARCH_RESULT_LIMIT + 5)
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/search", data={"query": "semantic"})

    assert response.status_code == 200
    assert f"Found {app_state.DEFAULT_SEARCH_RESULT_LIMIT} result(s)" in response.text
    assert (
        f"semantic result {app_state.DEFAULT_SEARCH_RESULT_LIMIT - 1}" in response.text
    )
    assert (
        f"semantic result {app_state.DEFAULT_SEARCH_RESULT_LIMIT}" not in response.text
    )


def test_settings_result_count_hint_does_not_claim_semantic_search(monkeypatch):
    """The Ask/keyword count does not govern Semantic Search; don't say it does."""
    client = TestClient(query.app)

    response = client.get("/settings")

    assert response.status_code == 200
    assert "Ask &amp; Keyword Result Count" in response.text
    assert "Semantic Search is not affected" in response.text
    assert f"top {app_state.DEFAULT_SEARCH_RESULT_LIMIT} matches" in response.text


def test_semantic_search_results_match_keyword_result_display(monkeypatch):
    """Semantic results should render source path, snippet, and score like keyword results."""
    app_state._state.show_source_paths = True
    app_state._state.search_pipeline = lambda _query: [
        {
            "_distance": 0.25,
            "_doc_id": "row-uuid",
            "source": "/original/source.pdf",
            "title": "source.pdf",
            "content": "semantic result text",
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/search", data={"query": "semantic"})

    assert response.status_code == 200
    assert 'class="result-title-link"' in response.text
    assert 'href="/source-file?path=' in response.text
    assert "semantic result text" in response.text
    assert "Score: 0.7500" in response.text
    assert "Relevance:" not in response.text


def test_semantic_search_results_hide_source_path_by_default(monkeypatch):
    """Semantic results should not show source paths unless explicitly enabled."""
    app_state._state.search_pipeline = lambda _query: [
        {
            "_distance": 0.25,
            "_doc_id": "row-uuid",
            "source": "/original/source.pdf",
            "title": "source.pdf",
            "content": "semantic result text",
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/search", data={"query": "semantic"})

    assert response.status_code == 200
    assert "/original/source.pdf" not in response.text
    assert 'href="/source-file?path=' not in response.text


def test_chat_response_includes_source_citations(monkeypatch):
    """Ask responses should include display-ready source chunks for trust."""
    app_state._state.chat_pipeline = lambda _message: "Answer from the vault."
    app_state._state.search_pipeline = lambda _message: [
        {
            "_distance": 0.2,
            "_doc_id": "row-uuid",
            "source": "/notes/source.txt",
            "title": "source.txt",
            "content": "Relevant source chunk",
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/chat", data={"message": "What matters?"})

    assert response.status_code == 200
    assert "Answer from the vault." in response.text
    assert 'id="server-citations"' in response.text
    assert "source.txt" in response.text
    assert "Relevant source chunk" in response.text
    assert "Copy Chunk" in response.text
    assert "fetch('/chunk-content?path=" in response.text
    assert '"lookup_path": "row-uuid"' in response.text


def test_chat_citations_hide_source_paths_by_default(monkeypatch):
    """The embedded citations JSON must not leak absolute paths when hidden."""
    app_state._state.chat_pipeline = lambda _message: "Answer from the vault."
    app_state._state.search_pipeline = lambda _message: [
        {
            "_distance": 0.2,
            "_doc_id": "row-uuid",
            "source": "/original/secret-dir/source.txt",
            "title": "source.txt",
            "content": "Relevant source chunk",
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/chat", data={"message": "What matters?"})

    assert response.status_code == 200
    assert "/original/secret-dir/source.txt" not in response.text
    # Chunk lookup still works through the stable row id.
    assert '"lookup_path": "row-uuid"' in response.text


def test_chat_page_offers_keyword_toggle_only_with_whoosh_index():
    """The keyword-boost checkbox should appear only when a Whoosh index exists."""
    client = TestClient(query.app)

    response = client.get("/chat")
    assert response.status_code == 200
    assert 'id="use-keyword-search"' not in response.text

    app_state._state.keyword_search_enabled = True
    response = client.get("/chat")
    assert response.status_code == 200
    assert 'id="use-keyword-search"' in response.text
    assert "Boost retrieval with keyword search" in response.text


def test_chat_uses_keyword_pipeline_when_requested(monkeypatch):
    """Checking the keyword option must route the question to the keyword-augmented pipeline."""
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.keyword_chat_pipeline = lambda _message: {
        "response": "Keyword-augmented answer.",
        "background": [],
        "keyword_hits": 2,
    }
    app_state._state.search_pipeline = lambda _message: []
    app_state._state.keyword_search_enabled = True
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post(
        "/chat", data={"message": "What matters?", "use_keyword_search": "on"}
    )

    assert response.status_code == 200
    assert "Keyword-augmented answer." in response.text
    assert "Plain answer." not in response.text
    # The meta line must confirm the boost so the user can tell it ran.
    assert "keyword search boosted retrieval (2 keyword hits" in response.text


def test_chat_keyword_note_reports_zero_hits(monkeypatch):
    """A boost that found nothing extra must say so instead of looking ignored."""
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.keyword_chat_pipeline = lambda _message: {
        "response": "Keyword-augmented answer.",
        "background": [],
        "keyword_hits": 0,
    }
    app_state._state.search_pipeline = lambda _message: []
    app_state._state.keyword_search_enabled = True
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post(
        "/chat", data={"message": "What matters?", "use_keyword_search": "on"}
    )

    assert response.status_code == 200
    assert "no extra keyword hits" in response.text


def test_chat_without_keyword_option_has_no_keyword_note(monkeypatch):
    """A plain ask must not mention keyword search in the meta line."""
    import re

    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.search_pipeline = lambda _message: []
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/chat", data={"message": "What matters?"})

    assert response.status_code == 200
    match = re.search(r'id="server-answered-by" data-content="([^"]*)"', response.text)
    assert match is not None
    assert "keyword" not in match.group(1)


def test_chat_keyword_citations_show_the_merged_retrieval(monkeypatch):
    """Keyword-boosted Ask must display the chunks the RAG prompt actually used.

    Citations previously came from a separately run vector-only search, so the
    keyword-search hits merged into the prompt never appeared in the browser.
    """
    from talkpipe.search.abstract import SearchResult

    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.keyword_chat_pipeline = lambda _message: {
        "response": "Keyword-augmented answer.",
        "background": [
            SearchResult(
                score=0.9,
                doc_id="vector-row",
                document={
                    "source": "/notes/semantic.txt",
                    "title": "semantic.txt",
                    "content": "Chunk found by vector search",
                },
            ),
            SearchResult(
                score=4.2,
                doc_id="keyword-row",
                document={
                    "source": "/notes/keyword.txt",
                    "title": "keyword.txt",
                    "content": "Chunk found only by keyword search",
                },
            ),
        ],
    }
    app_state._state.search_pipeline = lambda _message: [
        {
            "_distance": 0.1,
            "_doc_id": "vector-row",
            "source": "/notes/semantic.txt",
            "title": "semantic.txt",
            "content": "Chunk found by vector search",
        }
    ]
    app_state._state.keyword_search_enabled = True
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post(
        "/chat", data={"message": "What matters?", "use_keyword_search": "on"}
    )

    assert response.status_code == 200
    assert "Chunk found by vector search" in response.text
    assert "Chunk found only by keyword search" in response.text
    assert '"lookup_path": "keyword-row"' in response.text


def test_chat_falls_back_to_plain_pipeline_without_keyword_pipeline(monkeypatch):
    """Requesting keyword search must degrade gracefully — and say so."""
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.keyword_chat_pipeline = None
    app_state._state.search_pipeline = lambda _message: []
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post(
        "/chat", data={"message": "What matters?", "use_keyword_search": "on"}
    )

    assert response.status_code == 200
    assert "Plain answer." in response.text
    # The degradation must be visible, not silent (issue #19).
    assert "keyword search is unavailable right now" in response.text


def test_chat_page_includes_full_chunk_modal():
    """Ask sources should offer the same full-chunk viewer as search pages."""
    client = TestClient(query.app)

    response = client.get("/chat")

    assert response.status_code == 200
    assert 'id="document-modal"' in response.text
    assert "openDocumentModal" in response.text
    assert "View full chunk" in response.text


def test_search_pages_include_full_chunk_modal():
    """The shared chunk modal must stay present on both search pages."""
    client = TestClient(query.app)

    for path in ("/search", "/keyword-search"):
        response = client.get(path)

        assert response.status_code == 200
        assert 'id="document-modal"' in response.text
        assert "openDocumentModal" in response.text


def test_copy_buttons_work_without_secure_context():
    """Copying must not depend on the secure-context-only Clipboard API.

    navigator.clipboard is undefined on plain-http origins other than
    localhost (e.g. browsing to another machine), so every page needs the
    execCommand fallback helper available."""
    client = TestClient(query.app)

    response = client.get("/chat")

    assert response.status_code == 200
    assert "function copyTextToClipboard" in response.text
    assert "document.execCommand('copy')" in response.text
    # Chunk copies must start the clipboard write synchronously in the click
    # handler (Firefox drops writes once the click's transient user
    # activation is spent, e.g. after an awaited fetch).
    assert "function copyPendingTextToClipboard" in response.text
    assert "copyPendingTextToClipboard(textPromise)" in response.text
    # The page's copy handlers go through the fallback-aware helpers.
    assert "copyTextToClipboard(currentAnswer)" in response.text


def _chat_error_response(monkeypatch, exc: Exception) -> str:
    """Post a chat message whose pipeline raises exc; return the page text."""

    def failing_pipeline(_message):
        raise exc

    app_state._state.chat_pipeline = failing_pipeline
    app_state._state.search_pipeline = lambda _message: []
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)
    response = client.post("/chat", data={"message": "What matters?"})
    assert response.status_code == 200
    return response.text


def test_chat_ollama_connection_error_points_at_settings(monkeypatch):
    """Ollama connection failures should lead with the in-app Settings fix.

    The provider's own message opens with environment variables and a config
    file; the Settings page needs nothing outside the app, so it must be
    offered as the fix rather than as a trailing tip.
    """
    body = _chat_error_response(
        monkeypatch,
        RuntimeError("Failed to connect to Ollama at 'http://localhost:11434'."),
    )
    assert "Set the Ollama server URL on the Settings page" in body
    assert "Connections &amp; credentials" in body
    assert "no environment variable needed" in body
    # The fix comes first, the provider's own text after it.
    assert body.index("Set the Ollama server URL") < body.index("Failed to connect")


def test_chat_missing_openai_key_error_points_at_settings(monkeypatch):
    """Missing OpenAI credentials should lead with the in-app Settings fix."""
    body = _chat_error_response(
        monkeypatch,
        RuntimeError(
            "Could not initialize the OpenAI client: Missing credentials. "
            "Set the OPENAI_API_KEY environment variable."
        ),
    )
    assert "Enter the API key on the Settings page" in body
    assert "Connections &amp; credentials" in body
    assert "no environment variable needed" in body
    assert body.index("Enter the API key") < body.index("Missing credentials")


def test_chat_missing_anthropic_key_error_points_at_settings(monkeypatch):
    """Missing Anthropic credentials should lead with the in-app Settings fix."""
    body = _chat_error_response(
        monkeypatch,
        RuntimeError(
            "Could not initialize the Anthropic client: no API key provided. "
            "Set the ANTHROPIC_API_KEY environment variable."
        ),
    )
    assert "Enter the API key on the Settings page" in body
    assert "no environment variable needed" in body


def test_vault_text_search_default_limit_returns_all_whoosh_results(
    tmp_path, monkeypatch
):
    """VaultTextSearch should not impose a low UI-facing result cap."""
    captured: dict[str, object] = {}

    class _FakeSearchWhoosh:
        def as_function(self, single_in: bool, single_out: bool):
            return lambda _value: []

    def _fake_search_whoosh(**kwargs):
        captured.update(kwargs)
        return _FakeSearchWhoosh()

    monkeypatch.setattr(vault_search, "searchWhoosh", _fake_search_whoosh)
    monkeypatch.setattr(
        vault_search,
        "get_whoosh_index_path",
        lambda _vault_path: str(tmp_path / "fulltext_vault"),
    )

    VaultTextSearch(vault_path=str(tmp_path))

    assert captured["limit"] is None


def test_chunk_content_route_finds_lancedb_row_by_id_and_middle_snippet(monkeypatch):
    """Chunk content route should resolve keyword results sent with LanceDB row ids."""
    app_state._state.vault_path = "/tmp/test-vault"
    full_text = "Introductory text. The matching passage appears in the middle."
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-uuid",
                "document": {
                    "content": full_text,
                    "path": "/notes/source.txt",
                },
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get(
        "/chunk-content",
        params={"path": "row-uuid", "snippet": "matching passage appears"},
    )

    assert response.status_code == 200
    assert response.json() == {"path": "row-uuid", "content": full_text}


def test_chunk_content_route_finds_lancedb_row_by_source_path(monkeypatch):
    """Chunk content route should resolve flat Whoosh results sent by source path."""
    app_state._state.vault_path = "/tmp/test-vault"
    full_text = "Introductory text. The matching passage appears in the middle."
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-uuid",
                "document": {
                    "content": full_text,
                    "source": "/notes/source.txt",
                },
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get(
        "/chunk-content",
        params={"path": "/notes/source.txt", "snippet": "matching passage appears"},
    )

    assert response.status_code == 200
    assert response.json() == {"path": "/notes/source.txt", "content": full_text}


def test_chunk_content_route_falls_back_to_snippet_for_stale_whoosh_id(monkeypatch):
    """Chunk content route should tolerate stale Whoosh ids when snippet matches."""
    app_state._state.vault_path = "/tmp/test-vault"
    full_text = "Introductory text. The matching passage appears in the middle."
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "current-row-uuid",
                "document": {
                    "content": full_text,
                    "source": "/notes/source.txt",
                },
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get(
        "/chunk-content",
        params={"path": "stale-whoosh-uuid", "snippet": "matching passage appears"},
    )

    assert response.status_code == 200
    assert response.json() == {"path": "stale-whoosh-uuid", "content": full_text}


def test_source_file_route_is_disabled_by_default(tmp_path):
    """Source-file endpoint should not expose files unless source paths are enabled."""
    source_file = tmp_path / "source.txt"
    source_file.write_text("source text")
    client = TestClient(query.app)

    response = client.get("/source-file", params={"path": str(source_file)})

    assert response.status_code == 404
    assert response.json() == {"error": "Source file links are disabled."}


def test_source_file_route_blocks_unreferenced_file_when_enabled(tmp_path, monkeypatch):
    """Source-file endpoint should not serve files absent from the vault index."""
    app_state._state.show_source_paths = True
    source_file = tmp_path / "source.txt"
    source_file.write_text("source text")
    monkeypatch.setattr(query, "_indexed_source_paths", lambda _vault_path: set())
    client = TestClient(query.app)

    response = client.get("/source-file", params={"path": str(source_file)})

    assert response.status_code == 404
    assert response.json() == {"error": "Source file is not referenced by this vault."}


def test_source_file_route_serves_referenced_file_when_enabled(tmp_path, monkeypatch):
    """Source-file endpoint should serve only files referenced by the vault index."""
    app_state._state.show_source_paths = True
    source_file = tmp_path / "source.txt"
    source_file.write_text("source text")
    monkeypatch.setattr(
        query,
        "_indexed_source_paths",
        lambda _vault_path: {str(source_file)},
    )
    client = TestClient(query.app)

    response = client.get("/source-file", params={"path": str(source_file)})

    assert response.status_code == 200
    assert response.text == "source text"


def test_search_results_include_open_file_link(monkeypatch):
    """Semantic results should offer an Open link keyed by lookup path."""
    app_state._state.search_pipeline = lambda _query: [
        {
            "_distance": 0.25,
            "_doc_id": "row-uuid",
            "source": "/original/source.pdf",
            "title": "source.pdf",
            "content": "semantic result text",
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/search", data={"query": "semantic"})

    assert response.status_code == 200
    assert 'href="/open-file?path=row-uuid"' in response.text
    # The Open link must not leak the filesystem path when paths are hidden.
    assert "/original/source.pdf" not in response.text


def test_keyword_search_results_include_open_file_link(monkeypatch):
    """Keyword results should offer an Open link keyed by lookup path."""
    app_state._state.keyword_search_enabled = True
    app_state._state.keyword_search_pipeline = lambda _query: [
        {
            "doc_id": "row-uuid",
            "score": 1.0,
            "document": {
                "content": "indexed text",
                "path": "/original/source.pdf",
                "filename": "source.pdf",
            },
        }
    ]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    response = client.post("/keyword-search", data={"query": "indexed"})

    assert response.status_code == 200
    assert 'href="/open-file?path=row-uuid"' in response.text
    assert "/original/source.pdf" not in response.text


def test_search_highlighting_never_parses_snippet_text_as_html():
    """Snippets are document text: highlighting must not turn it into markup.

    Writing the snippet's text back through innerHTML made any HTML inside an
    indexed document live in the results page (an <img onerror=...> ran).
    """
    client = TestClient(query.app)

    for path in ("/search", "/keyword-search"):
        response = client.get(path)

        assert response.status_code == 200
        assert "snippet.innerHTML" not in response.text
        assert "snippet.replaceChildren(" in response.text


def test_chat_answer_rendering_escapes_raw_html():
    """Answers are model output that can echo document text: no raw HTML.

    marked passes raw HTML through by default, and the answer is inserted with
    innerHTML, so the page overrides marked's html and link renderers.
    """
    client = TestClient(query.app)

    response = client.get("/chat")

    assert response.status_code == 200
    assert "marked.use(" in response.text
    assert "html: function (token) { return escapeHtml(token.text); }" in (
        response.text
    )
    assert "javascript|vbscript|data" in response.text


def test_chat_page_offers_open_file_link():
    """Ask citations should link to the source document via /open-file."""
    client = TestClient(query.app)

    response = client.get("/chat")

    assert response.status_code == 200
    assert "'/open-file?path=' + encodeURIComponent(lookupPath)" in response.text


def test_open_file_route_serves_file_by_row_id(tmp_path, monkeypatch):
    """Open-file should resolve a docs-row id to its source file and inline it."""
    source_file = tmp_path / "source.txt"
    source_file.write_text("source text")
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-uuid",
                "document": {"content": "source text", "path": str(source_file)},
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": "row-uuid"})

    assert response.status_code == 200
    assert response.text == "source text"
    assert response.headers["content-disposition"].startswith("inline")


def test_open_file_route_serves_file_by_indexed_path(tmp_path, monkeypatch):
    """Open-file should also accept the indexed path as the lookup key."""
    source_file = tmp_path / "source.txt"
    source_file.write_text("source text")
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-uuid",
                "document": {"content": "source text", "source": str(source_file)},
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": str(source_file)})

    assert response.status_code == 200
    assert response.text == "source text"


def test_open_file_route_downloads_types_browsers_should_not_render(
    tmp_path, monkeypatch
):
    """Types that could run scripts with the app origin must download instead."""
    source_file = tmp_path / "source.html"
    source_file.write_text("<script>alert(1)</script>")
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-uuid",
                "document": {"content": "alert", "path": str(source_file)},
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": "row-uuid"})

    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment")


def test_open_file_route_rejects_unindexed_key(monkeypatch):
    """Open-file must not serve anything the vault index does not reference."""
    monkeypatch.setattr(vault_store, "_load_docs_rows", lambda _vault_path: [])
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": "/etc/passwd"})

    assert response.status_code == 404
    assert response.json() == {"error": "Source file is not referenced by this vault."}


def test_open_file_route_reports_missing_file(tmp_path, monkeypatch):
    """A referenced file absent from this filesystem should explain itself."""
    missing = tmp_path / "gone.txt"
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-uuid",
                "document": {"content": "text", "path": str(missing)},
            }
        ],
    )
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": "row-uuid"})

    assert response.status_code == 404
    assert "re-index" in response.json()["error"]


def test_open_file_route_requires_vault():
    """Open-file should fail cleanly when no vault is selected."""
    app_state._state.vault_path = ""
    client = TestClient(query.app)

    response = client.get("/open-file", params={"path": "row-uuid"})

    assert response.status_code == 400


def test_first_run_redirect_is_not_an_error():
    """With no vault, the landing hint is a status message, not a red alert.

    It is the first thing a new user sees and nothing has failed, so it must
    not arrive as error= (which renders in the danger style, role="alert").
    """
    app_state._state.vault_path = ""
    client = TestClient(query.app)

    for path in ("/", "/search", "/keyword-search", "/chat"):
        response = client.get(path, follow_redirects=False)

        assert response.status_code == 303
        location = response.headers["location"]
        assert location.startswith("/documents?")
        assert "message=Add+a+folder" in location
        assert "error=" not in location


def test_indexed_source_paths_reads_references_from_docs_rows(monkeypatch):
    """Allowed source-file paths should come from indexed docs-row metadata."""
    monkeypatch.setattr(
        vault_store,
        "_load_docs_rows",
        lambda _vault_path: [
            {
                "id": "row-id",
                "document": {
                    "content": "text",
                    "source": "/indexed/source.pdf",
                    "id": "/indexed/source.pdf",
                },
            },
            {"id": "row-id-2", "document": {"path": "/indexed/other.txt"}},
        ],
    )

    assert vault_store._indexed_source_paths("/tmp/test-vault") == {
        "/indexed/source.pdf",
        "/indexed/other.txt",
    }


def test_apply_vault_embedding_config_restores_recorded(tmp_path):
    """Opening a vault should switch the active embedder to its recorded one."""
    from talkpipe_vault.pipelines import vault_metadata

    vault_metadata.record_embedding_config(
        str(tmp_path),
        source="openai",
        model="text-embedding-3-large",
        dimension=3072,
    )
    app_state._state.embedding_source = "leftover"
    app_state._state.embedding_model = "leftover"

    app_state._apply_vault_embedding_config(str(tmp_path))

    assert app_state._state.embedding_source == "openai"
    assert app_state._state.embedding_model == "text-embedding-3-large"


def test_apply_vault_embedding_config_legacy_uses_saved_override(tmp_path):
    """A legacy vault (no record) falls back to the saved override, not leftovers."""
    from talkpipe_vault.apps import user_settings

    user_settings.save_model_overrides(
        embedding_source="ollama", embedding_model="nomic-embed-text"
    )
    # Simulate a different vault having been opened just before.
    app_state._state.embedding_source = "openai"
    app_state._state.embedding_model = "text-embedding-3-large"

    app_state._apply_vault_embedding_config(str(tmp_path))

    assert app_state._state.embedding_source == "ollama"
    assert app_state._state.embedding_model == "nomic-embed-text"


def test_apply_vault_embedding_config_legacy_without_override_is_none(tmp_path):
    """A legacy vault with no saved override leaves the embedder unset (default)."""
    app_state._state.embedding_source = "openai"
    app_state._state.embedding_model = "text-embedding-3-large"

    app_state._apply_vault_embedding_config(str(tmp_path))

    assert app_state._state.embedding_source is None
    assert app_state._state.embedding_model is None


def test_load_saved_model_overrides_drops_unavailable_source():
    """A saved provider that is no longer installed must not brick startup.

    The stale source/model pair falls back to None (TalkPipe config/defaults)
    so init_pipelines can still build pipelines and the server boots.
    """
    from talkpipe_vault.apps import user_settings

    user_settings.save_model_overrides(
        embedding_source="uninstalled-plugin-source",
        embedding_model="some-model",
        chat_source="ollama",
        chat_model="mistral-small",
    )

    app_state.load_saved_model_overrides()

    assert app_state._state.embedding_source is None
    assert app_state._state.embedding_model is None
    # The valid chat override is untouched.
    assert app_state._state.chat_source == "ollama"
    assert app_state._state.chat_model == "mistral-small"


def test_load_saved_model_overrides_keeps_available_source():
    """Valid saved overrides keep working exactly as before."""
    from talkpipe_vault.apps import user_settings

    user_settings.save_model_overrides(
        embedding_source="model2vec",
        embedding_model="minishlab/potion-retrieval-32M",
    )

    app_state.load_saved_model_overrides()

    assert app_state._state.embedding_source == "model2vec"
    assert app_state._state.embedding_model == "minishlab/potion-retrieval-32M"


def test_apply_vault_embedding_config_ignores_unavailable_recorded_source(
    tmp_path, monkeypatch
):
    """A vault recorded with a now-missing embedder falls back instead of raising."""
    monkeypatch.setattr(
        vault_metadata,
        "load_embedding_config",
        lambda path: {"source": "uninstalled-plugin-source", "model": "some-model"},
    )
    app_state._state.embedding_source = "leftover"
    app_state._state.embedding_model = "leftover"

    app_state._apply_vault_embedding_config(str(tmp_path))

    assert app_state._state.embedding_source is None
    assert app_state._state.embedding_model is None


def test_record_vault_embedding_config_writes_sidecar(tmp_path, monkeypatch):
    """Recording should persist source/model (and probed dimension) to the vault."""
    from talkpipe_vault.pipelines import vault_metadata

    monkeypatch.setattr(
        vault_metadata, "probe_embedding_dimension", lambda source, model: 256
    )
    vaults._record_vault_embedding_config(
        str(tmp_path), "model2vec", "minishlab/potion-retrieval-32M"
    )
    embedding = vault_metadata.load_embedding_config(str(tmp_path))
    assert embedding["source"] == "model2vec"
    assert embedding["model"] == "minishlab/potion-retrieval-32M"
    assert embedding["dimension"] == 256


def test_config_status_reports_embedding_mismatch(tmp_path, monkeypatch):
    """The config-status endpoint flags a vault indexed with a different embedder."""
    from talkpipe_vault.pipelines import diagnostics, vault_metadata

    vault_metadata.record_embedding_config(
        str(tmp_path), source="openai", model="text-embedding-3-large"
    )
    app_state._state.vault_path = str(tmp_path)
    # Current embedder differs from what the vault was indexed with.
    app_state._state.embedding_source = "model2vec"
    app_state._state.embedding_model = "minishlab/potion-retrieval-32M"
    monkeypatch.setattr(
        diagnostics,
        "_functional_probe",
        lambda role, key, model, timeout: (True, 384),
    )
    client = TestClient(query.app)

    body = client.get("/api/config-status").json()
    match = next(c for c in body["checks"] if c["name"] == "Embedding ↔ index")
    assert match["status"] == "error"
    assert "text-embedding-3-large" in match["summary"]


def test_documents_page_sends_finished_index_job_to_home():
    """A successful indexing job should land on Home; a failed one stays here."""
    client = TestClient(query.app)

    response = client.get("/documents")

    assert response.status_code == 200
    body = response.text
    # Success: redirect to Home carrying the flash message.
    assert "window.location = '/' + (params.toString() ? '?' + params : '')" in body
    # Failure: reload the Documents page so the error sits next to the form.
    assert "window.location = '/documents?' + params" in body


class TestRetrievalFilter:
    """Saving, gating, and applying the open vault's retrieval filter."""

    DROP_DRAFTS = (
        "| lambdaFilter[expression=\"'draft' not in document.get('content', '')\"]"
    )

    @pytest.fixture(autouse=True)
    def no_pipeline_rebuild(self, monkeypatch):
        """These tests cover storage and gating, not pipeline construction."""
        monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)

    def _save(self, client, **data):
        payload = {"action": "save", "script": self.DROP_DRAFTS}
        payload.update(data)
        return client.post(
            "/vaults/retrieval-filter", data=payload, follow_redirects=False
        )

    def test_save_writes_the_script_into_the_vault(self, tmp_path):
        client = TestClient(query.app)

        response = self._save(client, enabled="1")

        assert response.status_code in (302, 303)
        assert retrieval_filter.load_script(str(tmp_path)) == self.DROP_DRAFTS
        assert user_settings.get_retrieval_filter_flags(str(tmp_path)) == {
            "enabled": True,
            "strict": False,
        }

    def test_save_without_enabling_leaves_the_filter_inert(self, tmp_path):
        client = TestClient(query.app)

        self._save(client)

        assert retrieval_filter.load_script(str(tmp_path)) == self.DROP_DRAFTS
        assert (
            user_settings.get_retrieval_filter_flags(str(tmp_path))["enabled"] is False
        )

    def test_strict_flag_is_persisted(self, tmp_path):
        client = TestClient(query.app)

        self._save(client, enabled="1", strict="1")

        assert user_settings.get_retrieval_filter_flags(str(tmp_path))["strict"] is True

    def test_invalid_script_is_reported_and_not_saved(self, tmp_path):
        client = TestClient(query.app)

        response = self._save(client, script="| noSuchSegmentExists")

        assert response.status_code == 200
        assert "noSuchSegmentExists" in response.text
        assert retrieval_filter.load_script(str(tmp_path)) is None

    def test_validate_reports_success_without_saving(self, tmp_path):
        client = TestClient(query.app)

        response = self._save(client, action="validate")

        assert response.status_code == 200
        assert "compiles" in response.text
        assert retrieval_filter.load_script(str(tmp_path)) is None

    def test_blank_script_asks_for_remove_instead(self, tmp_path):
        client = TestClient(query.app)

        response = self._save(client, script="   ")

        assert response.status_code == 200
        assert "Remove" in response.text

    def test_remove_deletes_the_script_and_its_flags(self, tmp_path):
        client = TestClient(query.app)
        self._save(client, enabled="1")

        response = client.post(
            "/vaults/retrieval-filter",
            data={"action": "remove"},
            follow_redirects=False,
        )

        assert response.status_code in (302, 303)
        assert retrieval_filter.load_script(str(tmp_path)) is None
        assert (
            user_settings.get_retrieval_filter_flags(str(tmp_path))["enabled"] is False
        )

    def test_configuring_without_an_open_vault_is_refused(self):
        app_state._state.vault_path = ""
        client = TestClient(query.app)

        response = self._save(client, enabled="1")

        assert response.status_code in (302, 303)
        assert "Open+a+folder+or+a+vault" in response.headers["location"]


class TestRetrievalFilterSection:
    """The filter must read as a setting of the open vault, not of the app.

    It is stored per vault path, so the page has to say so: issue #25 reported
    that a standalone panel with "enable on this machine" wording read like a
    machine-wide switch covering every vault.
    """

    def _documents_page(self, tmp_path) -> str:
        response = TestClient(query.app).get("/documents")
        assert response.status_code == 200
        return response.text

    def test_section_sits_inside_the_vault_panel(self, tmp_path):
        body = self._documents_page(tmp_path)

        assert body.index('id="retrieval-filter"') > body.index(
            'id="vault-open-progress"'
        )
        assert body.index('id="retrieval-filter"') < body.index("Recent Vaults")

    def test_section_names_the_vault_it_applies_to(self, tmp_path):
        body = self._documents_page(tmp_path)

        assert "Retrieval filter for this vault" in body
        assert str(tmp_path) in body
        assert "It applies to this vault" in body

    def test_enable_checkbox_is_scoped_to_the_vault(self, tmp_path):
        body = self._documents_page(tmp_path)

        assert "on this machine for this vault" in body

    def test_help_offers_the_containment_recipes(self, tmp_path):
        """isIn/isNotIn are shown next to the lambdaFilter recipes (issue #27)."""
        body = self._documents_page(tmp_path)

        assert "isNotIn[field=" in body
        assert "isIn[field=" in body

    def test_section_is_absent_without_an_open_vault(self):
        app_state._state.vault_path = ""

        response = TestClient(query.app).get("/documents")

        assert 'id="retrieval-filter"' not in response.text


class TestLoadActiveFilter:
    """A script only runs when it is present, enabled here, and compiling."""

    DROP_DRAFTS = TestRetrievalFilter.DROP_DRAFTS

    def test_enabled_and_valid_script_is_applied(self, tmp_path):
        retrieval_filter.save_script(str(tmp_path), self.DROP_DRAFTS)
        user_settings.set_retrieval_filter_flags(
            str(tmp_path), enabled=True, strict=False
        )

        assert pipelines._load_active_filter(str(tmp_path)) == self.DROP_DRAFTS
        assert app_state._state.result_filter_active is True

    def test_script_that_is_not_enabled_does_not_run(self, tmp_path):
        """A vault copied from elsewhere must not execute its bundled script."""
        retrieval_filter.save_script(str(tmp_path), self.DROP_DRAFTS)

        assert pipelines._load_active_filter(str(tmp_path)) is None
        assert app_state._state.result_filter_active is False
        assert app_state._state.result_filter_error is None

    def test_broken_script_is_recorded_and_not_applied(self, tmp_path):
        retrieval_filter.save_script(str(tmp_path), "| noSuchSegmentExists")
        user_settings.set_retrieval_filter_flags(
            str(tmp_path), enabled=True, strict=False
        )

        assert pipelines._load_active_filter(str(tmp_path)) is None
        assert app_state._state.result_filter_active is False
        assert "noSuchSegmentExists" in app_state._state.result_filter_error

    def test_vault_without_a_script_is_unfiltered(self, tmp_path):
        assert pipelines._load_active_filter(str(tmp_path)) is None
        assert app_state._state.result_filter_active is False


def _extra_effort_chat_outcome(message):
    outcome = _agent_chat_outcome(message)
    outcome.response = f"Extra-effort answer about {message}."
    return outcome


def test_chat_extra_effort_is_greyed_out_until_use_agent_is_checked(monkeypatch):
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    client = TestClient(query.app)

    assert 'id="use-extra-effort"' not in client.get("/chat").text

    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    app_state._state.agent_chat_extra_pipeline = _extra_effort_chat_outcome
    text = client.get("/chat").text
    assert "Extra Effort" in text
    assert re.search(r'id="use-extra-effort"[^>]*disabled', text)
    # The tooltip names the raised cap: twice the default 8 iterations.
    assert "up to 16 iterations" in text


def _query_options_row(page):
    """The markup of the page's one row of query options."""
    start = page.index('<div class="query-options">')
    return page[start : page.index("</div>", start)]


def test_chat_options_share_one_row_with_the_ask_button(monkeypatch):
    # The options sit in one wrapping row beside the Ask button rather than
    # stacked between the question and the answer.
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.keyword_search_enabled = True
    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    client = TestClient(query.app)

    page = client.get("/chat").text
    row = _query_options_row(page)
    for box in ("use-keyword-search", "use-agent", "use-extra-effort"):
        assert f'id="{box}"' in row
    assert page.count('class="query-option"') == 3
    controls = page[page.index('<div class="ask-controls">') :]
    assert controls.index(row) < controls.index('id="ask-btn"')
    # The long explanations moved into the tooltips.
    assert "let an agent gather the context; slower" not in page


def test_search_options_share_one_row(monkeypatch):
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.agent_search_pipeline = _agent_outcome
    app_state._state.result_filter_active = True
    client = TestClient(query.app)

    row = _query_options_row(client.get("/search").text)
    for box in ("use_agent", "use_extra_effort", "apply_filter"):
        assert f'name="{box}"' in row


def test_chat_extra_effort_runs_the_raised_cap_agent_only_with_use_agent(monkeypatch):
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.chat_pipeline = lambda _message: "Plain answer."
    app_state._state.search_pipeline = lambda _message: []
    app_state._state.agent_chat_pipeline = _agent_chat_outcome
    app_state._state.agent_chat_extra_pipeline = _extra_effort_chat_outcome
    client = TestClient(query.app)

    response = client.post(
        "/chat",
        data={"message": "podman", "use_agent": "on", "use_extra_effort": "on"},
    )
    assert "Extra-effort answer about podman." in response.text
    assert "Extra Effort · Agent judged it had enough" in response.text

    response = client.post("/chat", data={"message": "podman", "use_agent": "on"})
    assert "Agent answer about podman." in response.text
    assert "Extra Effort ·" not in response.text

    # Without Use Agent the box means nothing: the plain pipeline answers.
    response = client.post(
        "/chat", data={"message": "podman", "use_extra_effort": "on"}
    )
    assert "Plain answer." in response.text


def test_search_extra_effort_runs_the_raised_cap_agent(monkeypatch):
    from talkpipe_vault.pipelines.agent_search import AgentSearchOutcome

    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)
    monkeypatch.setattr(query, "_update_document_counts", lambda vault_path: None)
    app_state._state.search_pipeline = lambda _query: []
    app_state._state.agent_search_pipeline = _agent_outcome
    app_state._state.agent_search_extra_pipeline = lambda text: AgentSearchOutcome(
        results=[], note="Agent hit the 16-iteration cap: kept 0 chunks."
    )
    client = TestClient(query.app)

    page = client.get("/search").text
    assert re.search(r'name="use_extra_effort"[^>]*disabled', page)

    response = client.post(
        "/search", data={"query": "podman", "use_agent": "1", "use_extra_effort": "1"}
    )
    assert "Extra Effort: Agent hit the 16-iteration cap" in response.text
    # The agent box stays checked, so Extra Effort comes back enabled and checked.
    assert not re.search(r'name="use_extra_effort"[^>]*disabled', response.text)

    response = client.post("/search", data={"query": "podman", "use_agent": "1"})
    assert "Agent judged it had enough" in response.text
