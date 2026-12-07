"""Incoming records (level 1): CSV parsing, the plan for one record (which values are written
verbatim and which go to the storage agent) and the match of a record to the people already in
the database. Nothing here writes: the merge assistant (level 3) composes these with the tools.

A CSV's headers become property keys; cells keep their text as entered (typed properties get
their normalised value at write time) and list columns are split into items. Rows that describe
the same person (same `ID`, or the same name and first email) are grouped so they land in file
order. A record matches a person by a shared identity key (email, phone, LinkedIn, GitHub, the
file's ID), else by the folded name when it is unique or corroborated by company, location or an
email domain; several plausible people is `ambiguous`, nothing is `new`."""

import collections
import csv
import io
import re
import statistics
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from app import fields, history, normalize, people, properties
from app.property_specs import CANONICAL, IDENTITY_KEYS

_LIST_SEPARATORS = re.compile(r"\s*(?:\n|;|\s\|\s)\s*")
# Free text that often contains commas/newlines but is never a list.
_PROSE = re.compile(r"(^|_)(bio|bios|note|notes|description|message|messages|summary|liner|"
                    r"comment|comments|about|location|address|city|country|region|name|title|"
                    r"role|company|goals?|preferences)($|_)")
LIST_TYPES = ("list", "enum_list")
SIMPLE_TEXT_CHARS = 160       # a text this short is written as entered; longer prose is filed by
                              # the storage agent
MATCH_SAMPLE = 20             # rows a preview matches against the database

csv.field_size_limit(10_000_000)


@dataclass
class Row:
    row_no: int
    values: dict[str, Any]
    source_id: str | None = None


@dataclass
class ParsedCsv:
    """A CSV read into rows ready for the merge assistant."""

    file: str
    columns: list[dict]
    rows: list[Row]
    total: int = 0                 # rows with content
    skipped: int = 0               # rows without a name

    @property
    def used_keys(self) -> list[str]:
        return sorted({k for r in self.rows for k in r.values})


def _looks_like_list(values: list[str], split) -> bool:
    """A column is a list when a good share of values split into several short items."""
    multi = [parts for v in values if len(parts := [p for p in split(v) if p.strip()]) > 1]
    if len(multi) < 0.2 * len(values) or max(len(v) for v in values) > 600:
        return False
    lengths = sorted(len(p.strip()) for parts in multi for p in parts)
    return statistics.median(lengths) <= 30 and lengths[int(0.9 * (len(lengths) - 1))] <= 80


def _split_commas(values: list[str]) -> bool:
    return _looks_like_list(values, lambda v: v.split(","))


def _column_kind(key: str, values: list[str], ptype: str | None) -> str:
    """How a column's cells are stored: list | list_comma | text. Cells keep their text as
    entered (typed properties get a normalised value from app.normalize at write time); list
    types are split into items, and a free-text column (no spec) is inspected for lists."""
    if not values:
        return "text"
    if ptype in ("list", "enum_list"):
        return "list_comma" if _split_commas(values) else "list"
    if ptype in ("url", "contact"):      # several per cell is common: "a@x.io; b@x.io"
        return "list" if _looks_like_list(values, _LIST_SEPARATORS.split) else "text"
    if ptype is not None:
        return "text"
    if _PROSE.search(key):
        return "text"
    if _looks_like_list(values, _LIST_SEPARATORS.split):
        return "list"
    if _split_commas(values):
        return "list_comma"
    return "text"


def _coerce(value: str, kind: str) -> Any:
    if kind == "list":
        return [p for p in _LIST_SEPARATORS.split(value) if p]
    if kind == "list_comma":
        return [p.strip() for p in value.split(",") if p.strip()]
    return value


SKIP = "skip"


def record_key(key: str) -> str:
    """The property key a record's key means: a header spelling (`Phone`, `LinkedIn URL`) or an
    alias (`phone`, `title`) becomes the key (`phone_number`, `linkedin`, `role`); a key is kept."""
    slug = fields.slugify(str(key))
    return fields.HEADER_ALIASES.get(slug) or slug


