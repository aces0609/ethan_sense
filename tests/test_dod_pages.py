"""The war.gov listing and article HTML are turned into links and parseable paragraphs (offline)."""

from __future__ import annotations

import dod
import pipelines_common as pc

LISTING = (
    '<div article-id="1"\n'
    '   article-title="Contracts for Nov. 2, 2026"\n'
    '   article-alt="x"\n'
    '   article-url="https://www.war.gov/News/Contracts/Contract/Article/4639373/contracts-for-nov-2-2026/"\n'
    '   article-summary="Today">'
)

ARTICLE = (
    "<html><body><div class='x'><div class=\"body\"><p><strong>NAVY</strong></p>"
    "<p>Lockheed Martin Corp., Fort Worth, Texas, is awarded a $100,000,000 firm-fixed-price contract "
    "for F-35 spares (N00019-26-C-0001). Work will be performed in Fort Worth, Texas (100%), and is "
    "expected to be completed by Dec. 31, 2028. The Naval Air Systems Command, Patuxent River, "
    "Maryland, is the contracting activity.</p></div></div></body></html>"
)


def test_listing_attributes_give_title_and_url():
    assert pc.dod_listing_links(LISTING) == [
        (
            "Contracts for Nov. 2, 2026",
            "https://www.war.gov/News/Contracts/Contract/Article/4639373/contracts-for-nov-2-2026/",
        )
    ]


def test_article_html_becomes_paragraphs_the_parser_reads():
    text = pc.html_to_text(ARTICLE)
    assert "NAVY" in text and "<p>" not in text
    rows = dod.parse_announcements(text, ["lockheed"], title="Contracts for Nov. 2, 2026")
    assert rows and rows[0]["piid"] == "N0001926C0001" and rows[0]["announcement_date"] == "2026-11-02"
