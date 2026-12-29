"""Starter workflows for the ChatterLang Composer's Recipes tab.

talkpipe's Composer (1.5.0b2 and later) lists the recipes that installed
packages name in the ``talkpipe.composer.recipes`` entry point after its
own. These are the vault's: index a folder, search it by meaning and by
keyword, answer from it, and let an agent gather what answers. All but the
first run on four sample notes that come with the package, so none needs
files of the reader's own; point ``vault_path`` at a folder of yours once
it is indexed.

The models are the ones set in Edit ▸ Settings (or the vault's defaults:
an in-process embedder, and ``mistral-small`` on Ollama), so none is named.
The sample notes' index is kept in the vault's data folder
(``index_location="home"``), not beside the installed package.

This module is plain data and imports nothing from Qt; the Composer's
``Recipe`` objects are made from it in :mod:`talkpipe_vault.composer`.
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple


class VaultRecipe(NamedTuple):
    """A named ChatterLang script and what it is for, as the Composer's
    ``Recipe`` takes them."""

    name: str
    summary: str
    script: str


def sample_notes() -> str:
    """The folder of sample notes that comes with the package, written so
    that it can stand inside a ChatterLang string on any system."""
    return (Path(__file__).parent / "samples" / "notes").as_posix()


_NOTES = sample_notes()
#: The statement that indexes the sample notes; the searches follow it.
_INDEX_SAMPLES = (
    f'INPUT FROM echo[data="{_NOTES}"]\n'
    '| indexFolder[index_location="home"]\n'
    '| formatItem[field_list="files_total:Sample notes indexed"]\n'
    "| print;\n"
)

INDEX_A_FOLDER = VaultRecipe(
    "Vault: index a folder of your documents",
    "Asks for a folder and indexes every document in it (PDF, Word, "
    "Markdown, text, HTML, CSV) for the two searches: by keyword first, "
    "then by meaning. The index is kept in the folder itself, in .tpvault, "
    "so run it again and only new and changed files are processed. Then "
    "put the folder's path in vault_path in any recipe below.",
    'INPUT FROM askFile[directory=True, label="Folder of documents to index"]\n'
    "| indexFolder\n"
    '| formatItem[field_list="root:Folder,files_total:Files found,'
    "files_keyword:Searchable by keyword,files_embedded:Searchable by "
    'meaning,embedding:Embedder"]\n'
    "| print",
)

SEARCH_BY_MEANING = VaultRecipe(
    "Vault: search notes by meaning",
    "Indexes the sample notes, then finds the passages closest in meaning "
    "to each question: none of the questions uses the notes' own words. "
    "Each hit is printed with the note it came from.",
    _INDEX_SAMPLES + 'INPUT FROM echo[data="When does the heating get looked at?|'
    'What do I need for my holiday?", delimiter="|"]\n'
    f'| vaultSearch[vault_path="{_NOTES}", limit=1, multi_emit=True]\n'
    '| formatItem[field_list="document.title:Note,document.content:Text"]\n'
    "| print",
)

ASK_THE_NOTES = VaultRecipe(
    "Vault: ask your notes a question",
    "Answers each question from the sample notes and names the notes it "
    "drew on. With keyword_search the model also picks keywords from the "
    "question, so a passage found by either search reaches the answer.",
    _INDEX_SAMPLES + 'INPUT FROM echo[data="Who is my dentist and when is my next '
    'appointment?|Who is fixing the roof, and what will it cost?", '
    'delimiter="|"]\n'
    '| toDict[field_list="_:question"]\n'
    f'| vaultChat[vault_path="{_NOTES}", field="question", set_as="answer", '
    "keyword_search=True, limit=3]\n"
    '| formatItem[field_list="question:Question,answer:Answer"]\n'
    "| print",
)

KEYWORD_AND_MEANING = VaultRecipe(
    "Vault: keyword and meaning together",
    "A hybrid search built from its parts: the same query goes to the "
    "search by meaning and the search by keyword, and mergeSearchResults "
    "fuses the two lists by rank, so a passage both found comes first.",
    _INDEX_SAMPLES + 'INPUT FROM echo[data="boiler service"]\n'
    '| toDict[field_list="_:query"]\n'
    f'| vaultSearch[vault_path="{_NOTES}", field="query", set_as="by_meaning", '
    "limit=3]\n"
    f'| vaultTextSearch[vault_path="{_NOTES}", field="query", '
    'set_as="by_keyword", limit=3, multi_emit=False]\n'
    '| mergeSearchResults[field_list="by_meaning,by_keyword", set_as="hits", '
    'strategy="rrf"]\n'
    '| extractProperty[property="hits"]\n'
    "| flatten\n"
    '| formatItem[field_list="document.title:Note,document.content:Text"]\n'
    "| print",
)

AGENT_GATHERS = VaultRecipe(
    "Vault: an agent gathers what answers",
    "For a question no single passage answers, an agent searches the "
    "sample notes as often as it needs to, by meaning and by keyword. "
    "Every hit is judged against the question before the agent sees it, "
    "and only the ones that help are kept. The answer is built from "
    "those, and the note says how the search ended.",
    _INDEX_SAMPLES + 'INPUT FROM echo[data="Which appointments and visits do I have in '
    # the delimiter: echo would split the question at its comma
    '2027, and when is each?", delimiter="|"]\n'
    f'| vaultAgentChat[vault_path="{_NOTES}"]\n'
    '| formatItem[field_list="response:Answer,note:How the search ended"]\n'
    "| print",
)

VAULT_RECIPES: tuple[VaultRecipe, ...] = (
    INDEX_A_FOLDER,
    SEARCH_BY_MEANING,
    ASK_THE_NOTES,
    KEYWORD_AND_MEANING,
    AGENT_GATHERS,
)

__all__ = [
    "AGENT_GATHERS",
    "ASK_THE_NOTES",
    "INDEX_A_FOLDER",
    "KEYWORD_AND_MEANING",
    "SEARCH_BY_MEANING",
    "VAULT_RECIPES",
    "VaultRecipe",
    "sample_notes",
]
