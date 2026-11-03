"""Offline tests for the pure parsers and the SAM.gov request handling (no network)."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import pandas as pd
import pytest

import awards
import dod
import pipelines_common as pc

NAVY = ("1700", "DEPT OF THE NAVY")
AIR = ("5700", "DEPT OF THE AIR FORCE")


def _record(piid, signed, amount, dept=("9700", "DEPT OF DEFENSE"), sub=NAVY, total=None):
    return {
        "contractId": {"piid": piid, "modificationNumber": "0"},
        "coreData": {
            "awardOrIDV": "AWARD",
            "federalOrganization": {
                "contractingInformation": {
                    "contractingDepartment": {"code": dept[0], "name": dept[1]},
                    "contractingSubtier": {"code": sub[0], "name": sub[1]},
                }
            },
        },
        "awardDetails": {
            "dates": {"dateSigned": f"{signed} 00:00:00"},
            "dollars": {"actionObligation": amount},
            "totalContractDollars": {"totalBaseAndAllOptionsValue": total or amount},
        },
    }


def test_agency_labels_split_dod_by_service_and_collapse_equal_subtiers():
    assert awards.agency_label("9700", "DEPT OF DEFENSE", "1700", "DEPT OF THE NAVY") == "DoD – Navy"
    assert (
        awards.agency_label("9700", "DEPT OF DEFENSE", "5700", "DEPT OF THE AIR FORCE")
        == "DoD – Air Force"
    )
    assert awards.agency_label("8900", "ENERGY, DEPARTMENT OF", "8900", "ENERGY, DEPARTMENT OF") == "DOE"


def test_net_obligations_are_summed_per_window_by_date_signed():
    as_of = date(2026, 10, 21)
    recs = [
        _record("A", "2025-12-01", 300e6),
        _record("A", "2023-03-01", 200e6),
        _record("B", "2022-04-01", 50e6),
        _record("C", "2026-02-01", -10e6, sub=AIR),  # a de-obligation counts negative
        _record("D", "2019-01-01", 999e6),  # outside five years
    ]
    rows = {r.label: r for r in awards.by_agency(awards.parse_actions(recs), as_of)}
    navy = rows["DoD – Navy"]
    assert navy.obligated[1] == 300e6 and navy.obligated[3] == 300e6 and navy.obligated[5] == 550e6
    assert rows["DoD – Air Force"].obligated[1] == -10e6
    assert sum(r.obligated[5] for r in rows.values()) == 540e6


def test_sam_award_params_use_tilde_for_or_and_the_api_date_format():
    p = pc.SamClient.award_params(["U1", "U2"], date(2021, 10, 22), date(2026, 10, 21))
    assert p == {"awardeeUniqueEntityId": "U1~U2", "dateSigned": "[10/22/2021,10/21/2026]"}


def test_resolve_uei_set_matches_names_and_strict_mode_drops_the_first_word_rule():
    rows = [
        {"Recipient UEI": "U1", "Recipient Name": "LOCKHEED MARTIN CORPORATION", "Award Amount": 5},
        {"Recipient UEI": "U2", "Recipient Name": "LOCKHEED MARTIN SIKORSKY AIRCRAFT", "Award Amount": 9},
        {"Recipient UEI": "U3", "Recipient Name": "LOCKHEED SERVICES LLC", "Award Amount": 7},
        {"Recipient UEI": "U4", "Recipient Name": "ACME INC", "Award Amount": 100},
    ]
    ueis, _ = pc.resolve_uei_set(rows, "Lockheed Martin")
    assert ueis == ["U2", "U3", "U1"]
    strict, _ = pc.resolve_uei_set(rows, "Lockheed Martin", strict=True)
    assert strict == ["U2", "U1"]


def test_metric_series_picks_annual_values_and_keeps_the_latest_filing():
    def fact(tag, start, end, val, form="10-K", filed="2025-02-01", unit="USD"):
        return {
            "taxonomy": "us-gaap",
            "tag": tag,
            "unit": unit,
            "start": start,
            "end": end,
            "value": val,
            "form": form,
            "filed": filed,
        }

    facts = pd.DataFrame(
        [
            fact("Revenues", "2024-01-01", "2024-12-31", 100.0),
            fact("Revenues", "2024-01-01", "2024-12-31", 101.0, filed="2026-02-01"),  # restated
            fact("Revenues", "2024-10-01", "2024-12-31", 25.0),  # a quarter: not annual
            fact("Assets", None, "2024-12-31", 500.0),
        ]
    )
    out = pc.metric_series(facts, annual=True).set_index("metric")
    assert out.loc["revenue", "value"] == 101.0 and out.loc["total_assets", "value"] == 500.0


def test_dod_listing_links_read_markdown_and_html():
    md = "[Contracts For Oct. 15, 2026](https://www.war.gov/News/Contracts/Contract/Article/4300001/)"
    html = (
        '<a href="https://www.war.gov/News/Contracts/Contract/Article/4300002/">'
        "<span>Contracts For Oct. 14, 2026</span>"
    )
    assert dod.parse_ap_date("Oct. 15, 2026") == date(2026, 10, 15)
    assert pc.dod_listing_links(md) == [
        ("Contracts For Oct. 15, 2026", "https://www.war.gov/News/Contracts/Contract/Article/4300001/")
    ]
    assert pc.dod_listing_links(html)[0][1].endswith("/4300002/")


def test_dod_announcement_paragraph_becomes_a_row():
    text = (
        "NAVY\n\nLockheed Martin Corp., Fort Worth, Texas, is awarded a $100,000,000 firm-fixed-price "
        "contract for F-35 spares (N00019-26-C-0001). Work will be performed in Fort Worth, Texas "
        "(100%), and is expected to be completed by Dec. 31, 2028. The Naval Air Systems Command, "
        "Patuxent River, Maryland, is the contracting activity.\n"
    )
    rows = dod.parse_announcements(text, ["lockheed"], title="Contracts For Oct. 15, 2026")
    assert rows and rows[0]["piid"] == "N0001926C0001" and rows[0]["amount_usd"] == 100e6
    assert rows[0]["announcement_date"] == "2026-10-15"


# ---- SAM.gov request handling, with the network replaced ------------------------------------------


class _Resp:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code, self._body, self.content = status, body, content

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


@pytest.fixture
def sam(monkeypatch, tmp_path):
    monkeypatch.setattr(pc, "DATA", tmp_path)
    monkeypatch.setattr(pc, "SAM_CACHE", pc.DiskCache("samgov", 7))
    monkeypatch.setenv("SAM_GOV_API_KEY", "first")
    monkeypatch.setenv("SAM_GOV_API_KEY_2", "second")
    monkeypatch.setenv("SAM_GOV_DAILY_CAP", "10")
    return pc.SamClient


def test_sam_hands_over_to_the_second_key_on_a_429_and_counts_per_key(sam, monkeypatch):
    seen = []

    def fake(method, url, **kw):
        seen.append(kw["params"]["api_key"])
        if kw["params"]["api_key"] == "first":
            return _Resp(429, {"nextAccessTime": "2026-Oct-27"})
        return _Resp(200, {"totalRecords": "0", "awardSummary": []})

    monkeypatch.setattr(pc, "request", fake)
    c = sam()
    c.awards_page(["U"], date(2025, 10, 22), date(2026, 10, 21))
    assert seen == ["first", "second"] and c.key == "second"
    assert pc.sam_used(0) == 1 and pc.sam_used(1) == 1


def test_sam_extract_sends_emailid_no_and_unzips_the_download(sam, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("awardResponse_x.json", json.dumps({"awardSummary": [{"n": i} for i in range(250)]}))
    link = "https://api.sam.gov/contract-awards/v1/download?api_key=REPLACE_WITH_API_KEY&token=t"

    def fake(method, url, **kw):
        params = kw.get("params") or {}
        if params.get("format") == "json":
            assert params["emailId"] == "No"
            return _Resp(200, {"presignedUrl": link})
        if "download" in url:
            assert "api_key=first" in url
            return _Resp(200, content=buf.getvalue())
        return _Resp(200, {"totalRecords": "250", "awardSummary": [{"n": 0}] * 100})

    monkeypatch.setattr(pc, "request", fake)
    monkeypatch.setattr(pc.time, "sleep", lambda s: None)
    out = sam().pull_awards(["U"], date(2021, 10, 22), date(2026, 10, 21), max_calls=1, wait=0)
    assert out["method"] == "extract" and len(out["records"]) == 250


def test_search_name_drops_the_legal_suffix_and_form_d_marks_the_companys_own_filings(monkeypatch):
    assert pc.search_name("Anduril Industries, Inc.") == "Anduril Industries"
    assert pc.search_name("Lockheed Martin") == "Lockheed Martin"
    hits = {"hits": {"hits": [
        {"_source": {"adsh": "1", "form": "D", "display_names": ["Anduril Industries, Inc.  (CIK 0001)"], "ciks": ["0001"]}},
        {"_source": {"adsh": "2", "form": "D/A", "display_names": ["MWSI VC Anduril Industries-I, LLC  (CIK 0002)"], "ciks": ["0002"]}},
    ]}}
    monkeypatch.setattr(pc, "edgar_json", lambda url, params=None: hits)
    df = pc.fulltext_hits("Anduril Industries", forms=["D"], issuer="Anduril Industries, Inc.")
    assert df.issuer_match.tolist() == [True, False]
