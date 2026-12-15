# Vendored from packages/telemetry-kit-py/src/estate_telemetry_metrics.py at b601b01a75fe00b3780dbe27d7fa10ee546cfff2. Edit there.
# SPDX-License-Identifier: Apache-2.0
"""Estate telemetry metrics (Python 3.9+).

OpenMetrics registry: names start with the catalog owner and end in a unit,
counters end in ``_total``, and every family carries the four resource labels.
Single vendorable file. prometheus_client is its only dependency; it does not
import the rest of the kit. Never edit a vendored copy.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_PROMETHEUS_ERROR: Optional[ImportError] = None
try:
    from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
    from prometheus_client.openmetrics.exposition import generate_latest
except ImportError as _import_error:  # the checker does not need the client
    CollectorRegistry = None  # type: ignore
    Counter = None  # type: ignore
    Gauge = None  # type: ignore
    Histogram = None  # type: ignore
    generate_latest = None  # type: ignore
    _PROMETHEUS_ERROR = _import_error

__all__ = ["registry", "EstateRegistry", "check_exposition"]

# OpenMetrics content type required by docs/telemetry-standard.md §5.
_CONTENT_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"
_RESOURCE_LABELS = ("service_name", "service_version", "host_name", "owner")
_LABEL_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_SEGMENT_RE = re.compile(r"^[a-z0-9]+$")


def _snake_segments(value: str, leading_letter: bool) -> bool:
    """Two or more ``[a-z0-9]+`` segments joined by single underscores.

    Split, not one regex: ``(_[a-z0-9]+)+`` is a nested quantifier, which the
    owners' ReDoS audits (dlint DUO138) refuse even where it is linear.
    """
    parts = value.split("_")
    if len(parts) < 2 or not all(_SEGMENT_RE.fullmatch(part) for part in parts):
        return False
    return not leading_letter or "a" <= value[0] <= "z"


def _owner_prefix(owner: str) -> str:
    """Catalog owner, hyphens folded to underscores, as a name prefix."""
    return owner.replace("-", "_") + "_"


def _validate_name(name: str, owner: str, kind: str) -> None:
    prefix = _owner_prefix(owner)
    if not name.startswith(prefix):
        raise ValueError("metric name must start with %s" % prefix)
    rest = name[len(prefix):]
    # <owner>_<noun>_<unit>. The last segment is the unit.
    if not _snake_segments(name, leading_letter=True) or not _snake_segments(rest, leading_letter=False):
        raise ValueError("metric name must be <owner>_<noun>_<unit> in snake_case")
    if kind == "counter" and not name.endswith("_total"):
        raise ValueError("counter name must end with _total")


def _validate_labels(labels: Sequence[str]) -> None:
    seen = set()
    for label in labels:
        if (
            not isinstance(label, str)
            or not _LABEL_RE.fullmatch(label)
            or label in _RESOURCE_LABELS
            or label in seen
        ):
            raise ValueError("invalid label name: %s" % label)
        seen.add(label)


def _need_client() -> None:
    if _PROMETHEUS_ERROR is not None:
        raise ImportError(
            "estate_telemetry_metrics needs prometheus_client"
        ) from _PROMETHEUS_ERROR


if _PROMETHEUS_ERROR is None:
    class _Measured:
        """Hide a labelless series until something records it.

        prometheus_client exports that series as 0. The standard says an
        unmeasured series is absent.
        """

        _labelnames: Tuple[str, ...]
        _metrics: Dict[Any, Any]

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._estate_seen = False
            super().__init__(*args, **kwargs)

        def collect(self) -> Iterable[Any]:
            if not self._labelnames:
                if not self._estate_seen:
                    return []
            elif not self._metrics:
                return []
            return super().collect()  # type: ignore[misc,no-any-return]

    class _QuietCounter(_Measured, Counter):
        def inc(self, amount: float = 1, *args: Any, **kwargs: Any) -> None:
            super().inc(amount, *args, **kwargs)
            self._estate_seen = True

    class _QuietGauge(_Measured, Gauge):
        def set(self, value: float) -> None:
            super().set(value)
            self._estate_seen = True

        def inc(self, amount: float = 1) -> None:
            super().inc(amount)
            self._estate_seen = True

        def dec(self, amount: float = 1) -> None:
            super().dec(amount)
            self._estate_seen = True

        def set_to_current_time(self) -> None:
            super().set_to_current_time()
            self._estate_seen = True

    class _QuietHistogram(_Measured, Histogram):
        def observe(self, amount: float, *args: Any, **kwargs: Any) -> None:
            super().observe(amount, *args, **kwargs)
            self._estate_seen = True
else:
    _QuietCounter = None  # type: ignore
    _QuietGauge = None  # type: ignore
    _QuietHistogram = None  # type: ignore


class EstateRegistry:
    def __init__(self, service: str, version: str, host: str, owner: str) -> None:
        _need_client()
        self._service = service
        self._version = version
        self._host = host
        self._owner = owner
        self._registry = CollectorRegistry()

    def counter(self, name: str, help: str, labels: Sequence[str] = ()) -> Counter:
        _validate_name(name, self._owner, "counter")
        _validate_labels(labels)
        labelnames = tuple(labels)
        try:
            # prometheus_client strips a trailing _total and writes it on samples.
            return _QuietCounter(name, help, labelnames=labelnames, registry=self._registry)
        except ValueError:
            # Older builds reject the suffix and append it themselves.
            if not name.endswith("_total"):
                raise
            return _QuietCounter(
                name[:-6], help, labelnames=labelnames, registry=self._registry
            )

    def gauge(self, name: str, help: str, labels: Sequence[str] = ()) -> Gauge:
        _validate_name(name, self._owner, "gauge")
        _validate_labels(labels)
        return _QuietGauge(name, help, labelnames=tuple(labels), registry=self._registry)

    def histogram(
        self,
        name: str,
        help: str,
        labels: Sequence[str] = (),
        buckets: Optional[Sequence[float]] = None,
    ) -> Histogram:
        _validate_name(name, self._owner, "histogram")
        _validate_labels(labels)
        kwargs = {}
        if buckets is not None:
            kwargs["buckets"] = tuple(buckets)
        return _QuietHistogram(
            name, help, labelnames=tuple(labels), registry=self._registry, **kwargs
        )

    def exposition(self) -> Tuple[bytes, str]:
        raw = generate_latest(self._registry)  # type: ignore[no-untyped-call]
        if isinstance(raw, bytes):
            text = raw.decode("utf-8")
        else:
            text = raw
        text = _inject_resource_labels(text, (
            ("service_name", self._service),
            ("service_version", self._version),
            ("host_name", self._host),
            ("owner", self._owner),
        ))
        return text.encode("utf-8"), _CONTENT_TYPE


def registry(*, service: str, version: str, host: str, owner: str) -> EstateRegistry:
    return EstateRegistry(service, version, host, owner)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _closing_brace(line: str, start: int) -> int:
    """Index just past the ``}`` that closes the label block at ``start``."""
    i = start + 1
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "}":
            return i + 1
        i += 1
    return -1


def _split_sample_line(line: str) -> Optional[Tuple[str, str, str]]:
    """Split ``name[labels] rest`` . The brace text includes its braces."""
    n = len(line)
    if n == 0 or not (line[0].isalpha() or line[0] in "_:"):
        return None
    i = 0
    while i < n and (line[i].isalnum() or line[i] in "_:"):
        i += 1
    name = line[:i]
    brace = ""
    if i < n and line[i] == "{":
        end = _closing_brace(line, i)
        if end < 0:
            return None
        brace = line[i:end]
        i = end
    if i >= n or line[i] not in " \t":
        return None
    return name, brace, line[i:]


def _inject_resource_labels(text: str, pairs: Sequence[Tuple[str, str]]) -> str:
    rendered = ",".join('%s="%s"' % (key, _escape_label(value)) for key, value in pairs)
    out: List[str] = []
    for line in text.splitlines():
        if line == "" or line.startswith("#"):
            out.append(line)
            continue
        parsed = _split_sample_line(line)
        if parsed is None:
            out.append(line)
            continue
        name, brace, rest = parsed
        if brace:
            inner = brace[1:-1]
            if inner:
                brace = "{" + rendered + "," + inner + "}"
            else:
                brace = "{" + rendered + "}"
        else:
            brace = "{" + rendered + "}"
        out.append(name + brace + rest)
    body = "\n".join(out)
    if not body.endswith("\n"):
        body += "\n"
    if not body.endswith("# EOF\n"):
        body += "# EOF\n"
    return body


def _parse_labels(body: str) -> Dict[str, str]:
    labels: Dict[str, str] = {}
    i = 0
    n = len(body)
    while i < n:
        while i < n and body[i] == " ":
            i += 1
        if i >= n:
            break
        start = i
        while i < n and body[i] not in '=,}" ':
            i += 1
        key = body[start:i]
        if key == "":
            raise ValueError("empty label name")
        while i < n and body[i] == " ":
            i += 1
        if i >= n or body[i] != "=":
            raise ValueError("label name without value")
        i += 1
        while i < n and body[i] == " ":
            i += 1
        if i >= n or body[i] != '"':
            raise ValueError("label value is not quoted")
        i += 1
        chars: List[str] = []
        while i < n:
            ch = body[i]
            if ch == "\\":
                if i + 1 >= n:
                    raise ValueError("truncated label escape")
                chars.append(body[i + 1])
                i += 2
                continue
            if ch == '"':
                i += 1
                break
            chars.append(ch)
            i += 1
        else:
            raise ValueError("unterminated label value")
        labels[key] = "".join(chars)
        while i < n and body[i] == " ":
            i += 1
        if i < n and body[i] == ",":
            i += 1
            continue
        break
    return labels


def _parse_sample(line: str) -> Optional[Tuple[str, Dict[str, str]]]:
    parsed = _split_sample_line(line)
    if parsed is None:
        return None
    name, brace, rest = parsed
    if rest.strip() == "":
        return None
    labels: Dict[str, str] = {}
    if brace:
        try:
            labels = _parse_labels(brace[1:-1])
        except ValueError:
            return None
    return name, labels


def check_exposition(text: str, owner: str) -> List[str]:
    """Problems in an OpenMetrics document, or an empty list when it meets §5.

    A counter ``# TYPE`` name may include ``_total`` or omit it. Samples of a
    counter end in ``_total`` (the ``_created`` timestamp series is not a count).
    """
    if not isinstance(text, str):
        return ["exposition is not text"]
    problems: List[str] = []
    if not text.endswith("# EOF\n"):
        problems.append("exposition must end with # EOF")
    prefix = _owner_prefix(owner)
    families: Dict[str, Dict[str, object]] = {}
    order: List[str] = []
    pending: List[Tuple[str, Dict[str, str]]] = []

    def family(name: str) -> Dict[str, object]:
        if name not in families:
            families[name] = {"help": False, "type": None, "samples": []}
            order.append(name)
        return families[name]

    for line in text.splitlines():
        if line == "" or line == "# EOF":
            continue
        if line.startswith("# HELP "):
            rest = line[len("# HELP "):]
            name, _sep, _doc = rest.partition(" ")
            if name == "":
                problems.append("HELP is missing a name")
                continue
            family(name)["help"] = True
            continue
        if line.startswith("# TYPE "):
            rest = line[len("# TYPE "):]
            name, _sep, typ = rest.partition(" ")
            typ = typ.split()[0] if typ else ""
            if name == "" or typ == "":
                problems.append("TYPE is missing a name or a type")
                continue
            family(name)["type"] = typ
            continue
        if line.startswith("#"):
            continue
        parsed = _parse_sample(line)
        if parsed is None:
            problems.append("cannot parse sample")
            continue
        pending.append(parsed)

    for sample_name, labels in pending:
        match = ""
        for name in families:
            if sample_name == name or sample_name.startswith(name + "_"):
                if len(name) > len(match):
                    match = name
        if match == "":
            problems.append("%s has no TYPE" % sample_name)
            continue
        samples = families[match]["samples"]
        assert isinstance(samples, list)
        samples.append((sample_name, labels))

    for name in order:
        fam = families[name]
        if not fam["help"]:
            problems.append("%s is missing HELP" % name)
        declared = fam["type"]
        kind = declared if isinstance(declared, str) else ""
        if kind == "":
            problems.append("%s is missing TYPE" % name)
        if not name.startswith(prefix):
            problems.append("%s is missing owner prefix %s" % (name, prefix))
        base = name[:-6] if name.endswith("_total") else name
        samples = fam["samples"]
        assert isinstance(samples, list)
        for sample_name, labels in samples:
            assert isinstance(labels, dict)
            for key in _RESOURCE_LABELS:
                value = labels.get(key)
                if not isinstance(value, str) or value == "":
                    problems.append("%s is missing label %s" % (sample_name, key))
            if "owner" in labels and labels["owner"] != owner:
                problems.append("%s owner label must be %s" % (sample_name, owner))
            if kind == "counter" and sample_name not in (
                base + "_total",
                base + "_created",
                name + "_created",
            ):
                problems.append("%s must end in _total" % sample_name)
    return problems
