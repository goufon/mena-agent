# Contributing to mena-agent

Thank you for helping improve `mena-agent`! This guide keeps git history, pull requests, issues, and registry updates clean and consistent.

---

## Branch Naming

Always branch off `main` using a short, descriptive lowercase slug:

- `feat/<topic>` — new tool, decoder, or capability (e.g., `feat/on-demand-listing-refresh`)
- `fix/<topic>` — bug fix or edge-case correction (e.g., `fix/sale-validation-addr-none`)
- `docs/<topic>` — documentation, README, specs, or skill guides (e.g., `docs/readme-and-templates`)
- `refactor/<topic>` — internal restructuring without behavior changes
- `test/<topic>` — adding or expanding tests and fixtures
- `chore/<topic>` — tooling, dependencies, or repository housekeeping

Delete branches after squash-merging into `main`.

---

## Commit Messages (Conventional Commits)

Follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/):

```text
<type>(<optional-scope>): <short imperative summary>
```

Allowed types:
- `feat` — user-facing feature, decoder, or tool capability
- `fix` — bug fix
- `docs` — documentation only
- `refactor` — code restructure with no behavior change
- `test` — tests or fixtures only
- `perf` — performance improvement
- `chore` — maintenance, configs, build, templates

Examples:
- `feat(gifts): add on-demand 60s TTL incremental listing refresh`
- `fix(sale-data): reject broken addr_none sale contracts`
- `docs(readme): add architecture diagram and quick start guide`
- `test(nft-history): cover same-second gift_v1 deploy and purchase`

Rules:
- Use imperative mood in the summary (`add`, `fix`, `reject`, not `added`/`fixes`).
- Keep the subject line under 72 characters, no trailing period.
- Explain *why* in the commit body when the rationale is non-obvious.

---

## Pull Requests

- Use the Conventional Commits format for the **PR title** (since PRs are squash-merged into `main`).
- Fill out [.github/PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md) concisely:
  - **Summary** — what changed and why.
  - **Changes** — bulleted list of key edits.
  - **Verification** — exact test/golden/live verification results.
- Keep PRs focused on one logical change.

### Required Checks Before Merging
1. Unit tests pass: `.venv/bin/pytest -q`
2. Repository hygiene & secret guard passes: `.venv/bin/python scripts/check_repo_hygiene.py`
3. Frozen 101-NFT golden dataset passes with 0 diffs: `.venv/bin/python scripts/dataset_check.py`
4. Never commit secrets (`.env`, API keys) or local cache files (`.cache/`).
5. **Registry & golden edits (`mena_agent/registry/*.json`, `datasets/nft_history_v3.expected.json`):** must cite verified on-chain proof (live contract address, BoC layout or getter verification, fee wallet check — never assume marketplace ownership from open-source bytecode alone, ADR-0009) and receive explicit owner review.

---

## Issues

- Use the structured templates in `.github/ISSUE_TEMPLATE/` for bug reports and feature requests.
- For contract or pricing bugs, always include the **full TON address** (`EQ…`/`UQ…` or `0:…`), expected vs. actual behavior, and relevant transaction/action details.
- Suggested labels: `bug`, `enhancement`, `docs`, `registry`, `eval`, `good first issue`.
