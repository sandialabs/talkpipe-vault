"""VaultService: the TUI's in-process facade over the web app's helpers.

These tests run the real pipelines where they are cheap (model2vec embeddings
are in-process) and stub the LLM for Ask, mirroring the web-app tests.
"""

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from talkpipe_vault.apps import folders as folder_mode
from talkpipe_vault.apps import query, user_settings
from talkpipe_vault.apps import state as app_state
from talkpipe_vault.tui.service import VaultService
from tests.conftest import build_docs_vault

SAMPLE_DOCS = Path(__file__).resolve().parents[1] / "sampledocs"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv(user_settings.VAULT_HOME_ENV, str(tmp_path / "home"))
    monkeypatch.delenv("TALKPIPE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("TALKPIPE_DOCUMENT_ROOTS", raising=False)
    _drop_folder_scheduler()  # one left stopped by another test indexes nothing
    yield
    # The service works on the module-level singleton; leave it empty.
    VaultService()._clear_vault()
    _drop_folder_scheduler()


def _drop_folder_scheduler():
    if app_state._folder_scheduler is not None:
        app_state._folder_scheduler.stop()
        app_state._folder_scheduler = None


@pytest.fixture(scope="module")
def sample_vault(tmp_path_factory):
    vault = tmp_path_factory.mktemp("vault")
    build_docs_vault(SAMPLE_DOCS / "*", vault)
    return str(vault)


def _wait(status, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = status()
        if not snap["running"]:
            return snap
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_startup_without_vault_reports_no_vault():
    service = VaultService()
    outcome = service.startup("")
    assert outcome["ok"]
    assert not outcome.get("vault_path")
    assert service.status()["vault_path"] == ""


def test_startup_opens_vault_and_remembers_it(sample_vault):
    service = VaultService()
    outcome = service.startup(sample_vault)
    assert outcome["ok"], outcome
    status = service.status()
    assert status["vault_path"] == sample_vault
    assert status["chunks"] == 3
    assert status["keyword_search_enabled"] is False
    assert user_settings.get_recent_vaults()[0] == sample_vault
    assert service.recent_vaults()[0]["open"] is True


def test_startup_resume_uses_most_recent_vault(sample_vault):
    user_settings.remember_vault(sample_vault)
    service = VaultService()
    outcome = service.startup("", resume=True)
    assert outcome["ok"]
    assert "most recently used" in outcome["message"]
    assert service.vault_path == sample_vault


def test_startup_rejects_unsupported_layout(tmp_path):
    legacy = tmp_path / "legacy"
    (legacy / "vector_vault").mkdir(parents=True)
    service = VaultService()
    outcome = service.startup(str(legacy))
    assert not outcome["ok"]
    assert "vector_vault" in outcome["error"] or "legacy" in outcome["error"].lower()


def test_semantic_search_and_chunk_text(sample_vault):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    outcome = service.semantic_search("what is the sample document about")
    assert outcome["ok"], outcome
    assert len(outcome["results"]) == 3
    first = outcome["results"][0]
    assert {"filename", "snippet", "lookup_path", "score", "path"} <= set(first)
    chunk = service.chunk_text(first["lookup_path"], first["snippet"])
    assert chunk["ok"], chunk
    assert "Heading" in chunk["content"]
    source = service.source_file(first["lookup_path"])
    assert source["ok"], source
    assert Path(source["path"]).name.startswith("SampleDocument")
    assert service.semantic_search("   ")["results"] == []


def test_search_without_vault_fails_cleanly():
    service = VaultService()
    service.startup("")
    assert not service.semantic_search("x")["ok"]
    assert not service.keyword_search("x")["ok"]
    assert not service.ask("x")["ok"]
    assert not service.refresh()["ok"]
    assert not service.start_fulltext_index()["ok"]


def test_fulltext_index_then_keyword_search(sample_vault):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    no_index = service.keyword_search("heading")  # no index yet
    assert not no_index["ok"]
    # The message points at the button on the same tab, not the web page.
    assert "button above" in no_index["error"]
    started = service.start_fulltext_index()
    assert started["ok"], started
    snap = _wait(service.fulltext_status)
    assert snap["error"] is None
    assert snap["total_docs"] == 3
    assert service.status()["keyword_search_enabled"] is True
    outcome = service.keyword_search("heading")
    assert outcome["ok"], outcome
    assert outcome["results"]
    assert outcome["results"][0]["score"]


def test_ask_uses_chat_pipeline_and_citations(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    monkeypatch.setattr(
        service.state,
        "chat_pipeline",
        lambda q: f"Answer to {q}\n\nSources:\n- /x/y.txt",
    )
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))
    outcome = service.ask("What is it?")
    assert outcome["ok"], outcome
    assert outcome["answer"].startswith("Answer to What is it?")
    assert "- y.txt" in outcome["answer"]  # paths stripped without --show-source-paths
    assert outcome["citations"]
    assert "path" not in outcome["citations"][0]
    assert "Answered by" not in outcome["answered_by"]
    assert "/" in outcome["answered_by"]


def _agent_chat_outcome(message):
    from talkpipe.search.abstract import SearchResult

    from talkpipe_vault.pipelines.agent_search import AgentChatOutcome

    return AgentChatOutcome(
        results=[
            SearchResult(score=0.9, doc_id="row-1", document={"content": "kept chunk"})
        ],
        note="Agent judged it had enough to answer (covers the question): kept 1 chunk after 2 searches, ignored 3.",
        trace=["agent → vector_search(query='x')", "agent · keep c1 — on topic"],
        response=f"Agent answer to {message}",
    )


def test_ask_with_the_agent_answers_from_its_selection(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    monkeypatch.setattr(service.state, "chat_pipeline", lambda q: "Plain answer.")
    monkeypatch.setattr(service.state, "agent_chat_pipeline", _agent_chat_outcome)
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))

    outcome = service.ask("What is it?", use_agent=True)

    assert outcome["ok"], outcome
    assert outcome["answer"] == "Agent answer to What is it?"
    assert [c["snippet"] for c in outcome["citations"]] == ["kept chunk"]
    assert "Agent judged it had enough" in outcome["answered_by"]
    assert outcome["trace"][-1].endswith("on topic")


