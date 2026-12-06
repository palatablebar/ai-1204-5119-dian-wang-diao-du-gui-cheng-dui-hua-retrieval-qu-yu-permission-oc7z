"""Verbatim character-span restoration checker and traceable dispatch answer synthesizer."""

from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from grid_rag_sentinel.dispatch_turn_parser.contracts import ResolvedDispatchQuery
from grid_rag_sentinel.revoked_clause_drop.contracts import (
    LifecycleFilterResult,
    ValidClauseCandidate,
)

from .contracts import (
    EvidenceSpanCheckError,
    GroundedComplianceAnswer,
    VerifiedEvidenceSentence,
)

SPAN_SPLIT_RE = re.compile(r"[^。；！？\n]+[。；！？]?")
SUBCLAUSE_SPLIT_RE = re.compile(r"[^，,。；！？\n]+[，,。；！？]?")


def extract_verbatim_spans(raw_text: str, min_span_chars: int = 8) -> list[tuple[int, int, str]]:
    """Slice raw protocol text into sentence/sub-clause spans preserving exact raw offsets."""
    spans: list[tuple[int, int, str]] = []
    for match in SPAN_SPLIT_RE.finditer(raw_text):
        seg = match.group(0)
        left_trim = len(seg) - len(seg.lstrip())
        right_trim = len(seg) - len(seg.rstrip())
        start = match.start() + left_trim
        end = match.end() - right_trim
        if end - start >= min_span_chars:
            spans.append((start, end, raw_text[start:end]))

    if len(spans) <= 1 and len(raw_text) > 48:
        sub_spans: list[tuple[int, int, str]] = []
        for match in SUBCLAUSE_SPLIT_RE.finditer(raw_text):
            seg = match.group(0)
            left_trim = len(seg) - len(seg.lstrip())
            right_trim = len(seg) - len(seg.rstrip())
            start = match.start() + left_trim
            end = match.end() - right_trim
            if end - start >= min_span_chars:
                sub_spans.append((start, end, raw_text[start:end]))
        if sub_spans:
            return sub_spans

    if not spans and raw_text.strip():
        stripped = raw_text.strip()
        idx = raw_text.find(stripped)
        spans.append((idx, idx + len(stripped), raw_text[idx : idx + len(stripped)]))
    return spans


def verify_span_against_raw(
    raw_text: str, char_start: int, char_end: int, quoted_text: str
) -> bool:
    """Confirm that [char_start, char_end) slices raw_text verbatim to quoted_text."""
    if char_start < 0 or char_end <= char_start or char_end > len(raw_text):
        return False
    return raw_text[char_start:char_end] == quoted_text


def _score_span_relevance(span_text: str, query_tokens: Sequence[str]) -> tuple[int, tuple[str, ...]]:
    norm_span = unicodedata.normalize("NFKC", span_text).lower()
    matched = tuple(sorted({tok for tok in query_tokens if tok and tok in norm_span}))
    return len(matched), matched


