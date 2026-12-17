#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 响应解析器。

负责解析和提取 LLM 返回的 JSON 内容。
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from src.core.models import REUSABLE_ANSWER_STATUSES
from src.interfaces.json_fields import (
    DuplicateJSONKeyError as _DuplicateJSONKeyError,
    NonFiniteJSONError as _NonFiniteJSONError,
    loads_strict_json,
    reject_duplicate_json_keys as reject_duplicate_json_keys,
)
from src.interfaces.visible_answer_json import (
    FINAL_PRIVATE_FIELDS as FINAL_PRIVATE_FIELDS,
    FINAL_PRIVATE_TAG_PATTERN as FINAL_PRIVATE_TAG_PATTERN,
    load_visible_answer_json as load_visible_answer_json,
)
from src.utils.logger import get_logger, log_caught_failure

logger = get_logger(__name__)


_OUTER_STANDARD_BODY_FIELDS = (
    "missing_fields",
    "coverage",
    "evidence",
    "metrics",
    "items",
    "watch_triggers",
    "counterevidence",
    "information_as_of",
    "period_start",
    "period_end",
    "basis",
    "trend",
    "confidence",
)
_UUID_TAIL_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _damerau_levenshtein_at_most_two(left: str, right: str) -> bool:
    """Return True iff optimal string alignment distance between left and right is <= 2."""
    n, m = len(left), len(right)
    if abs(n - m) > 2:
        return False
    prev2: list[int] | None = None
    prev = list(range(m + 1))
    for i in range(1, n + 1):
        curr = [i] + [0] * m
        row_min = i
        for j in range(1, m + 1):
            cost = 0 if left[i - 1] == right[j - 1] else 1
            best = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            if (
                i > 1
                and j > 1
                and prev2 is not None
                and left[i - 1] == right[j - 2]
                and left[i - 2] == right[j - 1]
            ):
                best = min(best, prev2[j - 2] + 1)
            curr[j] = best
            if best < row_min:
                row_min = best
        if row_min > 2:
            return False
        prev2 = prev
        prev = curr
    return prev[m] <= 2


def _normalize_bound_entity_id(actual: Any, expected: str) -> Optional[str]:
    """Normalize omitted or 1-2 char UUID-tail typo entity_id in single-entity context.

    Rejects non-UUID IDs with any mismatch, prefix mismatches, foreign entities,
    and non-string scalar types.
    """
    if actual is None:
        return expected
    if not isinstance(actual, str):
        return None
    stripped = actual.strip()
    if not stripped or stripped == expected:
        return expected
    match = _UUID_TAIL_RE.search(expected)
    if match is None:
        return None
    prefix = expected[: match.start()]
    expected_uuid = match.group(0)
    if not stripped.startswith(prefix):
        return None
    actual_tail = stripped[len(prefix) :]
    if _damerau_levenshtein_at_most_two(actual_tail, expected_uuid):
        return expected
    return None


@dataclass(frozen=True, slots=True)
class _PackDiagnosticCollector:
    """Local mutable diagnostic collector replacing ambient ContextVar state."""

    items: List[Dict[str, Any]]
    prefix: str = ""
    question_id: Optional[str] = None

    def record(self, code: str, pointer: str = "") -> None:
        """Bounded codes/JSON pointers only: never retain values or exception text."""
        entry: Dict[str, Any] = {"code": code, "pointer": self.prefix + pointer}
        if self.question_id is not None:
            entry["question_id"] = self.question_id
        if len(self.items) < 64 and entry not in self.items:
            self.items.append(entry)

    def scoped(self, *, prefix: str, question_id: str) -> "_PackDiagnosticCollector":
        return _PackDiagnosticCollector(self.items, prefix=prefix, question_id=question_id)


def _record_parse_diagnostic(
    diagnostics: Optional[_PackDiagnosticCollector], code: str, pointer: str = ""
) -> None:
    if diagnostics is not None:
        diagnostics.record(code, pointer)


