"""Agent-driven retrieval for the Search and Ask pages.

Instead of showing (or answering from) the top-k vector hits, an agent
searches the vault iteratively, each search keeping what is worth having.
``vaultAgentSearch`` shows the chunks kept; ``vaultAgentChat`` answers the
question from them.

**How it is put together.** The agent is talkpipe-agents' ``llmAgent``
segment, running its *findings loop*: the vault's search tools
(``agent_tools``) are finding tools, and talkpipe-agents' ``JudgeFindings``
hook judges each call's findings with a ``FindingsSession`` per question.
The segments here own the *vault* concerns — opening the vault, the searches
the tools call, the retrieval prompt, running the RAG prompt over what the
agent kept — and nothing about running a model or judging. Which tools an
agent gets is a parameter, and so is its system prompt, so tools and agents
mix and match without editing this file::

    vaultAgentChat[vault_path="~/notes-vault",
                   tools="vector_search,enough_information,think"]

Names the vault does not own (``enough_information``, ``think`` above) come
from talkpipe-agents' own registry. What each tool does lives in
``agent_tools``; see its docstring, and ``docs/AGENT_RETRIEVAL.md`` for
using the tools elsewhere.

**Every search is judged inside the loop.** After a search tool returns its
hits, and before the agent sees them, the judge (``judgeSearchResults``'
``FindingsJudge``) decides on every hit — kept, with a relevance grade,
unless it is off the question or repeats a kept chunk nearly word for word —
in one batched model call that costs the agent no turn. Deciding cannot be skipped, and the judge
checks hits against the user's question, so an agent that drifts off it
(reading a word in the question as some other thing with the same name)
keeps nothing rather than the wrong thing. The agent's job is what to search
for: what the answer still lacks.

**The stopping criterion is the agent's judgement, not a result count.** It
searches, and asks itself after each search what the question still lacks;
it stops when it can answer, whether that took one chunk or eight.
``max_chunks`` (Settings → Agent Chunk Limit) is a ceiling on
how much context one run may collect, not a goal, and ``max_iterations``
(Settings → Agent Search Iterations) caps the agent turns — both exist only
to bound a run that never reaches the judgement. The outcome's note says
which of the endings happened, because each means something different
about how complete the selection is.

Every tool call and its outcome is reported through ``progress`` (stdout by
default, so the agent's behavior can be watched from the server console) and
collected in the outcome's ``trace`` for the results page.
"""

from __future__ import annotations

import copy
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Annotated, Any, Self

from talkpipe.chatterlang import register_segment
from talkpipe.data.extraction import ReadFile
from talkpipe.llm.chat import LLMPrompt
from talkpipe.pipe.basic import AbstractFieldSegment
from talkpipe.pipe.category import declare_category
from talkpipe.pipe.check import declare_check
from talkpipe.pipe.signature import declare_io
from talkpipe.pipelines.basic_rag import AppendRAGSources, ConstructRAGPrompt
from talkpipe.search.abstract import SearchResult
from talkpipe.util.config import parse_key_value_str
from talkpipe_agents import (
    FindingsJudge,
    FindingsSession,
    JudgeFindings,
    LLMAgent,
    build_agent_model,
)

from .agent_tools import SearchBackend, build_tools, parse_tool_names
from .checks import CHAT_PARAMS, check_vault_and_agent
from .config import (
    RAG_PROMPT_DIRECTIVE,
    RAG_SYSTEM_PROMPT,
    get_chat_model,
    get_chat_source,
    get_vector_db_path,
    get_whoosh_index_path,
)
from .declared import (
    CHAT_MODEL_CONFIGURED,
    CHAT_SOURCE_CONFIGURED,
    EMBEDDING_MODEL_CONFIGURED,
    EMBEDDING_SOURCE_CONFIGURED,
    VaultPath,
    agent_outcome_io,
)
from .judge_results import JudgeSearchResults, search_findings
from .keyword_search import ExtractSearchKeywords
from .search_results import SEARCH_RESULT_RENAMES
from .vault_paths import resolve_vault_paths
from .vault_search import VaultSearch, VaultTextSearch

