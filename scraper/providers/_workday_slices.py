from __future__ import annotations

"""Read past Workday's 2,000-posting ceiling by asking for smaller lists.

One Workday list stops at about 2,000 postings, whatever it holds. Accenture has
33,296 in India. The answer also carries its filters with their true counts, so a
list too long to read is split by one of them, and split again where a part is
still too long. On 2026-12-24 Accenture's 42 work areas added up to exactly its
33,296 jobs, and a part of 192 returned 192.

This only says what is listed. A list that moves while it is read can drop a
posting between two pages, so an id that is not here proves nothing.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

_log = logging.getLogger("mirror")

#: Workday repeats a page past this many postings.
CEILING = 2000
#: Its values are search radii, not parts of the list.
_NOT_A_SPLIT = frozenset({"distance"})

Facets = dict[str, list[str]]
Filters = dict[str, list[tuple[str, int]]]
#: One page of the list under these filters, from this offset.
Ask = Callable[[Facets, int], dict[str, Any]]


@dataclass
class SliceRead:
    """What was seen. ``stopped`` says why the reading ended early, if it did."""

    ids: set[str] = field(default_factory=set)
    size: int = 0
    pages: int = 0
    stopped: str | None = None


class _Stop(Exception):
    pass


def read_in_slices(
    ask: Ask,
    facets: Facets,
    *,
    read_id: Callable[[dict[str, Any]], str | None],
    page_size: int,
    max_pages: int,
) -> SliceRead:
    """Every posting id the board lists under ``facets``, as far as it lets us.

    A board that refuses part-way keeps what was read before it did.
    """
    read = SliceRead()

    def page(applied: Facets, offset: int) -> dict[str, Any]:
        if read.pages >= max_pages:
            raise _Stop(f"reached {max_pages} pages")
        read.pages += 1
        try:
            return ask(applied, offset)
        except Exception as exc:
            raise _Stop(f"page {read.pages} failed: {exc}") from exc

    def read_list(applied: Facets) -> None:
        for offset in range(0, CEILING, page_size):
            postings = page(applied, offset).get("jobPostings") or []
            read.ids |= {posting_id for posting in postings if (posting_id := read_id(posting))}
            if len(postings) < page_size:
                return

    def walk(applied: Facets, size: int) -> None:
        if size <= CEILING:
            read_list(applied)
            return
        split = _best_split(_filters(page(applied, 0)), applied, size)
        if split is None:
            _log.warning(f"    [WORKDAY] a part of {size} jobs cannot be split; its first {CEILING} are read")
            read_list(applied)
            return
        param, values = split
        # Shortest first: the long ones overlap most, so they add least per page.
        for value_id, count in sorted(values, key=lambda value: value[1]):
            walk({**applied, param: [value_id]}, count)

    try:
        read.size = _size(_filters(page(facets, 0)), facets)
        walk(facets, max(read.size, CEILING + 1))
    except _Stop as stop:
        read.stopped = str(stop)
    return read


def _filters(answer: dict[str, Any]) -> Filters:
    """``{filter: [(value id, count)]}``, with grouped filters laid flat."""
    found: Filters = {}

    def lay_flat(filters: list[Any]) -> None:
        for one in filters:
            if not isinstance(one, dict) or "facetParameter" not in one:
                continue
            values = one.get("values") or []
            found[one["facetParameter"]] = [
                (value["id"], int(value.get("count") or 0))
                for value in values if isinstance(value, dict) and value.get("id")
            ]
            lay_flat(values)

    lay_flat(answer.get("facets") or [])
    return found


def _size(filters: Filters, applied: Facets) -> int:
    """How many postings the applied filters hold; ``total`` stops at the ceiling."""
    counts = [
        sum(count for value_id, count in filters.get(param, []) if value_id in ids)
        for param, ids in applied.items()
    ]
    return min((count for count in counts if count), default=0)


def _best_split(
    filters: Filters, applied: Facets, size: int
) -> tuple[str, list[tuple[str, int]]] | None:
    """The filter whose parts cover the list with the fewest repeats.

    A posting in three cities is read three times, so of the filters whose counts
    reach the whole list the smallest sum wins. If none reaches it, the one that
    covers most.
    """
    usable = []
    for param, values in filters.items():
        values = [(value_id, count) for value_id, count in values if count > 0]
        if param in applied or param in _NOT_A_SPLIT or not values:
            continue
        if max(count for _, count in values) >= size:
            continue
        covered = sum(count for _, count in values)
        usable.append((covered < size, abs(covered - size), param, values))
    if not usable:
        return None
    _short, _repeats, param, values = min(usable)
    return param, values
