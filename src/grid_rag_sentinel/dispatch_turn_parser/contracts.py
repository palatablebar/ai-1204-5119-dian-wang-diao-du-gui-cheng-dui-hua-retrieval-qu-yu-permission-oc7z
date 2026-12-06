"""Public data contracts for multi-turn grid dispatch dialogue parsing (M1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DialogueTurn:
    """Single utterance from a grid dispatcher session."""

    turn_index: int
    speaker: str
    raw_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "speaker": self.speaker,
            "raw_text": self.raw_text,
        }


@dataclass(frozen=True)
class NormalizedTextMap:
    """Normalized text paired with exact character-index mapping back to raw_text."""

    raw_text: str
    normalized_text: str
    norm_to_raw_start: tuple[int, ...]
    norm_to_raw_end: tuple[int, ...]

    def raw_span_for(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        """Project a half-open [norm_start, norm_end) range back to exact raw_text offsets."""
        if not self.norm_to_raw_start or norm_start >= norm_end:
            return (0, 0)
        clamped_start = max(0, min(norm_start, len(self.norm_to_raw_start) - 1))
        clamped_end = max(clamped_start + 1, min(norm_end, len(self.norm_to_raw_end)))
        return (self.norm_to_raw_start[clamped_start], self.norm_to_raw_end[clamped_end - 1])

    def verify_slice(self, norm_start: int, norm_end: int) -> str:
        """Return the exact substring from raw_text corresponding to normalized bounds."""
        raw_start, raw_end = self.raw_span_for(norm_start, norm_end)
        return self.raw_text[raw_start:raw_end]


@dataclass(frozen=True)
class EntityOffsetSpan:
    """Extracted power-grid entity anchored to exact character offsets in raw source text."""

    entity_type: str
    canonical_value: str
    raw_slice: str
    turn_index: int
    char_start: int
    char_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type,
            "canonical_value": self.canonical_value,
            "raw_slice": self.raw_slice,
            "turn_index": self.turn_index,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class CorefResolution:
    """Link from an elliptical pronoun in a follow-up turn to its antecedent entity."""

    pronoun: str
    pronoun_char_start: int
    pronoun_char_end: int
    resolved_entity_type: str
    resolved_value: str
    antecedent_turn_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pronoun": self.pronoun,
            "pronoun_char_start": self.pronoun_char_start,
            "pronoun_char_end": self.pronoun_char_end,
            "resolved_entity_type": self.resolved_entity_type,
            "resolved_value": self.resolved_value,
            "antecedent_turn_index": self.antecedent_turn_index,
        }


@dataclass(frozen=True)
class StationVoltageBinding:
    """One substation ↔ operating-voltage correspondence resolved from the dialogue.

    A binding is the atomic unit of station-voltage context: a station always carries
    its own voltage, so multi-station inquiries never collapse into a flat voltage list
    that can attach one station's voltage to another station during retrieval.
    """

    station: str
    voltage_kv: int | None
    turn_index: int
    basis: str
    active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "station": self.station,
            "voltage_kv": self.voltage_kv,
            "turn_index": self.turn_index,
            "basis": self.basis,
            "active": self.active,
        }


@dataclass(frozen=True)
class ParseTurnRequest:
    """Input payload for resolving a dispatcher conversation history."""

    session_id: str
    turns: tuple[DialogueTurn, ...]

    @classmethod
    def from_raw_turns(cls, session_id: str, raw_turns: list[str] | tuple[str, ...]) -> "ParseTurnRequest":
        turns = tuple(
            DialogueTurn(turn_index=idx, speaker="dispatcher", raw_text=str(text))
            for idx, text in enumerate(raw_turns)
        )
        return cls(session_id=session_id, turns=turns)


@dataclass(frozen=True)
class ResolvedDispatchQuery:
    """Structured output of M1 turn parsing, entity extraction, and coreference resolution."""

    session_id: str
    turn_count: int
    raw_latest_turn: str
    normalized_latest_turn: str
    rewritten_query: str
    substations: tuple[str, ...]
    voltage_levels_kv: tuple[int, ...]
    equipment_mentions: tuple[str, ...]
    entity_spans: tuple[EntityOffsetSpan, ...]
    coref_links: tuple[CorefResolution, ...]
    switching_tokens: tuple[str, ...]
    is_empty_intent: bool
    warnings: tuple[str, ...] = field(default_factory=tuple)
    # Active station↔voltage bindings for the current inquiry focus (one per active
    # station; a current multi-station question yields several independent bindings).
    station_voltage_bindings: tuple[StationVoltageBinding, ...] = field(default_factory=tuple)
    # Full per-station ledger retained across every historical turn. Rows for stations
    # left behind by a switch are preserved here with active=False so the old station
    # voltage is never silently carried into the current retrieval context.
    station_ledger: tuple[StationVoltageBinding, ...] = field(default_factory=tuple)

    def active_station_voltage_map(self) -> dict[str, int]:
        """Return ``{canonical_station: operating_voltage_kv}`` for known active bindings."""
        return {
            binding.station: int(binding.voltage_kv)
            for binding in self.station_voltage_bindings
            if binding.active and binding.voltage_kv
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_count": self.turn_count,
            "raw_latest_turn": self.raw_latest_turn,
            "normalized_latest_turn": self.normalized_latest_turn,
            "rewritten_query": self.rewritten_query,
            "substations": list(self.substations),
            "voltage_levels_kv": list(self.voltage_levels_kv),
            "equipment_mentions": list(self.equipment_mentions),
            "entity_spans": [span.to_dict() for span in self.entity_spans],
            "coref_links": [link.to_dict() for link in self.coref_links],
            "switching_tokens": list(self.switching_tokens),
            "is_empty_intent": self.is_empty_intent,
            "warnings": list(self.warnings),
            "station_voltage_bindings": [binding.to_dict() for binding in self.station_voltage_bindings],
            "station_ledger": [binding.to_dict() for binding in self.station_ledger],
            "station_voltage_map": self.active_station_voltage_map(),
            "active_stations": [binding.station for binding in self.station_voltage_bindings],
        }