logger = logging.getLogger(__name__)

# A ceiling on how much context one run may collect, not a goal: the agent
# stops when it judges it can answer the question well, and this only bounds
# a run that never reaches that judgement.
DEFAULT_MAX_CHUNKS = 10
DEFAULT_MAX_ITERATIONS = 8
# Hits returned per search call, and how much of each chunk the agent sees.
DEFAULT_SEARCH_LIMIT = 8
# Terms in a keyword query built by the extract_keywords tool.
DEFAULT_MAX_KEYWORDS = 8

RETRIEVAL_SYSTEM_PROMPT = """You gather the text chunks from a personal document vault that are needed to answer a user's question well. You do not answer the question yourself; you direct the searches the answer will be built from.

Every search returns its results already judged against the question: the relevant ones are kept as findings for the answer, the rest are ignored, and the reply tells you what each kept finding contributes and what is already known. Your job is to decide what to search for.
1. Search with vector_search (natural-language, conceptual queries) and keyword_search (exact terms, names, identifiers; Whoosh syntax: terms are ANDed, use OR for alternatives and double quotes for phrases). Read the question's terms in their ordinary sense: a word in it names what it usually names, not some other thing that happens to share the name, unless the kept findings show otherwise.
2. Each search takes looking_for: say in one phrase what this search should find that the answer still lacks - a fact, a date, a name, the other side of a comparison, a second document to corroborate the first - so a result that supplies just that is kept even if it is not the whole answer. For the first search, leave it empty: the question itself is what is looked for.
3. After each search, ask yourself what the question still needs. Could it be answered completely and accurately from what is already known? If some part is still missing, search for that specific piece, using terms, names and phrasings from the kept findings. Do not repeat a query you already ran. If a search kept nothing, search with different terms rather than the same ones again.
4. Stop by calling enough_information as soon as the kept findings would let you answer the question well, saying in one short phrase what they cover. That judgement is the reason to stop - not the number of findings collected. More findings that add nothing are not better than stopping. If repeated searches keep nothing new and the question still cannot be fully answered, call enough_information anyway and say what is missing. If nothing at all has been kept after searching with different terms, the notes do not cover the question: enough_information is refused with nothing kept, so reply with the single word done instead. You have a limited number of turns, and every tool reply says how many are left; when it says the next turn is your last, call enough_information at once instead of searching again, so the answer is built from what has been kept.
Use extract_keywords when you want a keyword query built for you: give it the question or a topic in plain language and it returns a keyword query to pass to keyword_search. You may also write keyword queries yourself.
Use read_document when a kept finding suggests its document holds more of the answer - the finding is cut off, it is one step of a procedure or one item of a list, or its document is plainly where the question's topic is covered. The part read is judged like a search result; say in looking_for what you hope it holds.
After calling enough_information, or once you are told to stop, reply with the single word: done."""

# What the session tells the agent once the run is over. The agent only
# gathers; the answer is built afterwards from what it kept, so it should
# not spend a reply on one.
STOP_INSTRUCTION = "Stop calling tools and reply: done"

# The enough_reason a run gets when the judge found the first search's
# results sufficient and the agent was never started.
FIRST_SEARCH_ENOUGH = "the first search's results answer it, by the judge's verdict"

# Shown instead of an answer when the agent kept nothing: the RAG prompt would
# have no context at all, and a model asked to answer from nothing invents one.
# It leads with what that most often means for the reader -- the notes do not
# cover the question -- before the ways to check that it is not the agent.
# Every hit a search found was judged, so "nothing relevant" is accurate.
NO_CONTEXT_ANSWER = (
    "The notes in this vault don't appear to answer this question: the agent "
    "searched them and found nothing relevant. If you expected an answer, try "
    "rephrasing the question, indexing the documents that hold it, choosing a "
    "chat model with stronger tool calling, or asking without the agent."
)

