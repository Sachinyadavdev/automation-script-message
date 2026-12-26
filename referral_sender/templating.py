"""Safe personalized message templating with fallback and missing-key validation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .safety import sanitize_message_text

KEY_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
UNRESOLVED_RE = re.compile(r"\{\{[^{}]+\}\}|\{[A-Za-z_][A-Za-z0-9_]*(?:\|[^{}]*)?\}")
TITLE_PREFIX_RE = re.compile(
    r"^(?:(?:mr|mrs|ms|miss|dr|prof|er|engr|adv|ca|cs|cma|capt|col|maj|sir|md|shri|smt|sri)(?:\.\s*|\s+))+",
    re.IGNORECASE,
)


def compute_greeting_name(first_name: str, full_name: str = "") -> str:
    """Clean a LinkedIn first name for friendly greetings.

    Handles common export quirks like 'Er.Rahul', 'Adv. Amit', 'A. Sanjana',
    'KULDEEP KUMAR', and 'HEMADRI' while leaving normal names intact.
    """
    raw = (first_name or full_name or "").strip()
    if not raw:
        return ""

    # Strip leading honorific/professional prefixes such as Er., Dr., Adv., CA
    cleaned = TITLE_PREFIX_RE.sub("", raw).strip()
    if not cleaned:
        cleaned = raw

    # Replace dots stuck between initials/names (e.g. 'A. Sanjana' -> 'Sanjana')
    tokens = [t.strip(".,;:|()-_/") for t in re.split(r"[\s]+", cleaned)]
    tokens = [t for t in tokens if t]
    chosen = ""
    for tok in tokens:
        if len(tok) > 1:
            chosen = tok
            break
    if not chosen and tokens:
        chosen = tokens[0]

    # Fix ALL-CAPS or all-lowercase single words (preserve intentional camel/mixed case like McDonald)
    if chosen and (chosen.isupper() or chosen.islower()):
        chosen = chosen.capitalize()
    return chosen


@dataclass
class RenderResult:
    text: str
    missing_keys: list[str] = field(default_factory=list)
    used_keys: list[str] = field(default_factory=list)
    source: str = "template"

    @property
    def is_valid(self) -> bool:
        return bool(self.text.strip()) and not self.missing_keys


def normalize_key(name: str) -> str:
    """Normalize a column header or placeholder into snake_case."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name.strip().lower()).strip("_")
    return cleaned or "field"


def _find_matching_brace(text: str, open_idx: int) -> int:
    """Find the closing '}' matching the '{' at open_idx, respecting nesting."""
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _render_inner(template: str, context: dict[str, str], missing: list[str], used: list[str]) -> str:
    output: list[str] = []
    i = 0
    n = len(template)

    while i < n:
        ch = template[i]
        if ch == "{":
            # Double-brace Jinja-style placeholder: {{key}} or {{ key | default }}
            is_double = i + 1 < n and template[i + 1] == "{"
            if is_double:
                end_double = template.find("}}", i + 2)
                if end_double != -1:
                    expr = template[i + 2 : end_double].strip()
                    output.append(_evaluate_expression(expr, context, missing, used))
                    i = end_double + 2
                    continue

            close_idx = _find_matching_brace(template, i)
            if close_idx != -1:
                expr = template[i + 1 : close_idx]
                head = expr.split("|", 1)[0].strip()
                if KEY_NAME_RE.match(head):
                    output.append(_evaluate_expression(expr, context, missing, used))
                    i = close_idx + 1
                    continue

        output.append(ch)
        i += 1

    return "".join(output)


def _evaluate_expression(expr: str, context: dict[str, str], missing: list[str], used: list[str]) -> str:
    if "|" in expr:
        raw_key, fallback = expr.split("|", 1)
    else:
        raw_key, fallback = expr, None

    key = normalize_key(raw_key)
    value = str(context.get(key, "")).strip()

    if value:
        if key not in used:
            used.append(key)
        return value

    if fallback is not None:
        return _render_inner(fallback, context, missing, used)

    if key not in missing:
        missing.append(key)
    return "{" + key + "}"


