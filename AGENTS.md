# AGENTS.md

Guidance for coding agents working in this repository. Human contributors should start with `CONTRIBUTING.md` and `docs/development.md`.

## Project overview

SQLMesh is a data transformation framework with:

- virtual data environments for isolated development without warehouse costs
- a plan/apply workflow for safe deployments
- multi-dialect SQL with automatic transpilation through SQLGlot
- incremental processing that runs only the intervals that need it
- built-in unit tests, audits, and CI/CD integration

Python >= 3.9. CI tests 3.9 through 3.13.

## Commands

Environment setup is in `docs/development.md`. Day to day:

```bash
make install-dev     # install dev dependencies; rerun on ImportError or AttributeError
make style           # format, lint, and type-check; CI runs this on the whole tree
make fast-test       # quick feedback
make slow-test       # full local suite
pytest tests/core/test_context.py -v   # one module
```

Engine tests need credentials or Docker. See the `*-test` targets in `Makefile` and `tests/core/engine_adapter/integration/config.yaml`. Prefer `make duckdb-test` unless the change is engine-specific.

UI: run `pnpm run dev`, `pnpm run build`, or `pnpm run test` in `web/client`; `make ui-up` starts the Docker UI.

## Workflow for source changes

This applies to changes under `sqlmesh/`, `web/`, and `vscode/`. It does not apply to typo fixes, comment edits, or docs-only changes.

1. **Clarify.** If the request is ambiguous, ask the user before writing code. When you delegate, the coordinating agent asks; delegated agents return open questions instead of guessing.
2. **Test first.** Write a test that fails without the change and passes with it.
3. **Implement.**
4. **Review in a fresh context.** Give the reviewer the original request and the diff (`git diff main...HEAD`), not the implementer's summary or reasoning. Use a different model from the implementer when your tool allows it.
5. **Address blocking findings.** Blocking means bugs, data-safety or security problems, and unhandled edge cases. Fix them and review again. Stop when a pass reports no blocking findings. Report non-blocking suggestions to the user instead of iterating on them. After three review passes, stop and report whatever is still blocking.
6. **Document.** Update `docs/` only when user-facing behavior changes.

If your tool supports subagent definitions, `.claude/agents/` defines four roles:

- `developer` implements changes and their tests.
- `code-reviewer` reviews a diff and changes nothing.
- `technical-writer` edits only `docs/`.
- `qa-reviewer` writes a manual QA plan, and only when asked for one for a specific PR.

The coordinating agent decides which role runs. Roles don't start one another.

## Rules

Each rule says why it exists. When its reason no longer applies, delete it.

- Run `make style` before committing. Pre-commit hooks check only staged files, but CI checks everything.
- Sign off every commit (`git commit -s`). The DCO check in `.github/workflows/dco.yml` fails PRs without it.
- Use Conventional Commits for commit messages; the project's history and release notes follow it.
- Don't import duckdb, numpy, or pandas at module level. Ruff bans this because those imports slow CLI startup.
- Use `pathlib.Path` for filesystem paths, because SQLMesh supports Windows.
- Put tests in `tests/`, and prefer extending an existing module over creating a new one. Tests without a type marker are marked `fast` automatically (`tests/conftest.py`).
- Changes to how SQLMesh serializes or fingerprints state need a migration in `sqlmesh/migrations/`. Existing projects can't load new state without one.

## Architecture

- `sqlmesh/core/context.py`: `Context` orchestrates loading models, building plans, and running them. Start here.
- `sqlmesh/core/model/`: model definitions and kinds (FULL, INCREMENTAL_BY_TIME_RANGE, SCD_TYPE_2, and others).
- `sqlmesh/core/snapshot/`: immutable, fingerprinted versions of models. Changing a model's logic creates a new snapshot.
- `sqlmesh/core/plan/`: builds plans that determine what changes apply and in what order.
- `sqlmesh/core/engine_adapter/`: one adapter per SQL engine, behind a shared interface.
- `sqlmesh/core/state_sync/`: stores snapshots, environments, and intervals in the warehouse or an external database.
- `examples/sushi/`: the reference project used throughout the tests.

Key concepts:

- **Virtual environments**: environments share unchanged tables and point views at the right snapshot versions.
- **Fingerprinting**: snapshot identity comes from model content, so any logic change produces a new version.
- **Intervals**: incremental models track which time ranges have been processed.

### Migrations

`sqlmesh/migrations/vNNNN_<description>.py` modules run in numeric order when the stored schema version is behind the code. `sqlmesh/core/state_sync/db/migrator.py` drives them; `sqlmesh/utils/migration.py` handles cross-engine differences. Copy the structure of a recent migration. Each one defines `migrate_schemas` and `migrate_rows`.

### dbt integration

`sqlmesh/dbt/` loads dbt projects as SQLMesh projects. Start with `sqlmesh/dbt/loader.py` and `sqlmesh/dbt/manifest.py`. Test fixtures are in `tests/fixtures/dbt/sushi_test/`; `examples/sushi_dbt/` is a runnable example.

### GitHub CI/CD bot

`sqlmesh/cicd/bot.py` is the `sqlmesh_cicd` entry point. `sqlmesh/integrations/github/cicd/controller.py` manages GitHub API calls, check runs, and PR comments. `sqlmesh/integrations/github/cicd/command.py` implements the commands (tests, PR environments, prod plan and deploy, approvals). `sqlmesh/integrations/github/cicd/config.py` holds the Pydantic configuration.

### Other entry points

- `web/server/main.py` and `web/client/src/App.tsx`: web UI
- `vscode/extension/src/extension.ts`: VS Code extension