# Shown instead of an answer when the run failed before keeping anything: the
# agent never got to look, so the vault and the question are not the problem.
AGENT_ERROR_ANSWER = (
    "The agent stopped with an error before it kept any chunk, so there was "
    "nothing to answer from; the note says what went wrong. Check that the "
    "chat model is available and supports tool calling, or ask without the "
    "agent."
)

# Appended to the note of a run that ended without the agent's judgement, the
# ceiling, or the turn cap: that is how a model weak at tool calling ends a
# run, and nothing else on the page would tell the reader the model is why.
WEAK_TOOL_CALLING_HINT = (
    "Models weak at tool calling usually end a run this way; a chat model "
    "with stronger tool calling may do better."
)


@dataclass
class AgentSearchOutcome:
    """What an agent-driven search produced: the kept chunks (as
    SearchResult, best first), a one-line note describing how the run
    ended, and the tool-call trace."""

    results: list[SearchResult]
    note: str
    trace: list[str] = field(default_factory=list)
    # The exception text when the run stopped with an error, else "".
    # Keyword-only, so AgentChatOutcome's positional fields are unchanged.
    error: str = field(default="", kw_only=True)
    # How many chunks the agent was shown but neither kept nor ignored.
    undecided: int = field(default=0, kw_only=True)


@dataclass
class AgentChatOutcome(AgentSearchOutcome):
    """An agent-retrieved answer. Everything an AgentSearchOutcome carries —
    the kept chunks are the citations and the RAG context the answer was
    built from — plus the answer itself."""

    response: str = ""


def kept_results(session: FindingsSession) -> list[SearchResult]:
    """The chunks a run kept, as SearchResult, best first (by the judge's
    relevance grade, ties in keep order): each finding's original hit (a
    document part read whole is a hit of its own)."""
    return [finding.to_search_result() for finding in session.kept]


# The findings loop's endings (``FindingsSession.ending``), in the pages'
# words: chunks and searches rather than findings and calls. Ordered most to
# least satisfying; each means something different about how complete the
# selection is, so the note says which happened.
ENDING_NOTES = {
    "judge_enough": "found the first search enough: answered without an agent turn",
    "enough": "judged it had enough to answer",
    "capacity": "filled its {max_kept}-chunk maximum",
    "timeout": "hit its {max_seconds:g}-second time budget",
    "turn_cap": "hit the {max_iterations}-iteration cap",
    # It searched, every hit was judged, none was worth keeping, and it
    # stopped: the right ending for a question the notes do not cover
    # (enough_information is refused with nothing kept), so the model is not
    # to blame for it.
    "nothing_relevant": "found nothing relevant to keep",
    "undecided": "stopped without saying it had enough",
}


def outcome_note(
    session: FindingsSession, stop_reason: str, max_iterations: int
) -> str:
    """One line on how a finished run ended, in the pages' terms.

    The session says how it ended (``session.ending``); this only words it
    for chunks, searches and iterations, with a hint for the ending a weak
    tool-calling model causes. An error gets its own note (``select_chunks``).
    """
    ending = session.ending(stop_reason)
    how = ENDING_NOTES[ending].format(
        max_kept=session.max_kept,
        max_seconds=session.max_seconds or 0,
        max_iterations=max_iterations,
    )
    if ending == "enough" and session.enough_reason:
        how += f" ({session.enough_reason})"
    hint = f" {WEAK_TOOL_CALLING_HINT}" if ending == "undecided" else ""
    kept = len(session.kept_ids)
    undecided = len(session.undecided)
    searches = session.calls
    return (
        f"Agent {how}: kept {kept} chunk{'s' if kept != 1 else ''} after "
        f"{searches} search{'es' if searches != 1 else ''}, "
        f"ignored {len(session.ignored_ids)}"
        + (f", left {undecided} undecided" if undecided else "")
        + f".{hint}"
    )


# Reads a document for the read_document tool through the registry indexing
# reads with, so whatever could be indexed can be read back whole.
_read_file = ReadFile(skip_errors=False).as_function(single_in=True)


def _print_progress(message: str) -> None:
    print(message, flush=True)


