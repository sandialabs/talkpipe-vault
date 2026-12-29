"""The vault in talkpipe's ChatterLang Composer.

Only the Composer imports this module (through the
``talkpipe.composer.recipes`` entry point), so the rest of the package
never loads Qt. The recipes themselves are plain data in
:mod:`talkpipe_vault.recipes`.
"""

from __future__ import annotations

from talkpipe.app.composer.api import Recipe

from .recipes import VAULT_RECIPES

#: The ``talkpipe.composer.recipes`` entry point: the vault's recipes,
#: listed in the Recipes tab after the Composer's own.
RECIPES: tuple[Recipe, ...] = tuple(Recipe(*recipe) for recipe in VAULT_RECIPES)

__all__ = ["RECIPES"]
