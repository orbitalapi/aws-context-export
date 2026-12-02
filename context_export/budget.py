"""Agent-unit budget. AWS meters Context reads in agent units ($0.04 each, billed per second of work) and publishes no
per-call price. The estimates below come from AWS's own trial figures: 3,750 free units "covers about 2,700
retrievals, 20,000 searches or 125,000 traversals" (pricing page, read 1 Dec 2026). So a search is about 0.19 units
and a traversal about 0.03.

Curation and change-set reads are listed under metered "curation" work but have no published figure; they are counted
as one search each, which is meant to over- rather than under-estimate. Control-plane reads (ListAgentContexts,
GetAgentContext) and Glue/DynamoDB reads are not Context agent units.

A call answered from the cache costs nothing and is not counted.
"""
from __future__ import annotations

from dataclasses import dataclass, field

USD_PER_UNIT = 0.04
UNITS = {
    "SearchAgentContext": 3750 / 20000,      # 0.1875
    "TraverseAgentContext": 3750 / 125000,   # 0.03
    "ListCurationProposals": 3750 / 20000,
    "GetCurationProposal": 3750 / 20000,
    "ListChangeSets": 3750 / 20000,
    "GetChangeSet": 3750 / 20000,
    "ListChangeSetOperations": 3750 / 20000,
}


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Budget:
    max_units: float | None
    spent: float = 0.0
    calls: dict = field(default_factory=dict)
    cached: dict = field(default_factory=dict)
    refused: int = 0

    def cost(self, op: str) -> float:
        return UNITS.get(op, 0.0)

    def check(self, op: str) -> None:
        """Raise before a metered call that would take the crawl past --max-units."""
        if self.max_units is not None and self.spent + self.cost(op) > self.max_units + 1e-9:
            self.refused += 1
            raise BudgetExceeded(f"{op} would pass --max-units {self.max_units} (spent {self.spent:.2f})")

    def charge(self, op: str) -> None:
        self.spent += self.cost(op)
        self.calls[op] = self.calls.get(op, 0) + 1

    def note_cached(self, op: str) -> None:
        self.cached[op] = self.cached.get(op, 0) + 1

    def report(self) -> dict:
        return {
            "maxUnits": self.max_units,
            "estimatedAgentUnits": round(self.spent, 3),
            "estimatedUsd": round(self.spent * USD_PER_UNIT, 4),
            "liveCalls": dict(sorted(self.calls.items())),
            "cachedCalls": dict(sorted(self.cached.items())),
            "callsRefusedByBudget": self.refused,
            "unitsPerCall": {k: round(v, 4) for k, v in UNITS.items()},
            "basis": "AWS trial figures: 3,750 units = ~20,000 searches or ~125,000 traversals; curation reads "
                     "counted as one search each (no published figure). Estimates, not a bill.",
        }
