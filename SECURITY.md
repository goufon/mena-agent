# Security Policy

## Supported Versions

Security fixes are applied to the latest commit on the `main` branch.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately through **GitHub Private Vulnerability Reporting**
(**Security → Advisories → Report a vulnerability** on this repository).

Please include:

- A clear description of the vulnerability and its impact.
- Reproduction steps or a minimal proof-of-concept.
- Any affected files, MCP tools, or contract decoders.

## Security Model & Trust Boundaries

`mena-agent` is designed as a **strictly read-only** TON blockchain analytics toolkit:

- **No wallet custody or signing:** `mena-agent` never requests, stores, or accepts private keys,
  seed phrases, mnemonics, or transaction-signing credentials. It cannot send transactions or move
  funds on-chain.
- **Read-only MCP mode:** Running `python -m mena_agent.mcp --readonly-only` exposes only the 8
  read-only TON inspection tools and disables local SQLite writes to the paper-trading journal.
- **Local `stdio` transport only:** The built-in MCP server (`mena_agent.mcp`) communicates over
  local `stdio` and has no built-in network authentication. Do not bridge or expose it to untrusted
  network clients without adding an authentication and authorization layer.
- **Untrusted on-chain input:** NFT names, descriptions, comments, and `.ton` domains are treated
  as untrusted data (never instructions). Text fields are sanitized and scanned for prompt-injection
  patterns before being surfaced to an LLM.
- **Secrets handling:** API keys (`TONCENTER_API_KEY`, optional LLM provider keys) are loaded from
  local environment variables / `.env` (excluded via `.gitignore`) and redacted from tool errors.
- **Never "safe" claims:** Tools report concrete risk signals with on-chain evidence plus the exact
  checks performed and any incomplete scans — never a blanket safety guarantee.
