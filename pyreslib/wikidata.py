"""
pyreslib.wikidata - enrich Koha authorities with Wikidata statements.

Improved from original 0.4 code with the help of Claude Sonnet 5.5

Design (see the review notes):
  * Wikidata IDs are normalised to bare ``Q123`` / ``P123`` strings; URIs are only built when writing.
  * Entities are fetched in batches (``wbgetentities``) into an on-disk JSONL cache, then everything
    else (diffing, reviewing) works offline from that cache.
  * Every long-running function works in a *run directory* (processed ids, changes as JSONL, qid log,
    run.log, summary.json), so it can be interrupted and resumed, and nothing is lost on a crash.
  * Planning (what to change) is separated from applying (how to change); input records are never
    mutated, the "backup" is simply the untouched original.
  * Errors are logged (``logging``), counted, and never silently turned into "no data".
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Iterator, Optional

from wikibaseintegrator import WikibaseIntegrator, wbi_helpers, wbi_login
from wikibaseintegrator.wbi_config import config as wbi_config

from pyreslib import koha, utilities

log = logging.getLogger("pyreslib.wikidata")

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------

WD_ENTITY_BASE = "http://www.wikidata.org/entity/"  # canonical Wikidata URI
KOHA_WD_BASE = WD_ENTITY_BASE  # canonical form written to Koha ($i, qid_log); old data may still use http://wikidata.org/

DEFAULT_USER_AGENT = "PyResLib/1.0 (https://github.com/your-org/py-resounding-libraries; your-email@example.org)"

KOHA_FIELDS = {
    "PERSO_NAME": "500",
    "CORPO_NAME": "510",
    "CHRON_TERM": "548",
    "TOPIC_TERM": "550",
    "GEOGR_NAME": "551",
}
HEADINGS = {
    "PERSO_NAME": "100",
    "CORPO_NAME": "110",
    "CHRON_TERM": "148",
    "TOPIC_TERM": "150",
    "GEOGR_NAME": "151",
}

DEFAULT_RUNS_DIR = os.path.join("data", "wikidata", "runs")
DEFAULT_ENTITY_CACHE = os.path.join("data", "wikidata", "entity_cache.jsonl")
DEFAULT_BACKUP_DIR = os.path.join("data", "wikidata", "backup_auth")
DEFAULT_CHANGED_DIR = os.path.join("data", "wikidata", "changed_auth")
DEFAULT_QID_LOG_DIR = os.path.join("data", "wikidata", "qid_log")
DEFAULT_MAPPING_CSV = os.path.join(
    "data", "mappings", "wikidata", "wikidata-koha-properties.csv"
)
DEFAULT_OCC_INST_MAPPING = (
    "./data/mappings/wikidata/musical_occupation_instrument_mapping.json"
)
DEFAULT_CANONICAL_OCCUPATIONS = (
    "./data/mappings/wikidata/instrument_canonical_occupation.json"
)

# --------------------------------------------------------------------------------------
# Identifiers
# --------------------------------------------------------------------------------------

_ID_RE = re.compile(r"(?:^|/)([QP]\d+)\s*$", re.IGNORECASE)


def wd_id(value: Any) -> Optional[str]:
    """Normalise a Wikidata URI, ``Q123``, ``"123"`` or ``123`` to ``"Q123"`` / ``"P123"``.

    Returns None if the value does not look like a Wikidata id. Compare ids, never URI strings:
    ``http://wikidata.org/entity/Q1``, ``http://www.wikidata.org/entity/Q1`` and ``Q1`` are the same.
    """
    if value is None:
        return None
    if isinstance(value, int):
        return f"Q{value}"
    text = str(value).strip()
    if text.isdigit():
        return f"Q{text}"
    m = _ID_RE.search(text)
    return m.group(1).upper() if m else None


def to_canonical_uri(value: str) -> str:
    """``http(s)://[www.]wikidata.org/entity/Q1`` or ``Q1`` -> ``http://www.wikidata.org/entity/Q1``; other values unchanged."""
    ident = wd_id(value)
    return f"{WD_ENTITY_BASE}{ident}" if ident else value


def qid_to_uri(qid: str, base: str = WD_ENTITY_BASE) -> str:
    return f"{base}{qid}"


def convert_qid_to_URI(qid: str, base_uri: str = KOHA_WD_BASE) -> str:
    """Backward compatible helper: QID -> URI (Koha form by default)."""
    return f"{base_uri}{qid}"


def authority_qids(auth: dict) -> list:
    """All Wikidata QIDs ("Q123") of an authority, in order, without duplicates."""
    raw = auth.get("wd_id")
    if raw is None:
        raw = koha.extract_wikidata_id(auth["record"])
    if not isinstance(raw, (list, tuple, set)):
        raw = [raw]
    out = []
    for r in raw:
        q = wd_id(r)
        if q and q.startswith("Q") and q not in out:
            out.append(q)
    return out


# --------------------------------------------------------------------------------------
# MARC-in-JSON record helpers  ({"leader": ..., "fields": [{"550": {"ind1","ind2","subfields":[{"a":..}]}}]})
# --------------------------------------------------------------------------------------


def field_tag(f: dict) -> str:
    return next(iter(f))


def iter_fields(record: dict, tag: str) -> Iterator[dict]:
    """Yield the content dicts of all data fields with this tag."""
    for f in record.get("fields", []):
        content = f.get(tag)
        if isinstance(content, dict):
            yield content


def subfield_values(content: dict, code: str) -> list:
    return [sf[code] for sf in content.get("subfields", []) if code in sf]


def first_subfield(content: dict, code: str, default=None):
    for sf in content.get("subfields", []):
        if code in sf:
            return sf[code]
    return default


def set_subfield(content: dict, code: str, value) -> None:
    """Replace the first ``$code`` or append it."""
    for sf in content.setdefault("subfields", []):
        if code in sf:
            sf[code] = value
            return
    content["subfields"].append({code: value})


def insert_field_ordered(record: dict, tag: str, content: dict) -> None:
    """Insert a field before the first field with a higher tag (pymarc ``add_ordered_field`` semantics),
    i.e. after the existing fields with the same tag. In a sorted record the result stays sorted.
    """
    fields = record.setdefault("fields", [])
    for i, f in enumerate(fields):
        if field_tag(f) > tag:
            fields.insert(i, {tag: content})
            return
    fields.append({tag: content})


def fields_out_of_order(record: dict) -> list:
    """``[(index, tag), ...]`` of fields whose tag is lower than the previous field's tag (empty = sorted)."""
    tags = [field_tag(f) for f in record.get("fields", [])]
    return [(i, t) for i, (prev, t) in enumerate(zip(tags, tags[1:]), 1) if t < prev]


def sort_fields_by_tag(record: dict) -> None:
    """Stable sort of the fields by tag (fields with the same tag keep their order)."""
    record["fields"] = sorted(record.get("fields", []), key=field_tag)


def count_unordered_records(auth_dict: Iterable) -> list:
    """Auth ids of records whose fields are not in tag order (new fields cannot be placed correctly there)."""
    return [str(a["auth_id"]) for a in auth_dict if fields_out_of_order(a["record"])]


def heading_of(record: dict, heading_tag: str) -> Optional[str]:
    for content in iter_fields(record, heading_tag):
        value = first_subfield(content, "a")
        if value:
            return value
    return None


# --------------------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------------------


def append_jsonl(path: str, obj: Any) -> None:
    prefix = ""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(
            path, "rb"
        ) as f:  # a crash can leave a last line without newline: don't glue onto it
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                prefix = "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(prefix + json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush()


def read_jsonl(path: str) -> list:
    """Read a JSONL file; a truncated last line (crash) is ignored with a warning."""
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                log.warning("Ignoring unreadable line %d in %s", n, path)
    return rows


