"""Our own model of what happens on chain, and the translator into it.

Layer 2 of the architecture (system-map § 3.4): the anti-corruption layer.
Every quirk of Toncenter's data — action type versions (v1 / latest),
listing contracts, deleted accounts, metadata shapes — is known ONLY in
`toncenter.py`. Detectors and tools see our words: ownership change,
listing, auction start, money flow, account state, amount.

If Toncenter changes its vocabulary or we switch to our own indexer,
only the translator changes.
"""