@register_segment("vaultAgentSearch")
@declare_category(
    "search",
    title="Let an agent search a vault",
    words="agent iterative judge select results documents folder",
)
@declare_check(check_vault_and_agent, depends_on=CHAT_PARAMS)
@declare_io(agent_outcome_io(AgentSearchOutcome, response=False))
class AgentVaultSearch(AbstractFieldSegment):
    """
    Segment that lets an agent select a vault's search results iteratively.

    Expects input items containing a search query string (either as the full
    item or in a specified field). For each query an agent runs the vault's
    vector and keyword searches as tools — with an LLM keyword extractor it
    can call to build a keyword query — refining its queries from what it
    finds. Each search's hits are judged before the agent sees them, against
    the question and what the agent said the search was looking for, so
    every hit is kept or ignored. It runs until it judges that what has been
    kept would answer the question well and says so, or until the chunk
    ceiling or the iteration cap stops it.

    Emits an AgentSearchOutcome: the kept chunks as SearchResult objects
    (best first), a note describing how the run ended, and the trace of tool
    calls that was also reported through the progress callable.
    """

    def __init__(
        self,
        vault_path: Annotated[
            VaultPath,
            "Vault path (LanceDB created by makevectordatabase), or a folder "
            "with a folder-mode index; a list searches them together",
        ],
        field: Annotated[
            str | None, "The field to extract. If none, use full item."
        ] = None,
        set_as: Annotated[str | None, "The field to set/append the result as."] = None,
        multi_emit: Annotated[
            bool,
            "Whether this class potentially emits multiple results per item."
            "Should be set by the subclass constructor call or the field_segment decorator, not by the user.",
        ] = False,
        embedding_model: Annotated[
            str | None,
            "Model name for generating embeddings. If None, uses TalkPipe config or default.",
            EMBEDDING_MODEL_CONFIGURED,
        ] = None,
        embedding_source: Annotated[
            str | None,
            "Source/provider for the embedding model. If None, uses TalkPipe config or default.",
            EMBEDDING_SOURCE_CONFIGURED,
        ] = None,
        chat_model: Annotated[
            str | None,
            "Model the agent reasons (and, for vaultAgentChat, answers) with. If None, uses TalkPipe config or default.",
            CHAT_MODEL_CONFIGURED,
        ] = None,
        chat_source: Annotated[
            str | None,
            "Source/provider of the agent's model. If None, uses TalkPipe config or default.",
            CHAT_SOURCE_CONFIGURED,
        ] = None,
        tools: Annotated[
            str | list[str] | None,
            "Tools the agent gets, by name ('vector_search,read_document,…' or "
            "a list). Vault tools come from agent_tools; any other name is "
            "resolved in talkpipe-agents' registry. None = the default pack.",
        ] = None,
        system_prompt: Annotated[
            str | None, "The agent's system prompt. If None, uses the retrieval prompt."
        ] = None,
        max_chunks: Annotated[
            int,
            "Ceiling on chunks kept per run. Not a target: the agent stops "
            "when it judges it can answer the question, and this only bounds "
            "a run that never gets there.",
        ] = DEFAULT_MAX_CHUNKS,
        max_iterations: Annotated[
            int, "Cap on agent turns per query."
        ] = DEFAULT_MAX_ITERATIONS,
        search_limit: Annotated[
            int, "Hits returned to the agent per search call."
        ] = DEFAULT_SEARCH_LIMIT,
        rename_fields: Annotated[
            str | None,
            "Document fields to rename during normalization, as 'old:new,old:new'.",
        ] = SEARCH_RESULT_RENAMES,
        max_keywords: Annotated[
            int, "Maximum terms in a query built by the extract_keywords tool."
        ] = DEFAULT_MAX_KEYWORDS,
        progress: Annotated[
            Callable[[str], None] | None,
            "Called with each trace line as the agent works (tool calls, "
            "decisions, how the run ended). None prints them to stdout; pass "
            "a logger method, a list's append, or a no-op to keep them off it.",
        ] = None,
        first_search: Annotated[
            bool,
            "Run the plain vector search on the question first and judge its "
            "hits before the agent starts. When the judge finds them enough "
            "to answer, the run ends there, with no agent turn; otherwise the "
            "agent starts from what was kept and is told what is missing. Off "
            "by default: on the benchmark it helps some chat models and costs "
            "others, so it is a choice per deployment, not a default.",
        ] = False,
    ) -> None:
        super().__init__(field=field, set_as=set_as, multi_emit=multi_emit)
        self.vault_path = vault_path
        self.embedding_model = embedding_model
        self.embedding_source = embedding_source
        self.chat_model = chat_model if chat_model is not None else get_chat_model()
        self.chat_source = chat_source if chat_source is not None else get_chat_source()
        self.tool_names = parse_tool_names(tools)
        self.system_prompt = system_prompt or RETRIEVAL_SYSTEM_PROMPT
        self.max_chunks = max(1, max_chunks)
        self.max_iterations = max(1, max_iterations)
        self.search_limit = max(1, search_limit)
        self.max_keywords = max(1, max_keywords)
        self.first_search = first_search
        self.rename_fields = (
            parse_key_value_str(rename_fields, require_value=True)
            if rename_fields
            else {}
        )
        self.tell = progress or _print_progress
        # Resolve the tool names when the segment is built, not mid-search, so
        # an unknown tool surfaces up front (compile time for ChatterLang).
        # The tools hold no per-question state, so one set serves every run;
        # they call the search bindings below, which _bind_vault backs.
        self.agent_tools = build_tools(self.search_backend(), self.tool_names)
        self._bind_vault()

    def _bind_vault(self) -> None:
        """Open the vault and the models the search bindings below rely on.

        The one step of construction that touches the outside world — the
        vault on disk, the embedder, the judge and keyword-extraction models,
        the agent model — so a test double can replace just this and run the
        real constructor otherwise. The agent model is resolved here rather
        than per query so a bad chat configuration fails the build, where the
        app can fall back to plain search, instead of failing mid-search.
        A vault path that does not exist is refused here too: searching it
        would create an empty folder and send the agent through a whole run
        of empty searches before anyone saw the typo.
        """
        # A folder stands for its folder-mode index; resolved again at each
        # search, so a folder indexed after this segment was built is found.
        for path in resolve_vault_paths(self.vault_path):
            if not os.path.isdir(get_vector_db_path(path)):
                raise ValueError(
                    f"No vault at {path!r}: the folder does not exist. "
                    "Check the path, or build the vault first (makevectordatabase "
                    "or the Vaults & Documents page)."
                )
        build_agent_model(self.chat_source, self.chat_model)
        # The judge every search's hits go through: the same chat model as
        # the agent, so one configuration governs the run.
        self._judge = JudgeSearchResults(
            chat_model=self.chat_model, chat_source=self.chat_source
        )
        self._vector_search = VaultSearch(
            vault_path=self.vault_path,
            embedding_model=self.embedding_model,
            embedding_source=self.embedding_source,
            limit=self.search_limit,
        ).as_function(single_in=True, single_out=True)
        # Same LLM keyword distillation the Ask page's keyword boost uses.
        self._extract_keywords = ExtractSearchKeywords(
            chat_model=self.chat_model,
            chat_source=self.chat_source,
            max_keywords=self.max_keywords,
        ).as_function(single_in=True, single_out=True)

    def with_max_iterations(self, max_iterations: int) -> Self:
        """A copy of this segment that may take *max_iterations* turns.

        The copy shares the vault, embedder and model bindings (and the
        tools), which hold no per-query state, so the app can offer a longer
        run (Extra Effort) next to the normal one without opening the vault
        twice.
        """
        clone = copy.copy(self)
        clone.max_iterations = max(1, max_iterations)
        return clone

    # -- search bindings (overridable for tests) -----------------------------
    # What the tools search with. Each is looked up when a tool calls it, so
    # the tools pick up an override in a subclass or on the instance.

    def search_backend(self) -> SearchBackend:
        """The bindings below, as the tools' backend."""
        return SearchBackend(
            vector_search=lambda query: self.vector_search(query),
            keyword_search=lambda query: self.keyword_search(query),
            keyword_index_exists=lambda: self.keyword_index_exists(),
            extract_keywords=lambda question: self.extract_keywords(question),
            read_document=lambda source: self.read_document(source),
            rename_fields=self.rename_fields,
        )

    def vector_search(self, query: str) -> list[Any]:
        raw = self._vector_search(query)
        if isinstance(raw, dict):
            raw = [raw]
        return list(raw or [])

    def keyword_index_exists(self) -> bool:
        return any(
            os.path.isdir(get_whoosh_index_path(path))
            for path in resolve_vault_paths(self.vault_path)
        )

    def keyword_search(self, query: str) -> list[Any]:
        # Built per call: the index may not have existed when the segment was
        # constructed (it can be built between two questions).
        search = VaultTextSearch(vault_path=self.vault_path, limit=self.search_limit)
        return list(search.process_value(query))

    def extract_keywords(self, question: str) -> str:
        return str(self._extract_keywords(question))

    def read_document(self, source: str) -> str:
        # The source comes from a hit the vault returned, never from the
        # agent, so only documents this vault indexed can be read — with the
        # same extractors indexing used.
        if not os.path.isfile(source):
            raise FileNotFoundError(
                f"{os.path.basename(source)} is not on this server's filesystem"
            )
        return "\n".join(item.content for item in _read_file(source))

    @property
    def findings_judge(self) -> FindingsJudge | None:
        """The judge every finding is decided by; None runs the session
        without one, the agent keeping and ignoring by hand."""
        return self._judge.findings_judge

    def make_session(self, question: str = "") -> FindingsSession:
        """The findings session for one run on *question* (what the judge
        judges findings against)."""
        return FindingsSession(
            question,
            max_kept=self.max_chunks,
            max_turns=self.max_iterations,
            tell=self.tell,
            stop_instruction=STOP_INSTRUCTION,
        )

    def make_agent(self, session: FindingsSession) -> LLMAgent:
        """The llmAgent for one query, running the findings loop over
        *session*. The vault installs the loop's hook itself, rather than
        passing ``judge=True``, so that the session is its own: the agent is
        told to reply "done" once the run is over (it does not answer), and
        the vault reads the session to word the outcome. Built per query
        because the hook holds that query's session; the model behind it is
        cheap to resolve."""
        return LLMAgent(
            model=self.chat_model,
            source=self.chat_source,
            system_prompt=self.system_prompt,
            tools=self.agent_tools,
            max_turns=self.max_iterations,
            progress=session.tell,
            hooks=[JudgeFindings(session, self.findings_judge)],
        )

    def search_first(self, session: FindingsSession, query: str) -> str:
        """The plain retrieval, before the agent: run the vector search on
        the question itself and put its hits through the judge, exactly as
        the agent's own ``vector_search`` call would (the findings loop's
        ``JudgeFindings.seed``: one judge call, the hits kept or ignored in
        the session, the same reply text). When the judge's verdict is that
        what was kept answers the question, the session ends there and the
        agent is never started: the answer costs one search and one judge
        call, as plain Ask does. Returns the reply, for the agent's opening
        prompt otherwise."""
        findings = search_findings(self.vector_search(query), self.rename_fields)
        return str(
            JudgeFindings(session, self.findings_judge).seed(
                "vector_search",
                findings,
                args={"query": query},
                reason=FIRST_SEARCH_ENOUGH,
            )
        )

    def run_agent(self, session: FindingsSession, query: str) -> str:
        """Drive the agent over *session* for *query*; returns the stop reason.

        With ``first_search``, the plain search runs first (``search_first``)
        and the agent only when the judge found its results wanting; it then
        opens on the first search's reply and what the answer still lacks
        (the session's ``opening_prompt``), so its turns go to the gap rather
        than to repeating the first search."""
        reply = None
        if self.first_search:
            reply = self.search_first(session, query)
            if session.enough:
                return "first_search"
        prompt = session.opening_prompt(reply, tool="vector_search")
        agent = self.make_agent(session)
        agent.as_function(single_in=True, single_out=True)(prompt)
        # The library keeps the Strands result of the last item; its stop
        # reason tells a run the turn cap ended from one the agent ended.
        return str(agent.last_result.stop_reason) if agent.last_result else ""

    def select_chunks(self, value: str) -> AgentSearchOutcome:
        """Run one agent-driven selection for *value* and report the outcome.

        Kept separate from ``process_value`` so the Ask variant below — and
        the app, which builds one segment and drives both pages from it — can
        reuse the selection without the segment's emission behavior.
        """
        session = self.make_session(value)
        session.tell(
            f"agent search: {value!r} (at most {session.max_kept} chunks, "
            f"{self.max_iterations} iterations)"
        )
        try:
            stop_reason = self.run_agent(session, value)
        except Exception as exc:
            logger.warning("Agent search failed", exc_info=True)
            session.tell(f"agent search failed: {exc}")
            note = f"The agent stopped with an error ({exc}); " + (
                "showing what it kept." if session.kept_ids else "it kept nothing."
            )
            return AgentSearchOutcome(
                kept_results(session),
                note,
                session.trace,
                error=str(exc) or repr(exc),
                undecided=len(session.undecided),
            )
        note = outcome_note(session, stop_reason, self.max_iterations)
        session.tell(note)
        return AgentSearchOutcome(
            kept_results(session), note, session.trace, undecided=len(session.undecided)
        )

    def process_value(self, value: str) -> AgentSearchOutcome:
        return self.select_chunks(value)


