"""USAspending totals: a parent UEI and its subsidiaries are never added up twice (offline)."""

from __future__ import annotations

from datetime import date

import pytest

import pipelines_common as pc

START, END = date(2021, 12, 4), date(2026, 12, 3)


def fake_usaspending(monkeypatch, money: list[tuple[str, str, float]], page_size: int = 100):
    """`money` rows are (recipient UEI, parent UEI, amount). A request matches a row when either
    UEI is a search term, as the real recipient search does. Returns the terms of every request."""
    sent: list[list[str]] = []

    def post(path, body):
        terms = body["filters"]["recipient_search_text"]
        assert len(terms) <= pc.MAX_OR
        sent.append(list(terms))
        hit = [m for m in money if m[0] in terms or m[1] in terms]
        if "recipient" in path:
            totals: dict[str, float] = {}
            for uei, _, amount in hit:
                totals[uei] = totals.get(uei, 0.0) + amount
            rows = [{"uei": u, "amount": a} for u, a in totals.items()]
        else:
            rows = [{"name": "Navy", "amount": sum(m[2] for m in hit)}] if hit else []
        i = (body["page"] - 1) * page_size
        return {"results": rows[i : i + page_size], "page_metadata": {"hasNext": i + page_size < len(rows)}}

    monkeypatch.setattr(pc, "usa_post", post)
    return sent


def total(ueis):
    return sum(r["amount"] for r in pc.obligations_by_agency(ueis, START, END))


def test_a_short_list_goes_out_as_one_request(monkeypatch):
    money = [("C1", "P", 10.0), ("P", "P", 1.0), ("C2", "P", 5.0)]
    sent = fake_usaspending(monkeypatch, money)
    assert total(["P", "C1", "C2"]) == 16.0
    assert sent == [["P", "C1", "C2"]]


def test_a_long_list_keeps_a_family_together_and_counts_each_dollar_once(monkeypatch):
    children = [f"C{i}" for i in range(12)]
    others = [f"U{i}" for i in range(25)]
    money = [(c, "P", 10.0) for c in children] + [(u, u, 1.0) for u in others]
    money += [("C0", "ELSEWHERE", 3.0)]  # not all of C0's money is under the parent, so it stays
    ueis = [*children[:6], *others, "P", *children[6:]]
    fake_usaspending(monkeypatch, money)
    groups = pc.request_groups(ueis, START, END)
    assert all(len(g) <= pc.MAX_OR for g in groups)
    assert {"P", "C0"} <= set(next(g for g in groups if "P" in g))
    assert not set(children[1:]) & {u for g in groups for u in g}  # already covered by the parent
    assert total(ueis) == 120.0 + 25.0 + 3.0


def test_a_family_too_big_for_one_request_is_an_error_not_a_wrong_total(monkeypatch):
    children = [f"C{i}" for i in range(25)]
    money = [(c, "P", 10.0) for c in children] + [(c, "OTHER", 1.0) for c in children]
    fake_usaspending(monkeypatch, money)
    with pytest.raises(RuntimeError, match="do not fit"):
        total(["P", *children])


def test_every_result_page_is_added(monkeypatch):
    fake_usaspending(monkeypatch, [("A", "A", 2.0), ("B", "B", 4.0)], page_size=1)
    assert [r["uei"] for r in pc.usa_category("recipient", ["A", "B"], START, END)] == ["A", "B"]
