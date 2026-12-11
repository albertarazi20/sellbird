# Minimal stub for python-jobspy, an optional dependency Sellbird's Scout uses
# when installed (it ships no types). Covers only what sellbird/agents/scout.py
# calls; the real return is a pandas DataFrame, typed here by the two members
# Scout reads so pandas needn't be a dependency.
from collections.abc import Sequence
from typing import Literal, Protocol

class _JobsFrame(Protocol):
    @property
    def empty(self) -> bool: ...
    def to_dict(self, orient: Literal["records"]) -> list[dict[str, object]]: ...

def scrape_jobs(
    site_name: str | Sequence[str] | None = ...,
    search_term: str | None = ...,
    location: str | None = ...,
    results_wanted: int = ...,
    hours_old: int | None = ...,
) -> _JobsFrame: ...
