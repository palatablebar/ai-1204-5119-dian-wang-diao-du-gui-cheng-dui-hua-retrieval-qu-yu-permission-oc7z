"""Station ↔ voltage context guard for hybrid retrieval (M4).

The guard turns M1's per-station voltage bindings into retrieval-side eligibility and
ordering policy:

* station-specific clauses matching the active station but carrying a contradictory
  operating voltage are suppressed/blocked (never allowed to rank first);
* station-agnostic grid/province governing clauses (empty station or scope marker) are
  always treated as applicable umbrella evidence and are never punished for lacking a
  concrete station name;
* named clauses belonging to other stations stay under the existing cross-station
  suppression so loosened recall cannot cause station/voltage cross-talk ("串压串站").

The module is deliberately deterministic and stdlib-only; it never calls sibling
subpackages beyond the M1 contract types already depended on by M4.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from grid_rag_sentinel.dispatch_turn_parser.contracts import ResolvedDispatchQuery
from grid_rag_sentinel.protocol_chain_store.contracts import ProtocolRevision

# Context classes used both for scoring adjustment and deterministic rerank tiers.
CONTEXT_EXACT_STATION_VOLTAGE = "STATION_VOLTAGE_MATCH"
CONTEXT_UMBRELLA_GOVERNANCE = "STATION_AGNOSTIC_GOVERNANCE"
CONTEXT_VOLTAGE_MISMATCH = "SAME_STATION_VOLTAGE_MISMATCH"
CONTEXT_OTHER_STATION = "OTHER_STATION"
CONTEXT_UNCONSTRAINED = "UNCONSTRAINED"

# Rerank tier: trusted/applicable candidates first, voltage contradictions next,
# cross-station specific clauses last. Lower tier sorts first.
CONTEXT_TIER: Mapping[str, int] = {
    CONTEXT_EXACT_STATION_VOLTAGE: 0,
    CONTEXT_UMBRELLA_GOVERNANCE: 0,
    CONTEXT_UNCONSTRAINED: 0,
    CONTEXT_VOLTAGE_MISMATCH: 1,
    CONTEXT_OTHER_STATION: 2,
}

# Clause ``substation`` values that denote jurisdiction-wide governing documents rather
# than one physical substation. Empty string (the schema's station-agnostic sentinel)
# is the primary marker; scope words cover fixtures that encode scope textually.
UMBRELLA_STATION_MARKERS: frozenset[str] = frozenset(
    {
        "",
        "全网",
        "全电网",
        "全省",
        "全网通用",
        "全省通用",
        "电网通用",
        "通用",
        "通用规程",
        "统领规程",
        "各变电站",
        "各站",
        "所辖各变电站",
        "所辖各站",
        "各级变电站",
        "省调",
        "网调",
        "国调",
        "各级调度",
    }
)

_STATION_SUFFIX_RE = re.compile(r"(?:变电站|换流站|开关站|升压站)$")


def station_core_name(name: str) -> str:
    """Strip the station suffix so ``梅里变电站`` and ``梅里`` compare equal."""
    cleaned = str(name or "").strip()
    return _STATION_SUFFIX_RE.sub("", cleaned)


def station_name_matches(query_station: str, document_station: str) -> bool:
    """Bidirectional containment plus suffix-insensitive core equality."""
    query_name = str(query_station or "").strip()
    doc_name = str(document_station or "").strip()
    if not query_name or not doc_name:
        return False
    if query_name == doc_name:
        return True
    if query_name in doc_name or doc_name in query_name:
        return True
    query_core = station_core_name(query_name)
    doc_core = station_core_name(doc_name)
    if not query_core or not doc_core:
        return False
    return query_core == doc_core or query_core in doc_core or doc_core in query_core


def is_station_agnostic(document_station: str | None) -> bool:
    """True for umbrella/grid-province governing clauses without a concrete station."""
    name = str(document_station or "").strip()
    if name in UMBRELLA_STATION_MARKERS:
        return True
    # A short scope phrase without any station suffix (e.g. "江苏电网", "华东电网") is
    # treated as governance scope, not as a physical substation.
    if not _STATION_SUFFIX_RE.search(name) and len(name) <= 12 and any(
        token in name for token in ("电网", "全网", "全省", "省调", "网调", "国调", "调度", "各站", "通用")
    ):
        return True
    return False


@dataclass(frozen=True)
class StationContext:
    """Resolved active station bindings plus any corpus-inferred voltage fallback."""

    active_stations: tuple[str, ...]
    voltage_by_station: Mapping[str, int]
    binding_basis: Mapping[str, str] = field(default_factory=dict)
    inferred_voltage_by_station: Mapping[str, int] = field(default_factory=dict)
    multi_station: bool = False

    def voltage_for_station(self, document_station: str) -> int | None:
        """Return the operating voltage bound to the active station matching a doc."""
        for active_station in self.active_stations:
            if station_name_matches(active_station, document_station):
                voltage = self.voltage_by_station.get(active_station)
                if voltage:
                    return int(voltage)
                inferred = self.inferred_voltage_by_station.get(active_station)
                if inferred:
                    return int(inferred)
        return None

    def classify(self, rev: ProtocolRevision) -> str:
        """Classify one authorized revision against the current station context."""
        doc_station = str(rev.substation or "").strip()
        if is_station_agnostic(doc_station):
            return CONTEXT_UMBRELLA_GOVERNANCE
        if not self.active_stations:
            return CONTEXT_UNCONSTRAINED
        matched_active = any(station_name_matches(active, doc_station) for active in self.active_stations)
        if not matched_active:
            return CONTEXT_OTHER_STATION
        query_voltage = self.voltage_for_station(doc_station)
        doc_voltage = int(rev.voltage_kv or 0)
        if query_voltage and doc_voltage and doc_voltage != query_voltage:
            return CONTEXT_VOLTAGE_MISMATCH
        return CONTEXT_EXACT_STATION_VOLTAGE

    def to_diagnostics(self) -> dict[str, Any]:
        return {
            "active_stations": list(self.active_stations),
            "voltage_by_station": {k: int(v) for k, v in self.voltage_by_station.items()},
            "inferred_voltage_by_station": {
                k: int(v) for k, v in self.inferred_voltage_by_station.items()
            },
            "multi_station": bool(self.multi_station),
        }


def build_station_context(
    query: ResolvedDispatchQuery,
    authorized_revisions: Sequence[ProtocolRevision] = (),
) -> StationContext:
    """Build the guard context from M1 bindings, with legacy-field and corpus fallbacks.

    Modern parser output carries ``station_voltage_bindings``. For queries constructed
    directly against the legacy contract we reconstruct a best-effort map from the flat
    ``substations`` / ``voltage_levels_kv`` fields. When an active station has no
    dialogue voltage but every authorized clause for that station shares one positive
    voltage, that voltage is inferred (marked separately) so the mismatch guard still
    protects same-station clauses.
    """
    bindings = tuple(getattr(query, "station_voltage_bindings", ()) or ())
    active_stations: list[str] = []
    voltage_by_station: dict[str, int] = {}
    basis: dict[str, str] = {}

    for binding in bindings:
        if not binding.active:
            continue
        station = str(binding.station).strip()
        if not station:
            continue
        if station not in active_stations:
            active_stations.append(station)
            basis[station] = str(binding.basis)
        if binding.voltage_kv and station not in voltage_by_station:
            voltage_by_station[station] = int(binding.voltage_kv)

    if not active_stations and query.substations:
        legacy_stations = tuple(str(s).strip() for s in query.substations if str(s).strip())
        legacy_voltages = tuple(int(v) for v in query.voltage_levels_kv or ())
        active_stations = list(legacy_stations)
        if len(legacy_stations) == 1 and len(legacy_voltages) >= 1:
            voltage_by_station[legacy_stations[0]] = legacy_voltages[0]
            basis[legacy_stations[0]] = "legacy_flat_fields"
        elif len(legacy_stations) == len(legacy_voltages):
            for station, voltage in zip(legacy_stations, legacy_voltages):
                voltage_by_station[station] = voltage
                basis[station] = "legacy_flat_zip"

    inferred: dict[str, int] = {}
    for station in active_stations:
        if voltage_by_station.get(station):
            continue
        voltages: set[int] = set()
        for rev in authorized_revisions:
            doc_station = str(rev.substation or "").strip()
            if is_station_agnostic(doc_station):
                continue
            if station_name_matches(station, doc_station) and int(rev.voltage_kv or 0) > 0:
                voltages.add(int(rev.voltage_kv))
        if len(voltages) == 1:
            inferred[station] = next(iter(voltages))
            basis[station] = basis.get(station, "corpus_inferred") + "+corpus"

    return StationContext(
        active_stations=tuple(active_stations),
        voltage_by_station=dict(voltage_by_station),
        binding_basis=basis,
        inferred_voltage_by_station=inferred,
        multi_station=len(active_stations) > 1,
    )
