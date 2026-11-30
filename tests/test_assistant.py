"""LangChain assistant: SQL guard, approved tools, read-only access and the tool-calling loop.

The loop is tested with a scripted chat model (no API key needed). The 10 natural-language
questions from the test plan are run against the real model (results in the technical document).
"""
from __future__ import annotations

import mysql.connector
import pytest
from fake_llm import ScriptedChatModel, call, say

from farm_market import db as dbm
from farm_market.assistant import agent, tools
from farm_market.assistant.sql_guard import UnsafeQuery, validate_select


# ------------------------------------------------------------------ SQL guard (no database needed)
@pytest.mark.parametrize("sql", [
    "SELECT * FROM v_lot_stock",
    "select crop_name, sum(available) from v_lot_stock group by crop_name",
    "WITH t AS (SELECT * FROM v_request_progress) SELECT * FROM t",
    "SELECT * FROM Crops WHERE crop_name = 'update'",          # keyword only inside a string
])
def test_guard_accepts_safe_selects(sql):
    assert validate_select(sql).upper().endswith("LIMIT 100")


@pytest.mark.parametrize("sql,reason", [
    ("DELETE FROM Crops", "Only SELECT"),
    ("UPDATE Crops SET crop_name = 'x'", "Only SELECT"),
    ("SELECT 1; DROP TABLE Crops", "one statement"),
    ("SELECT * FROM Users", "not available"),
    ("SELECT image_data FROM HarvestLotImages", "not available"),
    ("SELECT * FROM mysql.user", "not allowed"),
    ("SELECT * FROM information_schema.tables", "not allowed"),
    ("SELECT * FROM v_lot_stock -- comment", "comments"),
    ("SELECT * FROM v_lot_stock INTO OUTFILE '/tmp/x'", "not allowed"),
    ("SELECT SLEEP(10) FROM Crops", "not allowed"),
    ("SELECT * FROM StockMovements FOR UPDATE", "not allowed"),
    ("", "Empty"),
])
def test_guard_rejects_unsafe_sql(sql, reason):
    with pytest.raises(UnsafeQuery, match=reason):
        validate_select(sql)


def test_guard_caps_limit():
    assert validate_select("SELECT * FROM Crops LIMIT 5000").endswith("LIMIT 100")
    assert validate_select("SELECT * FROM Crops LIMIT 5").endswith("LIMIT 5")


# ------------------------------------------------------------------ tools
def test_readonly_connection_cannot_write(db):
    with pytest.raises(mysql.connector.Error):
        with dbm.readonly_cursor() as cur:
            cur.execute("INSERT INTO Emirates VALUES ('XXX', 'Nowhere')")
    assert dbm.query("SELECT * FROM Emirates WHERE emirate_code = 'XXX'") == []


def test_tool_answers_match_sql(db):
    res = tools.search_available_produce(crop="Tomato", emirate="Ras Al Khaimah")
    expected = dbm.query("SELECT SUM(available) AS a FROM v_lot_stock WHERE crop_id = 1 AND emirate_code = 'RAK' "
                         "AND available > 0 AND (sell_by_date IS NULL OR sell_by_date >= CURDATE())")[0]["a"]
    assert sum(r["available"] for r in res["rows"]) == float(expected) == 90.0
    status = tools.get_request_status(3)
    assert "PARTIALLY_ALLOCATED" in status["summary"] and "outstanding 50" in status["summary"]
    assert len(tools.delivery_discrepancies()["rows"]) == 2


def test_tools_report_ambiguous_and_unknown_names(db):
    assert "candidates" in tools.list_market_requests(market="Market")
    unknown = tools.search_available_produce(crop="Mango")
    assert "No crop named" in unknown["error"] and "Tomato" in unknown["known_values"]
    assert "error" in tools.get_request_status(9999)
    assert "error" in tools.list_market_requests(status="WAITING")


def test_forecast_reported_separately(db):
    rows = tools.farm_stock_summary(farm="Liwa Sands Farm")["rows"]
    kinds = {r["kind"] for r in rows}
    assert kinds == {"current stock", "expected harvest (forecast)"}


def test_draft_is_not_saved(db):
    before = dbm.query_one("SELECT COUNT(*) AS n FROM MarketRequests")["n"]
    res = tools.draft_market_request("Cucumber", 40, "kg", "2099-01-01")
    assert res["draft"]["crop_id"] == 2
    assert dbm.query_one("SELECT COUNT(*) AS n FROM MarketRequests")["n"] == before
    assert "error" in tools.draft_market_request("Cucumber", -4, "kg", "2099-01-01")


def test_sql_tool_hides_database_errors(db):
    res = tools.run_readonly_sql("SELECT no_such_column FROM Crops")
    assert res["error"].startswith("The query could not be run")


# ------------------------------------------------------------------ agent loop
def test_agent_uses_tool_and_returns_records(users):
    model = ScriptedChatModel(script=[call("get_request_status", {"request_id": 3}),
                                      lambda msgs: say("Request 3 is partially allocated; 50 kg still needed.")])
    reply = agent.ask("What is the status of request 3?", users["saeed"], model=model)
    assert not reply.error and "50 kg" in reply.answer
    assert reply.tool_calls[0]["name"] == "get_request_status"
    assert reply.tool_calls[0]["result"]["rows"][0]["request_id"] == 3
    # the system prompt carries the user's role and market
    system = model.seen[1][1][0].content
    assert "MARKET_BUYER" in system and "Sharjah Green Souq" in system


def test_agent_handles_ambiguity(users):
    model = ScriptedChatModel(script=[call("list_market_requests", {"market": "Market"}),
                                      lambda msgs: say("Which market do you mean: Capital Fresh Market, East Coast Market or Oasis City Market?")])
    reply = agent.ask("Show requests for the market", users["admin"], model=model)
    assert "Which market" in reply.answer and "candidates" in reply.tool_calls[0]["result"]


def test_agent_survives_bad_tool_calls(users):
    model = ScriptedChatModel(script=[call("drop_everything", {}), call("get_request_status", {"request_id": "abc"}),
                                      say("Sorry, I could not find that.")])
    reply = agent.ask("break things", users["admin"], model=model)
    assert reply.answer == "Sorry, I could not find that."
    assert "Unknown tool" in reply.tool_calls[0]["result"]["error"]
    assert "error" in reply.tool_calls[1]["result"]


def test_agent_reports_unavailable_model(users, monkeypatch):
    with pytest.raises(agent.AssistantUnavailable, match="Unknown LLM provider"):
        agent.build_model("nosuch:model")
    with pytest.raises(agent.AssistantUnavailable, match="not installed|could not be started"):
        agent.build_model("openai:gpt-4o-mini")  # passes when langchain-openai is missing or no API key is set
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(agent.AssistantUnavailable, match="not installed|GEMINI_API_KEY"):
        agent.build_model("gemini:gemini-3.8-flash")
    assert agent.ask("", users["admin"], model=ScriptedChatModel(script=[])).error


def test_agent_step_limit(users):
    model = ScriptedChatModel(script=[call("list_reference_data", {"kind": "crops"}, f"c{i}") for i in range(agent.MAX_STEPS)])
    reply = agent.ask("loop forever", users["admin"], model=model)
    assert reply.error and "more specific" in reply.answer