def test_ask_says_when_the_agent_is_unavailable(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    monkeypatch.setattr(service.state, "chat_pipeline", lambda q: "Plain answer.")
    monkeypatch.setattr(service.state, "agent_chat_pipeline", None)
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))

    outcome = service.ask("What is it?", use_agent=True)

    assert outcome["ok"], outcome
    assert outcome["answer"] == "Plain answer."
    assert "the agent is unavailable right now" in outcome["answered_by"]
    assert outcome["trace"] == []


def test_semantic_search_with_the_agent_reports_its_trace(sample_vault, monkeypatch):
    from talkpipe_vault.pipelines.agent_search import AgentSearchOutcome

    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    plain_calls = []

    def select(text):
        return AgentSearchOutcome(
            results=_agent_chat_outcome(text).results,
            note="Agent stopped on its own: kept 1 of 5 chunks after 1 search, ignored 2.",
            trace=["agent → vector_search(query='x')"],
        )

    monkeypatch.setattr(
        service.state, "search_pipeline", lambda t: plain_calls.append(t) or []
    )
    monkeypatch.setattr(service.state, "agent_search_pipeline", select)
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))

    outcome = service.semantic_search("heading", use_agent=True)

    assert outcome["ok"], outcome
    assert plain_calls == []
    assert [r["snippet"] for r in outcome["results"]] == ["kept chunk"]
    assert outcome["note"].startswith("Agent stopped on its own")
    assert outcome["trace"] == ["agent → vector_search(query='x')"]


