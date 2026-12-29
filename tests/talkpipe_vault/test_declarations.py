"""What the vault's sources and segments declare to talkpipe: what each is
for, what it takes and emits, and which parameters the configuration fills
in. talkpipe's catalog, its type check and the ChatterLang Composer place a
component by these, so a component that declares nothing is listed under
"Everything else" and fits nowhere."""

import pytest
from talkpipe import catalog
from talkpipe.pipe.signature import describe

SOURCES = (
    "fileWatcher",
    "folderChanges",
    "listIntoVectorDB",
    "watchFolders",
    "watchIntoVectorDB",
)
# name -> the parameters it cannot be described without
SEGMENTS = {
    "buildVectorDBFromPaths": {"vault_path": "v"},
    "extractSearchKeywords": {},
    "filterSearchResults": {"script": "| firstN[n=1]", "field": "hits"},
    "indexFolder": {},
    "judgeSearchResults": {},
    "mergeSearchResults": {"field_list": "a,b", "set_as": "hits"},
    "searchLance": {"path": "v"},
    "vaultAgentChat": {"vault_path": "v"},
    "vaultAgentSearch": {"vault_path": "v"},
    "vaultChat": {"vault_path": "v"},
    "vaultSearch": {"vault_path": "v"},
    "vaultTextSearch": {"vault_path": "v"},
}
COMPONENTS = [(name, "source", {}) for name in SOURCES] + [
    (name, "segment", params) for name, params in SEGMENTS.items()
]


@pytest.mark.parametrize(("name", "kind", "params"), COMPONENTS)
def test_every_component_says_what_it_is_for_and_what_it_emits(name, kind, params):
    signature = catalog.signature_of(name, kind, **params)
    assert signature.category in ("input", "search"), name
    assert signature.title, name
    assert signature.words, name
    assert signature.declared, name
    assert signature.emits_text() != "unknown", name


def emits(name, **params):
    return describe(catalog.signature_of(name, **params).io.emits)


def test_the_types_say_what_a_following_step_gets():
    hit = "SearchResult {score: float, doc_id: str, document: dict[str, str] | None}"
    assert emits("vaultSearch", vault_path="v") == f"list[{hit}]"
    assert emits("vaultSearch", vault_path="v", multi_emit=True) == hit
    assert emits("vaultChat", vault_path="v") == "str"
    assert emits("vaultChat", vault_path="v", set_as="answer") == (
        "the input item with 'answer': str"
    )
    assert "response: str" in emits(
        "vaultChat", vault_path="v", keyword_search=True, include_background=True
    )
    assert emits("vaultTextSearch", vault_path="v").startswith("KeywordHit {")
    assert emits("vaultAgentChat", vault_path="v").startswith("AgentChatOutcome {")
    assert "response: str" in emits("vaultAgentChat", vault_path="v")
    assert emits("extractSearchKeywords") == "str"
    assert emits("indexFolder").startswith("FolderStatus {")
    assert "path: path" in emits("folderChanges", path="docs")
    assert "path: path" in emits("fileWatcher", path="docs")
    assert emits("judgeSearchResults").startswith(
        "the input item with 'judged': list[Judgement {"
    )
    assert emits("judgeSearchResults", drop_ignored=True) == (
        f"the input item with 'judged': list[{hit}]"
    )
    assert emits("mergeSearchResults", field_list="a,b", set_as="hits") == (
        f"the input item with 'hits': list[{hit}]"
    )


def test_what_fits_after_what():
    """The Composer's "what can come next": a folder path fits indexFolder,
    a question fits the searches, and what a search emits fits the merge."""
    after_folder = {
        c.name: c for c in catalog.can_follow("INPUT FROM askFile[directory=True]")
    }
    assert after_folder["indexFolder"].fit == "yes"
    after_question = {
        c.name: c.fit
        for c in catalog.can_follow('INPUT FROM echo[data="who is my dentist"]')
    }
    for name in ("vaultSearch", "vaultTextSearch", "vaultChat", "vaultAgentChat"):
        assert after_question[name] == "yes", name
    assert "mergeSearchResults" not in after_question  # a question is no item
    changes = {
        c.name: c for c in catalog.can_follow('INPUT FROM folderChanges[path="docs"]')
    }
    assert changes["readFile"].params.get("field") == "path"
    # a folder's status is no question: after indexing, a search is not
    # pointed at the folder's path as if it were one. A step that takes any
    # item (vaultAgentChat turns what it is given into text) may be listed
    # as that, with no field picked for it
    after_index = {
        c.name: c
        for c in catalog.can_follow('INPUT FROM echo[data="docs"] | indexFolder')
    }
    for name in ("vaultSearch", "vaultChat", "vaultAgentChat"):
        offered = after_index.get(name)
        assert offered is None or (
            not offered.specific and "field" not in offered.params
        ), name


def test_the_words_people_use_find_the_components():
    for name in ("vaultSearch", "vaultChat", "vaultAgentChat", "indexFolder"):
        assert "notes" in catalog.category_of(name, "segment").words, name
    for name in ("vaultSearch", "vaultTextSearch", "vaultAgentSearch"):
        assert "question" in catalog.category_of(name, "segment").words, name
    # help a user reads says what multi_emit does, not who may set it
    by_name = {p["name"]: p for p in catalog.parameters_of("vaultSearch")}
    assert "not by the user" not in by_name["multi_emit"]["description"]


def test_model_parameters_say_which_configuration_key_fills_them():
    by_name = {p["name"]: p for p in catalog.parameters_of("vaultChat")}
    assert by_name["chat_model"]["configured_by"] == "default_model_name"
    assert by_name["chat_model"]["configured_default"] == "mistral-small"
    assert by_name["chat_source"]["configured_by"] == "default_model_source"
    assert by_name["embedding_model"]["configured_by"] == "default_embedding_model_name"
    assert (
        by_name["embedding_source"]["configured_by"] == "default_embedding_model_source"
    )
    for name in ("indexFolder", "vaultAgentSearch", "judgeSearchResults"):
        marked = [p for p in catalog.parameters_of(name) if p["configured_by"]]
        assert marked, name
