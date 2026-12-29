"""Shared query parameters for ranked leaderboard reads."""

import json
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query

from ge_api.schemas import CompetitorKind
from ge_api.services.leaderboard_facets import (
    MAX_SEAT_CHOICES,
    MAX_SEAT_FILTERS,
    MAX_SEAT_FILTERS_BYTES,
    MAX_SEAT_LABEL_KEYS,
    FacetFilter,
)


async def parse_facet_filters(
    seat_filters: Annotated[
        str,
        Query(
            description=(
                f"JSON array up to {MAX_SEAT_FILTERS_BYTES} UTF-8 bytes "
                "after URL decoding. "
                f"Up to {MAX_SEAT_FILTERS} distinct seat predicates, each with a "
                f"nonempty list. In total, up to {MAX_SEAT_LABEL_KEYS} label lists "
                f"and {MAX_SEAT_CHOICES} choices, counting distinct values per list."
            )
        ),
    ] = "[]",
    competitor_kind: CompetitorKind | Literal["all"] = "all",
    step: str = "",
    min_score: float | None = None,
    max_score: float | None = None,
    include_unscored: bool = False,
) -> FacetFilter | None:
    """Validate the predicates before the route looks up the board."""
    try:
        if len(seat_filters.encode("utf-8")) > MAX_SEAT_FILTERS_BYTES:
            raise ValueError("Seat filters exceed the byte limit")
        filters = FacetFilter(
            seat_filters=json.loads(seat_filters),
            competitor_kind=competitor_kind,
            step=step,
            min_score=min_score,
            max_score=max_score,
            include_unscored=include_unscored,
        )
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "Invalid leaderboard facet filters") from exc
    if min_score is not None and max_score is not None and min_score > max_score:
        raise HTTPException(422, "min_score exceeds max_score")
    return filters if filters.model_dump(exclude_defaults=True) else None


LeaderboardFilters = Annotated[FacetFilter | None, Depends(parse_facet_filters)]
