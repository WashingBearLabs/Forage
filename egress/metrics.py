"""Egress counters over closed key sets; nothing a client sends is a key."""

from __future__ import annotations

from typing import Final

from egress.tokens import OUTCOME_KEYS, REFUSAL_TOKENS

CONNECTION_KINDS: Final[tuple[str, ...]] = ("connect", "plain", "background")
BYTE_DIRECTIONS: Final[tuple[str, ...]] = ("upstream", "downstream")
GAUGES: Final[tuple[str, ...]] = ("open", "pending")


class EgressMetrics:
    """Counters and gauges for the proxy, every key fixed at construction.

    A recorder given a key outside its set changes nothing but
    ``refusals.internal_error``, so cardinality cannot grow.
    """

    def __init__(self) -> None:
        self.connections: dict[str, int] = dict.fromkeys(CONNECTION_KINDS, 0)
        self.refusals: dict[str, int] = dict.fromkeys(REFUSAL_TOKENS, 0)
        self.outcomes: dict[str, int] = dict.fromkeys(OUTCOME_KEYS, 0)
        self.bytes: dict[str, int] = dict.fromkeys(BYTE_DIRECTIONS, 0)
        self.active: dict[str, int] = dict.fromkeys(GAUGES, 0)

    def _unknown(self) -> None:
        self.refusals["internal_error"] += 1

    def record_connection(self, kind: str) -> None:
        """Count one accepted connection of a known kind."""
        if kind in self.connections:
            self.connections[kind] += 1
        else:
            self._unknown()

    def record_refusal(self, token: str) -> None:
        """Count one refusal, before or after the status line."""
        if token in self.refusals:
            self.refusals[token] += 1
        else:
            self._unknown()

    def record_outcome(self, key: str) -> None:
        """Count one connection that ended without a refusal."""
        if key in self.outcomes:
            self.outcomes[key] += 1
        else:
            self._unknown()

    def record_bytes(self, direction: str, n: int) -> None:
        """Add ``n`` relayed bytes to one direction."""
        if direction in self.bytes and n >= 0:
            self.bytes[direction] += n
        else:
            self._unknown()

    def adjust_active(self, gauge: str, delta: int) -> None:
        """Move a gauge; it never goes below zero."""
        if gauge in self.active:
            self.active[gauge] = max(0, self.active[gauge] + delta)
        else:
            self._unknown()

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Return the counters as plain dicts."""
        return {
            "connections": dict(self.connections),
            "refusals": dict(self.refusals),
            "outcomes": dict(self.outcomes),
            "bytes": dict(self.bytes),
            "active": dict(self.active),
        }