def alias_record(record: dict[str, Any]) -> dict[str, Any]:
    """A record (property → value) with its keys resolved by `record_key`; `person_id` stays."""
    out: dict[str, Any] = {}
    for key, value in record.items():
        target = key if key == "person_id" else record_key(key)
        if target and target not in out:
            out[target] = value
    return out


def header_map(headers: list[str], columns: dict[str, str] | None = None) -> list[dict]:
    """Map CSV headers to property keys: the caller's `columns` (header or its slug → key, "id"
    for the file's identifier, "skip" to ignore the column), else `fields.HEADER_ALIASES`, else
    the slug; keys that collide are de-duplicated. Each column records its `role` (field |
    source_id | skip) and whether an alias or override renamed it."""
    overrides = {k.strip().lower(): v for k, v in (columns or {}).items()}
    seen: dict[str, int] = {}
    out = []
    for h in headers:
        slug = fields.slugify(h)
        target = overrides.get(h.strip().lower()) or overrides.get(slug) \
            or fields.HEADER_ALIASES.get(slug) or slug
        col = {"header": h, "key": target, "role": "field", "alias": target != slug}
        if target == SKIP:
            out.append({**col, "role": SKIP})
            continue
        if target == "id":
            out.append({**col, "key": "id", "role": "source_id"})
            continue
        key = fields.slugify(target) or target
        if not key or key in fields.SYSTEM_FIELDS:
            key = f"{fields.RESERVED_PREFIX}{key or 'blank'}"
        n = seen.get(key, 0)
        seen[key] = n + 1
        out.append({**col, "key": key if n == 0 else f"{key}_{n + 1}"})
    return out


def _header_row(rows: list[list[str]]) -> int:
    """The index of the header: the first row with two or more cells that is at least as wide as
    most rows (an export may start with a few one-cell lines of notes; data rows may be shorter
    than the header when trailing cells are omitted)."""
    widths = collections.Counter(len(r) for r in rows if any(c.strip() for c in r))
    if not widths:
        return 0
    modal = widths.most_common(1)[0][0]
    for i, row in enumerate(rows):
        if len(row) >= modal and sum(1 for c in row if c.strip()) >= 2:
            return i
    return 0


def _cell(text: str) -> str:
    value = text.strip()
    return "" if value.lower() in fields.NULL_TOKENS else value


def parse_csv(text: str, filename: str, columns: dict[str, str] | None = None) -> ParsedCsv:
    """Rows and the property keys they use; nothing is written. A preamble before the header is
    skipped, cells that say null / n/a / - are empty, `columns` overrides the header mapping."""
    text = text.lstrip("\ufeff")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise ValueError("CSV has no header row")
    header_i = _header_row(rows)
    headers = rows[header_i]
    cols = header_map(headers, columns)
    numbered = [(header_i + 1 + i, r) for i, r in enumerate(rows[header_i + 1:], start=1)
                if any(_cell(c) for c in r)]

    kinds = {}
    for i, c in enumerate(cols):
        if c["role"] != "field":
            continue
        values = [_cell(r[i]) for _, r in numbered if i < len(r) and _cell(r[i])]
        sp = properties.spec(c["key"])
        kinds[c["key"]] = _column_kind(c["key"], values, sp.type if sp else None)

    parsed = ParsedCsv(file=filename.rsplit("/", 1)[-1], columns=cols, rows=[], total=len(numbered))
    for row_no, row in numbered:
        doc: dict[str, Any] = {}
        raw_id = None
        for i, c in enumerate(cols):
            value = _cell(row[i]) if i < len(row) else ""
            if not value or c["role"] == SKIP:
                continue
            if c["role"] == "source_id":
                raw_id = value
            else:
                doc[c["key"]] = _coerce(value, kinds[c["key"]])
        if "name" not in doc:
            first, last = doc.get("first_name", ""), doc.get("last_name", "")
            if first or last:
                doc["name"] = f"{first} {last}".strip()
        if not doc.get("name"):
            parsed.skipped += 1
            continue
        parsed.rows.append(Row(row_no, doc, raw_id))
    return parsed


