# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Sensitive-span detector and masker (``~/dotfiles/docs/contracts/estate-spans.md``, v2).

Masking matches known values, not guesses (estate classification, 2026-12-08).
A span is a value in the known-value registry (``core.privacy.registry``) or a
backstop shape that is practically never wrong: a private-key block, a provider
token, a Luhn-valid card number. Nothing else is masked, and no candidate is
produced: a value that is neither is ordinary until it is registered.

Every pattern is linear. A detector never matches inside a mask token, so
masking is idempotent.
"""
from __future__ import annotations

import bisect
import hashlib
import hmac
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

Certainty = Literal["definite", "candidate"]

# Account numbers are ordinary (operator ruling 2026-12-08, "Which numbers"):
# "account" survives only in TOKEN_RE, so tokens stored before the ruling are
# still read (and --remask restores them).
KINDS: tuple[str, ...] = (
    "ssn", "identity", "tax-id", "card", "dob", "pin", "secret", "address", "health",
)
DEFINITE_KINDS: frozenset[str] = frozenset(
    {"ssn", "identity", "tax-id", "card", "dob", "pin", "secret"},
)
CANDIDATE_KINDS: frozenset[str] = frozenset({"address", "health"})

_TAIL = 4
# A tail shows only on a value with this many digits or more, so a short
# number is not mostly revealed.
_TAIL_MIN_DIGITS = 8

# Caller metadata that is stored on an artifact or its chunks, embedded into a
# context header, or shown as a title: masked like the content.
MASKED_METADATA_KEYS: frozenset[str] = frozenset({
    "title", "filename", "subject", "summary", "suggested_action", "description", "heading_path",
})

TOKEN_RE = re.compile(
    r"\[(ssn|identity|tax-id|account|card|dob|pin|secret|address|health)( ••••\d{4})?( s_[0-9a-f]{16})?\]",
)
# The review display of a candidate; never re-detected either.
_CANDIDATE_TOKEN_RE = re.compile(r"\[candidate (?:address|health)\]")


@dataclass(frozen=True)
class Span:
    kind: str
    start: int
    end: int
    certainty: Certainty

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "start": self.start, "end": self.end, "certainty": self.certainty}


@dataclass(frozen=True)
class MaskedSpan:
    """A span that was replaced: offsets are in the ORIGINAL text."""

    kind: str
    start: int
    end: int
    certainty: Certainty
    value: str
    last4: str
    span_id: str
    token: str


# ---------------------------------------------------------------------------
# Detection: registered values plus a near-certain backstop
# ---------------------------------------------------------------------------

# Digit groups joined by single separators (space, tab, dash, dot, slash, parentheses).
# The boundary is digits only: a registered value written against letters
# ("SSN123456789", "acct123456789012x") is still looked up.
# Possessive quantifiers: digits and separators are disjoint and each repeat starts
# with one separator, so a chain matches one way only and nothing backtracks.
_DIGIT_CHAIN = re.compile(r"(?<!\d)\d++(?:[ \t./()-]\d++)*+(?!\d)")  # noqa: DUO138 — possessive, linear
_DIGITS_MIN, _DIGITS_MAX = 6, 19
# A chain longer than this is checked in overlapping segments, keeping the work linear.
_CHAIN_SEGMENT = 256
# A secret is a run of these characters plus trailing "=" padding; "=", ":" and
# quotes end one, so "KEY=secret" yields "secret".
_TOKEN = re.compile(r"[A-Za-z0-9_+/.-]+=*")
_TOKEN_MIN = 8
_TOKEN_TRIM = ".-"
# A PIN is short enough to collide with years and amounts, so it is looked up
# only as a lone run of 4 to 8 digits within 24 characters of a PIN word.
_PIN_RUN = re.compile(r"(?<!\d)(?<!\d[ \t./()-])\d{4,8}(?!\d)(?![ \t./()-]\d)")
_PIN_WORD = re.compile(r"(?i)(?<![A-Za-z])(?:pin|pass ?code|security code|access code)(?![A-Za-z])")
_PIN_REACH = 24


_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z0-9 ]{0,40}-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z0-9 ]{0,40}-----")
# The base64 body after a BEGIN whose END is missing.
_PEM_BODY = re.compile(r"(?:\r?\n[A-Za-z0-9+/=:\- ]{1,200})*")
_PROVIDER_TOKEN = re.compile(
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"
    r"|\bsk-(?:ant-)?[A-Za-z0-9._-]{16,}\b|\bxai-[A-Za-z0-9]{16,}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
)
_CARD_MIN, _CARD_MAX = 13, 19
_LUHN_FOLD = 9

# Which source a raw span came from.
_REGISTRY, _BACKSTOP = 0, 1


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > _LUHN_FOLD:
                d -= _LUHN_FOLD
        total += d
    return total % 10 == 0


def yields_whole_token(value: str) -> bool:
    """Whether the detector's tokenizer can produce ``value`` whole, so a
    registered secret can match at all."""
    return len(value) >= _TOKEN_MIN and _TOKEN.fullmatch(value) is not None


def candidate_profile(text: str) -> tuple[int, int]:
    """How many registry candidates ``text`` holds (digit chains of 6+ digits and
    tokens of 8+ characters) and how many characters they cover, each counted
    once where a chain and a token overlap."""
    count = 0
    covered = bytearray(len(text))
    for m in _DIGIT_CHAIN.finditer(text):
        if sum(ch.isdigit() for ch in m.group(0)) >= _DIGITS_MIN:
            count += 1
            covered[m.start():m.end()] = b"\1" * (m.end() - m.start())
    for m in _TOKEN.finditer(text):
        if m.end() - m.start() >= _TOKEN_MIN and not m.group(0).isdigit():
            count += 1
            covered[m.start():m.end()] = b"\1" * (m.end() - m.start())
    return count, covered.count(1)


@dataclass
class _Scan:
    """Distinct normalized candidates looked up, kept as their kind (None for a
    miss) under Python's string hash: counts without holding a value."""

    looked_up: dict[int, str | None] = field(default_factory=dict)

    def kind_of(self, known: Any, value: str) -> str | None:
        key = hash(value)
        if key not in self.looked_up:
            self.looked_up[key] = known.kind_of(value)
        return self.looked_up[key]

    def is_pin(self, known: Any, value: str) -> bool:
        key = hash(("pin", value))
        if key not in self.looked_up:
            self.looked_up[key] = "pin" if known.is_pin(value) else None
        return self.looked_up[key] == "pin"

    @property
    def candidates(self) -> int:
        return len(self.looked_up)

    @property
    def hits(self) -> int:
        return sum(1 for kind in self.looked_up.values() if kind)