class EvidenceSpanVerifier:
    """Synthesizes grounded dispatch answers and forces refusal when valid evidence is absent."""

    def __init__(
        self,
        min_span_chars: int = 8,
        max_sentences: int = 4,
        require_exact_substring: bool = True,
        refuse_when_empty: bool = True,
    ) -> None:
        self.min_span_chars = max(1, int(min_span_chars))
        self.max_sentences = max(1, int(max_sentences))
        self.require_exact_substring = bool(require_exact_substring)
        self.refuse_when_empty = bool(refuse_when_empty)

    def _refusal_code_for(
        self, query: ResolvedDispatchQuery, lifecycle: LifecycleFilterResult
    ) -> str:
        if query.is_empty_intent:
            return "REFUSED_EMPTY_QUERY"
        status = lifecycle.status
        if status == "INVALID_OPERATION_TIME":
            return "REFUSED_INVALID_OPERATION_TIME"
        if status == "ALL_HITS_REVOKED_OR_INACTIVE":
            return "REFUSED_ALL_CLAUSES_REVOKED_OR_INACTIVE"
        if status == "UPSTREAM_AUTHORIZED_SET_EMPTY":
            return "REFUSED_AUTHORIZED_SET_EMPTY"
        if status == "UPSTREAM_NO_RELEVANT_AUTHORIZED_MATCH":
            return "REFUSED_NO_AUTHORIZED_MATCH"
        return "REFUSED_NO_VALID_EVIDENCE"

    def _build_refusal(
        self,
        query: ResolvedDispatchQuery,
        lifecycle: LifecycleFilterResult,
        reason_code: str,
    ) -> GroundedComplianceAnswer:
        reason_descriptions = {
            "REFUSED_EMPTY_QUERY": "当前问询缺少有效变电站或倒闸操作信息，已拒答。",
            "REFUSED_AUTHORIZED_SET_EMPTY": "当前调度员所属区域及权限层级无可用授权规程条款，严禁跨区引用，已强制拒答。",
            "REFUSED_NO_AUTHORIZED_MATCH": "在当前调度员授权区域内未检索到匹配的有效规程依据，已拒答并禁止跨区回退。",
            "REFUSED_ALL_CLAUSES_REVOKED_OR_INACTIVE": "命中的候选规程在当前操作时点均已废止、过期或尚未生效，已阻断过期倒闸步骤并强制拒答。",
            "REFUSED_INVALID_OPERATION_TIME": "查询操作时点格式无效，无法核验规程生效状态，已按安全策略拒答。",
            "REFUSED_SPAN_VERIFICATION_FAILED": "候选条文未通过原文字符跨度还原校验，已强制拒答。",
        }
        base_msg = reason_descriptions.get(
            reason_code, "未检索到合法有效的现行调度规程依据，已强制拒答。"
        )
        if lifecycle.blocked_obsolete_alerts:
            alert_block = "；".join(lifecycle.blocked_obsolete_alerts[:3])
            answer_text = f"【拒答｜{reason_code}】{base_msg} 拦截记录：{alert_block}"
        else:
            answer_text = f"【拒答｜{reason_code}】{base_msg}"
        return GroundedComplianceAnswer(
            session_id=query.session_id,
            edition=lifecycle.edition,
            config_hash=lifecycle.config_hash,
            operation_at=lifecycle.operation_at,
            decision_status="REFUSED",
            refusal_reason=reason_code,
            answer_text=answer_text,
            sentences=(),
            all_spans_verbatim_verified=True,
            cited_clause_ids=(),
            cited_revision_ids=(),
            obsolete_interception_notices=lifecycle.blocked_obsolete_alerts,
        )

    def _select_candidate_spans(
        self,
        candidate: ValidClauseCandidate,
        query_tokens: Sequence[str],
        quota: int,
    ) -> list[tuple[int, int, str, tuple[str, ...]]]:
        raw = candidate.revision.raw_text
        spans = extract_verbatim_spans(raw, min_span_chars=self.min_span_chars)
        scored = []
        for start, end, text in spans:
            overlap_count, matched = _score_span_relevance(text, query_tokens)
            scored.append((overlap_count, -start, start, end, text, matched))
        scored.sort(key=lambda item: (-item[0], item[2]))
        chosen = sorted(scored[:quota], key=lambda item: item[2])
        return [(s, e, t, m) for _, _, s, e, t, m in chosen]

    def synthesize_and_verify(
        self,
        query: ResolvedDispatchQuery,
        lifecycle: LifecycleFilterResult,
    ) -> GroundedComplianceAnswer:
        """Synthesize a sentence-grounded response or mandatory refusal if no valid evidence exists."""
        if query.is_empty_intent or not lifecycle.has_valid_candidates:
            reason_code = self._refusal_code_for(query, lifecycle)
            return self._build_refusal(query, lifecycle, reason_code)

        sentences: list[VerifiedEvidenceSentence] = []
        cited_clauses: list[str] = []
        cited_revisions: list[str] = []

        for cand in lifecycle.valid_candidates:
            remaining = self.max_sentences - len(sentences)
            if remaining <= 0:
                break
            quota = min(2, remaining)
            picked = self._select_candidate_spans(cand, query.switching_tokens, quota=quota)
            for char_start, char_end, quoted_text, matched in picked:
                verified = verify_span_against_raw(
                    cand.revision.raw_text, char_start, char_end, quoted_text
                )
                if self.require_exact_substring and not verified:
                    continue
                sent_idx = len(sentences) + 1
                citation_tag = (
                    f"[{cand.revision.protocol_code}｜{cand.revision.clause_id}/{cand.revision.revision_id}"
                    f"@{char_start}:{char_end}]"
                )
                rendered = f"{sent_idx}. 依据{citation_tag}：{quoted_text}"
                sentences.append(
                    VerifiedEvidenceSentence(
                        sentence_index=sent_idx,
                        clause_id=cand.revision.clause_id,
                        revision_id=cand.revision.revision_id,
                        protocol_code=cand.revision.protocol_code,
                        region_code=cand.revision.region_code,
                        clearance_tier=cand.revision.clearance_tier,
                        char_start=char_start,
                        char_end=char_end,
                        quoted_text=quoted_text,
                        rendered_sentence=rendered,
                        exact_match_verified=verified,
                        matched_terms=matched,
                    )
                )
                if cand.revision.clause_id not in cited_clauses:
                    cited_clauses.append(cand.revision.clause_id)
                rev_tag = f"{cand.revision.clause_id}/{cand.revision.revision_id}"
                if rev_tag not in cited_revisions:
                    cited_revisions.append(rev_tag)

        if not sentences:
            return self._build_refusal(query, lifecycle, "REFUSED_SPAN_VERIFICATION_FAILED")

        all_ok = all(item.exact_match_verified for item in sentences)
        lines = [item.rendered_sentence for item in sentences]
        if lifecycle.blocked_obsolete_alerts:
            lines.append("【废止拦截提示】" + "；".join(lifecycle.blocked_obsolete_alerts[:3]))

        return GroundedComplianceAnswer(
            session_id=query.session_id,
            edition=lifecycle.edition,
            config_hash=lifecycle.config_hash,
            operation_at=lifecycle.operation_at,
            decision_status="ANSWERED_GROUNDED",
            refusal_reason=None,
            answer_text="\n".join(lines),
            sentences=tuple(sentences),
            all_spans_verbatim_verified=all_ok,
            cited_clause_ids=tuple(cited_clauses),
            cited_revision_ids=tuple(cited_revisions),
            obsolete_interception_notices=lifecycle.blocked_obsolete_alerts,
        )

    def assert_all_spans_verbatim(
        self,
        answer: GroundedComplianceAnswer,
        lifecycle: LifecycleFilterResult,
    ) -> bool:
        """Independently re-verify every sentence span against surviving active revisions."""
        rev_map = {
            (cand.revision.clause_id, cand.revision.revision_id): cand.revision
            for cand in lifecycle.valid_candidates
        }
        for sent in answer.sentences:
            rev = rev_map.get((sent.clause_id, sent.revision_id))
            if rev is None:
                raise EvidenceSpanCheckError(
                    f"Sentence {sent.sentence_index} cites non-active or unauthorized clause "
                    f"{sent.clause_id}/{sent.revision_id}"
                )
            if not verify_span_against_raw(rev.raw_text, sent.char_start, sent.char_end, sent.quoted_text):
                raise EvidenceSpanCheckError(
                    f"Sentence {sent.sentence_index} span [{sent.char_start}:{sent.char_end}] "
                    f"does not match raw_text of {sent.clause_id}/{sent.revision_id}"
                )
        return True
