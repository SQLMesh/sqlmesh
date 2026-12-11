# AGENTS.md

Guidance for coding agents working in this repository. `docs/development.md` covers setup.

## Workflow for source changes

This applies to changes under `sqlmesh/`, `web/`, and `vscode/`. It does not apply to typo fixes, comment edits, or docs-only changes.

1. **Clarify.** If the request is ambiguous, ask the user before writing code. When you delegate, the coordinating agent asks; delegated agents return open questions instead of guessing.
2. **Test first.** Write a test that fails without the change and passes with it.
3. **Implement.**
4. **Review in a fresh context.** Give the reviewer the original request and the full diff, not the implementer's summary or reasoning. `git add -N . && git diff $(git merge-base main HEAD)` includes uncommitted and new files, which `git diff main...HEAD` leaves out. Use a different model from the implementer when your tool allows it.
5. **Address blocking findings.** Blocking means bugs, data-safety or security problems, and unhandled edge cases. Fix them and review again. Stop when a pass reports no blocking findings. Report non-blocking suggestions to the user instead of iterating on them. After three review passes, stop and report whatever is still blocking.
6. **Document.** Update `docs/` only when user-facing behavior changes.

If your tool supports subagents, the coordinating agent decides which role in `.claude/agents/` runs. Roles don't start one another.

## Before opening or updating a PR

Run `make style` and `make fast-test`, and fix any failures. The PR template asks you to confirm both. CI doesn't run `make fast-test`.

## Rules no check enforces

- Changes to how SQLMesh serializes or fingerprints state need a migration in `sqlmesh/migrations/`. Copy the structure of a recent one. Existing projects can't load new state without it.
- Engine tests need credentials or Docker. Use `make duckdb-test` unless the change is engine-specific.
- If tests fail with `ImportError` or `AttributeError` from a dependency, rerun `make install-dev` first.
- Use `pathlib.Path` for filesystem paths, because SQLMesh supports Windows.
- Extend an existing test module in `tests/` before creating a new one.

## Where things live

- `sqlmesh/core/context.py`: `Context` loads models, builds plans, and runs them. Start here.
- `sqlmesh/core/model/`: model definitions and kinds.
- `sqlmesh/core/snapshot/`: immutable, fingerprinted model versions. Changing a model's logic creates a new snapshot.
- `sqlmesh/core/plan/`: decides what changes apply and in what order.
- `sqlmesh/core/engine_adapter/`: one adapter per SQL engine, behind a shared interface.
- `sqlmesh/core/state_sync/`: stores snapshots, environments, and intervals. `sqlmesh/core/state_sync/db/migrator.py` runs the migrations.
- `sqlmesh/dbt/`: loads dbt projects. Fixtures are in `tests/fixtures/dbt/sushi_test/`.
- `sqlmesh/integrations/github/cicd/`: the GitHub CI/CD bot. `sqlmesh/cicd/bot.py` is its entry point.
- `web/server/main.py`, `web/client/src/App.tsx`, and `vscode/extension/src/extension.ts`: the web UI and VS Code extension.
- `examples/sushi/`: the reference project most tests use.
