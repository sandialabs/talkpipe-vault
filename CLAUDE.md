# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Coding conventions
- When commenting segments or sources, do not include the parameters in the code comment.
  Include a description of the data structure that it expects.
- For sources and segments, parameters should be defined using the Annotated typing convention.
- Every source and segment says what it is for and what it takes and emits, under its
  `@register_...` line: `@declare_category` (with a `title` and `words`) and `@declare_io` with a
  signature from `pipelines/declared.py`, and `@declare_check` where a step can be checked before
  it runs. `tests/talkpipe_vault/test_declarations.py` fails for one without them. After changing
  what a component emits, run `TALKPIPE_CHECK_SIGNATURES=1 pytest`.
- Commit messages must not include attribution to Claude (no "Co-Authored-By: Claude"
  trailers or "Generated with Claude Code" lines).

## Project Overview

TalkPipe Vault is an AI-powered personal information assistant: a web application for turning
folders of documents into a searchable vault (semantic search, keyword search, RAG Q&A). It is
built on the TalkPipe framework and demonstrates real-world usage of its composable pipelines.

- **Package**: `talkpipe-vault`
- **Module**: `talkpipe_vault`
- **Python**: 3.11.4+ required
- **TalkPipe**: >=1.5.0b2 (`talkpipe[libraries]`: every provider and reader, without the Composer's Qt that `all` includes; the `dev` extra adds `talkpipe[composer]`. 1.5 is what the components' categories, item types, checks and the Composer recipes need; ships `py.typed`, so mypy checks against its real signatures)
- **talkpipe-agents**: >=0.5.0b1 (from PyPI) — the `llmAgent`/Strands layer and the findings loop
  behind agent search. No `py.typed`, so it is in the mypy `ignore_missing_imports` list.
- **Status**: Alpha (active development)
- **License**: Apache 2.0

## Source Code Structure

```
src/talkpipe_vault/
├── __init__.py                 # Package initialization
├── initialize_plugin.py        # talkpipe.plugins entry point (no-op; entry points do the work)
├── watchdog.py                 # File system monitoring (fileWatcher source); path_matches, the pattern matching the watcher and folder mode share
├── recipes.py                  # The vault's ChatterLang Composer recipes, as plain data (no Qt)
├── composer.py                 # talkpipe.composer.recipes entry point: the recipes as Composer Recipe objects (imports Qt; only the Composer loads it)
├── samples/notes/              # Four made-up notes the recipes index and search
├── apps/
│   ├── query.py                # FastAPI web application: routes, page rendering, run_app; re-exports the modules below
│   ├── state.py                # AppState + _state singleton, effective settings, the folder scheduler and index paths, config status
│   ├── pipelines.py            # init_pipelines / _refresh_pipelines: builds every pipeline on the state
│   ├── folders.py              # Folder mode glue both interfaces share (add/close/remove, status, notices, lookups)
│   ├── vaults.py               # Named vaults: open/suggest/delete, retrieval-filter context, background index jobs
│   ├── results.py              # Hits → display rows, the shared agent branch, source-file responses
│   ├── vault_store.py          # Reading a vault's docs table and Whoosh index (rows, chunk/source lookup, rebuild)
│   ├── vault_server.py         # vault-server CLI entry point (port choice)
│   ├── vault_index.py          # vault-index CLI: runs indexFolder as a ChatterLang script
│   ├── user_settings.py        # Persisted UI settings (recent vaults, model overrides)
│   ├── templates/              # Jinja2 templates (base, home, documents,
│   │                           #   settings, search, keyword_search, chat, partials)
│   └── static/                 # favicon.svg, logo.jpg, icon-256.png + icon.ico (launcher)
├── tui/
│   ├── app.py                  # Textual terminal interface (vault-tui): tabs, dialogs, bindings
│   ├── app.tcss                # Its stylesheet
│   └── service.py              # VaultService: in-process facade over query.py's state/helpers
└── pipelines/
    ├── config.py               # Model/template config resolution + vault layout helpers
    ├── cli.py                  # Experimental watcher CLI helpers (not installed as scripts)
    ├── building_and_watching.py # Experimental watch/batch vector DB pipelines
    ├── search_results.py       # Result shape: normalize, mergeSearchResults, reciprocal rank fusion, filterSearchResults
    ├── keyword_search.py       # searchLance, extractSearchKeywords, keyword-query helpers
    ├── judge_results.py        # judgeSearchResults: an LLM judge over a search's hits
    ├── declared.py             # Item shapes (TypedDicts with Content/Meta) and the @declare_io signature of every source and segment
    ├── checks.py               # @declare_check functions: is the vault searchable, does the chat model answer
    ├── vault_paths.py          # resolve_vault_paths, check_searchable, _SearchesVaultPaths, _IndexView
    ├── vault_search.py         # vaultSearch, vaultTextSearch and the fan-out searches
    ├── vault_chat.py           # vaultChat
    ├── searching_and_prompting.py # Original import path: re-exports the five modules above
    ├── folder_files.py         # Folder mode's shared rules: index location, document files, change tracker, file diff
    ├── folder_manifest.py      # Manifest: a folder index's per-file state (sqlite)
    ├── folder_scheduler.py     # FolderScheduler: the background indexing thread
    ├── folder_index.py         # FolderIndex, open_folder helpers, indexFolder/watchFolders
    ├── folder_changes.py       # folderChanges: a folder's document files as a stream of changes
    ├── agent_tools.py          # The vault's agent tool pack (finding tools over a SearchBackend)
    └── agent_search.py         # vaultAgentSearch / vaultAgentChat, built on llmAgent
```

