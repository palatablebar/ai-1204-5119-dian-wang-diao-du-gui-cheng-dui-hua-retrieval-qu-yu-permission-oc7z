"""Multi-turn coreference resolution and offset-preserving entity extractor."""

from __future__ import annotations

import re
import unicodedata

from .contracts import (
    CorefResolution,
    DialogueTurn,
    EntityOffsetSpan,
    NormalizedTextMap,
    ParseTurnRequest,
    ResolvedDispatchQuery,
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
    """Strip leading action verbs from substation prefix and return (canonical, trimmed_chars)."""
    m = LEADING_NOISE_RE.match(prefix)
    trimmed = len(m.group(0)) if m else 0
    cleaned = prefix[trimmed:].strip()
    if len(cleaned) > 4:
        extra = len(cleaned) - 4
        trimmed += extra
        cleaned = cleaned[-4:]
    return (f"{cleaned}{suffix}" if cleaned else suffix), trimmed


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
        """Resolve multi-turn dispatcher inquiries while preserving character-level offsets."""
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
        latest_voltage_kv: tuple[int, int] | None = None
        last_map = build_normalized_text_map("")
        latest_turn = request.turns[-1]

        for turn in request.turns[:-1]:
            _, spans = self.extract_entities_from_turn(turn)
            all_spans.extend(spans)
            for sp in spans:
                if sp.entity_type == "voltage_kv":
                    latest_voltage_kv = (int(sp.canonical_value.replace("kV", "")), turn.turn_index)
                else:
                    latest_entity_by_type[sp.entity_type] = (sp.canonical_value, turn.turn_index)

        last_map, latest_spans = self.extract_entities_from_turn(latest_turn)
        all_spans.extend(latest_spans)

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

        substations: list[str] = []
        voltages: list[int] = []
        equipment: list[str] = []

        for sp in latest_spans:
            if sp.entity_type == "substation" and sp.canonical_value not in substations:
                substations.append(sp.canonical_value)
            elif sp.entity_type == "voltage_kv":
                kv = int(sp.canonical_value.replace("kV", ""))
                if kv not in voltages:
                    voltages.append(kv)
            elif sp.entity_type in {"bus", "transformer", "line", "equipment"}:
                if sp.canonical_value not in equipment:
                    equipment.append(sp.canonical_value)

        for link in coref_links:
            if link.resolved_entity_type == "substation" and link.resolved_value not in substations:
                substations.append(link.resolved_value)
            elif link.resolved_entity_type in {"bus", "transformer", "line"}:
                if link.resolved_value not in equipment:
                    equipment.append(link.resolved_value)

        if not substations and "substation" in latest_entity_by_type:
            substations.append(latest_entity_by_type["substation"][0])
        if not voltages and latest_voltage_kv is not None:
            voltages.append(latest_voltage_kv[0])

        rewritten_parts: list[str] = []
        if substations:
            rewritten_parts.append(" ".join(substations))
        if voltages:
            rewritten_parts.append(" ".join(f"{kv}kV" for kv in voltages))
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
            substations=tuple(substations),
            voltage_levels_kv=tuple(voltages),
            equipment_mentions=tuple(equipment),
            entity_spans=tuple(all_spans),
            coref_links=tuple(coref_links),
            switching_tokens=tokens,
            is_empty_intent=is_empty_intent,
            warnings=tuple(warnings),
        )
