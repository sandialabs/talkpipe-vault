"""What the vault's sources and segments declare to talkpipe.

talkpipe 1.5 places a component by what it declares: its category and title
(where the ChatterLang Composer and the reference list it), the items it
takes and emits (the type check, and "what can come next"), and which
parameters the configuration fills in. This module holds the shapes of the
items the vault emits and the signatures built from them; each component
applies its own with ``@declare_category`` and ``@declare_io`` where it is
defined. Nothing here does anything at run time.
"""

# No ``from __future__ import annotations`` here: with it a TypedDict cannot
# tell which of its keys are NotRequired, and every key counts as required.
from typing import Annotated, Any, NotRequired, TypedDict

from talkpipe.pipe.signature import (
    INPUT,
    INT,
    IO,
    PATH,
    STR,
    Assigns,
    ConfiguredBy,
    Content,
    FieldRole,
    FieldSpec,
    ListOf,
    Meta,
    Params,
    PathStr,
    Record,
    Requires,
    Type,
    With,
    also_reads,
    field_io,
    from_annotation,
    need,
)
from talkpipe.search.abstract import SearchResult

from .config import CHAT_MODEL, CHAT_SOURCE, EMBEDDING_MODEL, EMBEDDING_SOURCE

# ---------------------------------------------------------------------------
# Parameters the configuration fills in
# ---------------------------------------------------------------------------
# The key named is talkpipe's own (what its segments and the Composer's
# settings use); the vault also reads its shorter spelling of each
# (``chat_model``, ``embedding_source``, ...; see ``pipelines/config.py``).
# The second argument is the vault's default when no key is set.

CHAT_MODEL_CONFIGURED = ConfiguredBy("default_model_name", CHAT_MODEL)
CHAT_SOURCE_CONFIGURED = ConfiguredBy("default_model_source", CHAT_SOURCE)
EMBEDDING_MODEL_CONFIGURED = ConfiguredBy(
    "default_embedding_model_name", EMBEDDING_MODEL
)
EMBEDDING_SOURCE_CONFIGURED = ConfiguredBy(
    "default_embedding_model_source", EMBEDDING_SOURCE
)

#: A vault, or a folder with a folder-mode index; a list searches several.
VaultPath = PathStr | list[PathStr]

# ---------------------------------------------------------------------------
# The items the vault emits
# ---------------------------------------------------------------------------


class FileEvent(TypedDict):
    """A file that was created, modified or deleted (``fileWatcher``)."""

    event: Annotated[str, '"created", "modified" or "deleted"', Meta()]
    path: Annotated[PathStr, "The file's absolute path", Content(primary=True)]


class FolderChange(TypedDict):
    """A document file that is new, changed or gone (``folderChanges``)."""

    event: Annotated[str, '"added", "changed" or "deleted"', Meta()]
    path: Annotated[PathStr, "The file's absolute path", Content(primary=True)]
    relpath: Annotated[str, 'Its path within the folder, "/"-separated', Meta()]
    folder: Annotated[PathStr, "The folder's absolute path", Meta()]


