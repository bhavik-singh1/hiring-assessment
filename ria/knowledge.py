"""Everything Ria knows about packages, read from data/ and nothing typed in by hand.

    catalogue()            every package in data/package_details.md, parsed
    policies()             deposit, protection, GST, TCS ... parsed from the same file
    parse_lead(lead)       travellers, budget, travel window, call time from the lead's text fields
    shortlist(lead)        the few packages that fit THIS lead, with totals computed for its party size
    render_options(...)    the compact text that goes into the prompt
    quote(pkg, date, n)    total and pay-now for one package/date/party
    check_payment(args)    refuses a payment link whose package, date or amounts do not match the data
    get_details(...)       text from the data for any topic Ria is asked about

Prices in the data are "per adult, before GST". The data's own price_guide.md
confirms the formula (tests/test_knowledge.py compares against it).
"""
from __future__ import annotations

import datetime as dt
import functools
import re
from dataclasses import dataclass, field
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _plain(s: str) -> str:
    return s.replace("**", "").strip()


def _money(s: str) -> int:
    return int(s.replace(",", ""))


def inr(n: float) -> str:
    """Indian digit grouping: 459062 -> 4,59,062"""
    n = int(round(n))
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


def lakh(n: float) -> str:
    """How a person says it on the phone: 459062 -> '4.59 lakh'. Long digit strings get garbled by a speech model."""
    v = n / 100000
    if v >= 1:
        return f"{v:.2f}".rstrip("0").rstrip(".") + " lakh"
    return f"{inr(n)}"


# ------------------------------------------------------------------ catalogue

@dataclass
class Package:
    name: str
    code: str = ""
    kind: str = ""  # "group" or "customised"
    nights: int = 0
    cities: str = ""
    start_price: int = 0  # headline "starting price per adult"
    dates: dict[dt.date, int] = field(default_factory=dict)  # Mumbai departure -> per-adult price
    joining_direct: int | None = None  # land only, own flights
    bookable_online: bool = True
    flights_included: bool = False
    visa_included: bool = False
    tour_manager: bool = False
    indian_meals: bool = False
    sights: dict[str, str] = field(default_factory=dict)  # Eiffel/Versailles/Disneyland/Jungfraujoch/Titlis -> included/optional/level
    sections: dict[str, str] = field(default_factory=dict)  # label -> text, for get_details


def _blocks(text: str):
    lines = text.splitlines()
    starts = [i for i, l in enumerate(lines) if re.match(r"^## \d+\. ", l)]
    for k, i in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else len(lines)
        for j in range(i + 1, end):
            if lines[j].startswith("## ") or lines[j].strip() == "---":
                end = j
                break
        yield lines[i], lines[i + 1:end]


def _sections(body: list[str]) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    label = None
    for line in body:
        m = re.match(r"^- \*\*(.+?):\*\*\s*(.*)$", line)
        if m:
            label = _plain(m.group(1))
            out[label] = [_plain(m.group(2))] if m.group(2).strip() else []
        elif label and line.startswith("  - "):
            out[label].append(_plain(line[4:]))
    return {k: " | ".join(v) for k, v in out.items()}