def test_status_reports_agent_availability(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    monkeypatch.setattr(service.state, "agent_search_pipeline", None)
    monkeypatch.setattr(service.state, "agent_chat_pipeline", None)
    assert service.status()["agent_search_available"] is False
    assert service.status()["agent_chat_available"] is False

    monkeypatch.setattr(service.state, "agent_search_pipeline", lambda t: None)
    monkeypatch.setattr(service.state, "agent_chat_pipeline", lambda t: None)
    assert service.status()["agent_search_available"] is True
    assert service.status()["agent_chat_available"] is True


def test_save_settings_persists_the_agent_counts(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    monkeypatch.setattr(query, "_refresh_pipelines", lambda force=False: None)

    assert service.save_settings(
        agent_search_result_count="4", agent_search_iterations="6"
    )["ok"]
    assert service.state.agent_search_result_count == 4
    assert service.state.agent_search_iterations == 6
    view = service.settings_view()
    assert view["overrides"]["agent_search_result_count"] == 4
    assert view["models"]["agent_search_iterations"] == 6

    outcome = service.save_settings(agent_search_result_count="0")
    assert not outcome["ok"]
    assert "Agent chunk limit must be at least 1." in outcome["error"]


def test_ask_error_adds_connection_tip(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]

    def boom(_q):
        raise RuntimeError("ollama: connection refused")

    monkeypatch.setattr(service.state, "chat_pipeline", boom)
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))
    outcome = service.ask("hi")
    assert not outcome["ok"]
    # The in-app fix comes first; the library's environment-variable advice after.
    assert outcome["error"].startswith("Set the Ollama server URL on the Settings tab")
    assert "connection refused" in outcome["error"]


def test_open_vault_creates_and_confirms_non_vault_folders(tmp_path):
    service = VaultService()
    service.startup("")
    new = tmp_path / "fresh-vault"
    outcome = service.open_vault(str(new))
    assert outcome["ok"], outcome
    assert outcome["created"] is True
    assert service.vault_path == str(new)

    messy = tmp_path / "messy"
    messy.mkdir()
    (messy / "notes.txt").write_text("hello")
    outcome = service.open_vault(str(messy))
    assert not outcome["ok"]
    assert outcome["needs_confirm"] is True
    assert outcome["entry_count"] == 1
    outcome = service.open_vault(str(messy), confirm_non_vault=True)
    assert outcome["ok"], outcome
    assert "already holds files" in outcome["message"]
    assert not service.open_vault("")["ok"]


def test_delete_vault_rules(tmp_path):
    service = VaultService()
    service.startup("")
    victim = tmp_path / "victim"
    assert service.open_vault(str(victim))["ok"]
    other = tmp_path / "other"
    assert service.open_vault(str(other))["ok"]  # now victim is not the open one
    assert not service.delete_vault(str(tmp_path / "unknown"))["ok"]
    assert not service.delete_vault(str(other))["ok"]  # currently open
    outcome = service.delete_vault(str(victim))
    assert outcome["ok"], outcome
    assert not victim.exists()
    assert str(victim) not in user_settings.get_recent_vaults()


def test_list_directories_matches_web_api(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / ".hidden").mkdir()
    service = VaultService()
    listing = service.list_directories(str(tmp_path))
    assert listing["ok"]
    assert listing["directories"] == ["a", "b"]
    assert listing["path"] == str(tmp_path)
    bad = service.list_directories(str(tmp_path / "nope"))
    assert not bad["ok"]
    assert "error" in bad


def test_start_indexing_validates_then_indexes(tmp_path):
    service = VaultService()
    service.startup("")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "one.txt").write_text("The quick brown fox jumps over the lazy dog. " * 5)
    vault = tmp_path / "vault"
    assert not service.start_indexing("", "")["ok"]
    assert not service.start_indexing(str(tmp_path / "missing"), str(vault))["ok"]
    assert not service.start_indexing(str(docs), str(docs))["ok"]  # vault == source
    outcome = service.start_indexing(str(docs), str(vault))
    assert outcome["ok"], outcome
    assert "Created vault" in outcome["message"]
    snap = _wait(service.index_status, timeout=180)
    assert snap["error"] is None, snap
    assert snap["chunks"] >= 1
    service.refresh()
    assert service.status()["chunks"] >= 1
    assert service.vault_embedding_record()["source"]
    # A second run into the open vault needs no vault argument.
    outcome = service.start_indexing(str(docs), overwrite=True)
    assert outcome["ok"], outcome
    _wait(service.index_status, timeout=180)


