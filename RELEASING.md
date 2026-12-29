# Releasing TalkPipe Vault

There is no version string to bump. The package version is derived from the
git tag by `setuptools_scm`, so a release is a tag plus a published release
that triggers the publish workflow.

This plan assumes the TalkPipe and talkpipe-agents releases the vault
depends on are already out and working: their own release checklists cover
the libraries. What it does **not** assume is that the vault still works on
top of them: the automated suite exercises the plumbing, but the application
must be tried before the tag goes on. Do not skip the manual section.

The procedure is the same as TalkPipe's and talkpipe-agents', with the
application test added. The development branch here is `master`.

## Who does what

A release has two halves. **Preparation** is everything that can be checked
before a tag exists, and an agent can do all of it. **Publication** is the
tag, the pushes and the GitHub release, and a person does it. In a regular
release the agent never creates or pushes a tag, never pushes to `stable`,
never pushes to GitHub and never publishes a release. The one exception is
the [security hotfix](#security-hotfix-releases).

A release is driven by a release issue, opened from the *Release Checklist*
template, or by a person asking for it. A person may of course do the
preparation too: the steps are the same.

## Tag conventions

Tags are PEP 440 versions with a `v` prefix. The kind of release decides
where it may be tagged:

| Kind              | Tag         | Example     | Tagged on                        | `stable`         |
|-------------------|-------------|-------------|----------------------------------|------------------|
| Alpha             | `vX.Y.ZaN`  | `v1.4.0a1`  | `master` or a feature branch     | does not move    |
| Beta              | `vX.Y.ZbN`  | `v1.4.0b1`  | `master` only                    | does not move    |
| Release candidate | `vX.Y.ZrcN` | `v1.4.0rc1` | `master` only                    | does not move    |
| Final             | `vX.Y.Z`    | `v1.4.0`    | `master`, then `stable` advanced | moves to the tag |

- Do not use other spellings (`v1.0.0-beta.1`, `v1.0.0.b1`): they only make
  version sorting harder.
- A beta or a release candidate says the work is on `master`. Work that is
  still on a branch can only be an alpha, tagged on that branch.
- A final release and `stable` always agree: `stable`, the repository's
  default branch, is advanced to the tag in the same sitting.
- The vault follows [semantic versioning](https://semver.org/): PATCH for
  fixes only, MINOR for new features and options that keep existing
  behavior, MAJOR for changes that break an existing vault, configuration
  key, or command-line flag.

## Preparation (agent)

The work happens on a topic branch `chore/release-X.Y.Z` off `master`, with
a merge request back into it. A step that fails stops the release: report
it rather than working around it. A fix to the code goes through a merge
request of its own, and the preparation starts again afterwards.

1. **Check the request.** The version is a valid tag of the stated kind and
   higher than the last tag on that line, and the kind is allowed on the
   branch (table above). `master` is up to date, its working tree is clean,
   and its latest CI run is green.
2. **TalkPipe floors.** The `talkpipe[libraries]>=…` and
   `talkpipe-agents>=…` floors in `pyproject.toml` name the lowest releases
   this version works with, and those releases are on PyPI. A release that
   needs newer ones raises the floors and re-locks (`uv lock`) in a merge
   request of its own first. A pre-release floor (`talkpipe[libraries]>=1.5.0b2`)
   is allowed in a pre-release only: a final release of the vault waits for
   final releases of both.
3. **Changelog and install commands.** Rename the `## In Development`
   section in `CHANGELOG.md` to `## X.Y.Z (YYYY-MM-DD)` and add a fresh
   empty `## In Development` above it. While the current release is a
   pre-release, the README's and the Developer Guide's install commands and
   the Advanced Guide's image lines use the pre-release forms (`pip install
   --pre`, `uv tool install --prerelease allow`, the `experimental` image
   tag), and the README says which full release the plain forms give; a
   full release switches them back. These are the only changes in the
   merge request, unless a later step turns up an error in the
   documentation.
4. **Tests and the code-quality gate.** `pytest`, then
   `TALKPIPE_CHECK_SIGNATURES=1 pytest`, `ruff check .`,
   `ruff format --check .`, `mypy` and `uv lock --check`.
5. **Security.** `bandit -c pyproject.toml -r src/`, and `safety` the way
   the `security-scan` job runs it: in an environment of its own, scanning
   the packages of a second one that holds the vault (`safety` caps
   filelock below TalkPipe's floor, so it cannot share the vault's
   environment).
6. **Build.** The tag does not exist yet, so give the build the version:

   ```bash
   SETUPTOOLS_SCM_PRETEND_VERSION=X.Y.Z python -m build
   twine check dist/*
   ```

   The wheel holds the templates, the static files and
   `talkpipe_vault/samples/notes`.
7. **Fresh install.** Install the built wheel in a new environment,
   resolved from PyPI the way a user's install is (not from the lock).
   Check that the installed version is `X.Y.Z` and that importing
   `talkpipe` alone registers `vaultSearch` and `indexFolder`. Steps 8 to
   10 run in this environment, against the wheel and not the checkout.
8. **Test the application** ([below](#manual-application-test)), with a
   real chat model. An agent carries out everything there that a command, an
   HTTP request or a scripted terminal can show, and says in its report
   what it could only check that way (a page's look, a click) so the person
   knows what is left to try by hand.
9. **The Composer.** With `talkpipe[composer]` added to the environment:
   every vault component is in the Composer's component list with a
   category and a title; each "Vault: …" recipe runs as a script
   (`chatterlang_script`) against a real model and answers from the sample
   notes; and **Check** on a `vaultSearch` step reports a missing folder,
   an unindexed one and an indexed one correctly.
10. **Documentation examples.** Run every example that this release added
    or changed in `docs/DEVELOPER_GUIDE.md` and the README, as written.
11. **Container.** Build the image and run it as the manual section says.
    It must not contain Qt (`pip list` in the image shows no PySide6).
12. **Report.** Push the merge request and report, on the release issue
    when there is one: the result of each step with its evidence (commands,
    counts), the model used, anything that could not be run and why, the
    merge request link, and the publication commands below with the version
    filled in.

## Publication (person)

1. **Review** the report and the merge request, and merge it. Try by hand
   whatever the report says an agent could not see, in the web interface
   and, for a release that changes what the Composer shows, in
   `chatterlang_composer`.
2. **Wait for CI** on the merge commit to pass.
3. **Push to GitHub and resolve any CI/CD issues.** Push `master` and wait
   for CI there; it runs jobs the self-hosted server skips. Nothing copies
   commits between the two hosts. A fix goes through a merge request like
   any other change, and steps 2 and 3 repeat on the new commit, so the tag
   lands on a commit that passes on both hosts.

   ```bash
   git push github master
   ```

4. **Tag** the merge commit on `master` and push the tag to both hosts:

   ```bash
   git checkout master && git pull
   git tag -a vX.Y.Z -m "vX.Y.Z"
   git push origin vX.Y.Z
   git push github vX.Y.Z
   ```

5. **Advance `stable`**, for a final release only. `stable` only ever
   points at a full release, so skip this for alphas, betas and release
   candidates:

   ```bash
   git push origin vX.Y.Z^{commit}:stable
   git push github vX.Y.Z^{commit}:stable
   ```

6. **Publish a release** for the tag on GitHub (*Releases → Draft a new
   release*), marking alphas, betas and release candidates as
   pre-releases. The CI workflow's `release: published` trigger runs
   `publish-package`, which builds the sdist and wheel, `twine check`s
   them, and uploads to PyPI with the `PYPI_API_TOKEN` repository secret;
   the container job (GitHub only) pushes
   `ghcr.io/sandialabs/talkpipe-vault:<version>` plus `latest` (final) or
   `experimental` (pre-release). Watch the run finish. **Only the GitHub
   release publishes to PyPI.**
7. **Verify** with a fresh environment: `pip install talkpipe-vault==X.Y.Z`,
   `python -c "from importlib.metadata import version; print(version('talkpipe-vault'))"`,
   then `vault-server --no-browser` starts and the home page loads on
   http://127.0.0.1:8002. Pull the published container image and check it
   starts the same way, and `curl http://127.0.0.1:8002/api/health` reports
   the release version once started. For a pre-release, also check that the
   README's install commands (`pip install --pre`, `uv tool install
   --prerelease allow`, the `experimental` image tag) pick up the new
   version, and that they still read right once a full release follows.
8. **Close** the release issue, when there is one.

Nothing is bumped afterwards; the next commit on `master` reports itself as
`X.Y.(Z+1).devN` automatically.

## Manual application test

Run this from a **wheel installed into a new virtual environment**
(preparation steps 6 and 7), not the editable checkout — packaging mistakes (missing templates, static files, entry
points) only show up that way. Use a scratch `TALKPIPE_VAULT_HOME` and a
small folder of real documents (a few PDFs, some text or Markdown, one image
if the install supports it). Configure a real chat provider so the Ask page
can be judged against a real model — a working Ollama via
`TALKPIPE_OLLAMA_SERVER_URL`, or an OpenAI or Anthropic key; **eliza output
proves only that the plumbing runs**, never answer quality.

Web (`vault-server --no-browser`, http://127.0.0.1:8002):

- Folders: `vault-server ~/notes --no-browser` opens the folder; the pages
  show indexing progress, Keyword Search works before embedding finishes,
  Ask says what it is answering from, and Semantic Search turns on once the
  folder has vectors. A `.tpvault` appears inside the folder (or under app
  data when Settings says so). Adding, changing and deleting a file is
  picked up without a restart. A second folder added on Vaults & Documents
  is searched alongside the first and every result names its folder.
  **Close** keeps the folder listed but unsearched, **Open** brings it back
  at once, **Remove** with *also delete its index* removes the `.tpvault`.
  Changing the embedder in Settings offers **Re-embed** on the folder, and a
  folder indexed with another embedder still searches alongside the rest.
- Vaults & Documents: create a new vault from a folder via the folder
  browser; indexing shows progress and finishes; the vault appears under
  recent vaults and reopens with one click; adding a second folder to the
  open vault indexes only the new files.
- Settings: Configuration status reports the embedding and chat models as
  usable; changing the chat source/model and the Ollama URL persists across
  a server restart; a deliberately wrong URL is reported, not swallowed.
- Semantic Search returns relevant results; Keyword Search handles a phrase
  and a boolean query; each result's **Open** link serves the original
  document.
- Ask: answers cite sources that open; with a full-text index present the
  keyword-boost checkbox appears and the "Answered by" line reflects it.
- Restart the server with `--resume`: the last vault, or the folders you
  had open (closed ones stay closed), reopen and search still works.
  Starting `vault-server ~/papers` while the first server is running adds
  the folder to the running instance instead of starting a second one.

Terminal (`vault-tui`):

- `vault-tui <scratch-vault>` opens the vault; Search, Keywords, and Ask
  tabs return the same results as the web UI; the Settings tab saves a
  model change; `vault-tui --resume` reopens the last vault; the
  interface is usable in a small terminal (80×24) and in tmux.
- `vault-tui ~/notes` opens the folder; the Vault tab shows its indexing
  status, and **Close selected**, **Open selected** and **Remove selected**
  behave as in the web UI.

Command line and container:

- `makevectordatabase` indexes the same folder from the shell and the
  resulting vault opens in `vault-server`.
- `vault-index ~/notes` indexes a folder from the shell and exits with a
  one-line summary; a rerun finishes at once without re-embedding;
  `vault-server ~/notes` then opens the folder as already indexed.
- `podman build --build-arg APP_VERSION="$(python3 -m setuptools_scm)" -t
  talkpipe-vault .` succeeds and `podman run --rm -p
  8002:8002 -v <docs>:/documents:ro -v <home>:/vault talkpipe-vault` serves
  the home page on http://127.0.0.1:8002 (see the README for the full
  invocation) and `/api/health` reports the version; indexing `/documents`
  from inside the container works and the result survives a container
  restart. `setuptools_scm` is a build dependency, not part of the
  development environment: run it from one that has it (for example
  `uvx --from setuptools-scm python -m setuptools_scm`), and check that the
  build argument is not empty, or the build fails at `pip install` with
  "unable to detect version". Adding `/documents` as a folder puts its
  index under `/app/data` (the image sets `TALKPIPE_VAULT_ROOT`), and the
  folder reopens after the container is recreated with the same
  `vault_data` volume. Mount documents that carry no `.tpvault` from an
  earlier test: a folder that already holds an index is used as it is, and
  read-only, so nothing is written under `/app/data`.
- Upgrade check: install the previous release, create a vault, then upgrade
  to the wheel under test — the existing vault still opens and searches.
  Anything that requires re-indexing must be called out in the changelog.

## Security hotfix releases

Everything above describes a **regular release**: it is cut from `master`
and **a person reviews it**. An agent may prepare one (the changelog, the
merge request, the test runs), but a person reads the result and decides to
tag and publish it. That holds for every release except the one kind
described here.

A **security hotfix** may be carried out by an agent from start to finish,
without review, and only when all of this is true:

- its purpose is to clear the security advisories GitHub reports against
  `stable` (Dependabot alerts);
- every one of them is cleared by raising a dependency's lower bound in
  `pyproject.toml` and re-locking `uv.lock`, with no change under `src/`;
- beyond the floors it contains at most corrections to documentation and
  to code snippets, examples or tutorials that the upgrade made inaccurate.

Anything else is not a hotfix: a change to the source, a new feature, an
advisory with no patched version, a code-scanning or container-scan finding,
a floor that another dependency's cap forbids. That work goes through
`master` as a regular release, with human review. This autonomous procedure
never applies to a regular release.

A hotfix differs from the steps above in these points and no others:

1. **Branch.** It branches off `stable`, not `master`, as
   `chore/security-floors-YYYYMMDD`: the last release plus the floors, and
   nothing from development.
2. **Version.** The next PATCH after the release `stable` points at.
3. **Checks.** Every preparation step above still applies, on that branch,
   including the manual application test, which the agent carries out
   itself against the wheel under test. Two
   more: every version the lock moves to must have been on PyPI for at
   least three days, and the package must still install together with the
   released TalkPipe packages it depends on (nothing in the suite depends
   on the vault).
4. **CI.** The branch's final commit must pass on Gitea **and** on GitHub
   before `stable` moves. A merge request into `stable` starts no run; the
   evidence is the push run of the `chore/**` branch.
5. **Merge, tag, publish.** Only then is `stable` advanced, to the same
   commit on both hosts. The tag goes on that commit on `stable` rather than
   on `master`, and the GitHub release is published as in publication step 6.
6. **Afterwards**, as part of the same hotfix, the agent merges `stable`
   back into `master` through a merge request on Gitea, so `master` carries
   the tag and the floors. When CI passes on the merged `master` there, it
   pushes `master` to GitHub and checks CI there as well. It stops for a
   person if the merge conflicts anywhere other than the changelog, the
   lock file or a dependency floor, if GitHub's `master` holds commits that
   Gitea's does not, or if CI fails.

The agent stops and hands the release to a person as soon as one of the
conditions fails, CI fails for a reason that is not an infrastructure fault,
or the testing turns up anything beyond the corrections named above.

## Downstream

Nothing in the suite pins the vault. When a release changes the vault's
storage layout or command-line interface, say so prominently in the
changelog and in the README's upgrade notes.
