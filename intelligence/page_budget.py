# intelligence/page_budget.py
"""One words-per-page standard for every page-limit conversion.

Before this module, tender_reader budgeted each section at 300 words per
page while tor_compliance.build_tor_breakdown capped the whole draft at
500 words per page. A "10-page" proposal was planned as 3,000 words of
sections and then policed against a 5,000-word ceiling, so neither number
meant anything: sections were under-filled against the ToR's page allowance
and the length audit could never fire before the real page limit was blown.

400 is the single standard. The Word export (reporting/docx_builder.py) sets
Calibri 11 pt on python-docx's default page, which holds roughly 500 words of
unbroken single-spaced prose. Real proposal pages also carry headings,
bullets, Gantt and matrix tables, so about a fifth of each page is not
running prose. 400 words fills a stated page allowance without crossing a
page limit that can disqualify the bid.
"""

WORDS_PER_PAGE = 400


def pages_to_words(pages: float) -> int:
    """Word budget for a page allowance (never negative)."""
    try:
        value = float(pages)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    return int(round(value * WORDS_PER_PAGE))


def words_to_pages(words: int) -> float:
    """Estimated pages for a word count."""
    try:
        value = float(words)
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, value) / WORDS_PER_PAGE, 2)