def test_settings_round_trip(sample_vault):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    view = service.settings_view()
    assert "model2vec" in view["embedding_sources"]
    assert view["models"]["embedding_model"]
    assert {c["key"] for c in view["credentials"]} >= {
        "openai_api_key",
        "ollama_server_url",
    }

    assert not service.save_settings(chunk_size="abc")["ok"]
    assert not service.save_settings(shingle_size="3", shingle_overlap="5")["ok"]
    outcome = service.save_settings(
        chat_source="ollama", chat_model="llama3.2", rag_result_limit="7"
    )
    assert outcome["ok"], outcome
    view = service.settings_view()
    assert view["overrides"]["chat_model"] == "llama3.2"
    assert view["overrides"]["rag_result_limit"] == 7
    assert (
        json.loads(Path(view["settings_file"]).read_text())["chat_model"] == "llama3.2"
    )

    outcome = service.save_credentials({"ollama_server_url": "http://example:11434"})
    assert outcome["ok"], outcome
    creds = {c["key"]: c for c in service.settings_view()["credentials"]}
    assert creds["ollama_server_url"]["value"] == "http://example:11434"


def test_config_status_without_probe(sample_vault):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    report = service.config_status(probe=False)
    names = [c["name"] for c in report["checks"]]
    assert "Embeddings provider" in names[0] or "Embeddings" in names[0]
    assert report["overall"]


def test_retrieval_filter_lifecycle(sample_vault):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    assert service.filter_view()["available"] is True
    assert not service.save_filter(
        action="save", script="", enabled=True, strict=False
    )["ok"]
    bad = service.save_filter(
        action="validate", script="INPUT FROM (", enabled=True, strict=False
    )
    assert not bad["ok"]
    ok_script = '| lambdaFilter[expression="score > 0.5"]'
    good = service.save_filter(
        action="validate", script=ok_script, enabled=True, strict=False
    )
    assert good["ok"], good
    # Saving without enabling says how to turn it on rather than looking done.
    saved_off = service.save_filter(
        action="save", script=ok_script, enabled=False, strict=False
    )
    assert saved_off["ok"], saved_off
    assert "not enabled" in saved_off["message"]
    assert "Enabled on this machine" in saved_off["message"]
    assert service.filter_view()["enabled"] is False
    saved = service.save_filter(
        action="save", script=ok_script, enabled=True, strict=False
    )
    assert saved["ok"], saved
    assert service.filter_view()["enabled"] is True
    assert service.status()["filter_active"] is True
    removed = service.save_filter(
        action="remove", script="", enabled=False, strict=False
    )
    assert removed["ok"]
    assert service.filter_view()["script"] == ""


def test_service_never_touches_the_web_app_module_state_shape():
    """The facade only reads/writes AppState fields that exist on the web app."""
    service = VaultService()
    for attr in (
        "vault_path",
        "search_pipeline",
        "chat_pipeline",
        "keyword_search_enabled",
    ):
        assert hasattr(app_state._state, attr)
    assert service.state is app_state._state


def test_startup_resume_names_the_missing_vault_it_skipped(sample_vault, tmp_path):
    gone = tmp_path / "gone-vault"
    user_settings.remember_vault(sample_vault)
    user_settings.remember_vault(str(gone))  # most recent, but not on disk
    service = VaultService()
    outcome = service.startup("", resume=True)
    assert outcome["ok"]
    assert service.vault_path == sample_vault
    assert str(gone) in outcome["message"]
    assert "no longer exists" in outcome["message"]


