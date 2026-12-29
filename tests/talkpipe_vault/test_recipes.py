"""The vault's recipes for the ChatterLang Composer and the checks its
steps declare: every recipe is a script talkpipe compiles, the ones that
need no chat model run here on the sample notes, and a check says what a
user can do about a vault that cannot be searched."""

import pytest
import talkpipe
from talkpipe import catalog
from talkpipe.pipe.check import CheckFailed

from talkpipe_vault.pipelines import config
from talkpipe_vault.pipelines.checks import check_vault
from talkpipe_vault.recipes import (
    INDEX_A_FOLDER,
    KEYWORD_AND_MEANING,
    SEARCH_BY_MEANING,
    VAULT_RECIPES,
    sample_notes,
)
from tests.conftest import FAKE_EMBEDDING_SOURCE


@pytest.fixture
def offline(monkeypatch, tmp_path, fake_embedder, scripted_model):
    """The vault's data in a temporary folder, and models that need no
    server: the test embedder, and talkpipe-agents' scripted chat model."""
    from talkpipe.llm import config as llm_config

    class _Silent:
        """A chat provider for the steps that only have to be built."""

        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setitem(llm_config._promptAdapter, "scripted", _Silent)
    monkeypatch.setenv("TALKPIPE_VAULT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        config,
        "get_config",
        lambda: {
            "embedding_source": FAKE_EMBEDDING_SOURCE,
            "embedding_model": "fake",
            "chat_source": "scripted",
            "chat_model": "scripted",
        },
    )


@pytest.mark.parametrize("recipe", VAULT_RECIPES, ids=lambda r: r.name)
def test_every_recipe_compiles_and_says_what_it_does(recipe, offline):
    assert recipe.name.startswith("Vault: ")
    assert recipe.summary
    talkpipe.compile(recipe.script)


@pytest.mark.parametrize("recipe", [SEARCH_BY_MEANING, KEYWORD_AND_MEANING])
def test_the_search_recipes_run_on_the_sample_notes(recipe, offline, capsys):
    list(talkpipe.compile(recipe.script)())
    printed = capsys.readouterr().out
    assert "Sample notes indexed: 4" in printed
    assert "Note: " in printed
    assert ".md" in printed


def test_a_question_with_a_comma_is_one_question():
    """echo splits its data at commas unless told the delimiter."""
    import re

    for recipe in VAULT_RECIPES:
        for step in re.findall(r'echo\[data="([^"]*)"([^\]]*)\]', recipe.script):
            data, rest = step
            assert "," not in data or "delimiter=" in rest, recipe.name


def test_the_first_recipe_asks_for_a_folder_and_nothing_else_does():
    assert INDEX_A_FOLDER.script.startswith("INPUT FROM askFile[directory=True")
    assert all("askFile" not in r.script for r in VAULT_RECIPES[1:])


def test_a_vault_check_passes_once_the_folder_is_indexed(offline, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "note.txt").write_text("The boiler is serviced in October.")
    with pytest.raises(CheckFailed, match="no index yet"):
        check_vault({"vault_path": str(docs)})
    gone = catalog.check_component("vaultSearch", vault_path=str(tmp_path / "gone"))
    assert not gone.ok
    assert "does not exist" in gone.message
    list(talkpipe.compile(f'INPUT FROM echo[data="{docs}"] | indexFolder')())
    assert "can be searched" in check_vault({"vault_path": str(docs)})
    assert catalog.check_params("vaultChat") == (
        "vault_path",
        "chat_model",
        "chat_source",
    )
    assert sample_notes().endswith("samples/notes")