## The Web Application (primary user path)

`vault-server [folder|vault_path] [--dir FOLDER ...] [--as-vault] [--resume] [--host] [--port] [--show-source-paths] [--no-browser] [-v|-vv]` —
`-v` / `-vv` set `folder_index.console_verbosity` (indexing prints nothing by default; `-v` a dot
per chunk, `-vv` each file's path too — `folder_index.document_processor` is the one place that
reads it, for folder mode and named vaults alike);
`--resume` opens the most recently used vault (fallback: vault_path); the vault path is
optional; without it the last session's folders reopen, else the UI starts on the
Vaults & Documents page.

Startup (`apps/vault_server.py`): if a vault already serves the port (checked
through the unauthenticated `GET /api/health`, which reports `DIST_NAME` and
the version), the browser is opened at it and the process exits; if some other
program holds 8002 and no `--port` was given, the next free port in 8003–8022
is used and announced; an explicit `--port` that is taken fails before the
banner. The packaged `apps/static/icon-256.png` and `icon.ico` exist for desktop
launchers.

Routes in `apps/query.py`:
- `/documents` (+ `/documents/index`): the combined **Vaults & Documents** page — pick the
  documents to index *and* the vault to index them into, in one submit. Works with no
  vault open: `/api/suggest-vault` proposes a vault name derived from the chosen documents
  folder (`suggest_vault_path`), and `/documents/index` creates/opens that vault before
  indexing. Indexing uses TalkPipe's `build_rag_database()` driver (writes the
  `docs` table — the same driver behind TalkPipe's `makevectordatabase` CLI, with
  embedder preflight, dimension checking, overflow truncation, and skip counting).
- `/vaults/open` and `/vaults/delete` back the recent-vaults list on that page; recents are
  persisted via `user_settings.py` in `$TALKPIPE_VAULT_HOME` (default `~/.talkpipe-vault`).
  `GET /vaults` is a redirect alias for `/documents`.
- `/settings`: embedding + chat source/model overrides, persisted and applied immediately.
- `/`, `/search`, `/keyword-search` (+ index creation), `/chat`, `/chunk-content`,
  `/source-file`, `/open-file` (streams the source document behind a result/citation,
  resolved by lookup key — works without `--show-source-paths`), `/refresh`.
- The Search, Keyword Search and Ask posts are plain `def` routes (thread pool), so a
  minutes-long agent run does not hold the event loop. `_state.ask_running` /
  `_state.last_ask` remember Ask's running question and last answer for the vault they
  were asked of: `GET /chat` reopens on them, and `/api/ask-status` is polled by a page
  reopened mid-run (issue #106). It also carries `agent_step`, the running agent's latest
  trace line, which the page polls for and shows under the spinner during an agent Ask
  (issue #107). The line reaches the run through `apps/pipelines.agent_progress`, a
  context variable `_answer_with_agent(progress=…)` sets around the run: the one agent
  segment serves every run, and Strands copies the context into its tool threads.
- Pages that need a vault redirect to `/documents` when none is selected.

State lives in the module-level `_state: AppState` singleton (`apps/state.py`); pipelines
are rebuilt by `apps/pipelines.py`'s `_refresh_pipelines()` (throttled to every 5s unless
forced). `query.py` holds only the routes, page rendering and `run_app`; the helpers
live in `state.py`, `pipelines.py`, `folders.py`, `vaults.py`, `results.py` and
`vault_store.py`; `query.py` re-exports the public ones (its `__all__`) for code written
against it, while the terminal interface and the tests import the modules directly.
The process globals rebound at run time — `state._folder_scheduler`, `vaults._index_job`,
`vaults._fulltext_index_job` — are deliberately not re-exported: read them from their
module, and monkeypatch a helper in the module that *calls* it.

## The Terminal Interface

`vault-tui [vault_path] [--resume] [--show-source-paths]` (`talkpipe_vault/tui/`) is a
Textual application with the web interface's functionality for terminals (tmux, SSH,
headless machines). It runs **in-process**: `tui/service.py` (`VaultService`) calls the
same helpers the routes in `apps/query.py` call, imported from the apps modules
(`state`, `pipelines`, `folders`, `vaults`, `results`, `vault_store`; `init_pipelines`,
`_refresh_pipelines`, `start_index_job`, `_process_semantic_results`, `_collect_config_status`,
`_resolve_vault_request`, …) on the same `_state` singleton, so both interfaces share one
implementation and the web application is not modified. Keep it that way: a TUI feature
that needs new logic gets a helper in the apps module it belongs to (`state.py`,
`pipelines.py`, `folders.py`, `vaults.py`, `results.py`, `vault_store.py` — never in
`query.py`'s routes, or a pipelines module) that both
interfaces call — never TUI-only copies of route logic. Every service method is
synchronous and blocking; the app runs them in `@work(thread=True)` workers and updates
widgets via `call_from_thread`. Tests (`tests/talkpipe_vault/test_tui_*.py`) exercise the
service against a real docs-table vault and the app with Textual's `Pilot`. Bindings for
tabs/quit are `priority=True` (TextArea claims keys), labels are plain text (emoji width is
unreliable in terminals), and the screen gets a `compact` class under 26 rows. The Ask
answer is rendered with Textual's `Markdown` widget (LLM output is Markdown: tables,
headings, emphasis); "Copy answer" copies the model's source text, kept in
`_answer_text`, and non-Markdown prose shown in that widget (errors, the initial hint)
goes through `_plain_text_as_markdown` so it appears verbatim.