def _digit_chains(text: str) -> Iterator[tuple[list[int], str]]:
    """Each chain's digit positions and digits, in segments of at most ``_CHAIN_SEGMENT``."""
    overlap = _DIGITS_MAX - 1
    for m in _DIGIT_CHAIN.finditer(text):
        chunk = m.group(0)
        pos = [m.start() + i for i, ch in enumerate(chunk) if ch.isdigit()]
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if len(digits) < _DIGITS_MIN:
            continue
        step = _CHAIN_SEGMENT - overlap
        for lo in range(0, max(1, len(digits) - overlap), step):
            yield pos[lo:lo + _CHAIN_SEGMENT], digits[lo:lo + _CHAIN_SEGMENT]


def _registered(text: str, known: Any, scan: _Scan) -> Iterator[tuple[str, int, int, int]]:
    """Every contiguous digit window of a registered length, and every token, looked up."""
    lengths = sorted(n for n in getattr(known, "digit_lengths", ()) if _DIGITS_MIN <= n <= _DIGITS_MAX)
    if lengths:
        seen: set[tuple[int, int]] = set()
        for pos, digits in _digit_chains(text):
            for i in range(len(digits)):
                for n in lengths:
                    if i + n > len(digits):
                        break
                    start, end = pos[i], pos[i + n - 1] + 1
                    if (start, end) in seen:
                        continue
                    seen.add((start, end))
                    kind = scan.kind_of(known, digits[i:i + n])
                    if kind:
                        yield kind, start, end, _REGISTRY
    if getattr(known, "has_secrets", False):
        for m in _TOKEN.finditer(text):
            tok = m.group(0)
            if len(tok) < _TOKEN_MIN:
                continue
            variants = {tok}
            trimmed = tok.rstrip(_TOKEN_TRIM)
            if len(trimmed) >= _TOKEN_MIN:
                variants.add(trimmed)
            for value in variants:
                kind = scan.kind_of(known, value)
                if kind:
                    yield kind, m.start(), m.start() + len(value), _REGISTRY
    if getattr(known, "pin_lengths", ()):
        yield from _pins(text, known, scan)


