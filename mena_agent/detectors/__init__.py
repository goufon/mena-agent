"""Detectors: small independent "experts", each answering one question.

Layer 3 of the architecture (system-map § 3.4). Each takes records in our
own words (mena_agent.chain) plus the registry, and returns an ANSWER
together with its EVIDENCE — so the agent can never state something
without saying how it was established.

- accounts    — who is this address? wallet / contract / unknown
- marketplace — where did the deal happen?
- deals       — what was the deal? sale / swap / cancelled listing
- collection  — is the NFT really from the collection it claims?
- signals     — risk signals: circular ownership, short holds

Pure functions, no network. They read the registry, never edit it: they
may PROPOSE a candidate, a human confirms it (owner's decision 2026-11-02).
"""
