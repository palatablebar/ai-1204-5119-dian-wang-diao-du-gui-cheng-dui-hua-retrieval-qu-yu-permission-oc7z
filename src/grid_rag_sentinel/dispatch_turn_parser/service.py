"""Public service facade for M1 dispatch_turn_parser."""

from __future__ import annotations

from typing import Any, Sequence

from .contracts import (
    DialogueTurn,
    NormalizedTextMap,
    ParseTurnRequest,
    ResolvedDispatchQuery,
)
from .turn_resolver import (
    DispatchTurnResolver,
    build_normalized_text_map,
    extract_domain_tokens,
)


class DispatchTurnParserService:
    """Facade exposing multi-turn coreference resolution and offset-safe tokenization."""

    def __init__(self) -> None:
        self._resolver = DispatchTurnResolver()

    def parse_turns(
        self, session_id: str, raw_turns: Sequence[str]
    ) -> ResolvedDispatchQuery:
        """Resolve a sequence of raw dispatcher utterances into a structured query."""
        req = ParseTurnRequest.from_raw_turns(session_id=session_id, raw_turns=list(raw_turns))
        return self._resolver.resolve_request(req)

    def parse_request(self, request: ParseTurnRequest) -> ResolvedDispatchQuery:
        """Resolve a typed ParseTurnRequest."""
        return self._resolver.resolve_request(request)

    def parse_payload(self, payload: dict[str, Any]) -> ResolvedDispatchQuery:
        """Parse an HTTP/CLI JSON payload containing session_id and turns."""
        session_id = str(payload.get("session_id") or "DISP-ANON")
        raw_turns = payload.get("turns")
        if isinstance(raw_turns, str):
            turn_list = [raw_turns]
        elif isinstance(raw_turns, list):
            turn_list = [
                item.get("raw_text", "") if isinstance(item, dict) else str(item)
                for item in raw_turns
            ]
        else:
            turn_list = []
        turns = tuple(
            DialogueTurn(turn_index=idx, speaker="dispatcher", raw_text=text)
            for idx, text in enumerate(turn_list)
        )
        return self._resolver.resolve_request(ParseTurnRequest(session_id=session_id, turns=turns))

    def verify_entity_offsets(
        self, request: ParseTurnRequest, resolved: ResolvedDispatchQuery
    ) -> bool:
        """Verify that every recorded entity span slices back verbatim to its raw turn."""
        turns_by_idx = {turn.turn_index: turn.raw_text for turn in request.turns}
        for span in resolved.entity_spans:
            raw = turns_by_idx.get(span.turn_index)
            if raw is None:
                return False
            if raw[span.char_start : span.char_end] != span.raw_slice:
                return False
        for link in resolved.coref_links:
            if resolved.raw_latest_turn[link.pronoun_char_start : link.pronoun_char_end] != link.pronoun:
                return False
        return True

    def normalize_with_offsets(self, raw_text: str) -> NormalizedTextMap:
        """Normalize raw text while retaining exact character-index mappings."""
        return build_normalized_text_map(raw_text)

    def tokenize_query(self, text: str) -> tuple[str, ...]:
        """Extract power-grid domain tokens for downstream lexical and vector retrieval."""
        return extract_domain_tokens(text)