def _pins(text: str, known: Any, scan: _Scan) -> Iterator[tuple[str, int, int, int]]:
    """A registered PIN, only as a lone digit run near a PIN word."""
    words = [(m.start(), m.end()) for m in _PIN_WORD.finditer(text)]
    if not words:
        return
    starts = [w[0] for w in words]
    for m in _PIN_RUN.finditer(text):
        if len(m.group(0)) not in known.pin_lengths:
            continue
        # Words never overlap a digit run: the nearest one after it and before it.
        i = bisect.bisect_right(starts, m.end())
        near = (i < len(words) and words[i][0] - m.end() <= _PIN_REACH) or (
            i > 0 and m.start() - words[i - 1][1] <= _PIN_REACH
        )
        if near and scan.is_pin(known, m.group(0)):
            yield "pin", m.start(), m.end(), _REGISTRY


def _backstop(text: str) -> Iterator[tuple[str, int, int, int]]:
    for kind, start, end in _private_keys(text):
        yield kind, start, end, _BACKSTOP
    for m in _PROVIDER_TOKEN.finditer(text):
        yield "secret", m.start(), m.end(), _BACKSTOP
    for m in _DIGIT_CHAIN.finditer(text):
        yield from _cards(m)


# Card groupings inside a longer chain: 4-4-4-4 and Amex 4-6-5, joined by one
# uniform separator. A whole chain counts only when joined by spaces or dashes.
_CARD_GROUPS: tuple[tuple[int, ...], ...] = ((4, 4, 4, 4), (4, 6, 5))
_CARD_SEPARATORS = frozenset({" ", "-"})
_GROUP_SEPARATORS = frozenset({" ", "-", ".", "/", "\t"})


def _cards(chain: re.Match[str]) -> Iterator[tuple[str, int, int, int]]:
    """Luhn-valid cards in one digit chain: the whole chain at 13 to 19 digits
    joined only by spaces or dashes, any lone run of 13 to 19 digits, and the
    4-4-4-4 and 4-6-5 groupings under any one uniform separator (space, dash,
    dot, slash, tab), so a card beside other digits ("4111 1111 1111 1111 12/27")
    or written "4111.1111.1111.1111" is found. Only a true decimal is excluded:
    a run beside the dot of a chain with exactly one dot, or one led by "0.",
    is a fraction ("0.4111111111111111"), never a card on its own."""
    text, base = chain.group(0), chain.start()
    groups = [(g.start(), g.end()) for g in re.finditer(r"\d+", text)]
    seps = [text[groups[k][1]:groups[k + 1][0]] for k in range(len(groups) - 1)]
    digits = re.sub(r"\D", "", text)
    if set(seps) <= _CARD_SEPARATORS and _CARD_MIN <= len(digits) <= _CARD_MAX and _luhn(digits):
        yield "card", chain.start(), chain.end(), _BACKSTOP
    if len(groups) == 1:
        return
    decimal_chain = seps.count(".") == 1 or text.startswith("0.")
    for k, (gs, ge) in enumerate(groups):
        by_dot = (k > 0 and seps[k - 1] == ".") or (k < len(seps) and seps[k] == ".")
        if decimal_chain and by_dot:
            continue
        if _CARD_MIN <= ge - gs <= _CARD_MAX and _luhn(text[gs:ge]):
            yield "card", base + gs, base + ge, _BACKSTOP
    for pattern in _CARD_GROUPS:
        for i in range(len(groups) - len(pattern) + 1):
            run = groups[i:i + len(pattern)]
            if tuple(e - st for st, e in run) != pattern:
                continue
            joins = set(seps[i:i + len(pattern) - 1])
            if len(joins) == 1 and joins <= _GROUP_SEPARATORS and _luhn("".join(text[st:e] for st, e in run)):
                yield "card", base + run[0][0], base + run[-1][1], _BACKSTOP