def _parse_dates(text: str) -> dict[dt.date, int]:
    """'May 2027: Tue 04 May ₹2,28,601 (was ₹2,63,601); Sun 09 May ... each ₹1,99,391' -> {date: price}"""
    dates: dict[dt.date, int] = {}
    for seg in text.split(" | "):
        m = re.match(r"^([A-Za-z]{3})[a-z]* (\d{4}):\s*(.*)$", seg.strip())
        if not m:
            continue
        year, rest = int(m.group(2)), m.group(3)
        pending: list[dt.date] = []
        for tok in re.finditer(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+(\d{1,2})\s+([A-Za-z]{3})|(was\s+)?₹([\d,]+)", rest):
            if tok.group(1):
                pending.append(dt.date(year, MONTHS[tok.group(2).lower()], int(tok.group(1))))
            elif not tok.group(3):  # a price, not a "was" price
                for d in pending:
                    dates[d] = _money(tok.group(4))
                pending = []
    return dates


@functools.lru_cache(maxsize=1)
def catalogue() -> list[Package]:
    text = (DATA / "package_details.md").read_text(encoding="utf-8")
    packages = []
    for _, body in _blocks(text):
        s = _sections(body)
        name = re.split(r";| \(listing", s.get("Exact name", ""))[0].strip()
        if not name:
            continue
        p = Package(name=name, sections=s)
        p.code = (re.search(r"PKG\d+", s.get("Package code", "")) or re.search(r"PKG\d+", s.get("Exact name", "")) or [""])[0]
        p.kind = "customised" if re.search(r"custom", s.get("Type", ""), re.I) else "group"
        nd = re.search(r"(\d+)N/(\d+)D", s.get("Duration", "") + " " + s.get("Exact name", ""))
        p.nights = int(nd.group(1)) if nd else 0
        p.cities = re.sub(r"\s*\([^)]*\)", "", s.get("Cities", ""))
        pr = re.search(r"₹([\d,]+)", s.get("Price", ""))
        p.start_price = _money(pr.group(1)) if pr else 0
        for label, val in s.items():
            if label.startswith("Departure dates & prices"):
                p.dates = _parse_dates(val)
            elif label.startswith("Dates & prices"):  # customised: one price for every date, not open for booking
                first = re.search(r"₹([\d,]+)", val)
                p.start_price = _money(first.group(1)) if first else p.start_price
                p.bookable_online = not re.search(r"not (?:yet )?(?:bookable|open)", val, re.I)
            elif label.startswith("Joining Direct") and "prices" in label:
                jd = re.search(r"₹([\d,]+)", val)
                p.joining_direct = _money(jd.group(1)) if jd else None
        basis = s.get("Price basis", "")
        p.flights_included = "Airfare Included" in basis
        p.visa_included = bool(re.match(r"\W*(?:UK & )?Multiple entry", s.get("Visa", ""), re.I))
        p.tour_manager = s.get("Tour manager", "").lower().startswith("included")
        p.indian_meals = any("indian" in v.lower() for k, v in s.items() if k.startswith("Meals"))
        exc = next((v for k, v in s.items() if k.startswith(("Excursions included", "Sightseeing included"))), "")
        inc, _, notinc = exc.partition("Not included:")
        for sight, rx in (("Eiffel", r"Eiffel[^,;.|]*?(3rd level|level 3|2nd level|2nd floor|summit)"),
                          ("Versailles", r"Versailles"), ("Disneyland", r"Disneyland"),
                          ("Jungfraujoch", r"Jungfraujoch"), ("Titlis", r"Titlis")):
            m = re.search(rx, inc, re.I)
            if m:
                p.sights[sight] = (m.group(1) if m.lastindex else "included").lower().replace("level 3", "3rd level")
            elif re.search(rx, notinc, re.I) and sight == "Jungfraujoch" and re.search(r"optional", exc + s.get("Optional add-ons", ""), re.I):
                p.sights[sight] = "optional extra"
        packages.append(p)
    return packages


def find_package(name: str) -> Package | None:
    key = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
    pk = {re.sub(r"[^a-z0-9]+", " ", p.name.lower()).strip(): p for p in catalogue()}
    if key in pk:
        return pk[key]
    hits = [p for k, p in pk.items() if k.startswith(key) or key.startswith(k)]
    return hits[0] if len(hits) == 1 else None


def canonical_name(name: str) -> str:
    p = find_package(name)
    return p.name if p else name


# ------------------------------------------------------------------- policies

@functools.lru_cache(maxsize=1)
def policy_text() -> dict[str, str]:
    """Headings from the 'policy facts' part of package_details.md -> their text."""
    text = (DATA / "package_details.md").read_text(encoding="utf-8")
    part = text.split("## Thomas Cook company & policy facts", 1)[-1]
    out: dict[str, list[str]] = {}
    head = "general"
    for line in part.splitlines():
        m = re.match(r"^\*\*(.+?)\*\*\s*$", line.strip())
        if m:
            head = m.group(1)
            out[head] = []
        elif line.strip():
            out.setdefault(head, []).append(_plain(line.strip().lstrip("- ")))
    return {k: "\n".join(v) for k, v in out.items()}


@functools.lru_cache(maxsize=1)
def policies() -> dict:
    all_text = " ".join(policy_text().values()) + " " + " ".join(p.sections.get("Payment terms (customised packages, exact)", "") for p in catalogue())
    g = lambda rx, default=None: (re.search(rx, all_text) or [None, default])[1]
    return {
        "deposit_pp": _money(g(r"Minimum booking deposit INR ([\d,]+) per person", "100000")),
        "protection_pp": _money(g(r"Trip Protection INR ([\d,]+)", "3000")),
        "second_pct": int(g(r"(\d+)% of tour cost \d+ days prior", "50")),
        "second_days": int(g(r"\d+% of tour cost (\d+) days prior", "60")),
        "final_days": int(g(r"100% (\d+) days prior", "30")),
        "gst": int(g(r"GST @ (\d+)%", "5")) / 100,
        "tcs": int(g(r"TCS\) at the rate of (\d+)%", "2")) / 100,
        "custom_pct": int(g(r"(\d+)% of the total package cost", "10")),
        "custom_days": int(g(r"More than (\d+) days from the date of departure", "21")),
        "offers": [_plain(l.lstrip("- ")) for l in (DATA / "company_facts.md").read_text(encoding="utf-8").splitlines()
                   if re.search(r"HDFC|early-bird|EDGE", l)],
        "tollfree": g(r"Toll free: ([\d-]+)", ""),
    }


# ----------------------------------------------------------------------- lead

def parse_lead(lead: dict) -> dict:
    """Pull travellers, budget, start date, nights and 'now' out of the lead's free-text fields.
    Anything not found is None; the rest of the code copes."""
    text = " ".join(str(v) for v in lead.values())
    trip = str(lead.get("Builder trip", "")) or text
    out: dict = {"adults": None, "children": 0, "budget": None, "start": None, "nights": None, "now": None, "origin": None}
    m = re.search(r"(\d+)\s*adult", str(lead.get("Travellers", text)), re.I)
    out["adults"] = int(m.group(1)) if m else None
    m = re.search(r"(\d+)\s*child", str(lead.get("Travellers", text)), re.I)
    out["children"] = int(m.group(1)) if m else 0
    b = str(lead.get("Budget typed", ""))
    m = re.search(r"(?:rs\.?|₹|inr)\s*([\d,]+)", b, re.I)
    if m:
        out["budget"] = _money(m.group(1))
    else:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(lakh|lac|crore)", b, re.I)
        if m:
            out["budget"] = int(float(m.group(1)) * (100000 if m.group(2).lower() != "crore" else 10000000))
    m = re.search(r"(\d{1,2})\s*-\s*\d{1,2}\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", trip) or re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", trip)
    if m and m.group(2).lower() in MONTHS:
        out["start"] = dt.date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
    nights = [int(x) for x in re.findall(r"(\d+)\s*N\b", trip)]
    out["nights"] = sum(nights) or None
    m = re.match(r"\s*([A-Za-z ]+?)\s*(?:->|→|to)\s", trip)
    out["origin"] = m.group(1).strip() if m else None
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4}),?\s+(\d{1,2}):(\d{2})\s*(AM|PM)", str(lead.get("Call time", "")), re.I)
    if m and m.group(2)[:3].lower() in MONTHS:
        hour = int(m.group(4)) % 12 + (12 if m.group(6).upper() == "PM" else 0)
        out["now"] = dt.datetime(int(m.group(3)), MONTHS[m.group(2)[:3].lower()], int(m.group(1)), hour, int(m.group(5)), tzinfo=IST)
    return out