@register_segment("vaultAgentChat")
@declare_category(
    "search",
    title="Answer from a vault with an agent",
    words="agent rag question ask documents sources chat folder",
)
@declare_io(agent_outcome_io(AgentChatOutcome, response=True))
class AgentVaultChat(AgentVaultSearch):
    """
    Segment that answers a question from chunks an agent selected.

    Expects input items containing a question string (either as the full item
    or in a specified field). The agent gathers the context exactly as
    vaultAgentSearch does — iterative vector and keyword search, every hit
    judged as it arrives, until it judges that what has been kept would
    answer the question well — and the chunks kept become the background of
    a RAG prompt answered by the chat model, with the cited sources
    appended. When nothing was kept, no prompt is sent.

    Takes the same parameters as vaultAgentSearch. Emits an AgentChatOutcome:
    the answer, the kept chunks as SearchResult objects (best first), a
    note describing how the selection ended, and the trace of tool calls that
    was also reported through the progress callable.
    """

    @cached_property
    def _answer(self) -> Callable[[dict[str, Any]], Any]:
        # The same RAG prompt -> completion -> sources stages vaultChat ends
        # with, so an agent-gathered answer is worded and cited identically;
        # only the retrieval in front of them differs. Built on first use:
        # the chat model was already validated when the segment was built.
        return (
            ConstructRAGPrompt(
                prompt_directive=RAG_PROMPT_DIRECTIVE,
                background_field="_background",
                content_field="query",
                set_as="_ragprompt",
            )
            | LLMPrompt(
                model=self.chat_model,
                source=self.chat_source,
                system_prompt=RAG_SYSTEM_PROMPT,
                field="_ragprompt",
                set_as="_partial_rag_response",
            )
            | AppendRAGSources(
                partial_answer_field="_partial_rag_response",
                set_as="chat_response",
            )
        ).as_function(single_in=True, single_out=True)

    def answer(self, question: str, background: list[SearchResult]) -> str:
        """Answer *question* from *background* with the RAG prompt."""
        result = self._answer({"query": question, "_background": background})
        return str(result.get("chat_response", ""))

    def process_value(self, value: str) -> AgentChatOutcome:
        outcome = self.select_chunks(value)
        if outcome.results:
            response = self.answer(value, outcome.results)
        elif outcome.error:
            response = AGENT_ERROR_ANSWER
        else:
            response = NO_CONTEXT_ANSWER
        return AgentChatOutcome(
            outcome.results,
            outcome.note,
            outcome.trace,
            response,
            error=outcome.error,
            undecided=outcome.undecided,
        )