def test_status_reports_full_text_index_older_than_the_vault(sample_vault):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]
    assert service.status()["keyword_index_stale"] is False  # no index at all
    assert service.start_fulltext_index()["ok"]
    assert _wait(service.fulltext_status)["error"] is None
    assert service.status()["keyword_index_stale"] is False
    # Documents indexed after the full-text index was built (e.g. by
    # vault-server) make it stale until it is rebuilt.
    newest = time.time() + 1
    for entry in Path(sample_vault, "docs.lance").rglob("*"):
        if entry.is_file():
            os.utime(entry, (newest, newest))
    assert service.status()["keyword_index_stale"] is True
    outcome = service.keyword_search("nothing-matches-this")
    assert outcome["ok"]
    assert "out of date" in outcome["note"]
    assert "Rebuild full-text index" in outcome["empty_text"]
    time.sleep(1.1)  # so the rebuilt index is newer than the touched table
    assert service.start_fulltext_index()["ok"]
    assert _wait(service.fulltext_status)["error"] is None
    assert service.status()["keyword_index_stale"] is False


def test_startup_searches_a_documents_folder_in_place(tmp_path):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# a\n")
    service = VaultService()
    outcome = service.startup(str(docs))
    assert outcome["ok"], outcome
    assert outcome["folders"]
    assert service.state.folders == [str(docs.resolve())]
    assert not (docs / "docs.lance").exists()


def test_status_counts_a_folders_chunks_once_background_indexing_ends(tmp_path):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# Lighthouse\n\nThe keeper logged a storm.\n")
    service = VaultService()
    assert service.startup(str(docs))["ok"]
    deadline = time.monotonic() + 60
    while not all(folder["complete"] for folder in service.folders()):
        assert time.monotonic() < deadline, service.folders()
        time.sleep(0.1)
    # As a startup that finished before the indexer did leaves it; with no
    # search or refresh since, the header must still follow the indexer.
    service.state.shingled_chunks_count = 0
    assert service.status()["chunks"] >= 1


def test_keyword_results_over_several_folders_say_how_scores_compare(tmp_path):
    folders = []
    for name in ("notes", "papers"):
        root = tmp_path / name
        root.mkdir()
        (root / "a.md").write_text(f"# {name}\n\nThe lighthouse keeper's {name}.\n")
        folders.append(str(root))
    service = VaultService()
    assert service.startup("", folders=folders)["ok"]
    deadline = time.monotonic() + 60
    while not all(folder["complete"] for folder in service.folders()):
        assert time.monotonic() < deadline, service.folders()
        time.sleep(0.1)
    service.state.last_refresh_time = 0.0  # pipelines built before the index
    outcome = service.keyword_search("lighthouse")
    assert outcome["ok"], outcome
    assert len(outcome["results"]) == 2
    assert outcome["note"] == "scores compare within a folder"


def test_keyword_search_before_a_folders_index_exists_says_it_is_coming(
    tmp_path, monkeypatch
):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# a\n\nThe lighthouse.\n")
    service = VaultService()
    assert service.startup(str(docs))["ok"]
    # Pipelines last built before the keyword index existed (the refresh is
    # throttled): no full-text index button to point at in folder mode.
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))
    monkeypatch.setattr(service.state, "keyword_search_enabled", False)
    outcome = service.keyword_search("lighthouse")
    assert not outcome["ok"]
    assert "starts shortly" in outcome["error"]
    assert "button" not in outcome["error"]


def test_startup_asks_before_making_a_documents_folder_a_vault(tmp_path):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# a\n")
    (docs / "b.md").write_text("# b\n")
    service = VaultService()
    outcome = service.startup(str(docs), as_vault=True)
    assert not outcome["ok"]
    assert outcome["needs_confirm"]
    assert outcome["confirm_path"] == str(docs)
    assert outcome["entry_count"] == 2
    assert service.vault_path == ""
    # Confirmed, the same call opens it (the Vault form's flow).
    confirmed = service.startup(str(docs), confirm_non_vault=True, as_vault=True)
    assert confirmed["ok"], confirmed
    assert service.vault_path == str(docs)


def test_startup_reports_what_it_is_waiting_on(tmp_path):
    seen: list[str] = []
    service = VaultService()
    outcome = service.startup(str(tmp_path / "new-vault"), progress=seen.append)
    assert outcome["ok"], outcome
    assert len(seen) == 1
    assert "loading the embedding model model2vec/" in seen[0]
    assert str(tmp_path / "new-vault") in seen[0]