## Model Configuration Precedence (highest to lowest)

1. Explicit parameters passed to segments/sources
2. Web-interface Settings page (`$TALKPIPE_VAULT_HOME/settings.json`)
3. TalkPipe configuration (`~/.talkpipe.toml` or `TALKPIPE_*` env vars; also accepts
   `default_embedding_model_name`/`default_model_name` style keys)
4. Defaults in `pipelines/config.py`: model2vec/minishlab/potion-retrieval-32M (embeddings, in-process),
   ollama/mistral-small (chat)

**Providers are whatever TalkPipe registers** — nothing here is Ollama-specific. The
Settings page/tab dropdowns are `getEmbeddingSources()` / `getPromptSources()`, i.e.
`model2vec`, `ollama`, `openai` for embeddings and `ollama`, `openai`, `anthropic`,
`eliza` for chat, plus anything an installed plugin registers; `pipelines/diagnostics.py`
has a tailored check per provider and probes unrecognized ones by using them.
`apps/credentials.py` persists `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`
and `TALKPIPE_OLLAMA_SERVER_URL` into the process environment (stored values win over
pre-existing ones). `eliza` is a scripted responder, not a model — plumbing checks only.
User-facing docs: README "LLM providers" is the authoritative section; `docs/ADVANCED.md`
"Provider notes" the reference.

Ollama server URL comes from `TALKPIPE_OLLAMA_SERVER_URL` (or `OLLAMA_SERVER_URL` in
`~/.talkpipe.toml`) — not `OLLAMA_BASE_URL`, which is meaningless to TalkPipe.

**Path fences** (`apps/access_control.py`): `TALKPIPE_VAULT_ROOT` confines vault
create/open/delete to one directory; `TALKPIPE_DOCUMENT_ROOTS` (os.pathsep-separated)
confines the folder picker and indexing. Unset/empty = unrestricted (the desktop
default); the container image sets `/app/data` and `/documents`. Enforced server-side
in `/api/directories`, `/vaults/open`, `/vaults/delete`, and `/documents/index` via
`access_control.confine` (realpath-then-prefix-check, so symlink escapes are caught;
the confined result, never the raw request path, is what touches the filesystem — with
no fence set the check runs against the filesystem root); a configured root that
doesn't exist fails startup loudly, and `run_app` warns when binding non-loopback with
no fences set. Deleting a remembered vault that lies outside the root only forgets it —
files outside the fence are never touched.

**Per-vault embedding restore:** embeddings are only comparable to a query embedded
with the same model, so the embedder is a property of the indexed data, not just a
preference. Indexing records `embedding_source`/`model`/`dimension` to
`vault_metadata.json` (see Vault Layout), and opening a vault applies that recorded
embedder over the Settings-page override (`init_pipelines` → `_apply_vault_embedding_config`).
Legacy vaults with no record leave the current setting unchanged and are flagged in the
Settings configuration status (`diagnostics._check_embedding_index_match`). Only embedding
config is data-coupled and restored this way — chat config stays a free preference, and
server URLs / API keys are resolved fresh at run time (a server URL is stored only as a
non-authoritative `indexed_via_url` breadcrumb).

## Vault Layout

- LanceDB lives directly at `vault_path` (same semantics as `makevectordatabase --path`);
  the web app reads the `docs` table (`DEFAULT_VECTOR_TABLE_NAME`).
- Whoosh full-text index lives at `vault_path/fulltext_vault`.
- `vault_path/vault_metadata.json` records the embedding config the vault was indexed with
  (`pipelines/vault_metadata.py`); it travels with the vault if copied/moved. Best-effort —
  a missing or unreadable file is treated as a legacy vault, never an error.
- A legacy `vault_path/vector_vault` layout is rejected with migration guidance
  (`ensure_supported_vault_layout`).
- **Folder mode** keeps a folder's index — an ordinary vault in this layout — in
  `<folder>/.tpvault/`, plus `manifest.db` (sqlite, per-file state, written only by the
  lock holder), `status.json` (progress for other processes), `writer.lock`,
  `.gitignore` (`*`) and `CACHEDIR.TAG`. Read-only, network, synced folders and a set
  `TALKPIPE_VAULT_ROOT` put it under `<vault root or home>/folder-indexes/` instead
  (`resolve_index_location`). Never add `.tpvault` to the vault markers in
  `_existing_non_vault_entries`: that would make the documents folder count as a vault.