def _private_keys(text: str) -> Iterator[tuple[str, int, int]]:
    """BEGIN..END over the whole text. Each marker is found once, so many BEGINs
    without an END stay linear."""
    found = [(m.start(), m.end()) for m in _PEM_END.finditer(text)]
    end_starts = [start for start, _ in found]
    stop = 0
    for begin in _PEM_BEGIN.finditer(text):
        if begin.start() < stop:
            continue
        i = bisect.bisect_left(end_starts, begin.end())
        if i < len(found):
            stop = found[i][1]
        else:
            body = _PEM_BODY.match(text, begin.end())
            stop = body.end() if body else begin.end()
        yield "secret", begin.start(), stop


def _blank_tokens(text: str) -> str:
    """Line breaks in place of every mask token, same length: no pattern matches in or across one."""
    def blank(m: re.Match[str]) -> str:
        return "\n" * len(m.group(0))

    return _CANDIDATE_TOKEN_RE.sub(blank, TOKEN_RE.sub(blank, text))


def _resolve(raw: Iterable[tuple[str, int, int, int]]) -> list[Span]:
    """Overlapping spans merge into their union, so a registered value never
    cancels a longer backstop span that holds it. The registry names the kind
    when it hit (its longest hit), the backstop otherwise, with one exception:
    a backstop secret (a PEM block or provider token) stays a secret, since
    digits inside a credential that happen to equal a registered number do not
    make the credential that number."""
    out: list[Span] = []
    group: list[tuple[str, int, int, int]] = []
    group_end = -1

    def close() -> None:
        if not group:
            return
        if any(r[3] == _BACKSTOP and r[0] == "secret" for r in group):
            kind = "secret"
        else:
            hits = [r for r in group if r[3] == _REGISTRY] or group
            # Longest hit; on a tie a PIN (found only beside a PIN word) wins,
            # then the kind name, so the choice never depends on set order.
            kind = max(hits, key=lambda r: (r[2] - r[1], r[0] == "pin", r[0]))[0]
        out.append(Span(kind, min(r[1] for r in group), max(r[2] for r in group), "definite"))

    for r in sorted((r for r in set(raw) if r[2] > r[1]), key=lambda r: (r[1], -r[2])):
        if group and r[1] < group_end:
            group.append(r)
            group_end = max(group_end, r[2])
            continue
        close()
        group, group_end = [r], r[2]
    close()
    return out


@dataclass(frozen=True)
class ScanResult:
    """``candidates`` and ``hits`` count distinct normalized values; ``distinct``
    holds their string hashes, so a caller can count across texts."""

    spans: list[Span]
    candidates: int
    hits: int
    distinct: frozenset[int] = frozenset()
    distinct_hits: frozenset[int] = frozenset()


def scan_spans(text: str, known: Any = None) -> ScanResult:
    """``find_spans`` plus how many registry candidates were checked and hit."""
    if not text:
        return ScanResult([], 0, 0)
    if known is None:
        from core.privacy.registry import known_values

        known = known_values()
    scan = _Scan()
    blanked = _blank_tokens(text)
    spans = _resolve([*_registered(blanked, known, scan), *_backstop(blanked)])
    return ScanResult(spans, scan.candidates, scan.hits, frozenset(scan.looked_up),
                      frozenset(k for k, kind in scan.looked_up.items() if kind))


def find_spans(text: str, known: Any = None) -> list[Span]:
    """Every span in ``text``, in order, never overlapping and never inside a token:
    a registered value (``known``, the registry by default) or a backstop shape.
    An unusable registry leaves the backstop; callers check ``registry_ready``."""
    return scan_spans(text, known).spans


# ---------------------------------------------------------------------------
# Tokens and ids
# ---------------------------------------------------------------------------

def normalized(value: str) -> str:
    return re.sub(r"[\s\-‐-―−]", "", value)


def last4(kind: str, value: str) -> str:
    """The tail a token shows: the last four digits of a value with eight or
    more digits (an SSN, tax ID, ID number or card keeps it for correlation);
    never for a secret or a PIN."""
    if kind in ("secret", "pin"):
        return ""
    digits = re.sub(r"\D", "", value)
    return digits[-_TAIL:] if len(digits) >= _TAIL_MIN_DIGITS else ""