def render_template(template: str, context: dict[str, Any], source: str = "template") -> RenderResult:
    """Render a personalized message template against contact fields."""
    normalized_ctx: dict[str, str] = {}
    for k, v in context.items():
        if v is None:
            continue
        normalized_ctx[normalize_key(str(k))] = str(v).strip()

    missing: list[str] = []
    used: list[str] = []
    rendered = _render_inner(template or "", normalized_ctx, missing, used)
    rendered = sanitize_message_text(rendered)

    return RenderResult(text=rendered, missing_keys=missing, used_keys=used, source=source)


def extract_placeholders(template: str) -> list[str]:
    """Return sorted unique placeholder keys referenced by a template."""
    found: list[str] = []

    def _scan(text: str) -> None:
        i = 0
        n = len(text)
        while i < n:
            if text[i] == "{":
                if i + 1 < n and text[i + 1] == "{":
                    end_double = text.find("}}", i + 2)
                    if end_double != -1:
                        expr = text[i + 2 : end_double].strip()
                        _record_expr(expr)
                        i = end_double + 2
                        continue
                close_idx = _find_matching_brace(text, i)
                if close_idx != -1:
                    expr = text[i + 1 : close_idx]
                    head = expr.split("|", 1)[0].strip()
                    if KEY_NAME_RE.match(head):
                        _record_expr(expr)
                        i = close_idx + 1
                        continue
            i += 1

    def _record_expr(expr: str) -> None:
        raw_key, *rest = expr.split("|", 1)
        head = raw_key.strip()
        if KEY_NAME_RE.match(head):
            key = normalize_key(head)
            if key not in found:
                found.append(key)
        if rest:
            _scan(rest[0])

    _scan(template or "")
    return found


def build_contact_context(contact: dict[str, Any]) -> dict[str, str]:
    """Build a flat placeholder context dictionary from a database contact row."""
    extra_raw = contact.get("extra_json") or "{}"
    if isinstance(extra_raw, str):
        try:
            extra = json.loads(extra_raw)
        except json.JSONDecodeError:
            extra = {}
    elif isinstance(extra_raw, dict):
        extra = extra_raw
    else:
        extra = {}

    context: dict[str, str] = {}
    for key, val in extra.items():
        if val is not None:
            context[normalize_key(str(key))] = str(val).strip()

    first_name = str(contact.get("first_name") or "").strip()
    last_name = str(contact.get("last_name") or "").strip()
    full_name = str(contact.get("full_name") or f"{first_name} {last_name}".strip()).strip()
    if not first_name and full_name:
        first_name = full_name.split()[0]

    target_role = str(contact.get("target_role") or "").strip()
    position = str(contact.get("position") or "").strip()

    canonical = {
        "first_name": first_name,
        "greeting_name": compute_greeting_name(first_name, full_name),
        "last_name": last_name,
        "full_name": full_name,
        "name": full_name,
        "company": str(contact.get("company") or "").strip(),
        "position": position,
        "title": position,
        "target_role": target_role,
        "role": target_role or position,
        "job_link": str(contact.get("job_link") or "").strip(),
        "job_url": str(contact.get("job_link") or "").strip(),
        "email": str(contact.get("email") or "").strip(),
        "connected_on": str(contact.get("connected_on") or "").strip(),
        "custom_note": str(contact.get("custom_note") or "").strip(),
        "profile_url": str(contact.get("profile_url") or "").strip(),
    }
    for k, v in canonical.items():
        if v:
            context[k] = v

    return context


def resolve_message_for_contact(
    contact: dict[str, Any],
    template: str,
    prefer_custom_message: bool = True,
    extra_context: dict[str, Any] | None = None,
) -> RenderResult:
    """Resolve the personalized message for a contact.

    If `prefer_custom_message` is True and the contact has a non-empty `custom_message`,
    that message is rendered (allowing placeholders inside custom messages too).
    Otherwise the shared `template` is rendered.
    """
    context = build_contact_context(contact)
    if extra_context:
        for k, v in extra_context.items():
            if v is not None and str(v).strip():
                context[normalize_key(str(k))] = str(v).strip()
    custom_message = str(contact.get("custom_message") or "").strip()

    if prefer_custom_message and custom_message:
        return render_template(custom_message, context, source="custom_message")

    return render_template(template, context, source="template")


def has_unresolved_placeholders(text: str) -> list[str]:
    """Detect any remaining unresolved placeholders like {company} or {{role}}."""
    return UNRESOLVED_RE.findall(text or "")