- The experimental watcher pipelines in `building_and_watching.py` write different tables
  (`full_documents`, `shingled_chunks`) that the web app does NOT read; they are not part
  of the stable path and are not installed as console scripts.

## TalkPipe Sources/Segments (registered entry points)

Sources: `fileWatcher`, `watchIntoVectorDB`, `listIntoVectorDB` (watcher ones experimental),
`watchFolders`, `folderChanges`.
Segments: `buildVectorDBFromPaths`, `vaultSearch`, `vaultChat`, `vaultTextSearch`,
`searchLance`, `extractSearchKeywords`, `mergeSearchResults`, `filterSearchResults`,
`judgeSearchResults`, `vaultAgentSearch`, `vaultAgentChat`, `indexFolder`.

**Declarations for the ChatterLang Composer** (talkpipe 1.5). Each of these carries a category
(`search`, or `input` for `folderChanges` and `fileWatcher`), a title, and a signature the
Composer plans with ("what can come next", the types on the connectors). The signatures and the
item shapes (`FolderStatus`, `FolderChange`, `FileEvent`, `KeywordHit`, `Judgement`,
`AnswerWithBackground`, `StoredChunk`, and hand-built records for the agent outcome dataclasses)
are in `pipelines/declared.py`; a signature is a function of the step's parameters wherever
`set_as`, `multi_emit` or `include_background` changes the output. Two things to know there:
the module has no `from __future__ import annotations` (with it a TypedDict cannot tell which
keys are `NotRequired`), and a signature must cope with a required parameter not yet filled in
(the Composer asks before the user has typed it), which `_stores` does for `set_as`.
`pipelines/checks.py` holds the checks: `check_vault` (folders exist and are indexed, via
`check_searchable`), then the chat model for the segments that call one. Model parameters are
marked `ConfiguredBy` with talkpipe's key and the vault's default, so the Composer shows what
fills an empty one. The Composer recipes are `recipes.py` (plain data, tested offline in
`tests/talkpipe_vault/test_recipes.py`) and `composer.py` (the entry point; importing it loads Qt).

**Pattern matching is the vault's own** (`watchdog.path_matches`): a pattern such as `*.swp` or
`~$*` is matched from the right of the path. watchdog 7 matches its patterns against the whole
path, so `PatternMatchingEventHandler` and `match_any_paths` no longer do that; do not go back to
them.

## Folder mode

Users point at folders instead of creating vaults. The engine lives in four
`pipelines/` modules that depend on nothing in `apps/` except
`default_index_home()` (lazy import); keep it that way so `indexFolder`,
`watchFolders` and `folderChanges` stay usable in other applications.

- `folder_files.py`: what both components share. `resolve_index_location`
  (in the folder, else app data for read-only, network, synced folders or a
  set `TALKPIPE_VAULT_ROOT`), `document_files` (hidden paths, temporary
  files and out-of-folder symlinks skipped; only extractor-readable
  extensions), `diff_files` (known-versus-disk comparison: stat, then hash,
  so a touched file is "touched" not "changed"), `ChangeTracker` (watcher
  events debounced, periodic rescans; `due()` returns the subtrees to
  compare) and `watch`. The watcher drops events with any hidden path
  component, since watchdog's `.*` ignore matches only the last component.
- `folder_manifest.py`: `Manifest`, the writer's per-file state in
  `manifest.db` (`pending` → `keyword` → `done`, or `error`).
- `folder_scheduler.py`: `FolderScheduler`, one daemon thread per process:
  scans, then keyword work for every folder, then vectors; `ingest.lock` in
  the vault home serializes batches across processes. Maintenance
  (`reembed`, `rebuild`) and closing a folder run on the worker through
  `submit()` / `remove()`.
- `folder_index.py`: `FolderIndex` is one folder. `try_become_writer()`
  takes `writer.lock` (filelock, an OS lock released on any exit); without it
  the folder is a reader showing the writer's `status.json`. `scan()`
  applies `diff_files` to the manifest (changed and deleted files lose their
  chunks from both stores at once), `keyword_batch()` chunks pending files
  into Whoosh, `vector_window()` embeds stored chunks via
  `build_rag_database(chunks=…)`. Chunk ids are
  `{uuid8}-{sha1(relpath)[:16]}:{n:05d}` in both stores, so redone batches
  replace rather than duplicate. Mark a file done only after the store call
  returns. `status()["finished"]` is true for a complete folder and for one
  whose scan found nothing to index; the interfaces' "still indexing" notices
  key off it, not `complete`.
- `folder_changes.py` (`folderChanges`) builds on `folder_files` and shares
  no state with the indexer: it reads no contents (pipelines use talkpipe's
  `readFile`) and keeps a per-name record in `<folder>/.tpstream/<name>.db`
  (`stream_state_path`; app data where the folder cannot hold it), apart from
  `.tpvault` so an index rebuild never re-sends a folder. A file is recorded
  only when the consumer asks for the next item (at-least-once); keep it
  that way.

The folder index and the fan-out search use `LanceDBDocumentStore`'s public
`delete_by_id_prefix`, `drop` and `vector_search_raw` (talkpipe 1.3.0). Two
private `_get_table()` calls remain because talkpipe has no public method for
them: the full-table scan in `apps/vault_store.py` (also its exact-id delete,
`_delete_docs_rows`) and the FTS index check in `pipelines/keyword_search.py`.

