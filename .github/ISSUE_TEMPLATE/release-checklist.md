---
name: Release Checklist
about: Steps for doing a new release (see RELEASING.md for detail)
title: Release vX.Y.Z
labels: ''
assignees: ''

---

Assumes the TalkPipe and talkpipe-agents releases this depends on are
already out and working. RELEASING.md has the detail of every line. The
first half can be done by an agent; the second is a person's.

**Preparation**

- [ ] Request: the version is valid for its kind and branch; `master` up to date, CI green, working tree clean
- [ ] `talkpipe[libraries]` and `talkpipe-agents` floors in `pyproject.toml` match what this release needs and are on PyPI (`uv lock` if changed; a pre-release floor only in a pre-release)
- [ ] CHANGELOG: `## In Development` → `## X.Y.Z (YYYY-MM-DD)`, fresh empty section above; install commands in their pre-release or plain forms; on a `chore/release-X.Y.Z` branch with a merge request
- [ ] `pytest`, `TALKPIPE_CHECK_SIGNATURES=1 pytest`, `ruff check .`, `ruff format --check .`, `mypy`, `uv lock --check`
- [ ] `bandit` and `safety`
- [ ] Build with `SETUPTOOLS_SCM_PRETEND_VERSION=X.Y.Z`, `twine check`, and install the wheel into a **new** virtual environment
- [ ] Application test, web UI (`vault-server --no-browser`, scratch `TALKPIPE_VAULT_HOME`, real chat model, not eliza)
    - [ ] a folder: indexing progress, keyword search before embedding, changes picked up, a second folder, Close / Open / Remove
    - [ ] create a vault from a folder, indexing completes, reopens from recent vaults, add a second folder
    - [ ] Settings: configuration status OK, model/URL change persists across restart, bad URL reported
    - [ ] Semantic search, keyword search (phrase + boolean), **Open** links serve documents
    - [ ] Ask: answer cites sources; keyword-boost checkbox and "Answered by" line behave
    - [ ] `--resume` restarts into the same vault or folders
- [ ] Application test, `vault-tui`: search/keywords/ask match the web UI, Settings saves, `--resume` works, usable at 80×24 and in tmux
- [ ] Application test, command line: `vault-index` and `makevectordatabase` output opens in `vault-server`
- [ ] Composer: components listed with category and title, the "Vault: …" recipes run with a real model, **Check** on a vault step
- [ ] Documentation examples added or changed in this release run as written
- [ ] Container built with `APP_VERSION`, run per README, reports the version, holds no Qt, index `/documents`, survives a restart
- [ ] Upgrade check: vault created by the previous release still opens (note any re-index requirement in the changelog)
- [ ] Report: each step's evidence, what could not be checked without a screen, the merge request, the publication commands

**Publication**

- [ ] Review the report, try by hand what it could not see, merge
- [ ] CI green on the merge commit; push `master` to GitHub and CI green there
- [ ] Tag the merge commit on `master` (`git tag -a vX.Y.Z -m vX.Y.Z`) and push the tag to both hosts; a final release also advances `stable`
- [ ] Publish the release on GitHub (pre-release for alphas/betas/rcs); watch `publish-package` and the container build finish
- [ ] Verify: `pip install talkpipe-vault==X.Y.Z` in a fresh venv, `vault-server --no-browser` serves http://127.0.0.1:8002; published container image starts
