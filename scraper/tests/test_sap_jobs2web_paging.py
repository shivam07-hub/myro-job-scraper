"""SAP Jobs2Web boards choose their own page size."""
from __future__ import annotations

import pytest

import providers.sap_jobs2web_html as sap
from utils import strip_html

PORTAL = {"company": "Example", "endpoint": "https://jobs.example.com/search/?q=&locationsearch=india", "india_only": True}


class _Response:
    status_code = 200

    def __init__(self, text, url=""):
        self.text = text
        self.url = url


def _site(monkeypatch, titles: list[str], page_size: int, *, show_total: bool = True, place=lambda n: "Pune, IN"):
    asked = []

    class Session:
        headers: dict = {}

        def get(self, url, **_):
            if "/search/" not in url:
                return _Response('<span itemprop="description"><p>Runs the plant floor.</p></span>', url)
            start = int(url.split("startrow=")[1].split("&")[0]) if "startrow=" in url else 0
            asked.append(start)
            page = list(enumerate(titles))[start:start + page_size]
            rows = "".join(
                f'<tr class="data-row"><td><a class="jobTitle-link" href="/job/x/{1000000 + n}/">{title}</a></td>'
                f'<td><span class="jobLocation">{place(n)}</span></td></tr>' for n, title in page
            )
            total = f"Results <b>{start + 1} – {start + len(page)}</b> of <b>{len(titles)}</b>" if show_total else ""
            return _Response(f'{total}<table id="searchresults"><tbody>{rows}</tbody></table>')

    monkeypatch.setattr(sap.requests, "Session", Session)
    return asked


@pytest.mark.parametrize("page_size", [10, 25, 50])
@pytest.mark.parametrize("show_total", [True, False])
def test_every_page_is_read_whatever_the_page_size(monkeypatch, page_size, show_total):
    # Nestlé, GMR, McDonald's and Mahindra show 10 a page: only the first was read.
    asked = _site(monkeypatch, [f"Engineer {n}" for n in range(57)], page_size, show_total=show_total)
    jobs = sap._scrape_sap_jobs2web_html(PORTAL)
    assert len(jobs) == 57
    assert asked[:2] == [0, page_size]


def test_a_page_with_no_india_jobs_is_not_the_end(monkeypatch):
    _site(monkeypatch, [f"Engineer {n}" for n in range(30)], 10, place=lambda n: "Lyon, FR" if 10 <= n < 20 else "Pune, IN")
    assert len(sap._scrape_sap_jobs2web_html(PORTAL)) == 20


@pytest.mark.parametrize("text", ["Manager - R&D", "Junior Manager - C&amp;I", "Deputy Manager, M&HCV"])
def test_title_ending_in_an_ampersand_word_survives(text):
    assert strip_html(text) == text.replace("&amp;", "&")


def test_text_after_the_last_tag_survives_an_ampersand_word():
    assert strip_html("<p>Leads</p> Global R&D").endswith("Global R&D")