**Search** (`vault_search.py`, `vault_chat.py`, `vault_paths.py`; the old
`searching_and_prompting.py` re-exports everything for existing imports and
must gain a name whenever one of the five modules gains a public one):
`VaultSearch`, `VaultTextSearch`,
`VaultChat` and `AgentVaultSearch` accept a list of paths; `resolve_vault_paths`
maps a documents folder to its index and `needs_fan_out` keeps a single named
vault on its old pipeline. The three segments share `_SearchesVaultPaths`:
options are attributes, what depends on the paths is built in `_build(paths)`,
and `_ensure_searchable()` (called before every query) runs `_build` again when
the indexes behind `vault_path` changed, then `check_searchable` refuses a
missing path or a documents folder with no index. `VaultChat._build` has one
pipeline shape: retrieval stages added as the options ask, then RAG prompt →
completion → sources. Fan-out groups indexes by recorded embedder (distance
merge inside a group, `reciprocal_rank_fusion` across), tags hits with
`folder`, rebases sources when a folder moved, and makes its embedders on
first use, skipping indexes with no vectors yet (`vectors_started`).
`keyword_fallback` adds keyword hits for folders still embedding.

**App glue** (`apps/folders.py`; the process's `FolderScheduler` and `_index_paths`
are in `apps/state.py`): `add_folder`,
`close_folder`, `open_closed_folder`, `remove_folder` (open or closed),
`reembed_folder`, `rebuild_folder` (all under `_folders_lock`),
`folders_status` (open folders' progress, then closed folders as
`closed: True` entries that nothing waits on), `_folder_banner`,
`_partial_index_note`,
and the lookups both interfaces use: `chunk_text`, `resolve_source_file`
(folder mode serves only a stored chunk's own path, never the request value).
`startup_folders` resolves what a command line opens for both `vault-server`
and `vault-tui`, and refuses a vault path together with `--dir`. Notices both
interfaces show are worded once (`SEMANTIC_SEARCH_WAITING_TEMPLATE`,
`KEYWORD_SEARCH_STARTING`, `FOLDERS_INDEX_THEMSELVES_TEMPLATE`,
`FOLDERS_KEEP_EMBEDDER_TEMPLATE`); the TUI fills in its page names. In folder
mode `_state.folders` lists the roots and `_state.vault_path` is the first
folder's index; folder and named-vault modes are exclusive. Routes:
`/folders/add`, `/folders/close`, `/folders/open`, `/folders/remove`,
`/folders/reembed`, `/folders/rebuild`;
`/api/index-status` carries `folders` and `banner`. Named-vault index runs
hold the vault's `writer.lock` (ignored by `existing_non_vault_entries`) and
pause the folder indexer (`_index_run_guard`). Settings: `open_folders`,
`closed_folders`, `recent_folders`, `last_session`, `index_location`. Tests use the offline
`fake_embedder` fixture (`tests/conftest.py`, source `fakehash`);
`docs/DEVELOPER_GUIDE.md` shows every component in Python and ChatterLang,
and every block there was run; keep it so. `docs/ADVANCED.md` is for operators
(Advanced Usage); component documentation goes in the Developer Guide.

**Agent retrieval** is built on talkpipe-agents' **findings loop** (issue #104;
`talkpipe_agents.findings`: `Finding`, `finding_tool`, `FindingsSession`, `FindingsJudge`,
the `JudgeFindings` hook, the `enough_information` / `keep_finding` / `ignore_finding`
session tools), and the vault keeps only what is the vault's, split in three, deliberately:
`pipelines/judge_results.py` owns *the judge as a segment* (`judgeSearchResults`, the generic
judge over search results, plus `search_findings`, the SearchResult → Finding adapter),
`pipelines/agent_tools.py` owns *what the tools do* (the searches, reading a document, the
keyword extractor), `pipelines/agent_search.py` owns *the pipeline that runs them* (the vault,
the retrieval prompt, the outcome note, the RAG answer). Nothing in the tool module knows
about agents, models, or prompts. `docs/AGENT_RETRIEVAL.md` is the developer's guide — using
the tools behind another agent, adding a finding tool (Python and the `findingTool` script
form), reading the outcome; keep it current when any of the three modules changes, and run
every block in it.