def test_opening_note_mentions_the_download_when_the_model_is_not_cached(
    monkeypatch,
):
    from talkpipe_vault.pipelines import diagnostics

    service = VaultService()
    monkeypatch.setattr(
        diagnostics, "_model2vec_cache_state", lambda _model: ("absent", None)
    )
    note = service.opening_note("/tmp/v")
    assert "downloaded from Hugging Face" in note
    assert "130 MB" in note
    monkeypatch.setattr(
        diagnostics, "_model2vec_cache_state", lambda _model: ("ready", "/cache")
    )
    assert "downloaded" not in service.opening_note("/tmp/v")


def test_startup_explains_an_unusable_parent(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("not a folder")
    outcome = VaultService().startup(str(blocker / "vault"))
    assert not outcome["ok"]
    assert f"the parent {blocker} is a file, not a folder" in outcome["error"]

    if os.geteuid() == 0:  # pragma: no cover - root can write anywhere
        pytest.skip("permissions do not apply to root")
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    sealed.chmod(0o555)
    try:
        outcome = VaultService().startup(str(sealed / "missing" / "vault"))
    finally:
        sealed.chmod(0o755)
    assert not outcome["ok"]
    assert f"the parent folder {sealed / 'missing'} does not exist" in outcome["error"]
    assert "Permission denied" in outcome["error"]


def test_ask_timeout_names_the_ollama_server(sample_vault, monkeypatch):
    service = VaultService()
    assert service.startup(sample_vault)["ok"]

    def slow(_q):
        raise TimeoutError("timed out")

    monkeypatch.setattr(service.state, "chat_pipeline", slow)
    monkeypatch.setattr(service.state, "last_refresh_time", float("inf"))
    monkeypatch.setenv("TALKPIPE_OLLAMA_SERVER_URL", "http://10.255.255.1:11434")
    monkeypatch.setattr(
        query,
        "_effective_models",
        lambda _state: {"chat_source": "ollama", "chat_model": "m"},
    )
    outcome = service.ask("hello")
    assert not outcome["ok"]
    assert "http://10.255.255.1:11434" in outcome["error"]
    assert "Settings tab (F6)" in outcome["error"]
    assert "timed out" in outcome["error"]


def test_source_file_reports_whether_it_is_text(tmp_path):
    from talkpipe_vault.tui.service import looks_like_text

    csv = tmp_path / "rows.csv"
    csv.write_text("a,b\n1,2\n")
    binary = tmp_path / "blob.bin"
    binary.write_bytes(bytes(range(256)))
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    assert looks_like_text(csv)
    assert not looks_like_text(binary)
    assert looks_like_text(empty)
    assert not looks_like_text(tmp_path / "missing.txt")


def test_save_credentials_normalises_server_urls(sample_vault):
    service = VaultService()
    service.startup(sample_vault)
    outcome = service.save_credentials({"ollama_server_url": "ollama.example:11434/"})
    assert outcome["ok"]
    assert "Added http://" in outcome["message"]
    creds = {c["key"]: c for c in service.settings_view()["credentials"]}
    assert creds["ollama_server_url"]["value"] == "http://ollama.example:11434"

    outcome = service.save_credentials({"openai_base_url": "ftp://llm.example/v1"})
    assert not outcome["ok"]
    assert outcome["error"].startswith("OpenAI base URL:")
    assert "http://host:port" in outcome["error"]
    outcome = service.save_credentials({"ollama_server_url": "http://"})
    assert not outcome["ok"]
    assert "no host" in outcome["error"]
    # A blank value still clears the field.
    outcome = service.save_credentials({"ollama_server_url": ""})
    assert outcome["ok"]
    creds = {c["key"]: c for c in service.settings_view()["credentials"]}
    assert not creds["ollama_server_url"]["value"]


def test_vault_deleted_underneath_is_reported_not_recreated(sample_vault, tmp_path):
    import shutil

    vault = tmp_path / "vault"
    shutil.copytree(sample_vault, vault)
    service = VaultService()
    assert service.startup(str(vault))["ok"]
    assert service.status()["chunks"] > 0
    assert service.vault_gone_note() == ""
    shutil.rmtree(vault)
    assert "no longer on disk" in service.vault_gone_note()
    outcome = service.semantic_search("python")
    assert not outcome["ok"]
    assert "no longer on disk" in outcome["error"]
    assert not service.keyword_search("python")["ok"]
    assert "no longer on disk" in service.ask("what?")["error"]
    outcome = service.refresh()
    assert not outcome["ok"]
    assert "Ctrl+R" in outcome["error"]


def test_folder_index_without_vectors_yet_is_not_reported_gone(tmp_path):
    # Keyword chunks are counted before the first vectors create docs.lance.
    from talkpipe_vault.pipelines import folder_index

    index = tmp_path / "notes" / ".tpvault"
    index.mkdir(parents=True)
    status = index / folder_index.STATUS_FILENAME
    status.write_text(json.dumps({"files_keyword": 1, "files_embedded": 0}))
    service = VaultService()
    service.state.vault_path = str(index)
    service.state.shingled_chunks_count = 1
    assert service.vault_gone_note() == ""
    # Once vectors were written, a missing docs table is a lost index.
    status.write_text(json.dumps({"files_keyword": 1, "files_embedded": 1}))
    assert "has lost its index" in service.vault_gone_note()
    # And a deleted index is gone whatever its last status said.
    shutil.rmtree(index)
    assert "no longer on disk" in service.vault_gone_note()


def test_semantic_search_waits_for_a_folders_first_vectors(tmp_path, monkeypatch):
    from talkpipe_vault.pipelines import folder_index
    from talkpipe_vault.tui.service import SEMANTIC_SEARCH_WAITING

    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# Lighthouse\n\nThe keeper logged a storm.\n")
    service = VaultService()
    assert service.startup(str(docs))["ok"]
    monkeypatch.setattr(folder_index, "vectors_started", lambda path: False)
    assert service.status()["semantic_search_waiting"]
    outcome = service.semantic_search("storm")
    assert not outcome["ok"]
    assert outcome["error"] == SEMANTIC_SEARCH_WAITING


def test_ask_says_indexing_just_started(tmp_path, monkeypatch):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# Lighthouse\n\nThe keeper logged a storm.\n")
    service = VaultService()
    assert service.startup(str(docs))["ok"]
    monkeypatch.setattr(
        folder_mode, "ask_waiting", lambda state: folder_mode.ASK_WAITING
    )
    outcome = service.ask("What did the keeper log?")
    assert outcome["ok"]
    assert outcome["answer"] == folder_mode.ASK_WAITING
    assert outcome["answered_by"] == ""


def test_startup_reopens_the_last_sessions_folders(tmp_path):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# Lighthouse\n\nThe keeper logged a storm.\n")
    assert VaultService().startup()["message"].startswith("No vault selected yet")
    user_settings.set_open_folders([str(docs)])
    user_settings.set_last_session(user_settings.SESSION_FOLDERS)
    service = VaultService()
    outcome = service.startup()
    assert outcome["ok"]
    assert outcome["folders"]
    assert "(last session)" in outcome["message"]
    assert service.state.folders == [str(docs.resolve())]


def test_close_and_open_a_folder_from_the_service(tmp_path):
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# a\n")
    service = VaultService()
    assert service.startup(str(docs))["ok"]
    root = str(docs.resolve())

    outcome = service.close_folder(root)
    assert outcome["ok"], outcome
    assert service.state.folders == []
    [entry] = service.folders()
    assert entry["closed"]
    assert entry["progress"] == folder_mode.FOLDER_CLOSED_PROGRESS
    assert root not in service.recent_folders()
    assert not service.status()["folder_mode"]

    outcome = service.open_folder(root)
    assert outcome["ok"], outcome
    assert service.state.folders == [root]
    assert not service.folders()[0]["closed"]
    assert not service.open_folder(root)["ok"]