def _identity_tokens(values: dict[str, Any], *, with_name: bool) -> list[str]:
    """The tokens two rows share when they describe one person: the folded name (unless the
    file identifies rows by ID) and each canonical identity value (an email, a phone, a LinkedIn
    or GitHub URL)."""
    out: list[str] = []
    name = fields.fold(str(values.get("name") or ""))
    if with_name and name:
        out.append(f"nm:{name}")
    for key in IDENTITY_KEYS:
        value = values.get(key)
        sp = properties.spec(key)
        if value in (None, "", []) or sp is None or sp.type not in CANONICAL:
            continue
        parsed = normalize.parse(value, sp.type).value
        for v in parsed if isinstance(parsed, list) else [parsed]:
            if v:
                out.append(f"{key}:{v}")
    return out


def group_rows(rows: list[Row]) -> list[list[Row]]:
    """The rows of one file that describe the same person, in file order: rows sharing the file's
    `ID`, a folded name (when they have no ID) or any identity value (an email, a phone, a
    LinkedIn or GitHub URL) are one group, transitively. One merge item each, so a person's rows
    land in order and two items never create the same person at once (the matcher would fold
    them sequentially; grouping makes the outcome the same whatever the concurrency)."""
    parent = list(range(len(rows)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_with: dict[str, int] = {}
    for i, r in enumerate(rows):
        tokens = ([f"id:{r.source_id}"] if r.source_id else []) + \
            _identity_tokens(r.values, with_name=r.source_id is None)
        for token in tokens:
            if token in first_with:
                parent[find(i)] = find(first_with[token])
            else:
                first_with[token] = i
    groups: dict[int, list[Row]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(find(i), []).append(r)
    return sorted(groups.values(), key=lambda g: g[0].row_no)


# --- the plan for one record ----------------------------------------------------------------------

def is_simple(value: Any, ptype: str) -> bool:
    """A value written as entered: anything but prose, and a text up to `SIMPLE_TEXT_CHARS`.
    Longer prose is filed by the storage agent, which can place its facts."""
    if ptype != "text":
        return True
    return len(fields.text_of(value)) <= SIMPLE_TEXT_CHARS


@dataclass
class RowPlan:
    direct: dict[str, Any]              # property → value, written verbatim
    appends: list[str]                  # the list properties among them (items are appended)
    lines: list[tuple[str, str]]        # (key, text) for the storage agent
    unknown: list[str]                  # keys with no property (their lines name the slug)

    def public(self) -> dict[str, Any]:
        return {"direct": sorted(self.direct), "agent": [k for k, _ in self.lines],
                "unknown": list(self.unknown)}


def property_type(key: str, catalog: dict[str, properties.Property]) -> str | None:
    """The type of a known property: registered, or typed in code but not written yet."""
    if key in catalog:
        return catalog[key].type
    sp = properties.spec(key)
    return sp.type if sp else None


def plan_row(values: dict[str, Any], catalog: dict[str, properties.Property], *,
             agent: bool = True) -> RowPlan:
    """Which of a record's values are written verbatim (a known property, not long prose) and
    which go to the storage agent as labelled lines (long prose, keys with no property). Without
    the agent every known value is verbatim and unknown keys are left out."""
    direct: dict[str, Any] = {}
    lines: list[tuple[str, str]] = []
    unknown: list[str] = []
    for key, value in values.items():
        if value in (None, "", []):
            continue
        ptype = property_type(key, catalog)
        if ptype is None:
            unknown.append(key)
            if agent:
                lines.append((key, fields.clean(fields.text_of(value))))
        elif not agent or is_simple(value, ptype):
            direct[key] = value
        else:
            lines.append((key, fields.clean(fields.text_of(value))))
    appends = [k for k in direct if property_type(k, catalog) in LIST_TYPES]
    return RowPlan(direct, appends, lines, unknown)


def restated(values: dict[str, Any], person: dict[str, Any],
             catalog: dict[str, properties.Property]) -> set[str]:
    """Keys whose value is the person's current one in canonical form (an email in another case,
    a URL spelt differently, a keyword with other punctuation): a restatement, not news, so it
    adds no history entry. Other types compare as text (the write path appends nothing for an
    equal text)."""
    out: set[str] = set()
    for key, value in values.items():
        ptype = property_type(key, catalog)
        current = person.get(key)
        if ptype not in CANONICAL or current in (None, "", []):
            continue
        mine, theirs = normalize.parse(value, ptype).value, normalize.parse(current, ptype).value
        if mine is None or theirs is None:
            continue
        mine_set = set(mine) if isinstance(mine, list) else {mine}
        theirs_set = set(theirs) if isinstance(theirs, list) else {theirs}
        if mine_set <= theirs_set:
            out.add(key)
    return out


def render_lines(lines: list[tuple[str, str]]) -> str:
    """The labelled passage the storage agent reads: one fact per line, `key: text`."""
    return "# Values of an incoming record; each line names the property it belongs to.\n" + \
        "\n".join(f"{k}: {v}" for k, v in lines)


# --- matching a record to a person ----------------------------------------------------------------

Decision = Literal["matched", "ambiguous", "new"]
_IDENTIFIERS = frozenset({*IDENTITY_KEYS, "source_id"})


@dataclass
class Match:
    decision: Decision
    person_id: str | None = None
    tier: str | None = None             # identifier | name | name+context
    keys: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)   # {person_id, name, keys}

    def public(self) -> dict[str, Any]:
        return asdict(self)


def _summary(doc: dict, hits: list[str]) -> dict:
    return {"person_id": str(doc["_id"]), "name": history.current(doc.get("name")),
            "tier": doc.get("tier"), "keys": hits}


def _domain(email: Any) -> str | None:
    first = email[0] if isinstance(email, list) and email else email
    return str(first).rsplit("@", 1)[-1].lower() if isinstance(first, str) and "@" in first else None


def _corroborates(values: dict[str, Any], doc: dict) -> bool:
    """A same-named person is the one when the record agrees on the company, the location or an
    email domain."""
    for key in ("company", "location"):
        mine, theirs = values.get(key), history.current(doc.get(key))
        if isinstance(mine, str) and isinstance(theirs, str) and fields.fold(mine) \
                and fields.fold(mine) == fields.fold(theirs):
            return True
    mine_domain = _domain(values.get("email"))
    theirs_domain = _domain(history.current(doc.get("email")))
    return bool(mine_domain and mine_domain == theirs_domain)


async def match_with_person(values: dict[str, Any]) -> dict[str, Any]:
    """The match decision for a lookup (REST `/people/find`, MCP `find_people`), with the matched
    person's current values under `person`, so the caller reads nothing before writing."""
    match = await match_record(values)
    out = match.public()
    if match.decision == "matched" and match.person_id:
        out["person"] = await people.get(match.person_id, include_history=False)
    return out


MAX_FIND = 50


async def match_many(records: list[dict[str, Any]]) -> dict[str, Any]:
    """One match decision per record (as `match_with_person`), in order, under `matches`; `people`
    is the matched records keyed by id (one copy each). Keys are aliased as in a merge."""
    matches = []
    people_: dict[str, dict] = {}
    for n, rec in enumerate(records, start=1):
        values = {k: v for k, v in alias_record(rec).items() if v not in (None, "", [])}
        if not {"name", *IDENTITY_KEYS} & set(values):
            raise ValueError(f"record {n} needs a name or an identifier (email, phone, linkedin, "
                             f"github)")
        match = await match_record(values)
        out = match.public()
        if match.decision == "matched" and match.person_id and match.person_id not in people_:
            people_[match.person_id] = await people.get(match.person_id, include_history=False)
        matches.append(out)
    return {"matches": matches, "people": people_}


async def match_record(values: dict[str, Any], source: dict | None = None) -> Match:
    """Who an incoming record is, deterministically: a shared identifier (email, phone, LinkedIn,
    GitHub, the file's ID) decides; else a folded name decides when exactly one person has it or
    exactly one of them is corroborated by company, location or email domain; several plausible
    people are `ambiguous` (listed, nothing decided); nothing is `new`."""
    cands = await people.find_candidates(values, source)
    if not cands:
        return Match("new")
    by_identifier = [(d, h) for d, h in cands if set(h) & _IDENTIFIERS]
    if by_identifier:
        # ranked by identifier hits alone: a shared name is no identifier, so a person sharing
        # one identifier never outranks the one sharing another just by also having the name
        strength = {str(d["_id"]): len(set(h) & _IDENTIFIERS) for d, h in by_identifier}
        best = max(strength.values())
        tops = [(d, h) for d, h in by_identifier if strength[str(d["_id"])] == best]
        if len({str(d["_id"]) for d, _ in tops}) == 1:
            doc, hits = tops[0]
            return Match("matched", str(doc["_id"]), "identifier", hits,
                         [_summary(d, h) for d, h in cands])
        return Match("ambiguous", candidates=[_summary(d, h) for d, h in by_identifier])
    by_name = [(d, h) for d, h in cands if "name" in h]
    if len(by_name) == 1:
        doc, hits = by_name[0]
        return Match("matched", str(doc["_id"]), "name", hits, [_summary(doc, hits)])
    if by_name:
        agreeing = [(d, h) for d, h in by_name if _corroborates(values, d)]
        if len(agreeing) == 1:
            doc, hits = agreeing[0]
            return Match("matched", str(doc["_id"]), "name+context", hits,
                         [_summary(d, h) for d, h in by_name])
        return Match("ambiguous", candidates=[_summary(d, h) for d, h in by_name])
    return Match("new")


# --- the preview a surface shows before a run ---------------------------------------------------------

async def preview(text: str, filename: str = "upload.csv",
                  columns: dict[str, str] | None = None) -> dict:
    """Columns with their plan (identifier | verbatim | agent | new | skip), the row count, and the
    match decisions of the first rows against the database."""
    parsed = parse_csv(text, filename, columns)
    known = await properties.known_keys()
    catalog = {p.key: p for p in await properties.catalog()}
    for col in parsed.columns:
        key = col["key"]
        if col["role"] == "source_id":
            col["plan"], col["new"] = "identifier", False
            continue
        if col["role"] == SKIP:
            col["plan"], col["new"] = SKIP, False
            continue
        col["new"] = key not in known
        if col["new"]:
            col["plan"] = "new"
            continue
        ptype = property_type(key, catalog) or "text"
        samples = [r.values[key] for r in parsed.rows if key in r.values][:50]
        col["plan"] = "verbatim" if all(is_simple(v, ptype) for v in samples) else "agent"
    matches = []
    for r in parsed.rows[:MATCH_SAMPLE]:
        source = {"file": parsed.file, "source_id": r.source_id} if r.source_id else None
        m = await match_record(r.values, source)
        matches.append({"row": r.row_no, "name": r.values.get("name"), "decision": m.decision,
                        "tier": m.tier, "person_id": m.person_id,
                        "candidates": [c["name"] for c in m.candidates][:3]})
    return {"rows": parsed.total, "skipped": parsed.skipped, "columns": parsed.columns,
            "matches": matches, "groups": len(group_rows(parsed.rows))}