**Each search's hits are judged inside the agent loop.** `vector_search` / `keyword_search`
/ `read_document` are finding tools: they return findings (a hit is
`Finding.from_search_result`, keyed by doc_id, the hit kept as `meta["result"]`), and the
`JudgeFindings` hook judges them after the call and before the model sees the result,
replacing the reply with the session's standard one (kept findings in full, one line per
ignored one, "already known", the status and the countdown). Deciding costs the agent no turn
and cannot be skipped, so the agent's job is what to search for — `vector_search(query,
looking_for)` / `keyword_search(query, looking_for)` / `read_document(finding_id, start,
looking_for)` — and `RETRIEVAL_SYSTEM_PROMPT` says so (and to read the question's terms in
their ordinary sense). Ids are the session's `f1…`; hits already decided are skipped, the
judge keeps by default and grades each hit 1–5, the kept list is ranked by grade (at
`max_chunks` a better hit displaces the weakest kept one, the rest are passed over), and a
judge failure keeps hits as `not judged`.
`JudgeSearchResults` keeps its name, fields and output (`{"result", "keep", "reason"}` dicts,
or kept `SearchResult`s with `drop_ignored`) but judges through its `findings_judge` (a
`FindingsJudge` whose `generate=` is a talkpipe `LLMPrompt`, so any talkpipe prompt source
judges — not talkpipe's guided generation: `gpt-oss:120b-cloud` ignores Ollama's format
schema and answers in prose, which the generic lenient reader handles). The prompt is the
generic one (Question / This call is looking for / Already known / Findings, labels `f1…`;
`r1`-style ids still match); `parse_judgements`, `Decision`, `Judgements` and
`JUDGE_SYSTEM_PROMPT` stay importable from `judge_results`. With no judge
(`findings_judge` returning None) findings are shown undecided and the agent uses
`keep_finding` / `ignore_finding`. The default pack (`DEFAULT_TOOL_NAMES`) is
`vector_search`, `keyword_search`, `extract_keywords`, `read_document`, `enough_information`;
`vault_agent_tool_names()` lists the four the vault owns; `keep_chunk` / `ignore_chunk` are
aliases (`TOOL_ALIASES`) for the generic hand tools.

`AgentVaultSearch.__init__` does everything pure first (parse tools, defaults, build the
tools, which validates the names) and then calls `_bind_vault()`, the one step that touches
the outside world (the vault, the embedder, the judge and keyword-extraction models, and
`build_agent_model` as the eager check that hides the checkboxes on a bad chat
configuration). Tests subclass and override `_bind_vault` rather than bypassing the
constructor, so a new attribute cannot go missing from the test double. `AgentVaultChat` adds
no `__init__` at all — its RAG pipeline is a `cached_property` — so there is one parameter
list, not two to keep in sync. The Ask route and `VaultService.ask` share
`query._answer_with_agent` and the `AGENT_*_NOTE` constants; do not re-inline that branch in
either.

`agent_tools.py` — the tools hold **no per-question state**, so one set (`self.agent_tools`)
is built per segment and shared by every run and by the Extra Effort copy; the running session
reaches a tool through Strands' invocation state (talkpipe-agents' `session_of(tool_context)`,
re-exported here). Each tool is a
factory over a `SearchBackend` (plain callables: `vector_search(query)`,
`keyword_search(query)`, `keyword_index_exists()`, `extract_keywords(question)`,
`read_document(source)`, `rename_fields`; any may be None and the tool says it is
unavailable). The segment's backend calls its own methods of those names late-bound, so a
subclass or an instance monkeypatch reaches the tools; those methods are the overridable
seams. A tool that cannot do what it was asked (empty query, no Whoosh index, unknown finding
id, unreadable document) **raises**: the model reads the error result and `AgentHooks` traces
`agent ← tool: error: …`. `read_document` takes a finding id, never a path: it reads the
`source` that finding records (`AgentVaultSearch.read_document` uses talkpipe's `ReadFile`,
i.e. the indexing extractors) and returns the part as one finding keyed
`document:{source}:{start}`, labelled `{title}, characters a-b of n` (how the agent knows where
to read on), whose hit has the source as doc_id so citations open the document.
`extract_keywords` is a plain `@strands_tool(context=True)` that checks `session.guard` itself.
`@vault_agent_tool("name")` registers a factory in `TOOL_FACTORIES`; `build_tools(backend,
names)` resolves a name list against it and **falls through to `resolve_agent_tools` for
anything it does not own** (the session tools, `think`, `calculator`, any `@finding_tool` or
`findingTool`), so a pipeline can mix in generic tools by name with no code change here. An
unknown name raises at construction — compile time for a ChatterLang script. That
fall-through is a developer/ChatterLang escape hatch: the interfaces only ever request the
default pack, so a generic file-reading tool cannot turn up behind a checkbox and sidestep
the path fences. The vault's finding tools are wrapped by `_finding_tool` (unregistered, and
typed, since talkpipe-agents ships no `py.typed`).

`agent_search.py` — `vaultAgentSearch` **does not build a Strands agent**; it configures
talkpipe-agents' `llmAgent` with `hooks=[JudgeFindings(session, self.findings_judge)]` over a
`FindingsSession` it makes per query (`make_session(question)`: `max_kept=max_chunks`,
`max_turns=max_iterations`, `tell=progress`, `stop_instruction=STOP_INSTRUCTION`, "Stop
calling tools and reply: done"). It installs the hook itself rather than passing
`judge=True` because the agent only gathers (the answer is built afterwards, so the session
must tell it to reply done, not to answer, and `llmAgent[judge=True]` would also append the
generic protocol, which tells it to answer) and because the outcome is worded from the
session. Model resolution, tool dispatch, judging, the countdown and the stop are all the
library's; the run's end is read from `agent.last_result.stop_reason`. Both the tool list and
the `system_prompt` are segment parameters. `make_session` / `make_agent` / `run_agent` /
`select_chunks`, `findings_judge` and the search bindings are the overridable seams; tests
run the real `llmAgent` with talkpipe-agents' `ScriptedModel` (the `scripted_model` pytest
fixture, `chat_source="scripted"`) and a `ScriptedJudge` deciding by doc_id.

**The plain search can run first** (`first_search`, default off): `search_first` runs the vector
search on the question and hands the hits to the loop's `JudgeFindings.seed`, which judges
them and ends the session on the judge's verdict (`accept_verdict`, reason
`FIRST_SEARCH_ENOUGH`); `run_agent` then returns `"first_search"` without building an agent,
or opens the agent on `session.opening_prompt(reply, tool="vector_search")`. All of that is
talkpipe-agents' mechanism (`llmAgent`'s `first_tool`); the vault adds only which search
runs first and the answer built from what was kept.

**The stopping criterion is the agent's own judgement that it could answer the question
well from what it kept, not a result count** — it says so by calling `enough_information`
(refused while nothing is kept: an answer needs context). `max_chunks` (Settings → Agent
Chunk Limit, default `DEFAULT_MAX_CHUNKS`) is a *ceiling* on collected context and
`max_iterations` (Settings → Agent Search Iterations) is passed straight through as
`llmAgent`'s `max_turns` and the session's; both only bound a run that never reaches that
judgement. The agent is told the turn budget: `run_agent`'s opening prompt says how many turns
it has, and the hook appends the countdown to every tool reply (`5 of 8 turns left.`; the last
turn spelled out, differently while nothing is kept). The stop is the session's `guard`,
which every finding tool checks before running. `outcome_note(session, stop_reason,
max_iterations)` words the findings loop's endings for the pages: the session names the
ending (`session.ending(stop_reason)`: `judge_enough`, `enough`, `capacity`, `timeout`,
`turn_cap`, `nothing_relevant`, `undecided`) and `ENDING_NOTES` maps each code to its words
in chunks, searches (`session.calls`: finding-tool calls, `read_document` included) and
iterations, with `WEAK_TOOL_CALLING_HINT` on `undecided`; the conditions are never re-derived
here. An error gets its own note. The outcome is an
`AgentSearchOutcome(results, note, trace)`: kept chunks as `SearchResult` best first
(`kept_results`: each finding's `to_search_result()`), the note, and the trace, which is also
printed (`progress`, stdout by default); a keyword-only `error` holds the exception text when
the run failed (`""` otherwise). The agent never builds the full-text index — when a vault has
none, `keyword_search` says so and the agent falls back to `vector_search`.
`vaultAgentChat` (`AgentVaultChat`) subclasses it for Ask: it calls `select_chunks` and
feeds the kept chunks to the same `ConstructRAGPrompt` → `LLMPrompt` → `AppendRAGSources`
stages `vaultChat` ends with, so an agent-gathered answer is worded and cited exactly like
a plain one — only the retrieval in front differs. It emits an `AgentChatOutcome` (an
`AgentSearchOutcome` plus `response`); when nothing was kept, no prompt is sent and
`NO_CONTEXT_ANSWER` is returned instead of asking a model to answer from an empty context
— accurate, since every hit was judged (`AGENT_ERROR_ANSWER` when the run failed before
keeping anything — the vault was never searched, so the answer must not blame it). The
outcome's `undecided` only counts findings shown but never decided, which only a judge-less
run can leave. `_bind_vault` refuses a vault path that does not exist, so a typo fails at
construction instead of creating an empty folder.

**Both pages are driven by one segment.** `_refresh_agent_pipelines` builds a single
`AgentVaultChat` per refresh and sets `_state.agent_search_pipeline = segment.select_chunks`
and `_state.agent_chat_pipeline = segment.as_function(...)` — one embedder, one judge and
one agent model, not two. The model is resolved eagerly, so a bad chat configuration leaves *both*
unset and both checkboxes hidden (Search: **Let an agent select the results**; Ask:
**Use Agent**) — the web pages show `_state.agent_unavailable_reason` (the build error)
in the checkbox's place — in the web interface and in the TUI (`#search-agent` / `#ask-agent`, shown
from `status()["agent_search_available"]` / `["agent_chat_available"]`). Both interfaces
render the trace in an "Agent tool calls" panel. Ask's **Use Agent** takes precedence over
the keyword boost (the agent already has keyword search as a tool), and a requested-but-
unavailable agent is reported in the "Answered by" line rather than silently ignored.
The vault's retrieval filter is *not* applied to an agent run — the agent searches through
its own tools, which the filter never sees — and both pages say so when a filter is active.

