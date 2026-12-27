"""Unit tests for the zero-dependency MCP stdio server (Stage 3, Step 3.1). Pure: no network."""

from __future__ import annotations

import io
import json
from pathlib import Path

from mena_agent.agent.tools import TOOLS
from mena_agent.journal import JOURNAL_TOOLS
from mena_agent.mcp import McpServer
from mena_agent.ton.address import to_friendly

WALLET = "0:" + "1" * 64
NFT1 = "0:" + "a" * 64


def _run_stdio(server: McpServer, messages: list[dict | str]) -> list[dict]:
    lines = [m if isinstance(m, str) else json.dumps(m, ensure_ascii=False) for m in messages]
    inp = io.StringIO("\n".join(lines) + "\n")
    out = io.StringIO()
    server.serve(inp, out)
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def test_mcp_handshake_ping_and_tools_list(tmp_path):
    with McpServer(include_journal=True, journal_path=tmp_path / "j.sqlite") as srv:
        resps = _run_stdio(srv, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        ])
    # Notification produces no response -> exactly 3 responses
    assert [r["id"] for r in resps] == [1, 2, 3]
    assert resps[0]["result"]["protocolVersion"] == "2025-03-26"
    assert resps[0]["result"]["serverInfo"]["name"] == "mena-agent"
    assert resps[1]["result"] == {}

    listed = resps[2]["result"]["tools"]
    names = [t["name"] for t in listed]
    assert set(names) == set(TOOLS) | set(JOURNAL_TOOLS)
    # Every ton_* tool is strictly marked readOnlyHint=True, destructiveHint=False
    for t in listed:
        assert t["inputSchema"]["type"] == "object"
        assert t["annotations"]["destructiveHint"] is False
        if t["name"] in TOOLS:
            assert t["annotations"]["readOnlyHint"] is True


def test_mcp_readonly_only_hides_journal_tools(tmp_path):
    with McpServer(include_journal=False, journal_path=tmp_path / "j.sqlite") as srv:
        resps = _run_stdio(srv, [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    names = [t["name"] for t in resps[0]["result"]["tools"]]
    assert set(names) == set(TOOLS)
    assert not (set(names) & set(JOURNAL_TOOLS))
    assert not (tmp_path / "j.sqlite").exists()


def test_mcp_calls_ton_tool_renders_fact_card_and_validates_args(tmp_path):
    seen_args = []

    def fake_portfolio(args: dict) -> dict:
        seen_args.append(args)
        return {
            "as_of": "2026-12-14T00:00:00Z",
            "complete": True,
            "errors": [],
            "wallet": {"address": WALLET, "is_wallet": True, "type": "wallet v4 r2", "status": "active", "balance_gram": "42", "seqno": 5},
            "jettons": {"totals": {"total": 0, "verified": 0, "unverified": 0, "truncated": False}, "verified": []},
            "nfts": {"totals": {"total": 0, "gifts": 0, "on_sale": 0, "unverified": 0, "truncated": False}, "by_collection": [], "items": []},
            "valuation": {"currency": "GRAM", "liquid_gram": "42", "nfts_floor_gram": None, "nfts_floor_priced": 0,
                          "nfts_unpriced": 0, "nfts_total": 0, "nfts_listed_gram": None, "nfts_listed_priced": 0,
                          "known_total_gram": "42", "complete": True, "partial": False, "floor_sampled": False, "note": "полная"},
            "signals": [],
            "roles": {"кошелёк": [WALLET]},
        }

    friendly_wallet = to_friendly(WALLET, bounceable=False)
    with McpServer(include_journal=False, ton_calls={"ton_portfolio": fake_portfolio}) as srv:
        resps = _run_stdio(srv, [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "ton_portfolio", "arguments": {"address": friendly_wallet}}},
            # Invalid TON address rejected cleanly with isError=True (not crash!)
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "ton_portfolio", "arguments": {"address": "not-an-address"}}},
            # Unknown tool returns JSON-RPC -32602
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "ton_send_money", "arguments": {}}},
            # Malformed JSON returns JSON-RPC -32700
            "{bad json",
        ])

    assert len(seen_args) == 1 and seen_args[0]["address"] == friendly_wallet and seen_args[0]["response_format"] == "concise"
    ok_res = resps[0]["result"]
    assert ok_res["isError"] is False
    text = ok_res["content"][0]["text"]
    assert "Факты (сформировано кодом):" in text
    assert "Баланс GRAM: 42 GRAM" in text
    assert friendly_wallet in text  # full address in legend!
    assert ok_res["structuredContent"]["wallet"]["balance_gram"] == "42"

    assert resps[1]["result"]["isError"] is True
    assert "неверный адрес" in resps[1]["result"]["content"][0]["text"]
    assert resps[2]["error"]["code"] == -32602
    assert resps[3]["error"]["code"] == -32700