def span_id(kind: str, value: str, key: str) -> str:
    """``s_`` and the first 16 hex of HMAC-SHA256(key, ``kind:normalized``): stable across documents."""
    if not key:
        raise ValueError("a span id needs CERID_SPAN_KEY")
    mac = hmac.new(key.encode("utf-8"), f"{kind}:{normalized(value)}".encode(), hashlib.sha256)
    return "s_" + mac.hexdigest()[:16]


def token_for(kind: str, value: str, sid: str = "") -> str:
    tail = last4(kind, value)
    parts = [kind]
    if tail:
        parts.append(f"••••{tail}")
    if sid:
        parts.append(sid)
    return "[" + " ".join(parts) + "]"


SpanIdFn = Callable[[str, str], str]


def mask_text(
    text: str,
    include: Literal["definite", "all"] = "definite",
    span_id_fn: SpanIdFn | None = None,
    known: Any = None,
) -> tuple[str, list[MaskedSpan]]:
    """Replace spans with tokens. ``span_id_fn(kind, value)`` gives the stored
    form ``[kind ••••1234 s_…]``; without it the prompt form ``[kind ••••1234]``.
    ``known`` is a registry snapshot, so a caller masking several texts sees one
    registry state."""
    spans = [s for s in find_spans(text, known) if include == "all" or s.certainty == "definite"]
    return apply_mask(text, spans, span_id_fn)


def apply_mask(
    text: str, spans: Sequence[Span], span_id_fn: SpanIdFn | None = None,
) -> tuple[str, list[MaskedSpan]]:
    """``text`` with already-found ``spans`` (sorted, not overlapping) replaced by tokens."""
    if not spans:
        return text, []
    out: list[str] = []
    masked: list[MaskedSpan] = []
    cursor = 0
    for sp in spans:
        value = text[sp.start:sp.end]
        sid = span_id_fn(sp.kind, value) if span_id_fn else ""
        token = token_for(sp.kind, value, sid)
        out.append(text[cursor:sp.start])
        out.append(token)
        cursor = sp.end
        masked.append(MaskedSpan(sp.kind, sp.start, sp.end, sp.certainty, value, last4(sp.kind, value), sid, token))
    out.append(text[cursor:])
    return "".join(out), masked


def mask_for_cloud(text: str, known: Any = None) -> str:
    """The masked cloud fallback: definite spans in prompt form, no store and no key."""
    return mask_text(text, "definite", known=known)[0] if text else text


def context_masked(
    text: str, start: int, end: int, kind: str, radius: int = 200,
    spans: Sequence[Span | MaskedSpan] | None = None,
    starts: Sequence[int] | None = None,
) -> str:
    """About ``2*radius`` characters around a candidate, the candidate shown as
    ``[candidate <kind>]`` and every other span masked. The window widens to take
    whole any span its edge would cut, so no part of one shows.

    ``spans`` are ``find_spans(text)`` (sorted, never overlapping) and ``starts``
    their start offsets, when the caller masks many candidates of one text: each
    call then touches only the spans inside its window."""
    every = find_spans(text) if spans is None else spans
    offsets = [sp.start for sp in every] if starts is None else starts
    lo, hi = max(0, start - radius), min(len(text), end + radius)
    i = bisect.bisect_right(offsets, lo) - 1
    if i >= 0 and every[i].start < lo < every[i].end:
        lo = every[i].start
    j = bisect.bisect_left(offsets, hi) - 1
    if j >= 0 and every[j].start < hi < every[j].end:
        hi = every[j].end
    out: list[str] = []
    cursor = lo
    k = bisect.bisect_left(offsets, lo)
    while k < len(every) and every[k].start < hi:
        sp = every[k]
        out.append(text[cursor:sp.start])
        if sp.start == start and sp.end == end:
            out.append(f"[candidate {kind}]")
        else:
            out.append(token_for(sp.kind, text[sp.start:sp.end]))
        cursor = sp.end
        k += 1
    out.append(text[cursor:hi])
    return "".join(out)