# ------------------------------------------------------------------ the money

def quote(pkg: Package, date: dt.date | None, travellers: int) -> dict:
    """Total and pay-now for a party, from the data's own rules."""
    pol = policies()
    per_adult = pkg.dates.get(date) if date else None
    if per_adult is None:
        per_adult = pkg.start_price
    base = per_adult * travellers
    total = round(base * (1 + pol["gst"]))
    if pkg.kind == "group":
        pay_now = min(total, (pol["deposit_pp"] + pol["protection_pp"]) * travellers)
    else:
        pay_now = round(base * pol["custom_pct"] / 100)
    return {"per_adult": per_adult, "total": total, "pay_now": pay_now, "tcs": round(total * pol["tcs"])}


def _nearest(pkg: Package, start: dt.date | None):
    if not pkg.dates:
        return None, None
    if start is None:
        d = min(pkg.dates)
        return d, 0
    d = min(pkg.dates, key=lambda x: abs((x - start).days))
    return d, abs((d - start).days)


def _with_overrides(lead: dict, overrides: dict | None) -> dict:
    """The lead's parsed facts, replaced by what the caller has since said (party size, budget, date)."""
    info = parse_lead(lead)
    o = overrides or {}
    if o.get("travellers"):
        info["adults"], info["children"] = int(o["travellers"]), 0
    if o.get("budget_inr"):
        info["budget"] = int(o["budget_inr"])
    if o.get("start_date"):
        try:
            info["start"] = dt.date.fromisoformat(str(o["start_date"]))
        except ValueError:
            pass
    return info


