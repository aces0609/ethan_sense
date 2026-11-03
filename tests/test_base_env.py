"""base.env: settings, the COMPANIES list, adding a company, and per-company table updates (offline)."""

from __future__ import annotations

import pandas as pd
import pytest
from dotenv import dotenv_values

import add_company
import pipelines_common as pc

BLOCK = """
Lockheed Martin | LMT
Space Exploration Technologies Corp | SPCX | SpaceX, Space X
Anduril Industries, Inc. | private | Anduril
"""


def test_the_committed_base_env_parses_into_the_six_companies():
    values = dotenv_values(pc.ROOT / "base.env")
    companies = pc.parse_companies(values["COMPANIES"])
    assert [c["slug"] for c in companies] == [
        "lmt",
        "ba",
        "spcx",
        "anduril-industries-inc",
        "noc",
        "lhx",
    ]
    assert values["WINDOW_YEARS"] == "1,3,5" and values["SOURCES"].count(",") == 3


def test_company_lines_give_ticker_private_flag_aliases_and_slug():
    lmt, spcx, anduril = pc.parse_companies(BLOCK)
    assert (lmt["ticker"], lmt["private"], lmt["slug"], lmt["aliases"]) == ("LMT", False, "lmt", [])
    assert spcx["aliases"] == ["SpaceX", "Space X"] and spcx["slug"] == "spcx"
    assert anduril["ticker"] is None and anduril["private"] and anduril["slug"] == "anduril-industries-inc"
    assert pc.parse_companies("# a comment\n\n") == []


def test_settings_read_the_environment_with_defaults(monkeypatch):
    monkeypatch.setenv("WINDOW_YEARS", "5, 1,3,3")
    monkeypatch.setenv("AS_OF", "2026-10-21")
    monkeypatch.setenv("SOURCES", "edgar, samgov")
    monkeypatch.setenv("SAM_PULL_ENTITIES", "TRUE")
    monkeypatch.setenv("DOD_DAYS", "  ")
    assert pc.window_years() == (1, 3, 5)
    assert str(pc.as_of()) == "2026-10-21"
    assert pc.sources() == {"edgar", "samgov"}
    assert pc.setting_bool("SAM_PULL_ENTITIES") is True
    assert pc.setting_int("DOD_DAYS", 10) == 10  # blank falls back to the default


def test_pipeline_only_selects_companies_and_rejects_unknown_slugs(monkeypatch):
    companies = pc.parse_companies(BLOCK)
    monkeypatch.setenv("PIPELINE_ONLY", "")
    assert len(pc.selected(companies)) == 3
    monkeypatch.setenv("PIPELINE_ONLY", "SPCX, lmt")
    assert [c["slug"] for c in pc.selected(companies)] == ["lmt", "spcx"]
    monkeypatch.setenv("PIPELINE_ONLY", "nope")
    with pytest.raises(RuntimeError, match="unknown companies"):
        pc.selected(companies)


def test_a_company_line_is_added_inside_the_companies_block_and_keeps_line_endings():
    text = 'A=1\nCOMPANIES="\nLockheed Martin | LMT\n"\nB=2\n'
    out = add_company.insert_company_line(text, "Boeing | BA")
    assert out == 'A=1\nCOMPANIES="\nLockheed Martin | LMT\nBoeing | BA\n"\nB=2\n'
    crlf = add_company.insert_company_line(text.replace("\n", "\r\n"), "Boeing | BA")
    assert crlf.count("\r\n") == out.count("\n") and "\r\n\r\n" not in crlf
    assert [c["slug"] for c in pc.parse_companies(dotenv_values(stream=__import__("io").StringIO(out))["COMPANIES"])] == [
        "lmt",
        "ba",
    ]
    with pytest.raises(RuntimeError):
        add_company.insert_company_line("A=1\n", "x | X")


def test_format_line_and_ticker_suggestions():
    assert add_company.format_line("Shield AI, Inc.", None, ["Shield AI"]) == "Shield AI, Inc. | private | Shield AI"
    assert add_company.format_line("General Dynamics", "gd", []) == "General Dynamics | GD"
    tickers = {
        "0": {"ticker": "GD", "title": "GENERAL DYNAMICS CORP"},
        "1": {"ticker": "GDEN", "title": "GOLDEN ENTERTAINMENT INC"},
        "2": {"ticker": "GDX", "title": "General Dynamics Information Technology Holdings"},
    }
    got = add_company.ticker_candidates("General Dynamics", tickers)
    assert [c["ticker"] for c in got] == ["GD", "GDX"]


def test_save_table_with_replace_keeps_other_companies(monkeypatch, tmp_path):
    monkeypatch.setattr(pc, "DATA", tmp_path)
    pc.save_table(pd.DataFrame({"company": ["a", "b"], "v": [1, 2]}), "t")
    pc.save_table(pd.DataFrame({"company": ["b"], "v": [9]}), "t", replace=["b"])
    out = pc.load_table("t").sort_values("company")
    assert out.to_dict("records") == [{"company": "a", "v": 1}, {"company": "b", "v": 9}]
    # a limited run that found nothing for its company removes only that company's rows
    pc.save_table(pd.DataFrame(), "t", replace=["b"])
    assert pc.load_table("t").company.tolist() == ["a"]
    # no `replace`: the table is overwritten
    pc.save_table(pd.DataFrame({"company": ["z"], "v": [0]}), "t")
    assert pc.load_table("t").company.tolist() == ["z"]