def _nested_answer_conflicts_with_outer(
    description: str, outer: Dict[str, Any], expected_question_id: Optional[str]
) -> bool:
    """Reject conflicting answer layers while preserving consistent S02 payloads."""
    candidate_text = description.strip()
    if not (candidate_text.startswith("{") and candidate_text.endswith("}")):
        return False
    try:
        candidate = loads_strict_json(candidate_text, allow_identical_duplicates=True)
    except (_DuplicateJSONKeyError, _NonFiniteJSONError):
        return True
    except json.JSONDecodeError:
        return False
    if not isinstance(candidate, dict):
        return False

    has_identity = bool({"id", "question_id"}.intersection(candidate))
    if not has_identity or not ({"status", "score"}.intersection(candidate)):
        return False

    if "status" in candidate and candidate["status"] != outer.get("status", "scored"):
        return True
    if "score" in candidate:
        outer_score = outer.get("score")
        if type(candidate["score"]) is not type(outer_score) or candidate["score"] != outer_score:
            return True

    nested_ids = [candidate[key] for key in ("id", "question_id") if key in candidate]
    if any(not isinstance(value, str) or not value.strip() for value in nested_ids):
        return True
    if len(set(nested_ids)) > 1:
        return True
    outer_question_id = outer.get("question_id") or expected_question_id
    return bool(nested_ids and outer_question_id is not None and nested_ids[0] != outer_question_id)


def _iter_top_level_json_objects(content: str):
    """Yield balanced outer JSON objects without treating nested metadata as answers."""
    start = None
    depth = 0
    in_string = False
    escaped = False

    for index, character in enumerate(content):
        if start is None:
            if character == "{":
                start = index
                depth = 1
                in_string = False
                escaped = False
            continue

        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue

        if character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                yield content[start : index + 1]
                start = None


@dataclass(frozen=True)
class ParsedLLMAnswer:
    """经过严格校验的模型回答；非打分状态的score始终为空。"""

    score: Optional[int]
    description: str
    status: str
    question_id: Optional[str] = None
    entity_id: Optional[str] = None
    company_name: Optional[str] = None
    information_as_of: Optional[str] = None


@dataclass(frozen=True)
class ParsedQuestionPack:
    """Independent immutable members of one structurally valid HTTP answer pack.

    Missing/invalid IDs are diagnostics, never synthetic answers or retry orders.
    The parser does not attest dispatch, search, cost, or an import ACK.
    """

    answers: Tuple[ParsedLLMAnswer, ...]
    missing_question_ids: Tuple[str, ...]
    invalid_question_ids: Tuple[str, ...]