class FolderStatus(TypedDict):
    """How far a folder's index is (``indexFolder``, ``watchFolders``)."""

    # no Content field: a status is about a folder, and a step that follows
    # should not be pointed at the folder's path as the text to work on
    root: Annotated[PathStr, "The folder", Meta()]
    name: Annotated[str, "The folder's name", Meta()]
    phase: Annotated[
        str, '"scanning", "keywords", "meaning", "ready", "paused", ...', Meta()
    ]
    files_total: Annotated[int, "Document files found", Meta()]
    files_keyword: Annotated[int, "Files searchable by keyword", Meta()]
    files_embedded: Annotated[int, "Files searchable by meaning", Meta()]
    files_pending: Annotated[int, "Files not indexed yet", Meta()]
    files_error: Annotated[int, "Files that could not be read", Meta()]
    files_empty: Annotated[int, "Files with no text", Meta()]
    chunks: Annotated[int, "Chunks stored", Meta()]
    keyword_coverage: Annotated[float, "Share of files searchable by keyword", Meta()]
    vector_coverage: Annotated[float, "Share of files searchable by meaning", Meta()]
    complete: Annotated[bool, "Every file is embedded", Meta()]
    finished: Annotated[bool, "Nothing more will be indexed", Meta()]
    role: Annotated[str, '"writer", "reader" or "read-only"', Meta()]
    writer: Annotated[str, "Who is indexing the folder", Meta()]
    stalled: Annotated[bool, "The writer stopped reporting", Meta()]
    error: Annotated[str, "Why the folder could not be indexed, or empty", Meta()]
    vector_error: Annotated[str, "Why embedding stopped, or empty", Meta()]
    embedding: Annotated[str, "The embedder, as source/model", Meta()]
    index_path: Annotated[PathStr, "Where the index is kept", Meta()]
    in_folder: Annotated[bool, "The index is inside the folder", Meta()]
    location_reason: Annotated[str, "Why the index is kept where it is", Meta()]
    watch_mode: Annotated[str, "How changes are noticed", Meta()]


class KeywordHit(TypedDict):
    """One keyword-search hit (``vaultTextSearch``, ``searchLance``)."""

    doc_id: Annotated[str, "The chunk's id in the index", Meta()]
    score: Annotated[float, "Relevance of the chunk to the query", Meta()]
    document: Annotated[
        dict[str, Any], "The stored chunk's fields", Content(primary=True)
    ]


class Judgement(TypedDict):
    """A search result and the judge's decision on it."""

    result: Annotated[SearchResult, "The result judged", Content(primary=True)]
    keep: Annotated[bool, "Whether it helps answer the question", Meta()]
    reason: Annotated[str, "Why, in the judge's words", Meta()]


class AnswerWithBackground(TypedDict):
    """``vaultChat``'s answer with what it was built from."""

    response: Annotated[str, "The answer", Content(primary=True)]
    background: Annotated[
        list[SearchResult], "The results the prompt was built from", Content()
    ]
    filter_error: Annotated[
        str | None, "Why the retrieval filter was not applied, or None", Meta()
    ]
    keyword_hits: NotRequired[
        Annotated[int, "Chunks the keyword search returned", Meta()]
    ]


HIT = from_annotation(SearchResult)
HITS = ListOf(HIT)
KEYWORD_HIT = from_annotation(KeywordHit)


def _outcome(py: type, *, response: bool) -> Record:
    """The record of an agent's outcome. The outcomes are dataclasses,
    which talkpipe cannot describe from an annotation, so their fields are
    listed here."""
    fields: dict[str, FieldSpec] = {}
    if response:
        fields["response"] = FieldSpec(
            STR, FieldRole.CONTENT, primary=True, description="The answer"
        )
    fields.update(
        results=FieldSpec(
            HITS,
            FieldRole.CONTENT,
            primary=not response,
            description="The chunks the agent kept, best first",
        ),
        note=FieldSpec(STR, FieldRole.METADATA, description="How the run ended"),
        trace=FieldSpec(
            ListOf(STR), FieldRole.METADATA, description="The agent's tool calls"
        ),
        error=FieldSpec(
            STR, FieldRole.METADATA, description="Why the run stopped, or empty"
        ),
        undecided=FieldSpec(
            INT, FieldRole.METADATA, description="Chunks shown but not decided on"
        ),
    )
    return Record(fields=fields, open=False, extensible=False, name=py.__name__, py=py)


def agent_outcome_io(py: type, *, response: bool) -> Any:
    """A question in, an agent's outcome out (``vaultAgentSearch``,
    ``vaultAgentChat``)."""
    record = _outcome(py, response=response)
    return lambda p: field_io(p, STR, record, converts=True)


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


