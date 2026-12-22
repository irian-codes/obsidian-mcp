# Maintaining this fork

Use a feature branch for each manual synchronization. No job in this fork
should publish an image or release to the upstream namespaces. Read the
[server guide](../AGENTS.md) before reconciling changes.

## Agent instructions

Keep `AGENTS.md` at the repository root as the developer entry point.
During a sync, compare instruction changes against the previous upstream
parent. Include files Git merged cleanly and files reported by
`tests/test_repository_instructions.py`. Review each file before removing it.

1. Extract changes to the server's behavior, test requirements and safety
   constraints. Check them against the fork's code and current tests.
2. Adapt the applicable instructions into the root guide. Put technical
   rationale in the relevant architecture note and link it from the guide.
   Keep general workflow preferences, personal rule files, tool-specific
   orchestration and deployment assumptions out of the fork.
3. Repair active references, including specification scenarios. Preserve
   historical mentions, compatibility fixtures and runtime guide behavior.
4. Remove tracked `CLAUDE.md`, `CLAUDE.local.md` and files within `.claude/`
   at any depth, regardless of case. Leave untracked personal files alone.
   Stage the reviewed paths, then run
   `python -m pytest -q tests/test_repository_instructions.py` from the
   checkout. The check reads the Git index, so a source archive alone cannot
   exercise it.

## Decide what to carry

Compare behavior against upstream for each sync. Keep the upstream version
when it covers the same use case, including its tool annotations, titles,
parameter documentation, dependency pins and base image. Preserve old SDK
fixtures as historical records. Review the smaller fork overlay separately.

| Surface | Required behavior | Evidence |
|---|---|---|
| Vault guidance | Explicit client, separate base and topic responses, one conversation reminder, complete files, refusal on missing selected sources | `test_vault_guide.py`, `test_mcp_server_metadata.py` |
| Edit previews | File and hunk headers and unterminated lines remain separate. Remove the fork formatter change when upstream covers both cases. | `test_issue_128_edit_note_frontmatter.py` |
| Note moves | Repair encoded relative Markdown links and qualify wikilinks across folders or on a name collision. Protect the moved note with its hash. Use the current backlink at preflight and report a partial move if it changes afterward. | `test_move_encoded_markdown_links.py`, `test_write_preconditions_notes.py` |
| Task edits | Keep upstream task IDs, hash exemptions and content retries. In required mode recheck the original folders before writing, including aliases and both paths of a move. Never retry a changed folder. | `test_task_tools_e2e.py`, `test_task_move_e2e.py` |
| Extra tools | Empty directories only. Keep native attachment inspection and no-clobber image import opt-in. Keep temporary file credentials out of diagnostics. | `test_empty_folder_trees.py`, `test_chatgpt_*.py` |
| Access and resource limits | Check SDK listings and direct calls for each permission. Account for all tools in the concurrency controller. | `test_issue_358_scoped_tools_list.py`, `integration/test_concurrency_tool_checkout_peaks_pg.py` |
| Optional OpenAI [spend limit](architecture/indexing-and-embeddings.md#shared-openai-embedding-spend-limit) | Verify the provider price and model. All participating workers reserve before every POST, including retries. | `test_embedding_budget.py` |

## Rehearse and review

1. Start clean. Fetch both remotes and record the full hashes of
   `origin/main`, `upstream/main` and their merge base. Inspect both sides with
   `git log --left-right --cherry-mark --oneline origin/main...upstream/main`.
2. Branch from the reviewed fork tip. Run
   `git merge --no-ff --no-commit <recorded-upstream-sha>`. Review resolved
   files **and clean merges** against each parent. Inspect changes to auth,
   provider traffic, indexing scope, defaults, migrations, workflow conditions
   and dependency constraints. Keep deployment-specific values outside Git.
3. Check `git diff --cached --check` and `git ls-files -u`. Inspect
   `git diff --cached <recorded-upstream-sha>` to account for every retained
   difference. Update the behavior table, active specs and architecture notes.
4. Follow [CI](../.github/workflows/ci.yml) with Python 3.12 and disposable
   PostgreSQL with pgvector. Run the full suite including ACL and nested mount
   checks, the schema gate, strict OpenSpec validation, dependency audit and
   the image scan. Exercise the SDK with default and opt-in tools. Investigate
   skipped gates. Never run these checks against a live database or provider.
5. Keep the merge commit and verify both parents. Build from the clean,
   committed tree. Record the source, archive digest and image ID privately.
   Test the old-to-new upgrade on populated synthetic data and restore the old
   database with the matching image and configuration. Verify credentials,
   edits made after backup, index scope, guide routing and failure handling.
6. Review both changes before release. Verify that the reviewed upstream tip
   is an ancestor and that the final server tree matches the tested tree.
   Requalify changed trees. Image adoption, migrations and vault changes are
   independent operational decisions. Never roll back a schema by switching
   only the application image.
