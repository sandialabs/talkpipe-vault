"""In-process facade over the vault application for the terminal interface.

The web routes in ``apps/query.py`` are thin wrappers around module-level
helpers (``init_pipelines``, ``_refresh_pipelines``, ``start_index_job`` …)
operating on the ``_state`` singleton. The TUI drives exactly those helpers
through this class, so both interfaces share one implementation and the web
application itself is untouched. Every method here is synchronous and may
block (embedding, LLM calls, index builds); the TUI calls them from worker
threads.

Return values are plain dicts/lists so the UI layer never sees pipeline
objects or exceptions: each operation reports ``ok``/``error``/``message``
the way the web pages report flash messages.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from talkpipe.llm.config import getEmbeddingSources, getPromptSources

from talkpipe_vault.apps import (
    access_control,
    credentials,
    pipelines,
    query,
    user_settings,
    vaults,
)
from talkpipe_vault.apps import folders as folder_mode
from talkpipe_vault.apps import results as result_views
from talkpipe_vault.apps import state as app_state
from talkpipe_vault.pipelines import (
    config,
    diagnostics,
    folder_index,
    retrieval_filter,
    vault_metadata,
)
from talkpipe_vault.pipelines.config import (
    FOLDER_INDEX_DIRNAME,
    ensure_supported_vault_layout,
)

# The default model2vec model unpacks to roughly this much on disk; the figure
# only sizes the first-run wait in the startup message.
DEFAULT_EMBEDDING_DOWNLOAD_NOTE = "about 130 MB for the default model"


def _newest_mtime(folder: Path) -> float | None:
    """Newest modification time of any file under ``folder`` (None if empty)."""
    if not folder.is_dir():
        return None
    newest: float | None = None
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                mtime = os.stat(os.path.join(root, name)).st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest:
                newest = mtime
    return newest


# Connection settings that hold a server address rather than a secret. Defined
# in apps.credentials so the web interface normalizes the same fields; re-exported
# here for the TUI tests that reference it.
URL_CREDENTIAL_KEYS = credentials.URL_CREDENTIAL_KEYS


def _ok(message: str = "", **extra: Any) -> dict[str, Any]:
    return {"ok": True, "message": message, "error": "", **extra}


def _fail(error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "message": "", "error": error, **extra}


def looks_like_text(path: Path, sample_bytes: int = 8192) -> bool:
    """True when the start of ``path`` decodes as UTF-8 text with no NUL bytes.

    The terminal can show any text file inline (CSV, JSON, YAML, source
    code …), not only the handful of extensions the browser renders inline,
    so the decision is made from the bytes rather than the suffix.
    """
    try:
        with path.open("rb") as handle:
            sample = handle.read(sample_bytes)
    except OSError:
        return False
    if b"\0" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        # A multi-byte character cut off at the sample boundary is still text.
        try:
            sample[:-3].decode("utf-8")
        except UnicodeDecodeError:
            return False
    return True


def _mkdir_failure(path: Path, exc: OSError) -> str:
    """Explain why a vault folder could not be created.

    ``mkdir(parents=True)`` under a missing, unwritable top-level folder
    raises "Permission denied: '/nonexistent'" — a folder the user never
    typed, for a reason that is not the real one.
    """
    parent = path.parent
    if parent.exists() and not parent.is_dir():
        return f"the parent {parent} is a file, not a folder."
    if not parent.exists():
        return (
            f"the parent folder {parent} does not exist and cannot be created "
            f"({exc.strerror or exc}: {exc.filename})."
        )
    return str(exc)


# The web page's notice, in this interface's names.
SEMANTIC_SEARCH_WAITING = folder_mode.SEMANTIC_SEARCH_WAITING_TEMPLATE.format(
    progress="the Vault tab", others="Keywords and Ask"
)


class VaultService:
    """Everything the TUI can do, expressed as plain-data operations."""

    def __init__(self, *, show_source_paths: bool = False) -> None:
        self.state = app_state._state
        self.state.show_source_paths = show_source_paths

    # -- startup ----------------------------------------------------------------

    def startup(
        self,
        vault_path: str = "",
        *,
        resume: bool = False,
        confirm_non_vault: bool = False,
        progress: Callable[[str], None] | None = None,
        folders: list[str] | None = None,
        as_vault: bool = False,
    ) -> dict[str, Any]:
        """Apply saved credentials/settings and open the initial vault or folders.

        Mirrors ``run_app``: a vault that cannot be opened degrades to "no
        vault" with a warning rather than aborting, so Settings and its
        configuration status stay reachable.

        A ``vault_path`` naming a folder of documents (no vault data, not
        empty) is not opened silently: the outcome carries ``needs_confirm``
        exactly as :meth:`open_vault` does, so the interface can ask before
        index files land among someone's notes. ``progress`` receives a
        one-line description of what the open is waiting on (loading — on a
        first run, downloading — the embedding model), because that can take
        minutes and nothing else on screen says so.

        Folder mode, as with ``vault-server``: *folders* (``--dir``) are
        searched directly, a ``vault_path`` that is a folder of documents
        joins them unless *as_vault*, and with no path at all the last
        session's folders reopen; *resume* also reopens them (ahead of a
        ``vault_path``) and falls back to the last vault.
        """
        problems = access_control.startup_errors()
        if problems:
            return _fail(" ".join(problems))
        credentials.apply()
        app_state.load_saved_model_overrides()
        vault_path, folders, resumed_folders, error = folder_mode.startup_folders(
            vault_path, folders or [], resume=resume, as_vault=as_vault
        )
        if error:
            return _fail(error)
        if folders:
            if progress is not None:
                progress(self.opening_note(", ".join(folders)))
            problems = folder_mode.open_saved_folders(self.state, folders)
            if not self.state.folders:
                return _fail(" ".join(problems))
            note = " (last session)" if resumed_folders else ""
            message = (
                f"Searching {', '.join(self.state.folders)}{note}; indexing "
                "runs in the background."
            )
            if problems:
                message += " " + " ".join(problems)
            return _ok(message, vault_path=self.state.vault_path, folders=True)
        chosen = ""
        resumed = False
        skipped: list[str] = []
        if resume:
            chosen = self.most_recent_usable_vault()
            resumed = bool(chosen)
            if chosen:
                skipped = self._missing_recent_vaults_before(chosen)
        if not chosen and vault_path:
            chosen = str(Path(vault_path).expanduser())
        if not chosen:
            return _ok("No vault selected yet — open or create one on the Vault tab.")
        if not access_control.vault_path_allowed(chosen):
            return _fail(
                f"Vault path {chosen} is outside {access_control.VAULT_ROOT_ENV} "
                f"({access_control.vault_root()})."
            )
        if not resumed and not confirm_non_vault:
            entries = app_state._existing_non_vault_entries(Path(chosen))
            if entries > 0:
                return _fail(
                    f"{chosen} already contains {entries} item(s) that are not "
                    "vault data.",
                    needs_confirm=True,
                    confirm_path=chosen,
                    entry_count=entries,
                )
        if progress is not None:
            progress(self.opening_note(chosen))
        try:
            Path(chosen).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _fail(
                f"Error opening vault at {chosen}: {_mkdir_failure(Path(chosen), exc)}"
            )
        try:
            pipelines.init_pipelines(chosen)
        except (OSError, ValueError) as exc:
            return _fail(f"Error opening vault at {chosen}: {exc}")
        except Exception as exc:
            self._clear_vault()
            return _fail(
                f"Could not open vault at {chosen}: {exc} Starting without a "
                "vault — check Settings → Configuration status, then reopen "
                "the vault from the Vault tab."
            )
        user_settings.remember_vault(chosen)
        note = " (most recently used)" if resumed else ""
        if skipped:
            # --resume fell through to an older vault: say which one is gone
            # rather than calling the fallback "most recently used".
            note = (
                f" — the most recent vault {skipped[0]} no longer exists, so the "
                "one used before it was opened instead"
            )
        return _ok(f"Opened vault {chosen}{note}.", vault_path=chosen)

    def opening_note(self, vault_path: str) -> str:
        """What opening ``vault_path`` is about to wait on.

        Opening a vault constructs the search pipelines, which load the
        embedding model; with model2vec that means a Hugging Face download on
        a first run. The toast that announces the open expires long before a
        slow download finishes, so this line stays on screen instead.
        """
        models = app_state._effective_models(self.state)
        source = str(models["embedding_source"])
        model = str(models["embedding_model"])
        note = f"Opening {vault_path}… loading the embedding model {source}/{model}"
        if source == "model2vec":
            state, _path = diagnostics._model2vec_cache_state(model)
            if state == "absent":
                return (
                    f"{note}, which is not cached yet, so it is being downloaded "
                    f"from Hugging Face ({DEFAULT_EMBEDDING_DOWNLOAD_NOTE}). This "
                    "can take a few minutes on a slow connection; the vault opens "
                    "when it finishes."
                )
        return f"{note}."

    @staticmethod
    def _missing_recent_vaults_before(chosen: str) -> list[str]:
        """Recent-list entries newer than ``chosen`` that are gone from disk."""
        missing: list[str] = []
        target = os.path.realpath(os.path.expanduser(chosen))
        for candidate in user_settings.get_recent_vaults():
            path = Path(candidate).expanduser()
            if os.path.realpath(path) == target:
                break
            if not path.is_dir():
                missing.append(candidate)
        return missing

    @staticmethod
    def most_recent_usable_vault() -> str:
        for candidate in user_settings.get_recent_vaults():
            path = Path(candidate).expanduser()
            if not path.is_dir() or not access_control.vault_path_allowed(str(path)):
                continue
            try:
                ensure_supported_vault_layout(str(path))
            except ValueError:
                continue
            return str(path)
        return ""

    def _clear_vault(self) -> None:
        state = self.state
        folder_mode._leave_folder_mode(state)
        state.vault_path = ""
        state.search_pipeline = None
        state.chat_pipeline = None
        state.keyword_chat_pipeline = None
        state.keyword_search_pipeline = None
        state.result_filter_active = False
        state.filtered_search_pipeline = None
        state.filtered_keyword_search_pipeline = None
        state.agent_search_pipeline = None
        state.agent_chat_pipeline = None
        state.agent_search_extra_pipeline = None
        state.agent_chat_extra_pipeline = None
        state.agent_unavailable_reason = ""
        state.shingled_chunks_count = 0
        state.keyword_search_enabled = False

    # -- status -------------------------------------------------------------------

    @property
    def vault_path(self) -> str:
        return self.state.vault_path

    def status(self) -> dict[str, Any]:
        """Header/status-bar facts (cheap; no pipeline work)."""
        state = self.state
        if state.folders:
            # Read from the folders' status files, so the header follows
            # background indexing rather than the last search.
            pipelines._update_document_counts(state.vault_path)
        return {
            "vault_path": state.vault_path,
            "folder_mode": bool(state.folders),
            "folder_names": [Path(root).name or root for root in state.folders],
            "folder_banner": folder_mode._folder_banner(state),
            "semantic_search_waiting": folder_mode.semantic_search_waiting(state),
            "chunks": state.shingled_chunks_count,
            "keyword_search_enabled": state.keyword_search_enabled,
            "keyword_index_stale": self.keyword_index_stale(),
            "filter_active": state.result_filter_active,
            "filter_error": state.result_filter_error,
            "show_source_paths": state.show_source_paths,
            "agent_search_available": state.agent_search_pipeline is not None,
            "agent_chat_available": state.agent_chat_pipeline is not None,
            "models": app_state._effective_models(state),
        }

    def keyword_index_stale(self) -> bool:
        """True when documents were indexed after the full-text index was built.

        Indexing (here or in vault-server) writes the LanceDB ``docs`` table
        but never touches the Whoosh index, so keyword search silently misses
        the new documents until it is rebuilt. Compared by newest file
        modification time under each folder.
        """
        state = self.state
        if not state.vault_path or not state.keyword_search_enabled:
            return False
        vault = Path(state.vault_path)
        fulltext = _newest_mtime(vault / config.FULLTEXT_VAULT_SUBDIR)
        docs = _newest_mtime(vault / "docs.lance")
        return fulltext is not None and docs is not None and docs > fulltext

    def vault_gone_note(self) -> str:
        """A warning when the open vault's index has vanished from disk, else "".

        A vault folder deleted (or unmounted) underneath the app does not
        error: LanceDB recreates the folder on the next query and every
        search just finds nothing, which looks like the documents were never
        indexed. Checked before each operation that would recreate it, while
        the in-memory chunk count still remembers what was there.

        A folder's index counts its keyword chunks before the first vectors
        are written, so until then it has no ``docs.lance`` to lose.
        """
        state = self.state
        if not state.vault_path or state.shingled_chunks_count <= 0:
            return ""
        vault = Path(state.vault_path)
        if (vault / "docs.lance").exists():
            return ""
        if vault.exists() and not folder_index.vectors_started(vault):
            return ""
        what = "is no longer on disk" if not vault.exists() else "has lost its index"
        return (
            f"The vault {state.vault_path} {what} — its {state.shingled_chunks_count} "
            "indexed chunk(s) are gone. If it was deleted or unmounted outside this "
            "app, restore it and press Ctrl+R, or index the documents again "
            "on the Vault tab (F2)."
        )

    def refresh(self) -> dict[str, Any]:
        """Force-rebuild pipelines and recount documents (the web Refresh)."""
        if not self.state.vault_path:
            return _fail("No vault is open.")
        gone = self.vault_gone_note()
        try:
            pipelines._refresh_pipelines(force=True)
            pipelines._update_document_counts(self.state.vault_path)
        except Exception as exc:
            return _fail(f"Refresh failed: {exc}")
        if gone:
            return _fail(gone)
        return _ok("Pipelines refreshed.")

    # -- vaults -------------------------------------------------------------------

    def recent_vaults(self) -> list[dict[str, Any]]:
        current = (
            os.path.realpath(self.state.vault_path) if self.state.vault_path else ""
        )
        return [
            {
                "path": path,
                "exists": Path(path).expanduser().is_dir(),
                "open": bool(current)
                and current == os.path.realpath(os.path.expanduser(path)),
            }
            for path in user_settings.get_recent_vaults()
        ]

    def vault_example(self) -> str:
        root = access_control.vault_root()
        return str(root / "my-vault") if root else "~/my-vault"

    def suggest_vault_path(self, source: str) -> str:
        return vaults.suggest_vault_path(source) if source.strip() else ""

    # -- folders ------------------------------------------------------------------

    def folders(self) -> list[dict[str, Any]]:
        """The open folders' progress, as the Vaults & Documents page lists it."""
        return folder_mode.folders_status(self.state)

    def recent_folders(self) -> list[str]:
        """Folders searched before that are neither open nor closed now."""
        listed = set(self.state.folders) | set(user_settings.get_closed_folders())
        return [p for p in user_settings.get_recent_folders() if p not in listed]

    def close_folder(self, root: str) -> dict[str, Any]:
        """Stop searching a folder but keep it listed (``/folders/close``)."""
        message, error = folder_mode.close_folder(self.state, root)
        return _fail(error) if error else _ok(message)

    def open_folder(self, root: str) -> dict[str, Any]:
        """Search a closed folder again (``/folders/open``)."""
        message, error = folder_mode.open_closed_folder(self.state, root)
        return _fail(error) if error else _ok(message)

    def add_folder(self, raw_path: str) -> dict[str, Any]:
        """Start searching a folder (``/folders/add``)."""
        message, error = folder_mode.add_folder(self.state, raw_path)
        return _fail(error) if error else _ok(message)

    def remove_folder(self, root: str, *, delete_index: bool = False) -> dict[str, Any]:
        """Stop searching a folder (``/folders/remove``)."""
        message, error = folder_mode.remove_folder(
            self.state, root, delete_index=delete_index
        )
        return _fail(f"{message} {error}".strip()) if error else _ok(message)

    def reembed_folder(self, root: str) -> dict[str, Any]:
        """Re-embed a folder with the Settings embedder (``/folders/reembed``)."""
        message, error = folder_mode.reembed_folder(self.state, root)
        return _fail(error) if error else _ok(message)

    def shutdown(self) -> None:
        """Finish the folder indexer's batch in progress and release the folders."""
        if app_state._folder_scheduler is not None:
            app_state._folder_scheduler.stop()

    def open_vault(
        self, raw_path: str, *, confirm_non_vault: bool = False
    ) -> dict[str, Any]:
        """Open an existing vault or create one (same rules as ``/vaults/open``).

        Returns ``needs_confirm`` with ``confirm_path``/``entry_count`` when
        the target is a non-empty folder that holds no vault data.
        """
        vault_path, placement_note, error = vaults._resolve_vault_request(raw_path)
        if vault_path is None:
            return _fail(error)
        if (vault_path / FOLDER_INDEX_DIRNAME).is_dir():
            # A folder searched in folder mode: open the folder, not a vault.
            return self.add_folder(str(vault_path))
        created = not vault_path.is_dir()
        entries = app_state._existing_non_vault_entries(vault_path)
        if entries > 0 and not confirm_non_vault:
            return _fail(
                f"{vault_path} already contains {entries} item(s) that are not "
                "vault data.",
                needs_confirm=True,
                confirm_path=str(vault_path),
                entry_count=entries,
            )
        error = vaults._activate_vault(vault_path)
        if error:
            return _fail(error)
        if created:
            message = (
                f"Created new vault at {vault_path}. Add documents to make it "
                f"searchable.{placement_note}"
            )
        elif entries > 0:
            message = (
                f"Started a new vault at {vault_path}. This folder already holds "
                "files that are not vault data; index files will be created "
                f"alongside them.{placement_note}"
            )
        else:
            message = f"Opened vault at {vault_path}.{placement_note}"
        return _ok(message, vault_path=str(vault_path), created=created)

    def delete_vault(self, raw_path: str) -> dict[str, Any]:
        """Forget a recent vault and delete its folder (``/vaults/delete``)."""
        resolved = os.path.expanduser(raw_path.strip())
        if not resolved:
            return _fail("No vault specified.")
        if resolved not in user_settings.get_recent_vaults():
            return _fail("That vault is not in the recent list.")
        state = self.state
        if state.vault_path and os.path.realpath(state.vault_path) == os.path.realpath(
            resolved
        ):
            return _fail(
                "Cannot delete the vault that is currently open. Open a different "
                "vault first."
            )
        real_path = access_control.confine_vault(resolved)
        if real_path is None:
            user_settings.forget_vault(resolved)
            return _ok(
                f"Removed {resolved} from the list. It is outside "
                f"{access_control.vault_root()}, so its files were left untouched."
            )
        if vaults._is_dangerous_delete_target(real_path):
            return _fail(
                f"Refusing to delete {resolved}: path is too broad to be a vault."
            )
        existed = real_path.is_dir()
        try:
            if existed:
                shutil.rmtree(real_path)
        except OSError as exc:
            return _fail(f"Failed to delete {resolved}: {exc}")
        user_settings.forget_vault(resolved)
        if existed:
            return _ok(f"Deleted vault {resolved} and removed it from the list.")
        return _ok(
            f"Removed {resolved} from the list (its folder was already gone from disk)."
        )

    def list_directories(self, path: str = "") -> dict[str, Any]:
        """Folder-picker listing, identical to ``GET /api/directories``."""
        response = asyncio.run(query.list_directories(path=path))
        payload: dict[str, Any] = json.loads(bytes(response.body))
        payload["ok"] = response.status_code < 400
        return payload

    # -- indexing -----------------------------------------------------------------

    def start_indexing(
        self,
        source: str,
        vault: str = "",
        *,
        overwrite: bool = False,
        confirm_non_vault: bool = False,
    ) -> dict[str, Any]:
        """Validate and start the background indexing job (``/documents/index``)."""
        source = source.strip()
        if not source:
            if vault.strip():
                return self.open_vault(vault, confirm_non_vault=confirm_non_vault)
            return _fail("Enter a folder or glob pattern to index.")
        if self.state.folders and not vault.strip():
            return _fail(
                folder_mode.FOLDERS_INDEX_THEMSELVES_TEMPLATE.format(
                    how="enter the vault"
                )
            )
        pattern = vaults._resolve_source_pattern(source)
        doc_roots = access_control.document_roots()
        confined_prefix = access_control.confine(
            vaults._nonglob_prefix(pattern), doc_roots
        )
        if confined_prefix is None:
            return _fail(
                "Indexing on this machine is limited to documents under "
                f"{access_control.describe(doc_roots)}."
            )
        if not confined_prefix.exists():
            return _fail(
                f"'{source}' matched no files. Check the folder path or glob pattern."
            )
        vault_note = ""
        if vault.strip():
            vault_path, placement_note, error = vaults._resolve_vault_request(vault)
            if vault_path is None:
                return _fail(error)
            if os.path.realpath(vault_path) == os.path.realpath(
                vaults._nonglob_prefix(pattern)
            ):
                return _fail(
                    f"The vault cannot be the folder being indexed ({vault_path}). "
                    "The vault holds the search index; choose a different, empty "
                    "folder for it."
                )
            already_open = bool(self.state.vault_path) and os.path.realpath(
                self.state.vault_path
            ) == os.path.realpath(vault_path)
            if not already_open:
                created = not vault_path.is_dir()
                entries = app_state._existing_non_vault_entries(vault_path)
                if entries > 0 and not confirm_non_vault:
                    return _fail(
                        f"{vault_path} already contains {entries} item(s) that are "
                        "not vault data.",
                        needs_confirm=True,
                        confirm_path=str(vault_path),
                        entry_count=entries,
                    )
                error = vaults._activate_vault(vault_path)
                if error:
                    return _fail(error)
                vault_note = (
                    f"Created vault {vault_path}.{placement_note} "
                    if created
                    else f"Indexing into vault {vault_path}.{placement_note} "
                )
        elif not self.state.vault_path:
            return _fail("Choose a vault to index these documents into.")

        models = app_state._effective_models(self.state)
        started = vaults.start_index_job(
            vault_path=self.state.vault_path,
            source=source,
            pattern=pattern,
            embedding_model=models["embedding_model"],
            embedding_source=models["embedding_source"],
            chunk_size=models["chunk_size"],
            shingle_size=models["shingle_size"],
            shingle_overlap=models["shingle_overlap"],
            overwrite=overwrite,
        )
        if not started:
            return _fail(
                "An indexing run is already in progress; wait for it to finish."
            )
        return _ok(
            f"{vault_note}Indexing started. Embedding with "
            f"{models['embedding_source']}/{models['embedding_model']}."
        )

    @staticmethod
    def index_status() -> dict[str, Any]:
        return vaults._index_job_snapshot()

    def start_fulltext_index(self) -> dict[str, Any]:
        if not self.state.vault_path:
            return _fail("No vault is open.")
        if not vaults.start_fulltext_index_job(self.state.vault_path):
            return _fail(
                "A full-text index build is already in progress; wait for it to finish."
            )
        return _ok("Building the full-text index.")

    @staticmethod
    def fulltext_status() -> dict[str, Any]:
        return vaults._fulltext_index_job_snapshot()

    # -- search -------------------------------------------------------------------

    def semantic_search(
        self,
        text: str,
        *,
        apply_filter: bool = False,
        use_agent: bool = False,
        extra_effort: bool = False,
    ) -> dict[str, Any]:
        state = self.state
        if not state.vault_path:
            return _fail("Open a vault first.")
        if not text.strip():
            return _ok(results=[], note="", trace=[])
        if not state.search_pipeline:
            return _fail("The search pipeline is not available; check Settings.")
        if gone := self.vault_gone_note():
            return _fail(gone)
        if waiting := folder_mode.semantic_search_waiting(
            state, SEMANTIC_SEARCH_WAITING
        ):
            return _fail(waiting)
        try:
            pipelines._refresh_pipelines()
            pipelines._update_document_counts(state.vault_path)
            note = ""
            trace: list[str] = []
            if use_agent and state.agent_search_pipeline:
                outcome = result_views._select_with_agent(
                    state, text, extra_effort=extra_effort
                )
                results = result_views._process_semantic_results(outcome.results)
                note = outcome.note
                trace = outcome.trace
                if apply_filter and state.filtered_search_pipeline:
                    note += f" {result_views.AGENT_SEARCH_FILTER_NOTE}"
            elif apply_filter and state.filtered_search_pipeline:
                raw, filter_error = state.filtered_search_pipeline(text)
                results = result_views._process_semantic_results(raw)
                note = result_views._filter_outcome_note(len(results), filter_error)
            else:
                if use_agent:
                    note = "the agent is unavailable right now — plain search was run"
                results = result_views._process_semantic_results(
                    state.search_pipeline(text)
                )[: app_state.DEFAULT_SEARCH_RESULT_LIMIT]
        except Exception as exc:
            return _fail(str(exc))
        return _ok(results=results, note=note, trace=trace)

    def keyword_search(
        self, text: str, *, apply_filter: bool = False
    ) -> dict[str, Any]:
        state = self.state
        if not state.vault_path:
            return _fail("Open a vault first.")
        if gone := self.vault_gone_note():
            return _fail(gone)
        try:
            pipelines._refresh_pipelines()
            pipelines._update_document_counts(state.vault_path)
        except Exception as exc:
            return _fail(str(exc))
        if not text.strip():
            return _ok(results=[], note="")
        if not state.keyword_search_enabled or not state.keyword_search_pipeline:
            if state.folders:
                # As the web page says: folders build their own keyword index.
                return _fail(folder_mode.KEYWORD_SEARCH_STARTING)
            return _fail(
                "Keyword search needs a full-text index for this vault. Build "
                "one with the Build full-text index button above."
            )
        try:
            note = ""
            if apply_filter and state.filtered_keyword_search_pipeline:
                raw, filter_error = state.filtered_keyword_search_pipeline(text)
                results = result_views._process_semantic_results(raw)
                note = result_views._filter_outcome_note(len(results), filter_error)
            else:
                results = result_views._process_keyword_results(
                    list(state.keyword_search_pipeline(text))
                )
                if len(state.folders) > 1 and results:
                    # Fused by rank: the scores need not descend down the list.
                    note = "scores compare within a folder"
        except Exception as exc:
            return _fail(str(exc))
        if not results and self.keyword_index_stale():
            # The note shares a one-line row with the buttons, so keep it short
            # and put the explanation where the results would have been.
            return _ok(
                results=results,
                note="full-text index out of date",
                empty_text=(
                    "Documents were indexed after the full-text index was built, "
                    "so keyword search cannot see them yet. Press Rebuild "
                    "full-text index to include them."
                ),
            )
        return _ok(results=results, note=note)

    def chunk_text(self, lookup_path: str, snippet: str = "") -> dict[str, Any]:
        if not self.state.vault_path:
            return _fail("No vault is open.")
        try:
            text = folder_mode.chunk_text(self.state, lookup_path, snippet)
        except Exception as exc:
            return _fail(f"Could not load the chunk: {exc}")
        if not text:
            return _fail("The chunk text could not be found in the vault.")
        return _ok(content=text)

    def source_file(self, lookup_path: str) -> dict[str, Any]:
        """Resolve a result to its source document on disk (``/open-file``)."""
        if not self.state.vault_path:
            return _fail("No vault is open.")
        try:
            path = folder_mode.resolve_source_file(self.state, lookup_path)
        except Exception as exc:
            return _fail(f"Could not resolve the source document: {exc}")
        if path is None:
            return _fail("This result's source document is not in the vault index.")
        if not path.is_file():
            return _fail(f"The source document is no longer at {path}.")
        return _ok(path=str(path), is_text=looks_like_text(path))

    # -- ask ----------------------------------------------------------------------

    def ask(
        self,
        message: str,
        *,
        use_keyword_search: bool = False,
        use_agent: bool = False,
        extra_effort: bool = False,
    ) -> dict[str, Any]:
        """Answer a question with citations (``POST /chat``).

        With ``use_agent``, the agent gathers the context it answers from
        instead of a single retrieval; the tool calls it made come back as
        ``trace`` so the terminal can show them the way the web page does.
        ``extra_effort`` raises the agent's iteration cap for this question.
        """
        state = self.state
        if not state.vault_path:
            return _fail("Open a vault first.")
        if not message.strip():
            return _fail("Enter a question.")
        if not state.chat_pipeline:
            return _fail("The Ask pipeline is not available; check Settings.")
        if gone := self.vault_gone_note():
            return _fail(gone)
        if waiting := folder_mode.ask_waiting(state):
            return _ok(answer=waiting, citations=[], answered_by="", trace=[])
        citations: list[dict[str, Any]] = []
        retrieval_note = ""
        filter_error: str | None = None
        trace: list[str] = []
        answered_by_agent = False
        try:
            pipelines._refresh_pipelines()
            pipelines._update_document_counts(state.vault_path)
            result: str | dict[str, Any]
            if use_agent and state.agent_chat_pipeline:
                response, citations, trace, retrieval_note = (
                    result_views._answer_with_agent(
                        state, message, extra_effort=extra_effort
                    )
                )
                answered_by_agent = True
            elif use_keyword_search and state.keyword_chat_pipeline:
                result = state.keyword_chat_pipeline(message)
                response = result["response"]
                citations = result_views._process_semantic_results(result["background"])
                filter_error = result.get("filter_error")
                hits = result.get("keyword_hits")
                if hits:
                    retrieval_note = (
                        f"keyword search boosted retrieval ({hits} keyword "
                        f"hit{'s' if hits != 1 else ''} merged into the context)"
                    )
                else:
                    retrieval_note = (
                        "keyword search boosted retrieval (no extra keyword hits "
                        "for this question)"
                    )
            else:
                if use_keyword_search:
                    retrieval_note = (
                        "keyword search is unavailable right now — answered from "
                        "semantic retrieval only"
                    )
                result = state.chat_pipeline(message)
                if isinstance(result, dict):
                    response = result["response"]
                    citations = result_views._process_semantic_results(
                        result["background"]
                    )
                    filter_error = result.get("filter_error")
                else:
                    response = result
                    citations = result_views._chat_citations(state, message)
            if use_agent and not answered_by_agent:
                retrieval_note = result_views._prefix_note(
                    retrieval_note, result_views.AGENT_UNAVAILABLE_NOTE
                )
            if not state.show_source_paths:
                response = result_views._strip_answer_source_paths(response)
        except Exception as exc:
            error = str(exc)
            lowered = error.lower()
            chat_source = str(app_state._effective_models(state).get("chat_source", ""))
            if "ollama" in lowered and ("connect" in lowered or "refused" in lowered):
                error = (
                    "Set the Ollama server URL on the Settings tab (F6), "
                    "Connections & credentials. " + error
                )
            elif chat_source == "ollama" and (
                "timed out" in lowered or "timeout" in lowered
            ):
                # The client's own text is just "timed out": say which server
                # was waited on and where the URL is changed, as the
                # connection-refused message does.
                url, url_source = diagnostics._ollama_url_and_source()
                error = (
                    f"Timed out waiting for Ollama at {url} ({url_source}). If "
                    "that is the wrong server, change the Ollama server URL on the "
                    "Settings tab (F6), Connections & credentials; if it is the "
                    "right one, the model may still be loading or the machine "
                    f"unreachable. Original error: {error}"
                )
            elif ("openai" in lowered or "anthropic" in lowered) and (
                "api key" in lowered or "api_key" in lowered or "credential" in lowered
            ):
                error = (
                    "Enter the API key on the Settings tab (F6), Connections & "
                    "credentials. " + error
                )
            return _fail(error)
        if not state.show_source_paths:
            citations = [{k: v for k, v in c.items() if k != "path"} for c in citations]
        answered_by = result_views._answered_by(state)
        if retrieval_note:
            answered_by = f"{answered_by} · {retrieval_note}"
        partial = folder_mode._partial_index_note(state)
        if partial:
            answered_by = f"{answered_by} · {partial}"
        if state.result_filter_active:
            if answered_by_agent:
                answered_by += f" · {result_views.AGENT_FILTER_NOTE}"
            else:
                answered_by += (
                    f" · the vault's retrieval filter failed and was skipped ({filter_error})"
                    if filter_error
                    else " · the vault's retrieval filter was applied"
                )
        elif state.result_filter_error:
            answered_by += (
                " · the vault's retrieval filter does not compile and was not applied"
            )
        return _ok(
            answer=response, citations=citations, answered_by=answered_by, trace=trace
        )

    # -- settings -----------------------------------------------------------------

    def settings_view(self) -> dict[str, Any]:
        state = self.state
        return {
            "models": app_state._effective_models(state),
            "overrides": {
                "embedding_source": state.embedding_source or "",
                "embedding_model": state.embedding_model or "",
                "chat_source": state.chat_source or "",
                "chat_model": state.chat_model or "",
                "chunk_size": state.chunk_size,
                "shingle_size": state.shingle_size,
                "shingle_overlap": state.shingle_overlap,
                "rag_result_limit": state.rag_result_limit,
                "agent_search_result_count": state.agent_search_result_count,
                "agent_search_iterations": state.agent_search_iterations,
            },
            "embedding_sources": list(getEmbeddingSources()),
            "chat_sources": list(getPromptSources()),
            "credentials": credentials.describe(),
            "credentials_store": str(credentials.store_path()),
            "settings_file": str(user_settings.settings_file_path()),
        }

    def save_settings(
        self,
        *,
        embedding_source: str = "",
        embedding_model: str = "",
        chat_source: str = "",
        chat_model: str = "",
        chunk_size: str = "",
        shingle_size: str = "",
        shingle_overlap: str = "",
        rag_result_limit: str = "",
        agent_search_result_count: str = "",
        agent_search_iterations: str = "",
    ) -> dict[str, Any]:
        state = self.state
        previous = app_state._effective_models(state)
        minimums = user_settings.INTEGER_SETTING_MINIMUMS
        try:
            chunk = app_state._parse_int_setting(
                chunk_size, "Chunk size", minimums["chunk_size"]
            )
            shingle = app_state._parse_int_setting(
                shingle_size, "Shingle size", minimums["shingle_size"]
            )
            overlap = app_state._parse_int_setting(
                shingle_overlap, "Shingle overlap", minimums["shingle_overlap"]
            )
            limit = app_state._parse_int_setting(
                rag_result_limit, "Ask result count", minimums["rag_result_limit"]
            )
            agent_count = app_state._parse_int_setting(
                agent_search_result_count,
                "Agent chunk limit",
                minimums["agent_search_result_count"],
            )
            agent_iterations = app_state._parse_int_setting(
                agent_search_iterations,
                "Agent search iterations",
                minimums["agent_search_iterations"],
            )
        except ValueError as exc:
            return _fail(str(exc))
        if shingle is not None and overlap is not None and overlap >= shingle:
            return _fail("Shingle overlap must be smaller than shingle size.")
        user_settings.save_model_overrides(
            embedding_source=embedding_source,
            embedding_model=embedding_model,
            chat_source=chat_source,
            chat_model=chat_model,
            chunk_size=chunk,
            shingle_size=shingle,
            shingle_overlap=overlap,
            rag_result_limit=limit,
            agent_search_result_count=agent_count,
            agent_search_iterations=agent_iterations,
        )
        app_state.load_saved_model_overrides()
        if state.vault_path:
            try:
                pipelines._refresh_pipelines(force=True)
            except Exception as exc:
                return _ok(
                    "Settings saved, but the pipelines could not be rebuilt with "
                    f"them: {exc}"
                )
        models = app_state._effective_models(state)
        message = "Settings saved."
        embedding_changed = (
            previous["embedding_source"],
            previous["embedding_model"],
        ) != (models["embedding_source"], models["embedding_model"])
        if embedding_changed and state.folders:
            message += folder_mode.FOLDERS_KEEP_EMBEDDER_TEMPLATE.format(
                action="Re-embed selected, on the Vault tab"
            )
        elif embedding_changed:
            message += (
                " The embedding model changed. A vault keeps the embedder it was "
                "indexed with when it is reopened (Ctrl+R restores it for the "
                "open vault); to move a vault to the new model, re-index its "
                "documents with Overwrite."
            )
        return _ok(message)

    def save_credentials(self, changes: dict[str, str | None]) -> dict[str, Any]:
        """Persist connection settings; secrets set to "" are cleared.

        URL fields are checked first: a bare ``host:port`` is completed with
        ``http://`` (the outcome says so), and a URL that can never work (no
        host, or a scheme other than http/https) is refused here, where the
        field is, rather than saved and reported by the configuration probe
        as "Can't reach Ollama".
        """
        try:
            cleaned, notes = credentials.normalize_url_changes(changes)
        except credentials.UrlCredentialError as exc:
            return _fail(str(exc), field=exc.key)
        try:
            credentials.set_values(cleaned)
        except Exception as exc:
            return _fail(f"Could not save connection settings: {exc}")
        message = " ".join(["Connection settings saved for this app.", *notes])
        if self.state.vault_path:
            try:
                pipelines._refresh_pipelines(force=True)
            except Exception as exc:
                return _ok(f"Connection settings saved; pipelines not rebuilt: {exc}")
        return _ok(message)

    def config_status(
        self, *, probe: bool = True, download: bool = False
    ) -> dict[str, Any]:
        try:
            return app_state._collect_config_status(
                self.state, probe=probe, allow_download=download
            )
        except Exception as exc:
            return {
                "overall": "error",
                "checks": [
                    {
                        "name": "Configuration status",
                        "status": "error",
                        "value": "",
                        "summary": f"The status check itself failed: {exc}",
                    }
                ],
            }

    # -- retrieval filter ---------------------------------------------------------

    def filter_view(self) -> dict[str, Any]:
        return vaults._retrieval_filter_context(self.state)

    def filter_blocker(self) -> str:
        """Why the filter cannot be edited now, or "" when it can."""
        return vaults.retrieval_filter_blocker(self.state)

    def save_filter(
        self, *, action: str, script: str, enabled: bool, strict: bool
    ) -> dict[str, Any]:
        state = self.state
        if blocker := vaults.retrieval_filter_blocker(state):
            return _fail(blocker)
        if action == "remove":
            retrieval_filter.remove_script(state.vault_path)
            user_settings.clear_retrieval_filter_flags(state.vault_path)
            pipelines._refresh_pipelines(force=True)
            return _ok("Retrieval filter removed.")
        if not script.strip():
            return _fail("Enter a script, or use Remove to delete the saved one.")
        error = retrieval_filter.validate_script(script)
        if action == "validate":
            return _fail(error) if error else _ok("The script compiles.")
        if error:
            return _fail(error)
        retrieval_filter.save_script(state.vault_path, script)
        user_settings.set_retrieval_filter_flags(
            state.vault_path, enabled=enabled, strict=strict
        )
        pipelines._refresh_pipelines(force=True)
        if enabled:
            return _ok("Retrieval filter enabled.")
        return _ok(
            'Retrieval filter saved but not enabled — tick "Enabled on this '
            'machine" in the dialog to apply it.'
        )

    # -- misc ---------------------------------------------------------------------

    def vault_embedding_record(self) -> dict[str, Any] | None:
        if not self.state.vault_path:
            return None
        return vault_metadata.load_embedding_config(self.state.vault_path)