def _one_or_all(p: Params, one: Type) -> IO:
    """A field segment that answers a query with a list: emitted whole,
    one item at a time with ``multi_emit``, or stored under ``set_as``."""
    if p["set_as"] or not p["multi_emit"]:
        return field_io(p, STR, ListOf(one))
    return IO((need(p, "field", STR),), one)


def vault_search_io(p: Params) -> IO:
    return _one_or_all(p, HIT)


def vault_text_search_io(p: Params) -> IO:
    return _one_or_all(p, KEYWORD_HIT)


def vault_chat_io(p: Params) -> IO:
    answer = from_annotation(AnswerWithBackground) if p["include_background"] else STR
    return field_io(p, STR, answer)


def search_lance_io(p: Params) -> IO:
    """``searchLance``: a query in, keyword hits out. Its query is turned
    into text, so anything is accepted."""
    requirement = need(p, "field", STR, converts=True)
    if p["set_as"]:
        return IO(
            (requirement, Assigns(p["set_as"], "set_as")),
            With(INPUT, p["set_as"], ListOf(KEYWORD_HIT)),
        )
    emitted = ListOf(KEYWORD_HIT) if p["all_results_at_once"] else KEYWORD_HIT
    return IO((requirement,), emitted)


def _stores(p: Params, name: Any, value: Type) -> IO:
    """The incoming item with ``value`` stored under ``name``. Before the
    name is given (it is a required parameter, and a tool asks what a
    component does before filling it in) the item is passed on as it is."""
    if not isinstance(name, str) or not name:
        # still an item that can take a field: a plain string cannot
        return IO((Assigns("result", "set_as"),), INPUT)
    return IO((Assigns(name, "set_as"),), With(INPUT, name, value))


#: ``mergeSearchResults``: the lists named in ``field_list`` become one.
#: A list that is not there contributes nothing.
merge_io = also_reads(
    lambda p: _stores(p, p["set_as"], HITS), "field_list", lenient=True
)

#: ``filterSearchResults``: the list in ``field``, filtered, stored under
#: ``set_as`` or back where it was.
filter_io = also_reads(
    lambda p: _stores(p, p["set_as"] or p["field"], HITS), "field", lenient=True
)

#: ``judgeSearchResults``: each result judged, or only the kept ones.
judge_io = also_reads(
    lambda p: _stores(
        p,
        p["set_as"],
        HITS if p["drop_ignored"] else ListOf(from_annotation(Judgement)),
    ),
    "results_field",
    "question_field",
    "looking_for_field",
    "known_field",
    "seen_field",
    lenient=True,
)


def index_folder_io(p: Params) -> IO:
    return field_io(p, PATH, from_annotation(FolderStatus))


#: ``buildVectorDBFromPaths``: file events in (their ``path`` is read), the
#: stored chunks out.
class StoredChunk(TypedDict):
    shingle_id: Annotated[str, "The chunk's id", Meta()]
    shingle: Annotated[str, "The chunk's text", Content(primary=True)]
    source: Annotated[PathStr | None, "The file it came from", Meta()]
    title: Annotated[str | None, "The file's name", Meta()]


build_from_paths_io = IO((Requires(PATH, "path"),), from_annotation(StoredChunk))

__all__ = [
    "CHAT_MODEL_CONFIGURED",
    "CHAT_SOURCE_CONFIGURED",
    "EMBEDDING_MODEL_CONFIGURED",
    "EMBEDDING_SOURCE_CONFIGURED",
    "AnswerWithBackground",
    "FileEvent",
    "FolderChange",
    "FolderStatus",
    "Judgement",
    "KeywordHit",
    "StoredChunk",
    "VaultPath",
    "agent_outcome_io",
    "build_from_paths_io",
    "filter_io",
    "index_folder_io",
    "judge_io",
    "merge_io",
    "search_lance_io",
    "vault_chat_io",
    "vault_search_io",
    "vault_text_search_io",
]
