"""Find and fix problems in a sales data CSV (leads, accounts, product listings).

The checker proposes fixes; nothing changes until a person accepts them. Each
issue has a stable id so the client can send back the ones it accepted.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
DOMAIN_TYPOS = {"gmial.com": "gmail.com", "gmai.com": "gmail.com", "gmail.co": "gmail.com",
                "gamil.com": "gmail.com", "hotmial.com": "hotmail.com", "yaho.com": "yahoo.com",
                "outlok.com": "outlook.com", "gmail.con": "gmail.com", "yahoo.con": "yahoo.com"}
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d.%m.%Y", "%b %d %Y",
                "%d %b %Y", "%Y/%m/%d")


def _kind(col: str) -> str:
    c = col.lower()
    for kind, keys in (("email", ("email", "e-mail")), ("phone", ("phone", "mobile", "tel")),
                       ("url", ("website", "url", "link", "domain")), ("date", ("date", "_at", "since")),
                       ("price", ("price", "amount", "value", "revenue")),
                       ("name", ("name", "company", "account", "city", "country"))):
        if any(k in c for k in keys):
            return kind
    return "text"


def _fix_email(v: str) -> str | None:
    e = v.strip().lower().replace(" ", "").rstrip(".").replace(",", ".")
    if "@" in e:
        user, _, dom = e.partition("@")
        e = f"{user}@{DOMAIN_TYPOS.get(dom, dom)}"
    return e if EMAIL_RE.match(e) else None


def _fix_phone(v: str, default_cc: str) -> str | None:
    digits = re.sub(r"\D", "", v)
    if v.strip().startswith("+") and 8 <= len(digits) <= 15:
        return "+" + digits
    if digits.startswith("00") and 10 <= len(digits) <= 17:
        return "+" + digits[2:]
    if default_cc and 7 <= len(digits.lstrip("0")) <= 12:
        return f"+{default_cc}{digits.lstrip('0')}"
    return None


def _fix_date(v: str) -> str | None:
    s = v.strip().replace(",", "")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _fix_price(v: str) -> str | None:
    s = re.sub(r"[^\d.,-]", "", v)
    if s.count(",") and s.count("."):
        s = s.replace(",", "")
    elif s.count(",") == 1 and len(s.split(",")[1]) == 2:
        s = s.replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return f"{float(s):.2f}"
    except ValueError:
        return None


def parse_csv(text: str) -> tuple[list[str], list[dict]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    rows = [dict(r) for r in reader]
    return list(reader.fieldnames or []), rows


def check(columns: list[str], rows: list[dict], default_cc: str = "") -> dict:
    issues: list[dict] = []

    def add(row: int, col: str, kind: str, old: str, new: str | None, note: str):
        issues.append({"id": f"{row}:{col}:{kind}", "row": row, "column": col, "kind": kind,
                       "old": old, "new": new, "note": note, "fixable": new is not None})

    kinds = {c: _kind(c) for c in columns}
    for c in columns:  # fall back to the values: a column of mostly dates is a date column
        vals = [(r.get(c) or "").strip() for r in rows if (r.get(c) or "").strip()]
        if kinds[c] == "text" and vals and sum(_fix_date(v) is not None for v in vals) >= 0.6 * len(vals):
            kinds[c] = "date"
    fill = {c: sum(bool((r.get(c) or "").strip()) for r in rows) / max(len(rows), 1) for c in columns}
    for i, r in enumerate(rows):
        for c in columns:
            v = r.get(c) or ""
            if not v.strip():
                if fill[c] >= 0.6:  # the column is normally filled, so a blank is a real gap
                    add(i, c, "missing", v, None, f"{c} is empty (filled in {fill[c]:.0%} of rows)")
                continue
            if v != v.strip() or "  " in v:
                add(i, c, "whitespace", v, " ".join(v.split()), "extra spaces")
                v = " ".join(v.split())
            k = kinds[c]
            if k == "email" and (not EMAIL_RE.match(v) or v != v.lower()
                                 or v.rsplit("@", 1)[-1].lower() in DOMAIN_TYPOS):
                new = _fix_email(v)
                add(i, c, "invalid_email", v, new, "typo or formatting in email" if new else "not a valid email")
            elif k == "phone":
                new = _fix_phone(v, default_cc)
                if new != v:
                    add(i, c, "phone_format", v, new, "normalised to E.164" if new else "cannot read phone number")
            elif k == "url" and not v.lower().startswith(("http://", "https://")):
                add(i, c, "url_scheme", v, "https://" + v.lower().strip("/"), "missing https://")
            elif k == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                new = _fix_date(v)
                add(i, c, "date_format", v, new, "normalised to YYYY-MM-DD" if new else "unreadable date")
            elif k == "price" and not re.fullmatch(r"-?\d+(\.\d{2})?", v):
                new = _fix_price(v)
                add(i, c, "number_format", v, new, "plain number with 2 decimals" if new else "not a number")
            elif k == "name" and (v.isupper() or v.islower()) and len(v) > 3 and "@" not in v:
                add(i, c, "casing", v, v.title(), "inconsistent capitalisation")

    key_col = next((c for c in columns if kinds[c] == "email"), None) or \
        next((c for c in columns if kinds[c] == "name"), None)
    if key_col:
        seen: dict[str, int] = {}
        for i, r in enumerate(rows):
            raw = (r.get(key_col) or "").strip()
            k = (_fix_email(raw) or raw.lower()) if kinds[key_col] == "email" else raw.lower()
            if not k:
                continue
            if k in seen:
                issues.append({"id": f"{i}:*:duplicate", "row": i, "column": key_col, "kind": "duplicate",
                               "old": raw, "new": None, "fixable": True,
                               "note": f"duplicate of row {seen[k] + 1} ({key_col}); fix = drop this row"})
            else:
                seen[k] = i

    by_kind: dict[str, int] = {}
    for it in issues:
        by_kind[it["kind"]] = by_kind.get(it["kind"], 0) + 1
    return {"rows": len(rows), "columns": [{"name": c, "kind": kinds[c], "fill": round(fill[c], 2)} for c in columns],
            "issue_count": len(issues), "by_kind": by_kind, "issues": issues}


def apply(columns: list[str], rows: list[dict], issues: list[dict], accepted: set[str]) -> str:
    rows = [dict(r) for r in rows]
    drop = set()
    for it in issues:
        if it["id"] not in accepted or not it["fixable"]:
            continue
        if it["kind"] == "duplicate":
            drop.add(it["row"])
        else:
            rows[it["row"]][it["column"]] = it["new"]
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
    w.writeheader()
    for i, r in enumerate(rows):
        if i not in drop:
            w.writerow(r)
    return out.getvalue()
