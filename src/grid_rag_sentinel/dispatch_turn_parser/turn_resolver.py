"""Multi-turn coreference resolution and offset-preserving entity extractor."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Sequence

from .contracts import (
    CorefResolution,
    DialogueTurn,
    EntityOffsetSpan,
    NormalizedTextMap,
    ParseTurnRequest,
    ResolvedDispatchQuery,
    StationVoltageBinding,
)

# Domain patterns executed on NFKC-normalized text with exact offset projection back to raw text.
VOLTAGE_PATTERN = re.compile(r"(1000|750|500|330|220|110|66|35|10)\s*[kK][vV]")
SUBSTATION_PATTERN = re.compile(
    r"([\u4e00-\u9fff]{2,8}?)(?:(?:1000|750|500|330|220|110|35)?(?:kV|kv|KV))?(变电站|换流站|开关站|升压站)"
)
BUS_PATTERN = re.compile(r"(?:(?:500|220|110|35)kV)?([ⅠⅡⅢⅣIV1234#＃]+母(?:线)?|双母线|旁路母线)")
XFMR_PATTERN = re.compile(r"([1-9#＃]+号?主变(?:压器)?|高抗|站用变)")
LINE_PATTERN = re.compile(r"([\u4e00-\u9fff]{2,8}\d{3,4}线|[\u4e00-\u9fff]{2,6}联络线)")
BREAKER_PATTERN = re.compile(r"(\d{3,4}断路器|母联断路器|旁路断路器|接地刀闸|电压互感器|母差保护|重合闸|同期装置)")

LEADING_NOISE_RE = re.compile(
    r"^(?:.*?(?:计划对|准备对|拟对|计划操作|准备操作|同时安排|执行|操作|查询|安排|关于|针对|在|对|将|和|与))"
)

# Leading action / switch / discourse wording that may be captured inside the station
# name regex prefix (e.g. "现在切换到车坊变电站", "先问梅里…", "以及车坊…"). The
# repeated group strips a whole chain so canonical station names stay place names such
# as "车坊变电站" rather than "换到车坊变电站".
STATION_PREFIX_NOISE_RE = re.compile(
    r"^(?:"
    # Multi-char action / discourse / switch phrases first (alternation order matters).
    r"计划对|准备对|拟对|计划操作|准备操作|同时安排|需要了解|想了解|了解一下|"
    r"先问一下|先问|请问|问一下|询问|查询|"
    r"然后切换到|接着切换到|随后切换到|再切换到|再切换至|再切换为|再切换成|"
    r"切换到|切换至|切换为|切换成|切换|"
    r"转换到|转换至|转换为|转到|转至|转为|转入|再转到|再转至|"
    r"换到|换至|换成|更换到|再换到|改到|改至|来到|前往|进入|"
    r"现在|当前|目前|随后|接着|然后|"
    r"执行|操作|安排|关于|针对|"
    # Connectives and single-char leading function words.
    r"以及|并且|而且|还是|或者|"
    r"再|又|并|且|还|也|就|都|已|已经|正|正在|先|后|"
    r"需|需要|要|想|请|帮|把|"
    r"到|在|对|将|和|与|同|跟|从|由|向|往|朝|于"
    r")+"
)

PRONOUN_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("substation", ("该站", "上述变电站", "本变电站", "上述站", "同上站", "该换流站")),
    ("bus", ("上述母线", "该母线", "同上母线", "那段母线")),
    ("transformer", ("上述主变", "该主变", "刚才提到的主变", "那台主变")),
    ("line", ("该线路", "上述线路", "那条线路", "同上线路", "该联络线")),
)

GRID_DOMAIN_LEXICON: tuple[str, ...] = (
    "冷备用", "热备用", "转检修", "检修", "合环", "解列", "倒负荷", "倒闸",
    "接地刀闸", "电压互感器", "二次空开", "母差保护", "互联压板", "验电",
    "中性点", "零序保护", "断路器", "同期", "相角差", "电压差", "黑启动",
    "特高压", "直流闭锁", "一键顺控", "双确认", "旁路代路", "重合闸",
    "稳控", "环网", "电子操作票", "口头回报", "抽水蓄能", "联络线", "潮流",
)

STOP_CHARS = set(" \t\r\n，。、；：！？（）()【】[]《》\"'“”‘’—-·　,.;:!?")


def build_normalized_text_map(raw_text: str) -> NormalizedTextMap:
    """Normalize text via NFKC while preserving 1-to-1 character offset projection."""
    norm_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for raw_idx, ch in enumerate(raw_text):
        nfkc = unicodedata.normalize("NFKC", ch)
        if not nfkc:
            continue
        for sub_ch in nfkc:
            norm_chars.append(sub_ch)
            starts.append(raw_idx)
            ends.append(raw_idx + 1)
    return NormalizedTextMap(
        raw_text=raw_text,
        normalized_text="".join(norm_chars),
        norm_to_raw_start=tuple(starts),
        norm_to_raw_end=tuple(ends),
    )


def extract_domain_tokens(text: str) -> tuple[str, ...]:
    """Tokenize power-grid Chinese/alphanumeric utterances deterministically for hybrid retrieval."""
    norm = build_normalized_text_map(text).normalized_text.lower()
    tokens: list[str] = []
    seen: set[str] = set()

    def _push(tok: str) -> None:
        cleaned = tok.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tokens.append(cleaned)

    for term in GRID_DOMAIN_LEXICON:
        if term.lower() in norm:
            _push(term.lower())

    for match in re.finditer(r"[a-z0-9]+(?:kv|hz)?", norm):
        _push(match.group(0))

    cjk_segments = re.findall(r"[\u4e00-\u9fff]+", norm)
    for seg in cjk_segments:
        if len(seg) <= 1:
            continue
        for idx in range(len(seg) - 1):
            _push(seg[idx : idx + 2])
        if len(seg) <= 6:
            _push(seg)

    return tuple(tokens)


def _canonical_substation(prefix: str, suffix: str) -> tuple[str, int]:
    """Strip leading action/switch verbs from substation prefix.

    Returns ``(canonical_name, trimmed_prefix_chars)`` where ``trimmed`` is the number
    of leading normalized characters removed from ``prefix`` so the caller can project
    the entity span back to the exact raw offset of the canonical name.
    """
    noise = STATION_PREFIX_NOISE_RE.match(prefix)
    trimmed = len(noise.group(0)) if noise else 0
    cleaned = prefix[trimmed:].strip()
    if len(cleaned) > 4:
        extra = len(cleaned) - 4
        trimmed += extra
        cleaned = cleaned[-4:]
    if not cleaned:
        cleaned = prefix[-4:].strip()
        trimmed = max(0, len(prefix) - len(cleaned))
    return (f"{cleaned}{suffix}" if cleaned else suffix), trimmed


@dataclass(frozen=True)
class _StationObservation:
    """One explicit station mention in a single turn with its same-turn voltage pairing."""

    station: str
    voltage_kv: int | None
    turn_index: int
    position: int
    basis: str


_STATION_SUFFIX_TAIL_RE = re.compile(r"(?:变电站|换流站|开关站|升压站)$")


def _station_core_name(station: str) -> str:
    """Return the place-name core of a canonical station (梅里变电站 -> 梅里)."""
    return _STATION_SUFFIX_TAIL_RE.sub("", str(station or "").strip())


def _station_voltage_link_score(
    station_span: EntityOffsetSpan, voltage_span: EntityOffsetSpan
) -> int:
    """Score how confidently a voltage span belongs to a station span in one turn.

    3 = voltage text is contained in the station match (e.g. 梅里500kV变电站);
    2 = raw intervals overlap; 1 = immediately adjacent (within 6 raw chars); 0 = no link.
    """
    s1, e1 = station_span.char_start, station_span.char_end
    s2, e2 = voltage_span.char_start, voltage_span.char_end
    if s2 >= s1 and e2 <= e1:
        return 3
    if s2 < e1 and s1 < e2:
        return 2
    gap = max(s1, s2) - min(e1, e2)
    if 0 <= gap <= 6:
        return 1
    return 0


def pair_turn_station_voltages(spans: Sequence[EntityOffsetSpan]) -> tuple[_StationObservation, ...]:
    """Bind each explicit station mention in one turn to its co-mentioned voltage.

    Pairing is resolved locally per turn and greedily by strongest interval link, so a
    multi-station utterance keeps independent ``station -> voltage`` correspondences
    instead of producing a cross-product flat voltage list.
    """
    station_spans = [sp for sp in spans if sp.entity_type == "substation"]
    voltage_spans = [sp for sp in spans if sp.entity_type == "voltage_kv"]
    observations: list[_StationObservation] = []
    used_voltages: set[int] = set()

    for station_span in sorted(station_spans, key=lambda sp: (sp.char_start, sp.char_end)):
        best_score = 0
        best_voltage_index: int | None = None
        for voltage_index, voltage_span in enumerate(voltage_spans):
            if voltage_index in used_voltages:
                continue
            score = _station_voltage_link_score(station_span, voltage_span)
            if score > best_score:
                best_score = score
                best_voltage_index = voltage_index
        if best_voltage_index is not None:
            used_voltages.add(best_voltage_index)
            voltage_span = voltage_spans[best_voltage_index]
            kv_value = int(voltage_span.canonical_value.replace("kV", ""))
            basis = "same_turn_span" if best_score >= 3 else "same_turn_proximity"
            observations.append(
                _StationObservation(
                    station=station_span.canonical_value,
                    voltage_kv=kv_value,
                    turn_index=station_span.turn_index,
                    position=station_span.char_start,
                    basis=basis,
                )
            )
        else:
            observations.append(
                _StationObservation(
                    station=station_span.canonical_value,
                    voltage_kv=None,
                    turn_index=station_span.turn_index,
                    position=station_span.char_start,
                    basis="station_mention",
                )
            )
    return tuple(observations)


def _clean_line_name(matched_text: str) -> tuple[str, int]:
    """Strip any stray leading conjunction/verb before a power-grid line designation."""
    m = LEADING_NOISE_RE.match(matched_text)
    trimmed = len(m.group(0)) if m else 0
    cleaned = matched_text[trimmed:]
    if cleaned.startswith(("变电站", "换流站", "开关站", "升压站")):
        trimmed += 3
        cleaned = cleaned[3:]
    elif cleaned.startswith("电站"):
        trimmed += 2
        cleaned = cleaned[2:]
    return (cleaned if cleaned else matched_text), trimmed


def _canonical_bus_name(matched_text: str) -> str:
    """Restore standard Chinese dispatch Roman numerals for busbars after NFKC normalization."""
    return (
        matched_text.replace("IV母", "Ⅳ母")
        .replace("III母", "Ⅲ母")
        .replace("II母", "Ⅱ母")
        .replace("I母", "Ⅰ母")
    )


class DispatchTurnResolver:
    """Stateful-per-request resolver for multi-turn substation switching inquiries."""

    def extract_entities_from_turn(
        self, turn: DialogueTurn
    ) -> tuple[NormalizedTextMap, list[EntityOffsetSpan]]:
        """Extract substations, voltage levels, and switching equipment with exact raw offsets."""
        text_map = build_normalized_text_map(turn.raw_text)
        norm = text_map.normalized_text
        spans: list[EntityOffsetSpan] = []

        for m in VOLTAGE_PATTERN.finditer(norm):
            raw_start, raw_end = text_map.raw_span_for(m.start(), m.end())
            kv_val = int(m.group(1))
            spans.append(
                EntityOffsetSpan(
                    entity_type="voltage_kv",
                    canonical_value=f"{kv_val}kV",
                    raw_slice=turn.raw_text[raw_start:raw_end],
                    turn_index=turn.turn_index,
                    char_start=raw_start,
                    char_end=raw_end,
                )
            )

        for m in SUBSTATION_PATTERN.finditer(norm):
            canonical, trimmed = _canonical_substation(m.group(1), m.group(2))
            norm_start = m.start() + trimmed
            raw_start, raw_end = text_map.raw_span_for(norm_start, m.end())
            spans.append(
                EntityOffsetSpan(
                    entity_type="substation",
                    canonical_value=canonical,
                    raw_slice=turn.raw_text[raw_start:raw_end],
                    turn_index=turn.turn_index,
                    char_start=raw_start,
                    char_end=raw_end,
                )
            )

        for entity_type, pattern in (
            ("bus", BUS_PATTERN),
            ("transformer", XFMR_PATTERN),
            ("line", LINE_PATTERN),
            ("equipment", BREAKER_PATTERN),
        ):
            for m in pattern.finditer(norm):
                val = m.group(0)
                trimmed = 0
                if entity_type == "line":
                    val, trimmed = _clean_line_name(val)
                elif entity_type == "bus":
                    val = _canonical_bus_name(val)
                raw_start, raw_end = text_map.raw_span_for(m.start() + trimmed, m.end())
                spans.append(
                    EntityOffsetSpan(
                        entity_type=entity_type,
                        canonical_value=val,
                        raw_slice=turn.raw_text[raw_start:raw_end],
                        turn_index=turn.turn_index,
                        char_start=raw_start,
                        char_end=raw_end,
                    )
                )

        spans.sort(key=lambda item: (item.char_start, item.char_end, item.entity_type))
        return text_map, spans

    def resolve_request(self, request: ParseTurnRequest) -> ResolvedDispatchQuery:
        """Resolve multi-turn dispatcher inquiries while preserving character-level offsets.

        Beyond pronoun coreference this builds a per-station voltage ledger: historical
        stations are retained individually instead of being compressed into one last
        entity, and the current focus bindings are recomputed for every request so a
        station switch releases the old station's voltage from retrieval context.
        """
        if not request.turns:
            return ResolvedDispatchQuery(
                session_id=request.session_id,
                turn_count=0,
                raw_latest_turn="",
                normalized_latest_turn="",
                rewritten_query="",
                substations=(),
                voltage_levels_kv=(),
                equipment_mentions=(),
                entity_spans=(),
                coref_links=(),
                switching_tokens=(),
                is_empty_intent=True,
                warnings=("EMPTY_CONVERSATION_TURNS",),
            )

        all_spans: list[EntityOffsetSpan] = []
        latest_entity_by_type: dict[str, tuple[str, int]] = {}
        last_map = build_normalized_text_map("")
        latest_turn = request.turns[-1]
        latest_position = len(request.turns) - 1

        # Station ledger: one row per canonical station seen in the conversation, in
        # first-mention order. Voltage is always attached to its own station, never to
        # a global "latest voltage" slot that a station switch could corrupt.
        station_order: list[str] = []
        ledger: dict[str, StationVoltageBinding] = {}
        observations_by_turn: dict[int, tuple[_StationObservation, ...]] = {}
        latest_spans: list[EntityOffsetSpan] = []

        for position, turn in enumerate(request.turns):
            text_map, spans = self.extract_entities_from_turn(turn)
            all_spans.extend(spans)
            observations = pair_turn_station_voltages(spans)
            observations_by_turn[position] = observations

            if position == latest_position:
                last_map = text_map
                latest_spans = list(spans)
            else:
                for sp in spans:
                    if sp.entity_type != "voltage_kv":
                        latest_entity_by_type[sp.entity_type] = (sp.canonical_value, turn.turn_index)

            for obs in observations:
                if obs.station not in ledger:
                    station_order.append(obs.station)
                    ledger[obs.station] = StationVoltageBinding(
                        station=obs.station,
                        voltage_kv=obs.voltage_kv,
                        turn_index=obs.turn_index,
                        basis=obs.basis,
                        active=False,
                    )
                else:
                    previous = ledger[obs.station]
                    merged_voltage = obs.voltage_kv if obs.voltage_kv is not None else previous.voltage_kv
                    merged_basis = obs.basis if obs.voltage_kv is not None else previous.basis
                    ledger[obs.station] = StationVoltageBinding(
                        station=obs.station,
                        voltage_kv=merged_voltage,
                        turn_index=obs.turn_index,
                        basis=merged_basis,
                        active=False,
                    )

        latest_norm = last_map.normalized_text
        coref_links: list[CorefResolution] = []
        warnings: list[str] = []

        for entity_type, pronouns in PRONOUN_GROUPS:
            for pronoun in pronouns:
                start_pos = 0
                while True:
                    idx = latest_norm.find(pronoun, start_pos)
                    if idx < 0:
                        break
                    raw_s, raw_e = last_map.raw_span_for(idx, idx + len(pronoun))
                    antecedent = latest_entity_by_type.get(entity_type)
                    if antecedent is not None:
                        coref_links.append(
                            CorefResolution(
                                pronoun=latest_turn.raw_text[raw_s:raw_e],
                                pronoun_char_start=raw_s,
                                pronoun_char_end=raw_e,
                                resolved_entity_type=entity_type,
                                resolved_value=antecedent[0],
                                antecedent_turn_index=antecedent[1],
                            )
                        )
                    else:
                        warnings.append(f"UNRESOLVED_PRONOUN:{pronoun}")
                    start_pos = idx + len(pronoun)

        equipment: list[str] = []
        for sp in latest_spans:
            if sp.entity_type in {"bus", "transformer", "line", "equipment"}:
                if sp.canonical_value not in equipment:
                    equipment.append(sp.canonical_value)
        for link in coref_links:
            if link.resolved_entity_type in {"bus", "transformer", "line"}:
                if link.resolved_value not in equipment:
                    equipment.append(link.resolved_value)

        # ---- Current-focus station resolution (switch-aware) -------------------
        # Sources in priority order:
        #   1. stations explicitly named in the latest turn (covers a fresh switch and
        #      a same-turn multi-station inquiry, each with its own voltage pairing);
        #   2. station pronouns in the latest turn resolved to prior antecedents;
        #   3. elliptical follow-ups ("该线路…") inherit the most recent prior station.
        active_station_names: list[str] = []
        active_source: dict[str, str] = {}

        def _activate(station: str, source: str) -> None:
            if station and station not in active_station_names:
                active_station_names.append(station)
                active_source[station] = source

        for obs in observations_by_turn.get(latest_position, ()):
            _activate(obs.station, obs.basis)

        for link in coref_links:
            if link.resolved_entity_type == "substation":
                _activate(link.resolved_value, "coref_antecedent")

        # Elliptical multi-station enumerations without the full station suffix
        # (e.g. "梅里和车坊这两个站分别操作") re-activate every ledger station whose
        # place-name core literally occurs in the latest utterance. Each such station
        # then inherits its own ledger voltage, keeping the multi-station pairs separate.
        for station in station_order:
            core = _station_core_name(station)
            if len(core) >= 2 and core in latest_norm:
                _activate(station, "latest_short_mention")

        if not active_station_names:
            prior_observations = [
                obs
                for position, obs_tuple in observations_by_turn.items()
                if position < latest_position
                for obs in obs_tuple
            ]
            if prior_observations:
                latest_prior = max(prior_observations, key=lambda obs: (obs.turn_index, obs.position))
                _activate(latest_prior.station, "context_carry")

        def _resolve_active_voltage(station: str, source: str) -> tuple[int | None, str]:
            # Prefer an explicit same-turn voltage pairing for this exact station.
            for obs in observations_by_turn.get(latest_position, ()):
                if obs.station == station and obs.voltage_kv is not None:
                    return obs.voltage_kv, obs.basis
            # Then the station's own ledger (never another station's latest voltage).
            row = ledger.get(station)
            if row is not None and row.voltage_kv is not None:
                basis = "coref_antecedent" if source == "coref_antecedent" else "station_history"
                return row.voltage_kv, basis
            return None, source

        active_bindings: list[StationVoltageBinding] = []
        voltages: list[int] = []
        for station in active_station_names:
            voltage_kv, basis = _resolve_active_voltage(station, active_source[station])
            active_bindings.append(
                StationVoltageBinding(
                    station=station,
                    voltage_kv=voltage_kv,
                    turn_index=latest_turn.turn_index,
                    basis=basis,
                    active=True,
                )
            )
            if voltage_kv is not None and voltage_kv not in voltages:
                voltages.append(voltage_kv)

        # Surface released historical station voltages as explicit context warnings so
        # downstream/audit consumers can prove the stale voltage was recomputed away.
        active_name_set = set(active_station_names)
        if active_bindings:
            for station in station_order:
                row = ledger[station]
                if station not in active_name_set and row.voltage_kv is not None:
                    warnings.append(
                        f"STALE_STATION_VOLTAGE_RELEASED:{station}:{row.voltage_kv}kV"
                    )
            if len(active_bindings) > 1:
                warnings.append("MULTI_STATION_VOLTAGE_BINDINGS_PRESERVED")

        ledger_rows = tuple(
            StationVoltageBinding(
                station=name,
                voltage_kv=ledger[name].voltage_kv,
                turn_index=ledger[name].turn_index,
                basis=ledger[name].basis,
                active=name in active_name_set,
            )
            for name in station_order
        )

        # The legacy flat fields are derived from the switch-aware active bindings so
        # existing M4/API consumers keep working without cross-station voltage leakage.
        substations = tuple(active_station_names)

        rewritten_parts: list[str] = []
        for binding in active_bindings:
            if binding.voltage_kv is not None:
                rewritten_parts.append(f"{binding.station} {binding.voltage_kv}kV")
            else:
                rewritten_parts.append(binding.station)
        if equipment:
            rewritten_parts.append(" ".join(equipment))

        resolved_latest_text = latest_norm
        for link in sorted(coref_links, key=lambda item: item.pronoun_char_start, reverse=True):
            resolved_latest_text = resolved_latest_text.replace(link.pronoun, link.resolved_value, 1)
        if resolved_latest_text.strip():
            rewritten_parts.append(resolved_latest_text.strip())

        rewritten_query = " ".join(part for part in rewritten_parts if part).strip()
        meaningful_chars = [ch for ch in latest_norm if ch not in STOP_CHARS]
        tokens = extract_domain_tokens(rewritten_query)
        is_empty_intent = (len(meaningful_chars) == 0) or (len(tokens) == 0)
        if is_empty_intent:
            warnings.append("EMPTY_QUERY_INTENT")

        return ResolvedDispatchQuery(
            session_id=request.session_id,
            turn_count=len(request.turns),
            raw_latest_turn=latest_turn.raw_text,
            normalized_latest_turn=latest_norm,
            rewritten_query=rewritten_query,
            substations=substations,
            voltage_levels_kv=tuple(voltages),
            equipment_mentions=tuple(equipment),
            entity_spans=tuple(all_spans),
            coref_links=tuple(coref_links),
            switching_tokens=tokens,
            is_empty_intent=is_empty_intent,
            warnings=tuple(warnings),
            station_voltage_bindings=tuple(active_bindings),
            station_ledger=ledger_rows,
        )
