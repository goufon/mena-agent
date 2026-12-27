"""Registry of verified collections: gift collections are marked and found by name."""

from mena_agent.registry import load


def test_gift_collections_are_marked_and_found_by_name():
    registry = load()
    cap = registry.collection_by_name("durov's cap")  # typed with a plain apostrophe; the name has ’
    assert cap is not None and cap.gift
    assert cap.address == "0:fd8a466aeb13e02a3ce67411b41b44bcd11bd42636f0807acf6570ca73fc2c13"
    assert not registry.collection_by_name("Telegram Usernames").gift
    assert cap in registry.gift_collections()
    assert all(c.gift for c in registry.gift_collections())


def test_gift_collections_follow_fragments_list():
    """All 126 of Fragment's 126 (2026-12-27); «Mirage Lamps» was deployed by Getgems Sales, not by the minter."""
    registry = load()
    gifts = registry.gift_collections()
    assert len(gifts) == 126
    lamps = registry.collection_by_name("Mirage Lamp")
    assert lamps and lamps.gift and lamps.address == "0:3d3a771621bf604600fb2c397f25ce44df8471e03786532403f8b4784cd2844a"
    for alias in ("Creamy Bowl", "Hoarse Horse", "Intelligence Cup", "Myth Mask"):
        entry = registry.collection_by_name(alias)
        assert entry is not None and entry.gift
