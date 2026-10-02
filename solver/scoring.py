"""Candidate scoring boundary for the pure-function solver."""

from __future__ import annotations

from collections.abc import Sequence

from solver.schema import ConstraintStack, RecipeCard, ScoredRecipe


def score_candidates(
    candidates: Sequence[RecipeCard],
    constraints: ConstraintStack,
) -> list[ScoredRecipe]:
    """Score already-filtered candidates against the current constraints.

    This contract-first baseline deliberately assigns a neutral score.  It
    makes the boundary executable while the scoring policy is implemented,
    and preserves retrieval order for deterministic downstream composition.

    Hard filtering is a caller responsibility and must happen before this
    function; this function performs no IO and does not mutate its inputs.
    """

    del constraints
    return [ScoredRecipe(recipe=candidate, score=0.0) for candidate in candidates]
