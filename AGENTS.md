# Project conventions

Read and follow [CLAUDE.md](CLAUDE.md) before working in this repository. It is
the canonical source for project conventions, commands, validation gates,
architecture decisions, and documentation requirements for both Claude and Codex.

Also read the shared engineering workflow at
`~/.claude/rules/engineering-workflow.md`, as required by `CLAUDE.md`. The explicit
project-specific overrides in `CLAUDE.md` take precedence over that workflow.
If the shared file is unavailable, report that limitation and continue with the
available project instructions. Claude-specific tools, model names, and slash
commands require an available equivalent; do not claim an unavailable gate ran.

Keep shared project conventions in `CLAUDE.md` so both agents use the same
instructions. Follow its architecture-note links before changing the relevant
area, and update those notes in the same change.

## Fork-specific behavior

This fork uses the upstream developer notes above. The following differences
take precedence here. No merge or deploy is implied by a source change.

- Keep private deployment settings, file maps, host paths and test evidence
  outside the public tree. Never publish upstream images or registry entries
  from fork workflows.
- The configured guide takes a client and optional topics. Keep complete
  source delivery, deployment context and refusal on missing files. The
  repository instructions do not define what a vault guide returns.
- The default tool list adds empty folder deletion. Native file inspection
  and no-clobber image import are opt-in. Test enabled tools, read-only
  discovery, direct denials and redaction with the actual MCP SDK.
- Preserve relative, encoded Markdown link repair. Strict write preconditions
  cover every task writer and both notes of a cross-note task move.
- See [fork maintenance](docs/fork-maintenance.md) for sync and test steps.