def test_mcp_paper_journal_full_shadow_mode_flow(tmp_path):
    friendly_nft = to_friendly(NFT1)
    sale_addr = "0:" + "b" * 64
    friendly_sale = to_friendly(sale_addr)

    def fake_check_offer(args: dict) -> dict:
        return {
            "as_of": "2026-12-14T00:00:00Z",
            "complete": True,
            "errors": [],
            "offer": {
                "kind": "sale",
                "platform": "getgems",
                "contract": {"address": sale_addr},
                "side1": {"wallet": WALLET, "gram": "0", "nfts": [NFT1], "jettons": []},
                "side2": {"wallet": None, "gram": "80", "nfts": [], "jettons": []},
            },
            "sides": {
                "side1": {"wallet": WALLET, "gram": "0", "nfts_count": 1, "jettons_count": 0},
                "side2": {"wallet": None, "gram": "80", "nfts_count": 0, "jettons_count": 0},
            },
            "valuation": None,
            "contract": {"address": sale_addr, "deployed": True, "status": "active", "kind": "fixprice_sale"},
            "wallets": [],
            "nfts": [{"address": NFT1, "side": "side1", "found": True, "burned": False, "is_sbt": False}],
            "jettons": [],
            "signals": [],
            "signals_summary": {"critical": 0, "warning": 0, "total": 0},
            "notes": [],
            "checks_run": ["проверка контракта сделки"],
            "omitted": {},
            "untrusted": {},
            "roles": {"контракт сделки": [sale_addr], "NFT": [NFT1]},
        }

    with McpServer(
        include_journal=True,
        journal_path=tmp_path / "shadow.sqlite",
        ton_calls={"ton_check_offer": fake_check_offer},
    ) as srv:
        resps = _run_stdio(srv, [
            {"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {
                "name": "ton_check_offer",
                "arguments": {"address": friendly_sale},
            }},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "paper_record_decision",
                "arguments": {
                    "action": "buy",
                    "entry_gram": 80,
                    "est_fee_gram": 4,
                    "target_exit_gram": 110,
                    "asset_address": friendly_nft,
                    "contract_address": friendly_sale,
                    "collection": "Plush Pepes",
                    "marketplace": "Getgems",
                    "offer_checked": True,
                    "thesis": "Below model floor with clean history",
                },
            }},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "paper_close_position",
                "arguments": {"decision_id": 1, "outcome": "sold", "exit_gram": 105, "actual_fee_gram": 5},
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "paper_add_lesson",
                "arguments": {"category": "pricing", "collection": "Plush Pepes", "rule": "Model floor + clean history works", "evidence_ids": [1]},
            }},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "paper_get_lessons",
                "arguments": {"collection": "Plush Pepes"},
            }},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "paper_portfolio_report",
                "arguments": {},
            }},
        ])

    assert all(r["result"]["isError"] is False for r in resps)
    assert resps[1]["result"]["structuredContent"]["id"] == 1
    assert resps[2]["result"]["structuredContent"]["pnl_gram"] == "20"
    assert resps[3]["result"]["structuredContent"]["id"] == 1
    assert resps[4]["result"]["structuredContent"]["count"] == 1
    rep = resps[5]["result"]["structuredContent"]
    assert rep["realized_pnl_gram"] == "20" and rep["available_cash_gram"] == "520"
    rep_text = resps[5]["result"]["content"][0]["text"]
    assert "Shadow Mode" in rep_text
    assert "\n\nJSON:\n" not in rep_text  # avoids 60KB Hermes spillover duplication


def test_hermes_skills_files_have_valid_frontmatter():
    root = Path(__file__).resolve().parents[1] / "hermes" / "skills" / "ton-trading"
    expected = {"ton-offer-safety", "ton-gift-hunter", "ton-paper-trader"}
    found = {p.parent.name for p in root.glob("*/SKILL.md")}
    assert found == expected
    for name in expected:
        text = (root / name / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith("---\n") and f"name: {name}\n" in text and "description:" in text