_GENERIC = {"central", "southern", "north", "south", "east", "west", "city", "airport", "hotel"}


def _relevant(p: Package, trip: str) -> bool:
    """A package is relevant if the lead's own trip text names one of the package's places.
    A lead with no trip text at all is treated as relevant to everything."""
    if not trip.strip():
        return True
    places = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", re.sub(r"\d+N", "", p.cities)) if w.lower() not in _GENERIC}
    return any(w in trip for w in places)


def shortlist(lead: dict, limit: int = 4, overrides: dict | None = None) -> list[dict]:
    info = _with_overrides(lead, overrides)
    n = (info["adults"] or 2) + (info["children"] or 0)
    start, budget, want_nights = info["start"], info["budget"], info["nights"]
    rows = []
    trip = (str(lead.get("Builder trip", "")) + " " + str(lead.get("Builder auto-picked", ""))).lower()
    for p in catalogue():
        if not _relevant(p, trip):
            continue
        d, gap = _nearest(p, start)
        if p.kind == "group" and d is None:
            continue
        if p.kind == "customised" and (not p.start_price or "winter" in p.name.lower()):
            continue
        if p.kind == "group" and start and gap > 21:
            continue
        q = quote(p, d, n)
        rows.append({"pkg": p, "date": d, "gap": gap, "q": q,
                     "over": (q["total"] - budget) if budget and q["total"] > budget else 0,
                     "score": (gap or 0) + 6 * abs(p.nights - (want_nights or p.nights)) + (60 if budget and q["total"] > budget else 0)
                              + (25 if p.kind == "customised" else 0)})
    rows.sort(key=lambda r: r["score"])
    picked = rows[:limit]
    if budget:  # a big budget should see the top end too
        richest = max((r for r in rows if r["q"]["total"] <= budget), key=lambda r: r["q"]["total"], default=None)
        if richest and richest not in picked and richest["q"]["total"] > 1.15 * max(r["q"]["total"] for r in picked):
            picked = picked[: limit - 1] + [richest]  # a big budget always sees the top tier it can afford
    return picked


def _sights_text(p: Package) -> str:
    bits = []
    for k, v in p.sights.items():
        if k == "Eiffel":
            bits.append(f"Eiffel {v}")
        elif v == "optional extra":
            bits.append(f"{k} optional extra")
        else:
            bits.append(k)
    return ", ".join(bits)


def render_options(lead: dict, overrides: dict | None = None) -> str:
    info = _with_overrides(lead, overrides)
    n = (info["adults"] or 2) + (info["children"] or 0)
    rows = shortlist(lead, overrides=overrides)
    if not rows:
        return "No catalogue package matches this lead. Say the expert will build it and use request_callback."
    lines = [f"Totals are for {n} traveller(s), GST included; TCS {int(policies()['tcs'] * 100)}% extra. Departures are from Mumbai."]
    if info["origin"] and info["origin"].lower() != "mumbai":
        lines.append(f"IMPORTANT: the lead starts from {info['origin']} but these prices are for Mumbai departures. Whenever you quote a price, "
                     f"say it is a Mumbai ballpark and that the expert confirms the price from {info['origin']}.")
    for i, r in enumerate(rows, 1):
        p, q = r["pkg"], r["q"]
        if p.kind == "group":
            head = (f"{i}. {p.name} | group, {p.nights}N | {p.cities} | departs {r['date']:%a %d %b %Y} | "
                    f"total about {lakh(q['total'])} | pay now {lakh(q['pay_now'])} | "
                    f"{'flights, ' if p.flights_included else ''}{'visa, ' if p.visa_included else ''}{'tour manager, ' if p.tour_manager else ''}"
                    f"{'Indian meals' if p.indian_meals else ''}")
            if r["gap"]:
                head += f" | {r['gap']} day{'s' if r['gap'] != 1 else ''} from their date"
        else:
            head = (f"{i}. {p.name} | customised, self-guided, {p.nights}N | {p.cities} | land only about {lakh(q['total'])} total, "
                    f"flights and visa extra, no tour manager | "
                    + ("dates not bookable online yet: the expert confirms" if not p.bookable_online else "dates on request"))
        sights = _sights_text(p)
        if sights:
            head += f" | {sights}"
        if r["over"]:
            head += f" | OVER their budget by about {lakh(r['over'])}"
        lines.append(head)
    return "\n".join(lines)