**Keyword-augmented Ask** (issue #11): `vaultChat[keyword_search=True]` composes the
reusable pipeline prompt → `extractSearchKeywords` (LLM distills the question into a
quoted Whoosh OR-query; falls back to the raw question on failure) → `vaultTextSearch`
→ vector search → `mergeSearchResults` (normalizes both hit shapes to SearchResult,
dedupes by doc_id — the Whoosh index reuses LanceDB row ids — and renames
path/filename → source/title so keyword hits are citable) → RAG prompt → completion.
The Ask page shows a "Boost retrieval with keyword search" checkbox when the vault
has a Whoosh index; `_refresh_pipelines` keeps a separate `keyword_chat_pipeline`
and Ask degrades to the plain pipeline when it can't be built. The answer's
"Answered by" meta line reports the keyword-boost outcome (applied with N keyword
hits, applied but no extra hits, or unavailable — degradation is never silent),
fed by the `keyword_hits` count `include_background` adds to the pipeline result
(issue #19: dedup against vector hits made the boost look like it was ignored).

## Development Commands

```bash
# Setup — local development resolves against the committed uv.lock.
# CI installs with pip on purpose, so it resolves the way a plain
# `pip install talkpipe-vault` does and breaks when users would break.
# uv.lock is a development convenience, not a security control: fix a
# vulnerable dependency by raising its floor in pyproject.toml, and re-run
# `uv lock` after any dependency change so `uv lock --check` stays green.
uv sync --extra dev

# Tests (Ollama-dependent tests skip unless a server is reachable; point at a
# remote server with TALKPIPE_OLLAMA_SERVER_URL — never commit a real URL/IP)
pytest
TALKPIPE_OLLAMA_SERVER_URL=http://<ollama-host>:11434 pytest

# Quality (CI fails on any finding from these -- no advisory mode)
ruff check .           # lint; fix most findings with: ruff check --fix .
ruff format --check .  # formatting; apply with: ruff format .
mypy                   # static types over src/ (config in pyproject.toml)
# `pre-commit install` (opt-in, per clone) runs the same three on every
# commit; `pre-commit run --all-files` reproduces the CI gate locally.

# Security. safety is in no extra: it caps filelock below talkpipe's floor,
# so it runs in its own environment, from an empty directory (CI does the same).
bandit -r src/
pip freeze --exclude-editable | (cd "$(mktemp -d)" && uvx safety check --stdin)
```

Test notes:
- `tests/conftest.py` provides `build_docs_vault()` (builds a docs-table vault via
  `python -m talkpipe.app.makevectordatabase` with explicit embedding flags — required
  since TalkPipe 0.12.4) and `is_ollama_available()`.
- Web-app tests use FastAPI's TestClient against `query.app` and monkeypatch
  `TALKPIPE_VAULT_HOME` to a tmp dir so real user settings are never touched. Follow that
  pattern for new UI tests.

## Container

```bash
podman build --build-arg APP_VERSION="$(python3 -m setuptools_scm)" -t talkpipe-vault -f Containerfile .
podman run --rm -p 8002:8002 --userns=keep-id \
    -v <host-data-dir>:/app/data:Z -v <host-docs-dir>:/documents:ro,Z \
    -e TALKPIPE_OLLAMA_SERVER_URL=http://host.containers.internal:11434 \
    talkpipe-vault
```

Default CMD runs `vault-server --resume` on port 8002 (no default vault): it
reopens the vault last used in the web interface, starting on the Vaults & Documents
page on the first run before any vault has been opened. Mount documents somewhere readable
(e.g. `/documents`) and index them from that page. Compose services (`vault`,
`vault-dev`) exist in docker-compose.yml; with podman, install a compose provider
(`pip install podman-compose`) and run `podman compose up -d`.

Podman notes:
- With rootless podman (pasta networking), browse to `http://127.0.0.1:8002`, not
  `localhost` — ports publish IPv4-only and pasta resets `::1` connections instead
  of refusing them, so name resolution to `::1` fails without fallback.
- The compose services mount `$VAULT_DOCUMENTS_DIR` (default `~/Documents`)
  read-only at `/documents` — the folder picker browses the *container*
  filesystem, so host files are only visible through this mount.
- The image sets `HF_HOME=/app/data/hf-cache`, so the embedding model is
  downloaded once, on first use, into the data volume and survives container
  recreation — keep `/app/data` on a volume (`-v <host-data-dir>:/app/data`,
  as the command above and the compose services do) or the model is
  re-downloaded every recreation.
- `container/entrypoint.sh` probes huggingface.co at startup when
  `HF_HUB_OFFLINE` is unset and switches to offline (cache-only) model loads
  if it is unreachable, so nothing hangs on connection timeouts; set
  `HF_HUB_OFFLINE=1`/`0` in `.env` to force a mode. If the model cannot be
  loaded at all (unreachable and not yet cached), the server still starts —
  without a vault, with a warning on stderr and diagnostics on the Settings
  page — and downloads the model once it starts with connectivity again.

## CI/CD

GitHub Actions (`.github/workflows/ci-cd.yml`), analogous to TalkPipe's pipeline:
1. Lint: ruff check, ruff format --check, mypy -- all gating
2. Test (Python 3.11/3.12/3.13): pytest+coverage, Codecov
3. Security scan: Bandit + Safety (depends on lint and test)
4. Container build: build/push to GHCR + Trivy scan
5. CodeQL analysis
6. Publish to PyPI on release

## Key Configuration Files

- `pyproject.toml`: package config, entry points, tool settings
- `Containerfile` / `docker-compose.yml`: container image and services
- `.env.example`: example container environment (model/provider settings and
  credentials; compose passes a service only the variables it names under
  `environment:`, so configuring a provider that way under compose means
  adding it there — the Settings page needs no environment variables)
- `.github/workflows/ci-cd.yml`: CI/CD pipeline
