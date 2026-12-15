## Summary

<!-- Briefly describe what this PR changes and why. -->

## Changes

- 

## Verification

- [ ] `.venv/bin/pytest -q` passes
- [ ] `.venv/bin/python scripts/dataset_check.py` passes (`101/101`, 0 diffs)
- [ ] Live mainnet check (if touching decoders, Toncenter queries, or MCP tools)

## Checklist

- [ ] PR title follows Conventional Commits (`feat(scope): ...`, `fix(scope): ...`, etc.)
- [ ] No secrets (`.env`, API keys) or `.cache/` files included
- [ ] Any registry changes (`mena_agent/registry/*.json`) include verified on-chain evidence