def render_money() -> str:
    pol = policies()
    out = [
        f"Group tours: pay now {lakh(pol['deposit_pp'])} + {inr(pol['protection_pp'])} trip protection per person; {pol['second_pct']}% of the cost {pol['second_days']} days before departure; the rest {pol['final_days']} days before.",
        f"Customised: {pol['custom_pct']}% now if more than {pol['custom_days']} days before departure, otherwise everything. Deposits are non-refundable.",
    ]
    out += pol["offers"]
    if pol["tollfree"]:
        out.append(f"Toll free {pol['tollfree']}.")
    return "\n".join(out)


# ------------------------------------------------------------------ the guard

def check_payment(args: dict, lead: dict) -> tuple[dict, list[str]]:
    """Fix or refuse a send_payment_link whose package, date or amounts disagree with the data.
    Returns (args with exact amounts, problems). Problems go back to the model."""
    p = find_package(str(args.get("package_name", "")))
    if p is None:
        return args, [f"unknown package {args.get('package_name')!r}; use a name from OPTIONS"]
    fixed = dict(args, package_name=p.name)
    if p.kind != "group" or not p.dates:
        return fixed, [f"{p.name} cannot be paid online (customised, dates not open); offer send_whatsapp_details or request_callback with the expert"]
    try:
        d = dt.date.fromisoformat(str(args.get("departure_date")))
    except ValueError:
        return fixed, ["departure_date must be YYYY-MM-DD"]
    if d not in p.dates:
        near = sorted(p.dates, key=lambda x: abs((x - d).days))[:3]
        return fixed, [f"{p.name} has no departure on {d}; available: {', '.join(str(x) for x in sorted(near))}"]
    n = args.get("travellers")
    if not isinstance(n, int) or n < 1:
        return fixed, ["travellers must be a whole number"]
    from . import limits
    if n > limits.current().max_travellers:
        return fixed, [f"parties of more than {limits.current().max_travellers} are handled by a human expert: use request_callback with with_human_expert=true"]
    q = quote(p, d, n)
    for key, want in (("total_trip_inr", q["total"]), ("amount_now_inr", q["pay_now"])):
        got = args.get(key)
        if not isinstance(got, (int, float)) or abs(got - want) > 0.03 * want:
            return fixed, [f"{key} should be about {want} for {n} traveller(s) on {d}; fix it"]
        fixed[key] = want
    return fixed, []


def needs_verification(lead: dict) -> bool:
    """Is there anything in the lead we can check a caller against? If not, nobody can be locked out."""
    info = parse_lead(lead)
    return bool(info["start"] or info["adults"] or str(lead.get("Builder trip", "")).strip())


def render_general() -> str:
    """What Ria may say before the caller is verified: prices in general, nothing about this customer."""
    group = [quote(p, min(p.dates), 2)["total"] for p in catalogue() if p.kind == "group" and p.dates]
    custom = [quote(p, None, 2)["total"] for p in catalogue() if p.kind == "customised" and p.start_price]
    parts = []
    if group:
        parts.append(f"Group tours (flights, visa, tour manager and Indian meals included) start at about {lakh(min(group))} for two, "
                     f"and go up to about {lakh(max(group))} for the long premium ones. GST included.")
    if custom:
        parts.append(f"Customised, self-guided packages start at about {lakh(min(custom))} for two, land only (flights and visa extra).")
    parts.append("The customer's own lead and the options that fit them are locked: verify_caller releases them.")
    return "\n".join(parts)