def information_date(value: Any) -> Optional[str]:
    """Accept only a real YYYY-MM-DD date; anything else becomes null (never guessed).

    A malformed claim is dropped to null with a warning — the answer itself is
    not discarded, and no date is ever fabricated (freshness contract: unknown
    stays unknown).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        logger.warning("information_as_of 必须是字符串")
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
        logger.warning("information_as_of 不是 YYYY-MM-DD 格式，按未知处理")
        return None
    try:
        date.fromisoformat(candidate)
    except ValueError as source_error:
        log_caught_failure(logger, source_error, 30, "information_as_of 不是真实日期，按未知处理")
        return None
    return candidate


class LLMResponseParser:
    """LLM 响应解析器类。"""

    def parse_response(self, content: str) -> Optional[Tuple[Optional[int], str]]:
        """解析 LLM 响应内容。

        Args:
            content: LLM 响应的原始字符串内容

        Returns:
            (评分, 描述) 元组，如果解析失败则返回 None
        """
        result = self.parse_structured_response(content)
        if result is None:
            return None
        return result.score, result.description

    def parse_question_pack_response_with_diagnostics(
        self,
        content: str,
        expected_question_ids: Tuple[str, ...],
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        *,
        standard_answer_objects: bool = False,
    ) -> Tuple[Optional[ParsedQuestionPack], dict]:
        """Observe the same parser once, without exposing response values."""
        collector = _PackDiagnosticCollector(items=[])
        parsed = self._parse_question_pack_response(
            content,
            expected_question_ids,
            expected_entity_id,
            expected_company_name,
            standard_answer_objects=standard_answer_objects,
            diagnostics=collector,
        )
        return parsed, {
            "schema_version": "1.0.0",
            "status": (
                "rejected"
                if parsed is None
                else (
                    "partial"
                    if parsed.missing_question_ids or parsed.invalid_question_ids
                    else "complete"
                )
            ),
            "rejections": collector.items,
        }

    def parse_question_pack_response(
        self,
        content: str,
        expected_question_ids: Tuple[str, ...],
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        *,
        standard_answer_objects: bool = False,
    ) -> Optional[ParsedQuestionPack]:
        """Parse an exact JSON ``{"answers": [...]}`` root, bounded to 1 MiB.

        Expected IDs must be an ordered list/tuple of 1..30 unique stable IDs;
        invalid caller inputs raise ValueError. Root ambiguity, extra/duplicate
        IDs, or another company's answer reject the entire pack (None). A known
        member that fails the existing single-answer rules remains invalid;
        valid members and missing IDs are returned in expected order. In
        particular, a partial known HTTP response never fills a missing score.

        Unlike the legacy single-answer vendor-preamble extraction, the pack
        root must contain JSON only. Each member is then checked by the same
        public strict single-answer parser, preserving its existing semantics.
        """
        return self._parse_question_pack_response(
            content,
            expected_question_ids,
            expected_entity_id,
            expected_company_name,
            standard_answer_objects=standard_answer_objects,
            diagnostics=None,
        )

    def _parse_question_pack_response(
        self,
        content: str,
        expected_question_ids: Tuple[str, ...],
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        *,
        standard_answer_objects: bool = False,
        diagnostics: Optional[_PackDiagnosticCollector] = None,
    ) -> Optional[ParsedQuestionPack]:
        if (
            not isinstance(expected_question_ids, (list, tuple))
            or len(expected_question_ids) < 1
            or any(
                not isinstance(qid, str)
                or not 1 <= len(qid) <= 160
                or re.fullmatch(r"[A-Z0-9_]+", qid) is None
                for qid in expected_question_ids
            )
            or len(set(expected_question_ids)) != len(expected_question_ids)
        ):
            raise ValueError("expected_question_ids must be 1..30 unique stable ordered IDs")
        if type(standard_answer_objects) is not bool:
            raise ValueError("standard_answer_objects must be an explicit bool")
        expected = tuple(expected_question_ids)
        if not isinstance(content, str) or len(content) > 1024 * 1024:
            _record_parse_diagnostic(diagnostics, "pack_content_type_or_size")
            return None
        try:
            if len(content.encode("utf-8")) > 1024 * 1024:
                _record_parse_diagnostic(diagnostics, "pack_content_size")
                return None

            root = load_visible_answer_json(content)
        except _DuplicateJSONKeyError:
            _record_parse_diagnostic(diagnostics, "duplicate_json_key")
            return None
        except (ValueError, RecursionError, UnicodeEncodeError):
            _record_parse_diagnostic(diagnostics, "invalid_json")
            return None
        if not isinstance(root, dict):
            _record_parse_diagnostic(diagnostics, "pack_root_type")
            return None
        if "answers" not in root:
            _record_parse_diagnostic(diagnostics, "pack_root_fields")
            return None
        if not isinstance(root["answers"], list):
            _record_parse_diagnostic(diagnostics, "pack_answers_type", "/answers")
            return None
        if len(root["answers"]) > len(expected):
            _record_parse_diagnostic(diagnostics, "pack_member_count", "/answers")
            return None

        for field, expected_value in (
            ("entity_id", expected_entity_id),
            ("company_name", expected_company_name),
        ):
            if field in root and expected_value is not None:
                if field == "entity_id":
                    if _normalize_bound_entity_id(root[field], expected_value) is None:
                        _record_parse_diagnostic(diagnostics, "foreign_" + field, "/" + field)
                        return None
                elif root[field] != expected_value:
                    _record_parse_diagnostic(diagnostics, "foreign_" + field, "/" + field)
                    return None
        for field in ("score", "status", "question_id", "id"):
            if field not in root:
                continue
            inner_key = "question_id" if field == "id" else field
            if (
                len(root["answers"]) != 1
                or not isinstance(root["answers"][0], dict)
                or inner_key not in root["answers"][0]
                or type(root[field]) is not type(root["answers"][0][inner_key])
                or root[field] != root["answers"][0][inner_key]
            ):
                _record_parse_diagnostic(diagnostics, "conflicting_wrapper_field", "/" + field)
                return None
        if "declared_question_ids" in root and (
            not isinstance(root["declared_question_ids"], list)
            or any(
                not isinstance(qid, str) or qid not in expected
                for qid in root["declared_question_ids"]
            )
        ):
            _record_parse_diagnostic(diagnostics, "pack_declaration_invalid")
            return None
        members = {}
        for index, member in enumerate(root["answers"]):
            pointer = "/answers/" + str(index)
            if not isinstance(member, dict):
                _record_parse_diagnostic(diagnostics, "pack_member_type", pointer)
                return None
            qid = member.get("question_id")
            if not isinstance(qid, str) or qid not in expected or qid in members:
                _record_parse_diagnostic(
                    diagnostics,
                    (
                        "duplicate_question_id"
                        if isinstance(qid, str) and qid in members
                        else "unexpected_question_id"
                    ),
                    pointer + "/question_id",
                )
                return None
            # In a single-entity request, normalize omitted or minor 1-2 char
            # UUID typos to expected_entity_id; reject clearly foreign issuers.
            if expected_entity_id is not None:
                if "entity_id" in member:
                    normalized_eid = _normalize_bound_entity_id(
                        member["entity_id"], expected_entity_id
                    )
                    if normalized_eid is None:
                        _record_parse_diagnostic(
                            diagnostics, "foreign_entity_id", pointer + "/entity_id"
                        )
                        return None
                    if member["entity_id"] != normalized_eid:
                        member = dict(member, entity_id=normalized_eid)
                else:
                    member = dict(member, entity_id=expected_entity_id)
            if expected_company_name is not None and "company_name" in member:
                name = member["company_name"]
                if not isinstance(name, str):
                    _record_parse_diagnostic(
                        diagnostics, "foreign_company_name", pointer + "/company_name"
                    )
                    return None
                if name.strip() != expected_company_name:
                    if expected_entity_id is not None:
                        # Immutable entity_id already verified; tolerate translated/alias
                        # company_name (e.g. "腾讯控股有限公司" vs "Tencent Holdings Limited").
                        member = dict(member, company_name=expected_company_name)
                    else:
                        _record_parse_diagnostic(
                            diagnostics, "foreign_company_name", pointer + "/company_name"
                        )
                        return None
            members[qid] = member

        # Without an explicit caller binding, an answer pack still cannot mix
        # two declared company identities. Invalid scalar types remain the
        # responsibility of the reused single-answer validator below.
        for field in ("entity_id", "company_name"):
            identities = {
                member[field].strip() if field == "company_name" else member[field]
                for member in members.values()
                if isinstance(member.get(field), str)
            }
            if len(identities) > 1:
                _record_parse_diagnostic(diagnostics, "mixed_identity", "/answers")
                return None

        answers = []
        missing = []
        invalid = []
        for qid in expected:
            if qid not in members:
                missing.append(qid)
                _record_parse_diagnostic(diagnostics, "missing_question", "/answers")
                continue
            member = members[qid]
            member_index = next(
                idx
                for idx, raw_member in enumerate(root["answers"])
                if isinstance(raw_member, dict) and raw_member.get("question_id") == qid
            )
            if standard_answer_objects and isinstance(member.get("description"), dict):
                merged_body = dict(member["description"])
                for body_field in _OUTER_STANDARD_BODY_FIELDS:
                    if body_field not in merged_body and body_field in member:
                        merged_body[body_field] = member[body_field]
                member = dict(member)
                member["description"] = json.dumps(
                    merged_body,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            member_diagnostics = (
                diagnostics.scoped(
                    prefix="/answers/" + str(member_index),
                    question_id=qid,
                )
                if diagnostics is not None
                else None
            )

            def _on_nonfinite(
                _value: str, _diag: Optional[_PackDiagnosticCollector] = member_diagnostics
            ) -> None:
                _record_parse_diagnostic(_diag, "nonfinite_json_number")

            standard_body = None
            if standard_answer_objects:
                try:
                    candidate = loads_strict_json(
                        member.get("description", ""),
                        reject_nonfinite=True,
                        allow_identical_duplicates=True,
                        nonfinite_error="nonfinite JSON number",
                        on_nonfinite=_on_nonfinite,
                    )
                except (TypeError, ValueError, RecursionError):
                    candidate = None
                if (
                    isinstance(candidate, dict)
                    and "question_id" in candidate
                    and "response_kind" in candidate
                ):
                    merged = False
                    for body_field in _OUTER_STANDARD_BODY_FIELDS:
                        if body_field not in candidate and body_field in member:
                            candidate[body_field] = member[body_field]
                            merged = True
                    if merged:
                        member = dict(
                            member,
                            description=json.dumps(
                                candidate,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            ),
                        )
                    if "information_as_of" in candidate:
                        standard_body = candidate
            # Reconcile outer/inner information_as_of when one side is None or omitted;
            # reject invalid date spellings or genuine two-sided conflicts.
            if standard_body is not None:
                inner_date = standard_body["information_as_of"]
                outer_present = "information_as_of" in member
                outer_date = member.get("information_as_of")
                if not outer_present or (outer_date is None and inner_date is not None):
                    member = dict(member, information_as_of=inner_date)
                elif inner_date is None and outer_date is not None:
                    if information_date(outer_date) == outer_date:
                        updated_body = dict(standard_body, information_as_of=outer_date)
                        member = dict(
                            member,
                            description=json.dumps(
                                updated_body,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            ),
                        )
                        standard_body = updated_body
            claimed_date = member.get("information_as_of")
            if standard_answer_objects and (
                (claimed_date is not None and information_date(claimed_date) != claimed_date)
                or (
                    standard_body is not None and claimed_date != standard_body["information_as_of"]
                )
            ):
                _record_parse_diagnostic(
                    member_diagnostics, "invalid_information_date", "/information_as_of"
                )
                answer = None
            else:
                answer = self._parse_structured_response(
                    json.dumps(member, ensure_ascii=False, allow_nan=False),
                    expected_question_id=qid,
                    expected_entity_id=expected_entity_id,
                    expected_company_name=expected_company_name,
                    strict_json_only=True,
                    diagnostics=member_diagnostics,
                )
            if answer is None:
                invalid.append(qid)
            else:
                answers.append(answer)
        return ParsedQuestionPack(tuple(answers), tuple(missing), tuple(invalid))

    def parse_structured_response(
        self,
        content: str,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        strict_json_only: bool = False,
    ) -> Optional[ParsedLLMAnswer]:
        """解析结构化答案；quick-scan要求完整外层JSON与精确实体绑定。

        strict_json_only 语义（Q02/Q03 联合批次）：真实厂商（如 MiniMax 搜索流）
        会在 JSON 前后输出分析文本。严格模式因此要求内容**恰好包含一个**完整
        顶层 JSON 对象，且必须通过全部身份/评分绑定校验；零个或多个对象一律
        fail-closed 拒绝。Q03 的硬化性质全部保留：重复键拒绝、嵌套/外层冲突
        拒绝、题义/实体/公司精确绑定。非严格路径保持既有首个有效对象兼容提取，
        并同样传递实体/公司绑定。
        """
        return self._parse_structured_response(
            content,
            expected_question_id=expected_question_id,
            expected_entity_id=expected_entity_id,
            expected_company_name=expected_company_name,
            strict_json_only=strict_json_only,
            diagnostics=None,
        )

    def _parse_structured_response(
        self,
        content: str,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        strict_json_only: bool = False,
        diagnostics: Optional[_PackDiagnosticCollector] = None,
    ) -> Optional[ParsedLLMAnswer]:
        try:
            result = self._try_parse_json_direct(
                content,
                expected_question_id,
                expected_entity_id,
                expected_company_name,
                diagnostics=diagnostics,
            )
        except _DuplicateJSONKeyError as source_error:
            log_caught_failure(logger, source_error, 30, "LLM返回的JSON包含重复字段；停止兼容提取")
            return None
        if result is not None:
            return result

        candidates = list(_iter_top_level_json_objects(content))
        if strict_json_only:
            if len(candidates) != 1:
                logger.warning(
                    "严格模式要求内容恰好包含一个完整外层JSON对象（发现 %d 个）",
                    len(candidates),
                )
                return None
            try:
                llm_response = loads_strict_json(candidates[0], allow_identical_duplicates=True)
            except _DuplicateJSONKeyError as source_error:
                log_caught_failure(
                    logger, source_error, 30, "严格提取候选包含重复JSON字段；拒绝回答"
                )
                return None
            except (json.JSONDecodeError, _NonFiniteJSONError):
                return None
            return self._validate_and_extract(
                llm_response,
                content,
                "严格提取",
                expected_question_id,
                expected_entity_id,
                expected_company_name,
                diagnostics=diagnostics,
            )

        logger.warning("无法直接解析JSON，尝试从文本中提取")
        return self._try_extract_json_with_regex(
            content,
            expected_question_id,
            expected_entity_id,
            expected_company_name,
            diagnostics=diagnostics,
        )

    def _try_parse_json_direct(
        self,
        content: str,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        diagnostics: Optional[_PackDiagnosticCollector] = None,
    ) -> Optional[ParsedLLMAnswer]:
        """尝试直接解析 JSON。"""
        try:
            llm_response = loads_strict_json(content, allow_identical_duplicates=True)
            return self._validate_and_extract(
                llm_response,
                content,
                "直接JSON",
                expected_question_id,
                expected_entity_id,
                expected_company_name,
                diagnostics=diagnostics,
            )
        except (json.JSONDecodeError, _NonFiniteJSONError):
            return None

    def _try_extract_json_with_regex(
        self,
        content: str,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        diagnostics: Optional[_PackDiagnosticCollector] = None,
    ) -> Optional[ParsedLLMAnswer]:
        """从普通文本提取完整外层 JSON 对象以保持旧CLI兼容。"""
        for json_str in _iter_top_level_json_objects(content):
            try:
                llm_response = loads_strict_json(json_str, allow_identical_duplicates=True)
            except _DuplicateJSONKeyError as source_error:
                log_caught_failure(
                    logger, source_error, 30, "提取候选包含重复JSON字段；停止兼容提取"
                )
                return None
            except (json.JSONDecodeError, _NonFiniteJSONError) as e:
                logger.debug("跳过无效JSON候选: %s", e)
                continue

            result = self._validate_and_extract(
                llm_response,
                content,
                "兼容提取",
                expected_question_id,
                expected_entity_id,
                expected_company_name,
                diagnostics=diagnostics,
            )
            if result is not None:
                return result
        return None

    def _validate_and_extract(
        self,
        data: Any,
        raw_content: str,
        method: str,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        diagnostics: Optional[_PackDiagnosticCollector] = None,
    ) -> Optional[ParsedLLMAnswer]:
        """验证 JSON 数据并提取评分和描述。"""
        if not isinstance(data, dict):
            _record_parse_diagnostic(diagnostics, "answer_type")
            return None

        # Normalize direct flat standard answer objects (no outer score/description wrapper)
        # or object-typed description fields carrying the full standard answer payload.
        if (
            "description" not in data
            and "score" in data
            and "question_id" in data
            and "response_kind" in data
            and isinstance(data.get("summary"), str)
            and data["summary"].strip()
        ):
            wrapped = dict(data)
            wrapped["description"] = json.dumps(
                data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
            data = wrapped
        elif isinstance(data.get("description"), dict) and (
            "question_id" in data["description"] and "response_kind" in data["description"]
        ):
            merged_body = dict(data["description"])
            for body_field in _OUTER_STANDARD_BODY_FIELDS:
                if body_field not in merged_body and body_field in data:
                    merged_body[body_field] = data[body_field]
            wrapped = dict(data)
            wrapped["description"] = json.dumps(
                merged_body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
            data = wrapped

        if "score" not in data or "description" not in data:
            logger.warning("LLM返回的JSON格式不符合要求: 缺失 score 或 description")
            _record_parse_diagnostic(
                diagnostics,
                "missing_required_field",
                "/score" if "score" not in data else "/description",
            )
            return None

        description = data.get("description")
        if not isinstance(description, str) or not description.strip():
            logger.warning("LLM返回的description必须是非空字符串")
            _record_parse_diagnostic(diagnostics, "invalid_description", "/description")
            return None
        if _nested_answer_conflicts_with_outer(description, data, expected_question_id):
            logger.warning("LLM返回的description与外层答案状态、评分或题目ID冲突")
            _record_parse_diagnostic(diagnostics, "nested_answer_conflict", "/description")
            return None

        status = data.get("status", "scored")
        score = data.get("score")
        if not isinstance(status, str) or status not in REUSABLE_ANSWER_STATUSES:
            logger.warning("LLM返回了无效的答案状态")
            _record_parse_diagnostic(diagnostics, "invalid_status", "/status")
            return None
        if status == "scored":
            if type(score) is not int or not 1 <= score <= 10:
                logger.warning("LLM返回的评分必须是1-10之间的严格整数")
                _record_parse_diagnostic(diagnostics, "invalid_score", "/score")
                return None
        elif score is not None:
            logger.warning("非打分状态的score必须为null")
            _record_parse_diagnostic(diagnostics, "non_scored_score_not_null", "/score")
            return None

        question_id = data.get("question_id")
        if status == "answered":
            try:
                body = load_visible_answer_json(description)
            except (ValueError, RecursionError):
                body = None
            if (
                not isinstance(question_id, str)
                or not question_id.strip()
                or not isinstance(body, dict)
                or body.get("response_kind") != "fact"
                or body.get("question_id") != question_id
                or body.get("status") != "answered"
                or "score" not in body
                or body["score"] is not None
            ):
                _record_parse_diagnostic(
                    diagnostics, "invalid_fact_answer_transport", "/description"
                )
                return None
        if expected_question_id is not None:
            if not isinstance(question_id, str) or question_id != expected_question_id:
                logger.warning("LLM返回的问题ID与当前待办ID不一致")
                _record_parse_diagnostic(diagnostics, "question_id_mismatch", "/question_id")
                return None
        elif question_id is not None and not isinstance(question_id, str):
            logger.warning("LLM返回的问题ID格式无效")
            _record_parse_diagnostic(diagnostics, "invalid_question_id", "/question_id")
            return None

        entity_id = data.get("entity_id")
        if expected_entity_id is not None:
            normalized_eid = _normalize_bound_entity_id(entity_id, expected_entity_id)
            if normalized_eid is None:
                logger.warning("LLM返回的实体ID与当前目标公司不一致")
                _record_parse_diagnostic(diagnostics, "entity_id_mismatch", "/entity_id")
                return None
            entity_id = normalized_eid
        elif entity_id is not None and not isinstance(entity_id, str):
            logger.warning("LLM返回的实体ID格式无效")
            _record_parse_diagnostic(diagnostics, "invalid_entity_id", "/entity_id")
            return None

        company_name = data.get("company_name")
        if expected_company_name is not None:
            if company_name is not None and not isinstance(company_name, str):
                logger.warning("LLM返回的公司名称格式无效")
                _record_parse_diagnostic(diagnostics, "company_name_mismatch", "/company_name")
                return None
            if not isinstance(company_name, str) or company_name.strip() != expected_company_name:
                if expected_entity_id is not None:
                    # Immutable entity_id already verified above; normalize omitted or
                    # translated/alias company_name rather than discarding a valid paid answer.
                    logger.info(
                        "实体ID已匹配，规范化LLM返回的公司名称别名 -> %s",
                        expected_company_name,
                    )
                    company_name = expected_company_name
                else:
                    logger.warning("LLM返回的公司名称与当前目标公司不一致")
                    _record_parse_diagnostic(diagnostics, "company_name_mismatch", "/company_name")
                    return None
        elif company_name is not None and not isinstance(company_name, str):
            logger.warning("LLM返回的公司名称格式无效")
            _record_parse_diagnostic(diagnostics, "invalid_company_name", "/company_name")
            return None

        if status == "scored":
            logger.info("成功解析LLM响应（%s），评分: %d/10", method, score)
        return ParsedLLMAnswer(
            score=score,
            description=description.strip(),
            status=status,
            question_id=question_id,
            entity_id=entity_id,
            company_name=company_name,
            information_as_of=information_date(data.get("information_as_of")),
        )


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.llm-response-parser-module/1.0.0"
MODULE_API_EXPORTS = frozenset(["reject_duplicate_json_keys"])
