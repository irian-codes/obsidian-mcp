# Obsidian MCP server

This public fork serves an Obsidian vault through FastAPI, the Python MCP
SDK and PostgreSQL with pgvector. Use Python 3.12 and a Git checkout.
Install `requirements-dev.txt` in an isolated environment. Use `make help`
for the command list. Read the relevant design notes below before editing
and update them with the change. See [fork maintenance](docs/fork-maintenance.md)
for the differences to preserve and [instruction triage](docs/fork-maintenance.md#agent-instructions)
when syncing upstream.

## Work safely

- Keep credentials, host paths, private deployment configuration, real
  notes and raw test evidence outside Git. Keep any local Make overrides
  in ignored `Makefile.local`. Use synthetic fixtures for general validation.
  Source changes never authorize deployment, image publication or migration
  of an installed database. Keep fork publication workflows disabled.
- Preserve the authenticated vault-root boundary. Keep `--workers 1` and
  `--no-proxy-headers`. The process owns the rate limits and the application
  validates proxy trust. `MCP_SANDBOX_MODE` bypasses authentication and
  startup checks. Use it only for isolated registry introspection.
- Exercise writes and retrieval through the actual MCP tools. Check stale
  versions, concurrent edits, partial moves and final file bytes. Never
  replay a write with an uncertain outcome. Preserve upstream task hash
  exemptions and content retries. Required mode rechecks folders for every
  task writer and both paths of a move, even without hashes. Keep encoded
  link repair.
- Keep the client and topic guide map separate from these developer
  instructions. Test the default and optional tool sets, read-only discovery,
  direct denials and redaction. An annotation cannot enforce permission.

## Validation

| Change | Check |
|---|---|
| Server | Run `python -m pytest -q -rs` with the disposable database and settings in [CI](.github/workflows/ci.yml). Report missing coverage. Run `make audit` and scan the exact image before release. |
| Integration | `make test-integration` exercises real PostgreSQL. Without `PGVECTOR_TEST_ADMIN_URL` most integration modules skip and the transfer gate errors. Only for explicit offline work, `OMCP_ALLOW_SKIP_TRANSFER_INTEGRATION=1` permits that omission. Check POSIX ACLs and the nested mount test on a capable host. |
| Schema | Run `make test-schema` on a throwaway database and verify `alembic check` after upgrades. Never run this concurrently with `make test-integration` on the same container and port. |
| Search, chunking, model, provider or reranking | Run `make search-eval` for the fixture. The [search change gate](docs/architecture/search.md#search-evaluation-harness-356) also requires a separately authorized restored full backup. Follow the [export and snapshot procedure](DEPLOYMENT.md#measuring-search-quality) to target only the scratch copy. Export usage there and supply both `SEARCH_EVAL_DATA` and `SEARCH_EVAL_DATABASE_URL` to `make search-eval-snapshot` before applying the candidate. Keep the same data, URL, owner and judgments when scoring with the incumbent as `BASELINE`. Corpus loss invalidates the run. Only a reviewed `attachable: true` report may be attached. When thresholds apply, run `python -m scripts.search_eval gate` and include the per-slice verdicts. |
| Panel, login or consent | Exercise affected controls in a browser and check for CSP violations. |
| Specifications | Keep [active requirements](openspec/specs/) consistent. Run `npx -y @fission-ai/openspec@1.3.1 validate --all --strict`. Preserve [archived decisions](openspec/changes/archive/). |

## Where to look

- [Vault access and tenancy](docs/architecture/vault-roots-and-tenancy.md),
  [note, task and file tools](docs/architecture/vault-tools.md),
  [transfers and redemption](docs/architecture/file-transfer.md).
- [Schema and migrations](docs/architecture/schema-and-migrations.md),
  [indexing and embeddings](docs/architecture/indexing-and-embeddings.md),
  [search and evaluation](docs/architecture/search.md).
- [OAuth](docs/architecture/oauth-and-grants.md),
  [native OIDC](docs/native-oidc.md),
  [control panel](docs/architecture/control-panel.md).
- [Concurrency and rate limits](docs/architecture/rate-limits.md),
  [security events](docs/architecture/security-event-logging.md),
  [usage attribution](docs/architecture/usage-attribution.md).