def verify_caller(args: dict, lead: dict) -> dict:
    """Does what the caller volunteered (places, month, party size) match what is in the lead?
    Anyone can say "I'm Rohan"; only the person who built the trip knows these. Two of the three must match."""
    info = parse_lead(lead)
    trip = (str(lead.get("Builder trip", "")) + " " + str(lead.get("Builder auto-picked", ""))).lower()
    lead_places = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", re.sub(r"\d+N|\(.*?\)", " ", str(lead.get("Builder trip", ""))))}
    said_places = [w.lower() for w in re.findall(r"[A-Za-z]{4,}", str(args.get("places") or ""))]
    checks: dict[str, bool | None] = {"places": None, "month": None, "party": None}
    if said_places:
        checks["places"] = any(w in lead_places or w in trip for w in said_places)
    month = str(args.get("month") or "").strip().lower()[:3]
    if month in MONTHS:
        checks["month"] = (info["start"].month == MONTHS[month]) if info["start"] else (month in trip)
    n = args.get("travellers")
    if isinstance(n, (int, float)) and info["adults"]:
        checks["party"] = int(n) == info["adults"] + (info["children"] or 0)
    if not lead_places and not info["start"] and not info["adults"]:
        return {"verified": True, "note": "the lead has nothing to check against"}
    given = [k for k, v in checks.items() if v is not None]
    matched = [k for k in given if checks[k]]
    verified = len(given) >= 2 and len(matched) >= 2 and len(given) - len(matched) <= 1
    return {"verified": verified, "need_more": len(given) < 2,
            "message": ("Verified. Speak now: respond to what they just said, and you may discuss their trip and book." if verified else
                        "Speak now: ask them to tell you which places, which month and how many are travelling (at least two); do not say them yourself."
                        if len(given) < 2 else "That does not match. Speak now: share nothing from the lead and do not book; politely say you could not confirm it is them.")}


def resolve_callback(args: dict, lead: dict) -> tuple[dict, list[str]]:
    """The model says WHEN as 'N days from now at HH:MM' (it has no clock); we turn that into the
    ISO timestamp the interface wants, counted from the lead's own call time."""
    now = parse_lead(lead)["now"]
    if now is None:
        now = dt.datetime.now(IST)
    days, hhmm = args.get("days_from_now"), str(args.get("time", ""))
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm.strip())
    if not isinstance(days, (int, float)) or not 0 <= days <= 30 or not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return args, ["give days_from_now (0 = today, 1 = tomorrow ... max 30) and time as HH:MM in 24-hour IST"]
    when = (now + dt.timedelta(days=int(days))).replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    if when <= now:
        return args, [f"that time has already passed; it is now {now:%H:%M} IST. Call request_callback again with a later time, or days_from_now=1 for tomorrow"]
    return {"when": when.isoformat(), "with_human_expert": args.get("with_human_expert")}, []


# ---------------------------------------------------------------- lookup tool

TOPICS = {
    "itinerary": ["Day-by-day itinerary"], "inclusions": ["Inclusions (exact)", "Inclusions / exclusions", "Inclusions (exact headings)"],
    "exclusions": ["Exclusions (exact)", "Exclusions (exact gist)", "Inclusions / exclusions"],
    "hotels": ["Hotels (same or similar; star rating not shown)", "Hotels (same or similar; stars not shown)", "Hotels (Premium, same or similar)"],
    "meals": ["Meals", "Meals (vegetarian/Jain only)"], "visa": ["Visa", "Insurance"], "tour_manager": ["Tour manager"],
    "optional": ["Optional add-ons"], "notes": ["Things to note"], "dates": ["Departure dates & prices", "Dates & prices"],
    "transfers": ["Transfers", "Transfers / trains"], "sightseeing": ["Excursions included", "Sightseeing included (exact)"],
}
POLICY_TOPICS = {"payment": "payment", "cancellation": "cancel", "taxes": "taxes", "offers": "offers", "forex": "forex",
                 "insurance": "insurance", "visa": "visa", "refund": "cancel", "emi": "payment"}


def get_details(package_name: str | None, topic: str, limit: int = 900) -> str:
    topic = (topic or "").lower().strip()
    p = find_package(package_name) if package_name else None
    chunks: list[str] = []
    if p and topic in TOPICS:
        for label, val in p.sections.items():
            if any(label.startswith(k.split(" (")[0]) and (k == label or label.startswith(k.split(" (")[0])) for k in TOPICS[topic]):
                chunks.append(f"{label}: {val}")
    if topic in POLICY_TOPICS:
        key = POLICY_TOPICS[topic]
        for head, val in policy_text().items():
            if key in head.lower() or (key == "offers" and "offer" in head.lower()):
                chunks.append(f"{head}: {val}")
        if topic in ("payment", "cancellation", "emi", "refund") and p:
            for label, val in p.sections.items():
                if re.search(r"payment|cancel|EMI", label, re.I):
                    chunks.append(f"{label}: {val}")
    if not chunks:
        return ""
    text = "\n".join(chunks)
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " ..."