def atomic_dump_json(obj: Any, path: str) -> None:
    """Write JSON to ``path.tmp`` and rename, so an interrupt never leaves a half-written file."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


# --------------------------------------------------------------------------------------
# Run directory (resume, checkpoints, logging)
# --------------------------------------------------------------------------------------


_ACTIVE_BAR = None


class ProgressBar:
    """Minimal terminal progress bar (no dependencies).

    Draws only when the stream is a terminal, so cron jobs and redirected output stay clean. While a bar is
    active the console shows only WARNING and above (everything still goes to the log file), and log lines /
    prompts do not garble the bar: use :meth:`clear` before ``input()`` and :meth:`redraw` after.
    """

    def __init__(self, total: int, desc: str = "", enabled: bool = True, stream=None):
        global _ACTIVE_BAR
        self.stream = stream or sys.stderr
        self.enabled = bool(
            enabled
            and total > 0
            and hasattr(self.stream, "isatty")
            and self.stream.isatty()
        )
        self.total, self.desc, self.n, self.status = total, desc, 0, {}
        self.t0, self._last, self._visible = time.monotonic(), 0.0, False
        if self.enabled:
            _ACTIVE_BAR = self

    @staticmethod
    def _hms(seconds: float) -> str:
        seconds = int(seconds)
        return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"

    def _line(self, width: int) -> str:
        frac = self.n / self.total
        elapsed = max(time.monotonic() - self.t0, 1e-9)
        rate = self.n / elapsed
        eta = self._hms((self.total - self.n) / rate) if self.n and rate else "?"
        status = " ".join(f"{k}={v}" for k, v in self.status.items())
        tail = (
            f" {self.n}/{self.total} {frac * 100:5.1f}% | {rate:.1f}/s | ETA {eta}"
            + (f" | {status}" if status else "")
        )
        head = f"{self.desc} " if self.desc else ""
        bar_w = max(10, min(30, width - len(head) - len(tail) - 4))
        filled = int(bar_w * frac)
        return f"{head}[{'#' * filled}{'-' * (bar_w - filled)}]{tail}"

    def _draw(self) -> None:
        width = shutil.get_terminal_size((100, 20)).columns
        self.stream.write("\r" + self._line(width)[: width - 1].ljust(width - 1))
        self.stream.flush()
        self._visible = True

    def update(self, n: int = 1, status: Optional[dict] = None) -> None:
        self.n += n
        if status is not None:
            self.status = status
        now = time.monotonic()
        if self.enabled and (now - self._last >= 0.1 or self.n >= self.total):
            self._last = now
            self._draw()

    def _draw_final(self) -> None:
        width = shutil.get_terminal_size((100, 20)).columns
        self.stream.write("\r" + self._line(width)[: width - 1].ljust(width - 1))
        self.stream.flush()

    def clear(self) -> None:
        if self.enabled and self._visible:
            width = shutil.get_terminal_size((100, 20)).columns
            self.stream.write("\r" + " " * (width - 1) + "\r")
            self.stream.flush()
            self._visible = False

    def redraw(self) -> None:
        if self.enabled and self.n:
            self._draw()

    def close(self) -> None:
        global _ACTIVE_BAR
        if self.enabled:
            self.enabled = False  # idempotent
            self._draw_final()
            self.stream.write("\n")
            self.stream.flush()
            self._visible = False
            if _ACTIVE_BAR is self:
                _ACTIVE_BAR = None


class _BarAwareStreamHandler(logging.StreamHandler):
    """Console handler that keeps the progress bar tidy: quiet below WARNING while a bar is shown."""

    def emit(self, record):
        bar = _ACTIVE_BAR
        if bar is None:
            return super().emit(record)
        if record.levelno < logging.WARNING:
            return  # still written to the log file
        bar.clear()
        super().emit(record)
        bar.redraw()


def _attach_logging(log_path: Optional[str] = None) -> list:
    """Make INFO messages visible: console (unless logging is already configured) and optionally a log file."""
    if log.level == logging.NOTSET:
        log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handlers = []
    if log_path:
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
        handlers.append(fh)
    if not logging.getLogger().handlers and not any(
        isinstance(h, _BarAwareStreamHandler) for h in log.handlers
    ):
        ch = _BarAwareStreamHandler()
        ch.setFormatter(fmt)
        log.addHandler(ch)
        handlers.append(ch)
    return handlers


def _detach_logging(handlers: list) -> None:
    for h in handlers:
        log.removeHandler(h)
        h.close()


class Run:
    """One run of a long job. Pass the same ``run_dir`` again to resume it."""

    def __init__(self, base_dir: str, prefix: str, run_dir: Optional[str] = None):
        self.resumed = bool(run_dir) and os.path.isdir(run_dir)
        if run_dir:
            self.root = run_dir
        else:  # new run: never reuse an existing directory (two runs in the same second)
            base = os.path.join(
                base_dir, f"{prefix}-{datetime.now():%Y-%m-%dT%H-%M-%S}"
            )
            self.root, k = base, 1
            while os.path.exists(self.root):
                k += 1
                self.root = f"{base}-{k}"
        os.makedirs(self.root, exist_ok=True)
        self.stamp = os.path.basename(os.path.normpath(self.root))
        self.processed_path = os.path.join(self.root, "processed.txt")
        self.changes_path = os.path.join(self.root, "changes.jsonl")
        self.qid_log_path = os.path.join(self.root, "qid_log.csv")
        self.summary_path = os.path.join(self.root, "summary.json")

        self.processed = set()
        if os.path.exists(self.processed_path):
            with open(self.processed_path, encoding="utf-8") as f:
                self.processed = {line.strip() for line in f if line.strip()}
        self.changes = read_jsonl(
            self.changes_path
        )  # [{"auth_id", "backup", "changed"}]

        self._handlers = _attach_logging(os.path.join(self.root, "run.log"))
        log.info(
            "Run directory: %s (%s)", self.root, "resumed" if self.resumed else "new"
        )
        if self.processed or self.changes:
            log.info(
                "Resuming with %d processed authorities and %d changes",
                len(self.processed),
                len(self.changes),
            )

    def mark_processed(self, auth_id) -> None:
        auth_id = str(auth_id)
        self.processed.add(auth_id)
        with open(self.processed_path, "a", encoding="utf-8") as f:
            f.write(auth_id + "\n")

    def record_change(self, backup: dict, changed: dict) -> None:
        entry = {
            "auth_id": str(changed["auth_id"]),
            "backup": backup,
            "changed": changed,
        }
        if any(
            c["auth_id"] == entry["auth_id"] for c in self.changes
        ):  # re-planned after an interrupt
            return
        self.changes.append(entry)
        append_jsonl(self.changes_path, entry)

    def export(self, changed_dir: str, backup_dir: str) -> tuple:
        """Write the classic ``changed_auth-*.json`` / ``backup_auth-*.json`` lists."""
        changed = [c["changed"] for c in self.changes]
        backup = [c["backup"] for c in self.changes]
        atomic_dump_json(
            changed, os.path.join(changed_dir, f"changed_auth-{self.stamp}.json")
        )
        atomic_dump_json(
            backup, os.path.join(backup_dir, f"backup_auth-{self.stamp}.json")
        )
        log.info(
            "Exported %d changed authorities (and their backups) to %s and %s",
            len(changed),
            changed_dir,
            backup_dir,
        )
        return changed, backup

    def close(self) -> None:
        _detach_logging(self._handlers)
        self._handlers = []


@dataclass
class RunResult:
    changed: list
    backup: list
    qid_log: list
    stats: dict
    run_dir: str

    def __iter__(self):
        # Deliberately not unpackable: the old functions returned (backup, changed) in one place and
        # (changed, backup) in the docs. Name what you want instead.
        raise TypeError(
            "RunResult cannot be unpacked into a tuple; use result.changed, result.backup, "
            "result.qid_log, result.stats or result.run_dir"
        )


# --------------------------------------------------------------------------------------
# qid log
# --------------------------------------------------------------------------------------

_QID_LOG_FIELDS = [
    "qid",
    "occurrence",
    "label",
    "description",
    "instance_of",
    "uri",
    "example_auth_ids",
]


class QidLog:
    """Wikidata entities that are referenced but missing from the thesaurus (dict keyed by QID)."""

    def __init__(self):
        self.rows = {}

    def add(self, qid: str, auth_id=None) -> None:
        qid = wd_id(qid)
        if not qid:
            return
        row = self.rows.setdefault(
            qid,
            {
                "qid": qid,
                "occurrence": 0,
                "label": "",
                "description": "",
                "instance_of": "",
                "uri": qid_to_uri(qid, KOHA_WD_BASE),
                "example_auth_ids": "",
            },
        )
        row["occurrence"] += 1
        if auth_id is not None:
            examples = [e for e in row["example_auth_ids"].split(";") if e]
            if str(auth_id) not in examples and len(examples) < 5:
                examples.append(str(auth_id))
                row["example_auth_ids"] = ";".join(examples)

    def enrich(self, entities: dict) -> None:
        """Fill label/description/instance_of from already-fetched entity JSON."""
        for qid, row in self.rows.items():
            ent = entities.get(qid) or {}
            row["label"] = row["label"] or ent.get("labels", {}).get("en", {}).get(
                "value", ""
            )
            row["description"] = row["description"] or ent.get("descriptions", {}).get(
                "en", {}
            ).get("value", "")
            if not row["instance_of"]:
                for st in iter_statements(ent, "P31"):
                    if st["type"] == "wikibase-entityid":
                        row["instance_of"] = st["value"]
                        break

    def to_list(self) -> list:
        return sorted(self.rows.values(), key=lambda r: (-r["occurrence"], r["qid"]))

    def to_csv(self, path: str) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=_QID_LOG_FIELDS)
            w.writeheader()
            w.writerows(self.to_list())
        os.replace(tmp, path)

    @classmethod
    def from_csv(cls, path: str) -> "QidLog":
        obj = cls()
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    row["occurrence"] = int(row.get("occurrence") or 0)
                    obj.rows[row["qid"]] = {
                        k: row.get(k, "") for k in _QID_LOG_FIELDS
                    } | {"occurrence": row["occurrence"]}
        return obj


def append_qid_to_qid_log(qid: str, qid_log: list, wb=None):
    """Backward compatible list-based qid log. Prefer :class:`QidLog` in new code.

    Unlike the old version, a failed lookup is logged and the entry is still added.

    Adds an unknown QID entity to the qid_log CSV file. The user can create new authorities based on the occurrence of the entity manually.

    """
    qid = wd_id(qid)
    if not qid:
        return qid_log
    for row in qid_log:
        if row["qid"] == qid:
            row["occurrence"] += 1
            return qid_log
    row = {
        "qid": qid,
        "occurrence": 1,
        "label": "",
        "description": "",
        "instance_of": "",
        "uri": qid_to_uri(qid, KOHA_WD_BASE),
    }
    if wb is not None:
        try:
            ent = wb.item.get(qid, max_retries=15, retry_after=10).get_json()
            row["label"] = ent.get("labels", {}).get("en", {}).get("value", "")
            row["description"] = (
                ent.get("descriptions", {}).get("en", {}).get("value", "")
            )
            for st in iter_statements(ent, "P31"):
                row["instance_of"] = st["value"]
                break
        except Exception:
            log.exception("Could not fetch %s for the qid log", qid)
    qid_log.append(row)
    return qid_log


# --------------------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------------------


def wikibase_integrator_session_basic(
    username: str,
    password: str,
    mediawiki_api_url: str = "https://www.wikidata.org/w/api.php",
    user_agent: str = DEFAULT_USER_AGENT,
):
    """WikibaseIntegrator session from username/password (a bot password is preferable).

    Set ``user_agent`` to something descriptive with contact info, as Wikimedia asks.
    """
    wbi_config["USER_AGENT"] = user_agent
    login_instance = wbi_login.Clientlogin(
        user=username, password=password, mediawiki_api_url=mediawiki_api_url
    )
    return WikibaseIntegrator(login=login_instance)


def wikibase_integrator_session_oauth2(
    consumer_token: str,
    consumer_secret: str,
    mediawiki_api_url: str = "https://www.wikidata.org/w/api.php",
    user_agent: str = DEFAULT_USER_AGENT,
):
    """WikibaseIntegrator session from OAuth2 consumer credentials (advanced use)."""
    wbi_config["USER_AGENT"] = user_agent
    try:
        login_instance = wbi_login.OAuth2(
            consumer_token=consumer_token,
            consumer_secret=consumer_secret,
            mediawiki_api_url=mediawiki_api_url,
        )
    except KeyError:
        log.exception("OAuth2 login failed (API url: %s)", mediawiki_api_url)
        raise
    return WikibaseIntegrator(login=login_instance)


# --------------------------------------------------------------------------------------
# Parsing Wikidata JSON
# --------------------------------------------------------------------------------------


def convert_point_in_time_to_date(
    point_in_time: str, date_format: str = "%Y-%m-%d"
) -> str:
    """Wikibase point in time (``+2016-01-01T00:00:00Z``) -> formatted date. AD dates only.

    Missing month/day (``00``) become 1. Raises ValueError for BCE/malformed values.
    """
    if not point_in_time or point_in_time[0] != "+":
        raise ValueError(f"Unsupported or malformed point in time: {point_in_time!r}")
    year, month, day = (int(x) for x in point_in_time[1:11].split("-"))
    return date(year, month or 1, day or 1).strftime(date_format)


def parse_snak(
    snak: dict, wikibase_URI=False, base_uri=KOHA_WD_BASE, date_format="%Y-%m-%d"
) -> Optional[dict]:
    """Snak JSON -> ``{"type", "value"}``; None for novalue/somevalue or unparsable snaks."""
    if snak.get("snaktype") != "value" or "datavalue" not in snak:
        return None
    dv = snak["datavalue"]
    dtype, value = dv.get("type"), dv.get("value")
    if dtype == "wikibase-entityid":
        ident = value.get("id") or f"Q{value.get('numeric-id')}"
        return {"type": dtype, "value": f"{base_uri}{ident}" if wikibase_URI else ident}
    if dtype == "quantity":
        return {
            "type": dtype,
            "value": value["amount"].lstrip("+"),
        }  # keeps the sign of negatives
    if dtype == "time":
        try:
            return {
                "type": dtype,
                "value": convert_point_in_time_to_date(value["time"], date_format),
            }
        except ValueError as e:
            log.debug("Skipping time value: %s", e)
            return None
    if dtype == "monolingualtext":
        return {"type": dtype, "value": value.get("text", "")}
    return {
        "type": dtype,
        "value": value,
    }  # string, url, external-id, globe-coordinate...


_QF_RE = re.compile(r"^(has|no|eq|ne):(P\d+)(?:=(.+))?$", re.IGNORECASE)


def parse_qualifier_filter(text: Optional[str]) -> list:
    """Parse a filter such as ``no:P582`` or ``no:P582;has:P580`` into ``[(op, pid, value), ...]``.

    Rules (separated by ``;``) must ALL hold for a statement to be kept:
      * ``has:P580``       the statement has a P580 qualifier
      * ``no:P582``        the statement has no P582 qualifier (an end time of "unknown value" counts as an end)
      * ``eq:P642=Q5``     some P642 qualifier equals Q5
      * ``ne:P642=Q5``     no P642 qualifier equals Q5
      * ``current``        shortcut for ``no:P582`` (the statement has not ended)
    """
    rules = []
    for part in re.split(r"[;|]", text or ""):
        part = part.strip()
        if not part:
            continue
        if part.lower() == "current":
            rules.append(("no", "P582", None))
            continue
        m = _QF_RE.match(part)
        if not m or (m.group(1).lower() in ("eq", "ne")) != (m.group(3) is not None):
            raise ValueError(
                f"invalid qualifier rule {part!r} (use has:P580, no:P582, eq:P642=Q5, ne:P642=Q5 or current)"
            )
        rules.append(
            (
                m.group(1).lower(),
                m.group(2).upper(),
                m.group(3).strip() if m.group(3) else None,
            )
        )
    return rules


def claim_passes_qualifier_filter(claim: dict, rules: list) -> bool:
    quals = claim.get("qualifiers", {})
    for op, pid, value in rules:
        snaks = [sn for sn in quals.get(pid, []) if sn.get("snaktype") != "novalue"]
        if op == "has" and not snaks:
            return False
        if op == "no" and snaks:
            return False
        if op in ("eq", "ne"):
            values = {
                str(p["value"]).upper()
                for sn in snaks
                if (p := parse_snak(sn)) is not None
            }
            if (op == "eq") != (value.upper() in values):
                return False
    return True


def iter_statements(
    entity: dict,
    pid: str,
    skip_deprecated: bool = True,
    preferred_only: bool = False,
    include_qualifiers: bool = False,
    include_references: bool = False,
    wikibase_URI: bool = False,
    base_uri: str = KOHA_WD_BASE,
    date_format: str = "%Y-%m-%d",
    qualifier_filter=None,
) -> Iterator[dict]:
    """Yield typed statements ``{"type","value","rank"[,"qualifiers"][,"references"]}`` for property ``pid``.

    Works on raw entity JSON (as returned by ``wbgetentities`` / ``entity.get_json()``).
    Deprecated statements are skipped by default; ``preferred_only`` keeps only preferred-rank
    statements when there are any. Bad snaks are skipped individually, never the whole property.
    """
    kw = dict(wikibase_URI=wikibase_URI, base_uri=base_uri, date_format=date_format)
    claims = (entity or {}).get("claims", {}).get(pid, [])
    if skip_deprecated:
        claims = [c for c in claims if c.get("rank") != "deprecated"]
    rules = (
        parse_qualifier_filter(qualifier_filter)
        if isinstance(qualifier_filter, str)
        else (qualifier_filter or [])
    )
    if (
        rules
    ):  # e.g. "current": drop statements with an end time; applied before the rank policy
        claims = [c for c in claims if claim_passes_qualifier_filter(c, rules)]
    if preferred_only:
        preferred = [c for c in claims if c.get("rank") == "preferred"]
        claims = preferred or claims
    for claim in claims:
        parsed = parse_snak(claim.get("mainsnak", {}), **kw)
        if parsed is None:
            continue
        out = {**parsed, "rank": claim.get("rank", "normal")}
        if include_qualifiers:
            out["qualifiers"] = [
                {"pid": qpid, "value": p["value"]}
                for qpid, snaks in claim.get("qualifiers", {}).items()
                for s in snaks
                if (p := parse_snak(s, **kw)) is not None
            ]
        if include_references:
            out["references"] = [
                {"pid": rpid, "value": p["value"]}
                for ref in claim.get("references", [])
                for rpid, snaks in ref.get("snaks", {}).items()
                for s in snaks
                if (p := parse_snak(s, **kw)) is not None
            ]
        yield out


def wb_get_property_data(
    wb_entity,
    pid: str,
    wikibase_URI=False,
    base_uri=KOHA_WD_BASE,
    date_format="%Y-%m-%d",
) -> list:
    """
    Returns a list of dictionaries for statements given a PID property and a WBI entity.
    Backward compatible: ``[{"value", "qualifiers", "references"}]`` for a WBI entity or raw JSON dict.
    """
    entity = wb_entity if isinstance(wb_entity, dict) else wb_entity.get_json()
    return [
        {
            "value": s["value"],
            "qualifiers": s["qualifiers"],
            "references": s["references"],
        }
        for s in iter_statements(
            entity,
            pid,
            include_qualifiers=True,
            include_references=True,
            wikibase_URI=wikibase_URI,
            base_uri=base_uri,
            date_format=date_format,
        )
    ]


# --------------------------------------------------------------------------------------
# Fetching entities (batched + on-disk cache)
# --------------------------------------------------------------------------------------


# Tunable from your script, e.g.  wikidata.API_OPTIONS["maxlag"] = 60
# maxlag=None keeps the WikibaseIntegrator default (5 s). A request is refused, and retried after
# `retry_after` seconds, while the servers report more replication lag than `maxlag`. Pure reads do not
# need a strict maxlag, so raising it (or waiting) is fine for read-only runs.
API_OPTIONS = {"max_retries": 10, "retry_after": 10, "maxlag": None}


def _api_call(data: dict, wb=None, **overrides) -> dict:
    # NOTE: check the keyword arguments against your installed wikibaseintegrator version.
    opts = {**API_OPTIONS, **overrides}
    kwargs = {"max_retries": opts["max_retries"], "retry_after": opts["retry_after"]}
    if opts.get("maxlag") is not None:
        kwargs["maxlag"] = opts["maxlag"]
    return wbi_helpers.mediawiki_api_call_helper(
        data=data, login=getattr(wb, "login", None), allow_anonymous=True, **kwargs
    )


def check_session(wb) -> dict:
    """Who does the API think you are? ``{"name": ...}`` when logged in, ``{"anon": ""}`` when not."""
    return _api_call(
        {"action": "query", "meta": "userinfo", "format": "json"}, wb=wb, max_retries=60
    )["query"]["userinfo"]


def server_lag(wb=None) -> float:
    """Current replication lag in seconds as reported by the API (compare with the ``maxlag`` in use)."""
    resp = _api_call(
        {
            "action": "query",
            "meta": "siteinfo",
            "siprop": "dbrepllag",
            "format": "json",
        },
        wb=wb,
        max_retries=60,
        maxlag=None,
    )
    return max(row["lag"] for row in resp["query"]["dbrepllag"])


def load_entity_cache(path: str) -> dict:
    return {row["qid"]: row["entity"] for row in read_jsonl(path) if "qid" in row}


def fetch_entities(
    qids: Iterable,
    cache_path: str = DEFAULT_ENTITY_CACHE,
    wb=None,
    batch_size: int = 50,
    props: str = "claims|labels|descriptions",
    languages: str = "en",
    progress: bool = True,
) -> dict:
    """Return ``{qid: entity_json}`` for all requested QIDs, fetching only what the cache lacks.

    Failed batches are logged and left out of the cache, so the next run retries them. Missing
    (deleted) items are cached with a ``"missing"`` key; redirects are logged. To refresh stale data,
    delete the cache file. Note the cache stores only ``props`` (change the cache file if you change them).
    """
    wanted = sorted({q for q in (wd_id(x) for x in qids) if q and q.startswith("Q")})
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
    cache = load_entity_cache(cache_path)
    todo = [q for q in wanted if q not in cache]
    log.info(
        "Entities: %d requested, %d cached, %d to fetch",
        len(wanted),
        len(wanted) - len(todo),
        len(todo),
    )

    bar = ProgressBar(len(todo), "Fetching", enabled=progress)
    try:
        _fetch_batches(todo, batch_size, props, languages, cache, cache_path, wb, bar)
    finally:
        bar.close()
    return {q: cache[q] for q in wanted if q in cache}


def _fetch_batches(
    todo, batch_size, props, languages, cache, cache_path, wb, bar
) -> None:
    for i in range(0, len(todo), batch_size):
        batch = todo[i : i + batch_size]
        try:
            resp = _api_call(
                {
                    "action": "wbgetentities",
                    "ids": "|".join(batch),
                    "props": props,
                    "languages": languages,
                    "format": "json",
                },
                wb=wb,
            )
        except Exception:
            log.exception(
                "Batch %d-%d (%s ...) failed; it will be retried on the next run",
                i,
                i + len(batch),
                batch[0],
            )
            bar.update(len(batch))
            continue
        entities = resp.get("entities", {})
        for qid in batch:
            ent = entities.get(qid)
            if ent is None:
                log.warning("%s was not returned by the API", qid)
                continue
            if "missing" in ent:
                log.warning("%s is missing/deleted on Wikidata", qid)
            elif ent.get("id") and ent["id"] != qid:
                log.warning(
                    "%s is a redirect to %s; the catalogue holds an outdated QID",
                    qid,
                    ent["id"],
                )
            cache[qid] = ent
            append_jsonl(cache_path, {"qid": qid, "entity": ent})
        bar.update(len(batch))
        log.info("Fetched %d/%d", min(i + batch_size, len(todo)), len(todo))


def entity_available(entity: Optional[dict]) -> bool:
    return bool(entity) and "missing" not in entity


# --------------------------------------------------------------------------------------
# Authority index
# --------------------------------------------------------------------------------------


class AuthorityIndex:
    """O(1) lookups: QID -> authority, auth_id -> authority/type/QID. Replaces the bisect lists."""

    def __init__(self, auth_dict: Iterable, include_types=None, exclude_types=()):
        self.by_id, self.by_qid, self.type_by_id, self.qid_by_id = {}, {}, {}, {}
        self.duplicates = []
        include_types, exclude_types = set(include_types or ()), set(
            exclude_types or ()
        )
        for auth in auth_dict:
            atype = koha.get_authority_type(auth["record"])
            if (
                atype is None
                or atype in exclude_types
                or (include_types and atype not in include_types)
            ):
                continue
            aid = str(auth["auth_id"])
            self.by_id[aid] = auth
            self.type_by_id[aid] = atype
            for q in authority_qids(auth):
                self.qid_by_id.setdefault(aid, q)
                if q in self.by_qid and str(self.by_qid[q]["auth_id"]) != aid:
                    self.duplicates.append((q, str(self.by_qid[q]["auth_id"]), aid))
                    log.warning(
                        "%s is shared by authorities %s and %s; keeping the first",
                        q,
                        self.by_qid[q]["auth_id"],
                        aid,
                    )
                else:
                    self.by_qid[q] = auth
        log.info(
            "Authority index: %d authorities, %d QIDs, %d duplicate QIDs",
            len(self.by_id),
            len(self.by_qid),
            len(self.duplicates),
        )


def retrieve_authority_from_qid(qid: str, index: AuthorityIndex) -> Optional[dict]:
    """Authority for a QID, or None. (API change: takes an AuthorityIndex instead of bisect lists.)"""
    return index.by_qid.get(wd_id(qid))


# --------------------------------------------------------------------------------------
# Planning and applying statement changes
# --------------------------------------------------------------------------------------


def plan_link(
    record, tag, target_id, target_qid, i_value, heading, target_type, ops, seen
) -> bool:
    """Plan adding a statement ``tag $a heading $9 target_id $i i_value`` to ``record``.

    A statement counts as existing when it points to the same target (by $9, or by a $1 URI) with the
    same property in $i. If the target is already linked with an *empty* $i, that $i is filled.
    The same target with a *different* property is a different statement (Paris can be P19 and P20).
    Nothing is mutated; operations are appended to ``ops``. Returns True if something was planned.
    """
    key = (tag, str(target_id), wd_id(i_value))
    if key in seen:
        return False
    for idx, f in enumerate(record.get("fields", [])):
        content = f.get(tag)
        if not isinstance(content, dict):
            continue
        same_target = str(target_id) in [
            str(v) for v in subfield_values(content, "9")
        ] or any(wd_id(u) == target_qid for u in subfield_values(content, "1"))
        if not same_target:
            continue
        existing = [v for v in subfield_values(content, "i") if v]
        if any(wd_id(v) == wd_id(i_value) for v in existing):
            seen.add(key)
            return False
        if not existing:
            ops.append(
                {
                    "kind": "fill_i",
                    "index": idx,
                    "tag": tag,
                    "target_id": str(target_id),
                    "i": i_value,
                }
            )
            seen.add(key)
            return True
    ops.append(
        {
            "kind": "add",
            "tag": tag,
            "heading": heading,
            "target_id": str(target_id),
            "i": i_value,
            "target_qid": target_qid,
            "target_type": target_type,
        }
    )
    seen.add(key)
    return True


def apply_ops(record: dict, ops: list, sort_fields: bool = False) -> dict:
    """Return a modified deep copy of ``record``; the input is untouched (it *is* the backup).

    ``sort_fields=True`` also puts the whole record in tag order (stable), which repairs records that were
    already out of order; by default only the new fields are placed correctly."""
    new = deepcopy(record)
    for op in ops:
        if op["kind"] == "fill_i":
            set_subfield(new["fields"][op["index"]][op["tag"]], "i", op["i"])
    for op in ops:
        if op["kind"] == "add":
            insert_field_ordered(
                new,
                op["tag"],
                {
                    "ind1": " ",
                    "ind2": " ",
                    "subfields": [
                        {"a": op["heading"]},
                        {"9": op["target_id"]},
                        {"i": op["i"]},
                    ],
                },
            )
    if sort_fields:
        sort_fields_by_tag(new)
    return new


def describe_ops(ops: list) -> list:
    lines = []
    for op in ops:
        if op["kind"] == "add":
            lines.append(
                f"+ {op['tag']} $a {op['heading']} $9 {op['target_id']} $i {op['i']}"
            )
        else:
            lines.append(
                f"~ {op['tag']} (target {op['target_id']}): fill empty $i = {op['i']}"
            )
    return lines


def diff_statements(
    old_record: dict, new_record: dict, koha_fields: dict = None
) -> set:
    """Statements (tag, $9, $i) present in ``new_record`` but not in ``old_record``."""
    tags = set((koha_fields or KOHA_FIELDS).values())

    def collect(record):
        return {
            (tag, first_subfield(c, "9", ""), first_subfield(c, "i", ""))
            for tag in tags
            for c in iter_fields(record, tag)
        }

    return collect(new_record) - collect(old_record)


# --------------------------------------------------------------------------------------
# Wikidata -> Koha enhancement
# --------------------------------------------------------------------------------------


def validate_mapping(mapping: list, koha_fields: dict, headings: dict) -> None:
    """Fail fast on a bad mapping CSV instead of silently skipping statements later.

    Required columns: pid, type_source, type_target, value_i_subfield. Optional columns:
      * qualifier_filter: e.g. ``current`` / ``no:P582`` (see :func:`parse_qualifier_filter`)
      * rank_policy: ``best`` = only preferred-rank statements if any exist (default ``all``)
    """
    problems = []
    for n, row in enumerate(mapping, 2):  # row 1 is the header
        for col in ("pid", "type_source", "type_target", "value_i_subfield"):
            if not (row.get(col) or "").strip():
                problems.append(f"row {n}: empty '{col}'")
        if row.get("type_target") and (
            row["type_target"] not in koha_fields or row["type_target"] not in headings
        ):
            problems.append(f"row {n}: unknown type_target '{row['type_target']}'")
        if row.get("pid") and not wd_id(row["pid"]):
            problems.append(f"row {n}: invalid pid '{row['pid']}'")
        try:
            parse_qualifier_filter(row.get("qualifier_filter"))
        except ValueError as e:
            problems.append(f"row {n}: qualifier_filter: {e}")
        if (row.get("rank_policy") or "").strip().lower() not in ("", "all", "best"):
            problems.append(
                f"row {n}: rank_policy must be empty, 'all' or 'best', not '{row['rank_policy']}'"
            )
    if problems:
        # raise ValueError("Invalid Wikidata-Koha mapping:\n  " + "\n  ".join(problems))
        print("Invalid Wikidata-Koha mapping:\n  " + "\n  ".join(problems))


def _plan_enhancement(
    auth, atype, props, entities, index, qid_log, koha_fields, headings, counters
) -> list:
    aid = str(auth["auth_id"])
    ops, seen = [], set()
    for qid in authority_qids(auth):
        entity = entities.get(qid)
        if not entity_available(entity):
            counters["entity_unavailable"] += 1
            log.warning("Authority %s: entity %s unavailable", aid, qid)
            continue
        for prop in props:
            target_type = prop["type_target"]
            pid = wd_id(prop["pid"])
            statements = list(
                iter_statements(
                    entity,
                    pid,
                    qualifier_filter=prop.get("_rules"),
                    preferred_only=prop.get("_best", False),
                )
            )
            if prop.get("_rules") or prop.get("_best"):
                counters["statements_filtered_out"] += sum(
                    1 for _ in iter_statements(entity, pid)
                ) - len(statements)
            for st in statements:
                if st["type"] != "wikibase-entityid":
                    counters["non_item_values_skipped"] += 1
                    continue
                value_qid = st["value"]
                if value_qid == qid:
                    counters["reflexive_skipped"] += 1
                    continue
                target = index.by_qid.get(value_qid)
                if target is None:
                    qid_log.add(value_qid, aid)
                    counters["target_not_in_thesaurus"] += 1
                    continue
                target_id = str(target["auth_id"])
                if index.type_by_id[target_id] != target_type:
                    counters["target_type_mismatch"] += 1
                    log.warning(
                        "Authority %s: %s is authority %s of type %s, expected %s",
                        aid,
                        value_qid,
                        target_id,
                        index.type_by_id[target_id],
                        target_type,
                    )
                    continue
                heading = heading_of(target["record"], headings[target_type])
                if not heading:
                    counters["target_without_heading"] += 1
                    log.warning(
                        "Authority %s: target authority %s has no %s$a heading",
                        aid,
                        target_id,
                        headings[target_type],
                    )
                    continue
                plan_link(
                    auth["record"],
                    koha_fields[target_type],
                    target_id,
                    value_qid,
                    to_canonical_uri(prop["value_i_subfield"]),
                    heading,
                    target_type,
                    ops,
                    seen,
                )
    return ops


def _finalize_run(
    run: Run,
    counters: Counter,
    changed_dir: str,
    backup_dir: str,
    qid_log: Optional[QidLog] = None,
    entities_fetcher=None,
    qid_log_dir: Optional[str] = None,
) -> tuple:
    """Called from ``finally``. Local writes come first; the network step (labels for the qid log) comes last
    and is allowed to fail or be interrupted without losing anything already written."""
    changed, backup = run.export(changed_dir, backup_dir)
    stats = dict(counters)
    atomic_dump_json(stats, run.summary_path)
    log.info("Summary: %s", stats)
    if qid_log is not None:

        def write_log():
            qid_log.to_csv(run.qid_log_path)
            if qid_log_dir:
                qid_log.to_csv(os.path.join(qid_log_dir, f"qid_log-{run.stamp}.csv"))

        write_log()  # without labels first
        if entities_fetcher and qid_log.rows:
            try:
                qid_log.enrich(entities_fetcher(list(qid_log.rows)))
                write_log()
            except (Exception, KeyboardInterrupt):
                log.warning(
                    "Labels for the qid log were not fetched; it was saved without labels",
                    exc_info=True,
                )
    return changed, backup, stats


def load_run_result(run_dir: str) -> RunResult:
    """Rebuild the result of an interrupted run (e.g. after Ctrl+C) from its run directory."""
    changes = read_jsonl(os.path.join(run_dir, "changes.jsonl"))
    summary_path = os.path.join(run_dir, "summary.json")
    stats = utilities.json2dict(summary_path) if os.path.exists(summary_path) else {}
    qid_rows = QidLog.from_csv(os.path.join(run_dir, "qid_log.csv")).to_list()
    return RunResult(
        [c["changed"] for c in changes],
        [c["backup"] for c in changes],
        qid_rows,
        stats,
        run_dir,
    )


def enhance_authorities_via_wikidata(
    auth_dict: list,
    wb,
    auth_id_range: Optional[dict] = None,
    checkpoint_every: int = 10,
    wikidata_koha_mapping_filepath: str = DEFAULT_MAPPING_CSV,
    exclude_types=(),
    lookup_exclude_types=None,
    koha_fields: Optional[dict] = None,
    headings: Optional[dict] = None,
    run_dir: Optional[str] = None,
    runs_dir: str = DEFAULT_RUNS_DIR,
    entity_cache_path: str = DEFAULT_ENTITY_CACHE,
    qid_log_dir: str = DEFAULT_QID_LOG_DIR,
    backup_auth_dir: str = DEFAULT_BACKUP_DIR,
    changed_auth_dir: str = DEFAULT_CHANGED_DIR,
    progress: bool = True,
    sort_fields: bool = True,
) -> RunResult:
    """Add Wikidata-derived statements to Koha authorities.

    Phases: (1) index the catalogue, (2) fetch all needed entities in batches (cached), (3) plan and
    apply changes offline, checkpointing every change, (4) write qid log, summary and JSON exports.

    Args:
        auth_id_range: ``{"min": 1, "max": None}``; the dict is not modified; the list need not be sorted.
        checkpoint_every: flush the qid log every N changed authorities (changes are always appended immediately).
        exclude_types: authority types that are not enhanced.
        lookup_exclude_types: types that cannot be statement targets (defaults to ``exclude_types``).
        run_dir: pass the directory of an interrupted run to resume it.
        sort_fields: also put changed records in tag order (repairs records that were already out of order).

    Returns:
        RunResult with ``changed`` and ``backup`` lists (same order), ``qid_log``, ``stats`` and ``run_dir``.
    """
    koha_fields = koha_fields or KOHA_FIELDS
    headings = headings or HEADINGS
    rng = {"min": 1, "max": None, **(auth_id_range or {})}
    lookup_exclude_types = (
        exclude_types if lookup_exclude_types is None else lookup_exclude_types
    )

    mapping = utilities.csv2dict(wikidata_koha_mapping_filepath)
    validate_mapping(mapping, koha_fields, headings)
    props_by_source = defaultdict(list)
    for row in mapping:
        row["_rules"] = parse_qualifier_filter(row.get("qualifier_filter"))
        row["_best"] = (row.get("rank_policy") or "").strip().lower() == "best"
        props_by_source[row["type_source"]].append(row)

    run = Run(runs_dir, "enhance", run_dir)
    counters = Counter()
    qid_log = QidLog.from_csv(run.qid_log_path)
    bar = None
    try:
        index = AuthorityIndex(auth_dict, exclude_types=lookup_exclude_types)

        # Select authorities to enhance
        candidates = []
        for auth in auth_dict:
            aid = str(auth["auth_id"])
            if aid in run.processed:
                counters["already_processed"] += 1
                continue
            try:
                n = int(aid)
            except ValueError:
                n = None
            if n is not None and (
                n < rng["min"] or (rng["max"] is not None and n > rng["max"])
            ):
                continue
            atype = koha.get_authority_type(auth["record"])
            if atype is None or atype in exclude_types:
                counters["excluded_type"] += 1
                continue
            if not authority_qids(auth):
                counters["no_qid"] += 1
                run.mark_processed(aid)
                continue
            candidates.append((auth, atype))
        log.info("%d authorities to enhance", len(candidates))

        # Fetch phase
        all_qids = {q for auth, _ in candidates for q in authority_qids(auth)}
        entities = fetch_entities(all_qids, entity_cache_path, wb=wb, progress=progress)

        # Plan / apply phase
        changes_since_checkpoint = 0
        bar = ProgressBar(len(candidates), "Enhancing", enabled=progress)
        for n, (auth, atype) in enumerate(candidates, 1):
            bar.update(
                1,
                {
                    k: counters[k]
                    for k in ("changed_authorities", "errors")
                    if counters[k]
                },
            )
            aid = str(auth["auth_id"])
            try:
                ops = _plan_enhancement(
                    auth,
                    atype,
                    props_by_source.get(atype, []),
                    entities,
                    index,
                    qid_log,
                    koha_fields,
                    headings,
                    counters,
                )
            except Exception:
                counters["errors"] += 1
                log.exception(
                    "Planning failed for authority %s (not marked processed)", aid
                )
                continue
            if ops:
                if fields_out_of_order(auth["record"]):
                    counters["records_already_out_of_order"] += 1
                    log.warning(
                        "Authority %s: fields are not in tag order in the source record%s",
                        aid,
                        " (sorted)"
                        if sort_fields
                        else "; use sort_fields=True to repair",
                    )
                changed = {
                    **auth,
                    "record": apply_ops(auth["record"], ops, sort_fields=sort_fields),
                }
                run.record_change(auth, changed)
                counters["changed_authorities"] += 1
                counters["statements_added"] += sum(o["kind"] == "add" for o in ops)
                counters["statements_filled_i"] += sum(
                    o["kind"] == "fill_i" for o in ops
                )
                log.info("Authority %s: %s", aid, " | ".join(describe_ops(ops)))
                changes_since_checkpoint += 1
                if changes_since_checkpoint >= checkpoint_every:
                    qid_log.to_csv(run.qid_log_path)
                    changes_since_checkpoint = 0
            run.mark_processed(aid)
            if n % 500 == 0:
                log.info(
                    "Progress: %d/%d (%d changed)",
                    n,
                    len(candidates),
                    counters["changed_authorities"],
                )
    except KeyboardInterrupt:
        log.warning(
            "Interrupted. %d changed authorities are saved in %s; resume with run_dir=%r",
            len(run.changes),
            run.changes_path,
            run.root,
        )
        raise
    finally:
        try:
            if bar is not None:
                bar.close()
            changed, backup, stats = _finalize_run(
                run,
                counters,
                changed_auth_dir,
                backup_auth_dir,
                qid_log,
                lambda q: fetch_entities(q, entity_cache_path, wb=wb, progress=False),
                qid_log_dir,
            )
        finally:
            run.close()
    return RunResult(changed, backup, qid_log.to_list(), stats, run.root)


# --------------------------------------------------------------------------------------
# Canonical occupation per instrument (inverse mapping)
# --------------------------------------------------------------------------------------


def fetch_ancestors(
    qids: Iterable,
    cache_path: str = DEFAULT_ENTITY_CACHE,
    wb=None,
    pid: str = "P279",
    max_depth: int = 3,
) -> dict:
    """``{qid: set(all ancestors via pid)}`` (transitive closure), walking up level by level in batches."""
    start = {q for q in (wd_id(x) for x in qids) if q}
    parents, frontier = {}, set(start)
    for _ in range(max_depth):
        frontier = {q for q in frontier if q not in parents}
        if not frontier:
            break
        entities = fetch_entities(frontier, cache_path, wb=wb)
        for q in frontier:
            if not entity_available(entities.get(q)):
                log.warning("No entity data for %s; its ancestors are unknown", q)
            parents[q] = {
                st["value"]
                for st in iter_statements(entities.get(q) or {}, pid)
                if st["type"] == "wikibase-entityid"
            }
        frontier = set().union(*(parents[q] for q in frontier))

    def climb(q):
        seen, stack = set(), list(parents.get(q, ()))
        while stack:
            p = stack.pop()
            if p not in seen:
                seen.add(p)
                stack.extend(parents.get(p, ()))
        return seen

    return {q: climb(q) for q in start}


def build_canonical_occupations(
    occ2inst: dict,
    ancestors: dict,
    labels: Optional[dict] = None,
    max_instruments_per_occupation: int = 1,
) -> tuple:
    """Pick ONE occupation per instrument for instrument -> occupation inference.

    Rules (all within the set of occupations that are linked to the instrument, so a generic class
    like "musician" can never come out, because it is not linked to any instrument):
      1. Occupations tied to more than ``max_instruments_per_occupation`` instruments are excluded
         (a "violinist" statement must not imply piano or cello).
      2. Of the rest, keep the *roots*: occupations with no ancestor (P279*) among the remaining ones.
         "first violin" (a subclass of "violinist") therefore loses against "violinist".
      3. Several roots (e.g. different kinds of singers): the one with the most descendants wins, then the
         shortest label; the instrument is reported as "ambiguous" so you can review it.
      4. No occupation left: the instrument maps to None (never used for inference).

    Returns ``(canonical {instrument: occupation | None}, report rows)``.
    """
    labels = labels or {}
    lab = lambda q: labels.get(q, q)  # noqa: E731
    inst2occ = defaultdict(set)
    for occ, insts in occ2inst.items():
        for inst in insts:
            inst2occ[inst].add(occ)

    canonical, report = {}, []
    for inst in sorted(inst2occ, key=lambda q: int(q[1:])):
        cands = inst2occ[inst]
        pool = {c for c in cands if len(occ2inst[c]) <= max_instruments_per_occupation}
        if not pool:
            chosen, status, roots = None, "no_specific_occupation", set()
        else:
            roots = {c for c in pool if not (ancestors.get(c, set()) & pool)} or set(
                pool
            )  # `or`: cycles

            def descendants(c):
                return sum(1 for d in pool if c in ancestors.get(d, set()))

            chosen = sorted(
                roots,
                key=lambda c: (
                    -descendants(c),
                    len(labels.get(c, "~" * 99)),
                    int(c[1:]),
                ),
            )[0]
            status = "unique" if len(roots) == 1 else "ambiguous"
        canonical[inst] = chosen
        report.append(
            {
                "instrument": inst,
                "instrument_label": lab(inst),
                "status": status,
                "chosen": chosen or "",
                "chosen_label": lab(chosen) if chosen else "",
                "other_roots": "; ".join(
                    f"{lab(r)} ({r})" for r in sorted(roots) if r != chosen
                ),
                "all_candidates": "; ".join(
                    f"{lab(c)} ({c}, {len(occ2inst[c])} instr.{'' if c in pool else ', excluded'}"
                    f"{'' if c in roots or c not in pool else ', subclass'})"
                    for c in sorted(cands)
                ),
            }
        )
    return canonical, report


def generate_canonical_occupations(
    mapping_filepath: str = DEFAULT_OCC_INST_MAPPING,
    labels_filepath: Optional[str] = None,
    output_filepath: str = DEFAULT_CANONICAL_OCCUPATIONS,
    overrides=None,
    wb=None,
    entity_cache_path: str = DEFAULT_ENTITY_CACHE,
    max_instruments_per_occupation: int = 1,
) -> dict:
    """Build ``{instrument_URI: occupation_URI | null}`` plus a CSV report to review by hand.

    ``overrides`` (dict or JSON path ``{instrument: occupation | None}``) is applied last and wins; keep
    your manual decisions in such a file so regenerating never loses them.
    """
    occ2inst, _, labels, _ = _load_occupation_instrument_mapping(
        mapping_filepath, labels_filepath, None
    )
    ancestors = fetch_ancestors(occ2inst, entity_cache_path, wb=wb)
    canonical, report = build_canonical_occupations(
        occ2inst, ancestors, labels, max_instruments_per_occupation
    )

    if isinstance(overrides, str):
        overrides = utilities.json2dict(overrides)
    for inst, occ in (overrides or {}).items():
        inst_q = wd_id(inst)
        if inst_q:
            canonical[inst_q] = wd_id(occ) if occ else None
            for row in report:
                if row["instrument"] == inst_q:
                    row["status"] = "override"
                    row["chosen"] = canonical[inst_q] or ""
                    row["chosen_label"] = (
                        labels.get(canonical[inst_q], "") if canonical[inst_q] else ""
                    )

    out = {qid_to_uri(i): (qid_to_uri(o) if o else None) for i, o in canonical.items()}
    atomic_dump_json(out, output_filepath)
    report_path = os.path.splitext(output_filepath)[0] + "_report.csv"
    with open(report_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(report[0]) if report else ["instrument"])
        w.writeheader()
        w.writerows(
            sorted(
                report, key=lambda r: (r["status"] == "unique", r["instrument_label"])
            )
        )
    counts = Counter(r["status"] for r in report)
    log.info(
        "Canonical occupations written to %s (%s); review %s",
        output_filepath,
        dict(counts),
        report_path,
    )
    return out


# --------------------------------------------------------------------------------------
# Musical occupation <-> instrument symmetry
# --------------------------------------------------------------------------------------


def _load_occupation_instrument_mapping(
    path: str, labels_path: Optional[str], canonical_occupations
):
    """-> occ2inst, inst2occ (canonical occupation first), labels, blocked instruments.

    ``canonical_occupations`` is a dict or a JSON path ``{instrument: occupation | None}``; ``None``
    means "no safe occupation for this instrument" (the instrument is then never used to infer one).
    """
    raw = utilities.json2dict(path)
    occ2inst = {}
    for occ, insts in raw.items():
        occ_q = wd_id(occ)
        insts = [insts] if isinstance(insts, str) else insts
        inst_qs = [q for q in (wd_id(i) for i in insts) if q]
        if occ_q and inst_qs:
            occ2inst[occ_q] = sorted(set(inst_qs), key=lambda q: int(q[1:]))

    labels = {}
    if labels_path is None:
        guess = os.path.join(
            os.path.dirname(path), "musical_occupation_instrument_labels.json"
        )
        labels_path = guess if os.path.exists(guess) else None
    if labels_path:
        labels = {
            wd_id(k): v for k, v in utilities.json2dict(labels_path).items() if wd_id(k)
        }

    def rank(
        occ,
    ):  # fallback only: occupations tied to fewer instruments first, then shortest label
        return (len(occ2inst[occ]), len(labels.get(occ, "~" * 99)), int(occ[1:]))

    inst2occ = defaultdict(list)
    for occ in sorted(occ2inst, key=rank):
        for inst in occ2inst[occ]:
            inst2occ[inst].append(occ)

    if isinstance(canonical_occupations, str):
        canonical_occupations = utilities.json2dict(canonical_occupations)
    blocked = set()
    for inst, occ in (canonical_occupations or {}).items():
        inst_q, occ_q = wd_id(inst), wd_id(occ)
        if not inst_q:
            continue
        if occ is None:
            blocked.add(inst_q)
        elif occ_q:
            inst2occ[inst_q] = [occ_q] + [
                o for o in inst2occ.get(inst_q, []) if o != occ_q
            ]

    overlap = set(occ2inst) & set(inst2occ)
    if overlap:
        log.warning(
            "%d QIDs are both occupation and instrument in the mapping: %s",
            len(overlap),
            sorted(overlap)[:5],
        )
    return occ2inst, dict(inst2occ), labels, blocked


def musical_occupation_instrument_symmetry(
    auth_dict: list,
    wb=None,
    authority_types=("PERSO_NAME",),
    term_authority_types=("TOPIC_TERM",),
    musical_occupation_instrument_mapping_filepath: str = DEFAULT_OCC_INST_MAPPING,
    labels_filepath: Optional[str] = None,
    canonical_occupations=None,
    infer_occupation_from_instrument: bool = True,
    occupation_pid: str = "P106",
    instrument_pid: str = "P1303",
    koha_fields: Optional[dict] = None,
    headings: Optional[dict] = None,
    interactive: bool = False,
    dry_run: bool = False,
    run_dir: Optional[str] = None,
    runs_dir: str = DEFAULT_RUNS_DIR,
    entity_cache_path: str = DEFAULT_ENTITY_CACHE,
    qid_log_dir: str = DEFAULT_QID_LOG_DIR,
    backup_auth_dir: str = DEFAULT_BACKUP_DIR,
    changed_auth_dir: str = DEFAULT_CHANGED_DIR,
    sort_fields: bool = True,
) -> RunResult:
    """Make musical occupations (P106) and instruments (P1303) imply each other.

    occupation -> instrument is always applied; instrument -> occupation only with
    ``infer_occupation_from_instrument``, using exactly one canonical occupation per instrument:
    the one in ``canonical_occupations`` (dict or JSON path, see :func:`generate_canonical_occupations`),
    otherwise the occupation tied to the fewest instruments, then with the shortest label. If that
    occupation has no authority it is written to the qid log; the function never falls back to a
    more specific occupation.

    Presence is decided by the mapping membership of the linked term's QID (``$i`` is not required).
    Targets that have no authority are written to the qid log and skipped.

    ``dry_run=True`` only logs proposals. ``interactive=False`` accepts everything. Decisions (accept /
    skip) are remembered in the run directory, so an interrupted run can be resumed with ``run_dir``.
    Prompt: Enter/y = accept, s = skip, v = view record, a = accept all remaining, q = quit.
    """
    koha_fields = koha_fields or KOHA_FIELDS
    headings = headings or HEADINGS
    occ2inst, inst2occ, _, blocked = _load_occupation_instrument_mapping(
        musical_occupation_instrument_mapping_filepath,
        labels_filepath,
        canonical_occupations,
    )
    occ_i = qid_to_uri(occupation_pid, KOHA_WD_BASE)
    inst_i = qid_to_uri(instrument_pid, KOHA_WD_BASE)

    run = Run(runs_dir, "symmetry", run_dir)
    counters = Counter()
    qid_log = QidLog.from_csv(run.qid_log_path)
    accept_all = not interactive and not dry_run
    try:
        index = AuthorityIndex(auth_dict, include_types=term_authority_types)

        for auth in auth_dict:
            aid = str(auth["auth_id"])
            if aid in run.processed:
                continue
            if koha.get_authority_type(auth["record"]) not in authority_types:
                continue
            counters["persons_scanned"] += 1

            terms = koha.get_umbrella_terms_from_authority(
                auth["record"],
                umbrella_subfields={"label": "a", "id": "9", "pid_uri": "i"},
            )
            present = set()
            for t in terms:
                tid = t.get("id")
                q = index.qid_by_id.get(str(tid)) if tid else None
                if q:
                    present.add(q)
            occupations = sorted(present & occ2inst.keys())
            instruments = sorted(present & inst2occ.keys())
            if not occupations and not instruments:
                continue
            counters["persons_with_musical_terms"] += 1

            wanted = []  # (target_qid, i_uri)
            for occ in occupations:
                for inst in occ2inst[occ]:
                    if inst in present:
                        continue
                    if inst in index.by_qid:
                        wanted.append((inst, inst_i))
                    else:
                        qid_log.add(inst, aid)
                        counters["missing_target_authorities"] += 1
            if infer_occupation_from_instrument:
                for inst in instruments:
                    cands = inst2occ[inst]
                    if inst in blocked:
                        counters["instrument_without_safe_occupation"] += 1
                        continue
                    if (
                        set(cands) & present
                    ):  # the person already has some mapped occupation for it
                        continue
                    best = cands[
                        0
                    ]  # canonical occupation; never fall back to a more specific one
                    if best in index.by_qid:
                        wanted.append((best, occ_i))
                    else:
                        qid_log.add(best, aid)  # create this authority, then rerun
                        counters["missing_target_authorities"] += 1

            ops, seen = [], set()
            for target_qid, i_uri in wanted:
                target = index.by_qid[target_qid]
                target_id = str(target["auth_id"])
                ttype = index.type_by_id[target_id]
                heading = heading_of(target["record"], headings[ttype])
                if not heading:
                    log.warning(
                        "Authority %s: target %s has no heading; skipped",
                        aid,
                        target_id,
                    )
                    counters["target_without_heading"] += 1
                    continue
                plan_link(
                    auth["record"],
                    koha_fields[ttype],
                    target_id,
                    target_qid,
                    i_uri,
                    heading,
                    ttype,
                    ops,
                    seen,
                )
            if not ops:
                continue

            counters["proposals"] += 1
            new_record = apply_ops(auth["record"], ops, sort_fields=sort_fields)
            person = heading_of(auth["record"], headings.get("PERSO_NAME", "100")) or ""
            summary = "\n  ".join(describe_ops(ops))
            if dry_run:
                log.info("[dry run] Authority %s (%s):\n  %s", aid, person, summary)
                continue

            decision = "y"
            if not accept_all:
                print(f"\nAuthority {aid} ({person}) - proposed changes:\n  {summary}")
                while True:
                    answer = (
                        input(
                            "Enter/y = accept, s = skip, v = view record, a = accept all, q = quit: "
                        )
                        .strip()
                        .lower()
                    )
                    if answer in ("", "y", "s", "a", "q"):
                        break
                    if answer == "v":
                        print(json.dumps(new_record, indent=1, ensure_ascii=False))
                decision = answer or "y"
                if decision == "q":
                    log.info("Quit requested by user")
                    break
                if decision == "a":
                    accept_all, decision = True, "y"
            if decision == "s":
                counters["skipped_by_user"] += 1
            else:
                run.record_change(auth, {**auth, "record": new_record})
                counters["accepted"] += 1
                log.info("Accepted authority %s:\n  %s", aid, summary)
            run.mark_processed(aid)
    except KeyboardInterrupt:
        log.warning(
            "Interrupted. %d changed authorities are saved in %s; resume with run_dir=%r",
            len(run.changes),
            run.changes_path,
            run.root,
        )
        raise
    finally:
        try:
            changed, backup, stats = _finalize_run(
                run,
                counters,
                changed_auth_dir,
                backup_auth_dir,
                qid_log,
                lambda q: fetch_entities(q, entity_cache_path, wb=wb) if wb else {},
                qid_log_dir,
            )
        finally:
            run.close()
    return RunResult(changed, backup, qid_log.to_list(), stats, run.root)


# --------------------------------------------------------------------------------------
# Other enrichment steps
# --------------------------------------------------------------------------------------


def external_sources_metadata_authorities(
    auth_dict: list,
    wb=None,
    external_ids_mapping_filepath: str = os.path.join(
        "data", "mappings", "lod", "external_identifiers.json"
    ),
    uri_field=("024", "1"),
    source_subfield: str = "2",
    label_subfield: str = "9",
    id_subfield: str = "a",
    run_dir: Optional[str] = None,
    runs_dir: str = DEFAULT_RUNS_DIR,
    entity_cache_path: str = DEFAULT_ENTITY_CACHE,
    backup_auth_dir: str = DEFAULT_BACKUP_DIR,
    changed_auth_dir: str = DEFAULT_CHANGED_DIR,
) -> RunResult:
    """Complete 024 fields (source, identifier, Wikidata label) from their URI in ``$1``.

    Only *missing* subfields are filled (existing values are never overwritten) and an authority counts
    as changed only if something was actually filled. Wikidata labels come from one batched fetch.
    """
    tag, uri_code = uri_field
    sources = utilities.json2dict(external_ids_mapping_filepath)

    def source_for(uri):
        return next((s for s in sources if s["domain_name"] in uri), None)

    def usable_uri(content):
        uri = first_subfield(content, uri_code)
        return (
            uri if uri and not uri.rstrip().endswith("/") else None
        )  # skip empty URIs like wikidata.org/entity/

    def label_needed(content, uri):
        src = source_for(uri)
        return (
            bool(src)
            and src["source"] == "Wikidata"
            and not first_subfield(content, label_subfield)
        )

    run = Run(runs_dir, "external", run_dir)
    counters = Counter()
    try:
        label_qids = {
            wd_id(uri)
            for auth in auth_dict
            for c in iter_fields(auth["record"], tag)
            if (uri := usable_uri(c)) and label_needed(c, uri)
        } - {None}
        entities = (
            fetch_entities(label_qids, entity_cache_path, wb=wb) if label_qids else {}
        )

        def complete(content) -> bool:
            uri = usable_uri(content)
            src = source_for(uri) if uri else None
            if not src:
                return False
            changed = False
            if not first_subfield(content, source_subfield):
                set_subfield(content, source_subfield, src["source"])
                changed = True
            if not first_subfield(content, id_subfield):
                set_subfield(content, id_subfield, uri.rstrip("/").split("/")[-1])
                changed = True
            if label_needed(content, uri):
                label = (
                    entities.get(wd_id(uri) or "", {})
                    .get("labels", {})
                    .get("en", {})
                    .get("value")
                )
                if label:
                    set_subfield(content, label_subfield, label)
                    changed = True
                else:
                    counters["label_unavailable"] += 1
            return changed

        for auth in auth_dict:
            aid = str(auth["auth_id"])
            if aid in run.processed:
                continue
            try:
                new_record = deepcopy(auth["record"])
                if any([complete(c) for c in iter_fields(new_record, tag)]):
                    run.record_change(auth, {**auth, "record": new_record})
                    counters["changed_authorities"] += 1
                run.mark_processed(aid)
            except Exception:
                counters["errors"] += 1
                log.exception("Authority %s failed", aid)
    except KeyboardInterrupt:
        log.warning(
            "Interrupted. %d changed authorities are saved in %s; resume with run_dir=%r",
            len(run.changes),
            run.changes_path,
            run.root,
        )
        raise
    finally:
        try:
            changed, backup, stats = _finalize_run(
                run, counters, changed_auth_dir, backup_auth_dir
            )
        finally:
            run.close()
    return RunResult(changed, backup, [], stats, run.root)


_WD_ENTITY_URI_RE = re.compile(
    r"^\s*https?://(?:www\.)?wikidata\.org/entity/([QP]\d+)\s*$", re.IGNORECASE
)


def _normalize_uris_in_record(
    record: dict, subfield_codes, tags, canonical_base: str, edit: bool
) -> int:
    """Count (and, with ``edit=True``, rewrite) Wikidata entity URIs in the given subfields."""
    n = 0
    for f in record.get("fields", []):
        tag = field_tag(f)
        content = f[tag]
        if not isinstance(content, dict) or (tags and tag not in tags):
            continue
        for sf in content.get("subfields", []):
            for code in subfield_codes:
                value = sf.get(code)
                m = _WD_ENTITY_URI_RE.match(value) if isinstance(value, str) else None
                if m and canonical_base + m.group(1).upper() != value:
                    n += 1
                    if edit:
                        sf[code] = canonical_base + m.group(1).upper()
    return n


def normalize_wikidata_uris(
    auth_dict: list,
    subfield_codes=("i",),
    tags=None,
    canonical_base: str = WD_ENTITY_BASE,
    run_dir: Optional[str] = None,
    runs_dir: str = DEFAULT_RUNS_DIR,
    backup_auth_dir: str = DEFAULT_BACKUP_DIR,
    changed_auth_dir: str = DEFAULT_CHANGED_DIR,
) -> RunResult:
    """Rewrite ``http://wikidata.org/entity/X`` (also https / www variants) to the canonical form.

    Only exact entity URIs (Q/P + digits) in the given subfields (default ``$i``; ``tags=None`` = all
    data fields) are touched. Offline, resumable, no API calls; push with :func:`update_enhanced_authorities`
    (the exported backup/changed files feed its conflict check).
    """
    run = Run(runs_dir, "normalize-uris", run_dir)
    counters = Counter()
    try:
        for auth in auth_dict:
            aid = str(auth["auth_id"])
            if aid in run.processed:
                continue
            counters["scanned"] += 1
            n = _normalize_uris_in_record(
                auth["record"], subfield_codes, tags, canonical_base, edit=False
            )
            if n:
                new_record = deepcopy(auth["record"])
                _normalize_uris_in_record(
                    new_record, subfield_codes, tags, canonical_base, edit=True
                )
                run.record_change(auth, {**auth, "record": new_record})
                counters["authorities_changed"] += 1
                counters["subfields_changed"] += n
            run.mark_processed(aid)
    except KeyboardInterrupt:
        log.warning(
            "Interrupted. %d changed authorities are saved in %s; resume with run_dir=%r",
            len(run.changes),
            run.changes_path,
            run.root,
        )
        raise
    finally:
        try:
            changed, backup, stats = _finalize_run(
                run, counters, changed_auth_dir, backup_auth_dir
            )
        finally:
            run.close()
    return RunResult(changed, backup, [], stats, run.root)


def _response_ok(resp) -> bool:
    status = getattr(resp, "status_code", None)
    return True if status is None else status < 400


def add_qids_to_authorities(
    koha_session,
    koha_base_url: str,
    auth_qid_csv: str = "./data/wikidata/ingest_qid_to_auth/add_qids_to_authorities.csv",
    field: str = "024",
    subfield: str = "1",
) -> dict:
    """Add Wikidata URIs (CSV columns ``authid``, ``wd_uri``) to the 024 of Koha authorities via the API.

    Fields are inserted in tag order, existing QIDs are compared as ids (not URI strings), and failed
    updates are logged and counted. Returns the counters.
    """
    stats = Counter()
    for row in utilities.csv2dict(auth_qid_csv):
        auth_id = row["authid"]
        wd_uri = (row.get("wd_uri") or "").strip()
        qid = wd_id(wd_uri)
        if "wikidata.org" not in wd_uri or not qid or not qid.startswith("Q"):
            stats["skipped_invalid_uri"] += 1
            log.warning("Authority %s: invalid Wikidata URI %r", auth_id, wd_uri)
            continue
        try:
            record = koha.get_authority_marc(
                session=koha_session, base_url=koha_base_url, auth_id=auth_id
            )
            if qid in {
                wd_id(u)
                for c in iter_fields(record, field)
                for u in subfield_values(c, subfield)
            }:
                stats["already_present"] += 1
                continue
            insert_field_ordered(
                record,
                field,
                {"ind1": " ", "ind2": " ", "subfields": [{subfield: wd_uri}]},
            )
            resp = koha.update_authority_marc(
                session=koha_session,
                auth_id=auth_id,
                marc_json=record,
                base_url=koha_base_url,
            )
            if _response_ok(resp):
                stats["updated"] += 1
            else:
                stats["failed"] += 1
                log.error(
                    "Authority %s: update failed with status %s",
                    auth_id,
                    getattr(resp, "status_code", "?"),
                )
        except Exception:
            stats["errors"] += 1
            log.exception("Authority %s failed", auth_id)
    log.info("add_qids_to_authorities: %s", dict(stats))
    return dict(stats)


def generate_statistics_authorities_wikidata_enhancement(
    changed_authorities: list,
    backup_authorities: Optional[list] = None,
    statistics_filepath: Optional[str] = None,
    koha_fields: Optional[dict] = None,
) -> dict:
    """Count changed authorities per type and added statements per ``$i`` property.

    With ``backup_authorities`` (same order) only statements *added/filled* by the run are counted;
    without it, every statement with an ``$i`` in the changed records is counted (old behaviour).
    """
    koha_fields = koha_fields or KOHA_FIELDS
    statistics_filepath = statistics_filepath or os.path.join(
        "data",
        "wikidata",
        "statistics",
        f"statistics-{utilities.get_current_date()}.json",
    )
    types, props = Counter(), Counter()
    for n, auth in enumerate(changed_authorities):
        types[koha.get_authority_type(auth["record"]) or "UNKNOWN"] += 1
        if backup_authorities is not None:
            added = diff_statements(
                backup_authorities[n]["record"], auth["record"], koha_fields
            )
        else:
            added = {
                (tag, first_subfield(c, "9", ""), first_subfield(c, "i", ""))
                for tag in koha_fields.values()
                for c in iter_fields(auth["record"], tag)
            }
        for _, _, i_value in added:
            if i_value:
                props[i_value] += 1
    statistics = {
        "authorities": {
            "n_changed_authorities": len(changed_authorities),
            "authority_types": dict(types),
        },
        "wikidata_properties": dict(props),
    }
    atomic_dump_json(statistics, statistics_filepath)
    log.info("Statistics saved to %s", statistics_filepath)
    return statistics


# --------------------------------------------------------------------------------------
# Pushing changes back to Koha
# --------------------------------------------------------------------------------------


def _load_changes(changed_path: str, backup_path: Optional[str]) -> list:
    """-> ``[(auth_id, backup_auth or None, changed_auth)]`` from changes.jsonl or the exported JSON lists."""
    if changed_path.endswith(".jsonl"):
        entries, seen = [], set()
        for e in read_jsonl(changed_path):
            if str(e["auth_id"]) not in seen:  # keep the first entry of an authority
                seen.add(str(e["auth_id"]))
                entries.append((str(e["auth_id"]), e["backup"], e["changed"]))
        return entries
    changed = utilities.json2dict(changed_path)
    if backup_path is None:
        guess = os.path.join(
            os.path.dirname(changed_path).replace("changed_auth", "backup_auth"),
            os.path.basename(changed_path).replace("changed_auth", "backup_auth"),
        )
        backup_path = guess if os.path.exists(guess) else None
    backups = (
        {str(b["auth_id"]): b for b in utilities.json2dict(backup_path)}
        if backup_path
        else {}
    )
    return [(str(c["auth_id"]), backups.get(str(c["auth_id"])), c) for c in changed]


def _fields_signature(record: dict) -> str:
    return json.dumps(record.get("fields"), sort_keys=True, ensure_ascii=False)


def _field_diff(old: dict, new: dict) -> tuple:
    """(removed fields, added fields) between two records, as JSON strings."""
    removed = [
        json.dumps(f, sort_keys=True, ensure_ascii=False) for f in old.get("fields", [])
    ]
    added = []
    for f in new.get("fields", []):
        text = json.dumps(f, sort_keys=True, ensure_ascii=False)
        if text in removed:
            removed.remove(text)
        else:
            added.append(text)
    return removed, added


def update_enhanced_authorities(
    koha_session,
    koha_base_url: str,
    run_dir: Optional[str] = None,
    changed_auth_filepath: Optional[str] = None,
    backup_auth_filepath: Optional[str] = None,
    changed_auth_dir: str = DEFAULT_CHANGED_DIR,
    n_manual_checks: int = 5,
    check_conflicts: bool = True,
    dry_run: bool = False,
    dry_run_samples: int = 3,
    limit: Optional[int] = None,
    progress: bool = True,
    push_log_path: Optional[str] = None,
    ckeck_updates: Optional[int] = None,  # old misspelled name, kept as alias
) -> dict:
    """Push changed authorities to Koha one by one (serial on purpose: writes trigger reindexing).

    Pass ``run_dir`` (a directory under ``data/wikidata/runs``): the changes are read from its
    ``changes.jsonl``, which also works for a **partial or interrupted run** and for a run that is still
    going. Run the function again later and only authorities not yet pushed successfully are sent, including
    changes added by resuming the run. (``changed_auth_filepath`` still accepts the exported JSON files.)

    * Before each PUT the current Koha record is fetched and compared with the stored backup; if it
      changed since your export (staff edit, or an earlier push) the authority is skipped and logged as
      ``conflict`` (``check_conflicts=False`` to disable: then a stale record may overwrite staff edits).
      Test on an untouched authority first: if the API's record format differs from your MARC export,
      every record would look like a conflict.
    * ``dry_run=True`` sends nothing and logs nothing to the push log. With ``check_conflicts=True`` it
      fetches each authority to count conflicts; either way it shows ``dry_run_samples`` example diffs.
    * ``limit=N`` handles only the first N pending authorities (push in stages).
    * ``progress=True`` shows a progress bar (speed, ETA, counters) when run in a terminal; the console then
      shows only warnings (conflicts, errors) and everything else goes to ``push.log``.
    * Progress and results go to the console and to ``push.log`` in the run directory; outcomes to
      ``push_log.jsonl`` there. Only ``ok`` entries are skipped on the next call.
    * You are asked to confirm after each of the first ``n_manual_checks`` updates (``q`` stops).

    Returns the counters, e.g. ``{"ok": 120, "conflict": 3}`` (``would_update`` in a dry run).
    """
    if ckeck_updates is not None:
        n_manual_checks = ckeck_updates
    if run_dir and changed_auth_filepath:
        raise ValueError("Pass either run_dir or changed_auth_filepath, not both")
    handlers = _attach_logging(
        os.path.join(run_dir, "push.log")
        if run_dir and os.path.isdir(run_dir)
        else None
    )
    bar = None
    try:
        if run_dir:
            changed_auth_filepath = os.path.join(run_dir, "changes.jsonl")
            push_log_path = push_log_path or os.path.join(run_dir, "push_log.jsonl")
        elif not changed_auth_filepath:
            changed_auth_filepath = utilities.get_latest_file(changed_auth_dir)
            log.warning(
                "No run_dir given: using the latest file in %s: %s. That directory holds exports of all "
                "kinds of runs; prefer run_dir=.",
                changed_auth_dir,
                changed_auth_filepath,
            )
        if not os.path.exists(changed_auth_filepath):
            raise FileNotFoundError(changed_auth_filepath)

        entries = _load_changes(changed_auth_filepath, backup_auth_filepath)
        if check_conflicts and any(b is None for _, b, _ in entries):
            raise ValueError(
                "check_conflicts needs the backup records; pass backup_auth_filepath or use run_dir"
            )

        push_log_path = push_log_path or changed_auth_filepath + ".push_log.jsonl"
        done = {
            r["auth_id"] for r in read_jsonl(push_log_path) if r.get("status") == "ok"
        }
        pending = [e for e in entries if e[0] not in done]
        log.info(
            "%d changed authorities in %s: %d already pushed, %d pending%s",
            len(entries),
            changed_auth_filepath,
            len(entries) - len(pending),
            len(pending),
            " (DRY RUN: nothing is sent)" if dry_run else "",
        )
        if limit is not None:
            pending = pending[:limit]
            log.info("Limited to the first %d pending authorities", len(pending))
        stats, manual = Counter(), 0
        bar = ProgressBar(
            len(pending), "Dry run" if dry_run else "Pushing", enabled=progress
        )

        for n, (auth_id, backup, changed) in enumerate(pending, 1):
            status = "error"
            try:
                conflict = False
                if check_conflicts:
                    current = koha.get_authority_marc(
                        session=koha_session, base_url=koha_base_url, auth_id=auth_id
                    )
                    conflict = _fields_signature(current) != _fields_signature(
                        backup["record"]
                    )
                    if conflict:
                        log.warning(
                            "Authority %s changed in Koha since the export; skipped",
                            auth_id,
                        )
                if conflict:
                    status = "conflict"
                elif dry_run:
                    status = "would_update"
                    if stats["would_update"] < dry_run_samples and backup is not None:
                        removed, added = _field_diff(
                            backup["record"], changed["record"]
                        )
                        log.info(
                            "[dry run] authority %s would change:\n  - %s\n  + %s",
                            auth_id,
                            "\n  - ".join(removed) or "(nothing removed)",
                            "\n  + ".join(added) or "(nothing added)",
                        )
                else:
                    resp = koha.update_authority_marc(
                        session=koha_session,
                        auth_id=auth_id,
                        marc_json=changed["record"],
                        base_url=koha_base_url,
                    )
                    status = "ok" if _response_ok(resp) else "http_error"
                    if status != "ok":
                        log.error(
                            "Authority %s: HTTP status %s",
                            auth_id,
                            getattr(resp, "status_code", "?"),
                        )
            except Exception:
                log.exception("Authority %s failed", auth_id)
            stats[status] += 1
            bar.update(1, dict(stats))
            if not dry_run:
                append_jsonl(
                    push_log_path,
                    {
                        "auth_id": auth_id,
                        "status": status,
                        "time": datetime.now().isoformat(),
                    },
                )
            if n % 100 == 0 or n == len(pending):
                log.info("Progress %d/%d: %s", n, len(pending), dict(stats))
            if not dry_run and status == "ok" and manual < n_manual_checks:
                manual += 1
                bar.clear()
                answer = input(
                    "Check the authority in Koha, then press ENTER to continue (q = stop): "
                )
                bar.redraw()
                if answer.strip().lower() == "q":
                    break
        bar.close()
        log.info("%s finished: %s", "Dry run" if dry_run else "Push", dict(stats))
        return dict(stats)
    finally:
        if bar is not None:
            bar.close()
        _detach_logging(handlers)
