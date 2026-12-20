#!/usr/bin/env python3
"""Offline checks on ria/knowledge.py: totals vs data/price_guide.md, the payment guard, other leads.
    python tests/test_knowledge.py
"""
import datetime as dt
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from ria import knowledge as k  # noqa: E402

LEAD = json.loads((REPO / "data" / "lead.json").read_text(encoding="utf-8"))["lead"]
fails = []


def check(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        fails.append(label)


# 1. every row of price_guide.md we can map to a package: computed total and pay-now agree (the guide uses '~')
guide = (REPO / "data" / "price_guide.md").read_text(encoding="utf-8")
rows = [l for l in guide.splitlines() if l.startswith("|") and "₹" in l]
want = {"Europe for All, group tour": ("Europe for All - Summer 2027", dt.date(2027, 5, 16)),
        "Swiss French Delight": ("Swiss French Delight - Summer 2027", dt.date(2027, 5, 18)),
        "European Dhamaka": ("European Dhamaka - Summer 2027", dt.date(2027, 5, 9)),
        "Swiss French Magic with Riviera": ("Swiss French Magic With French Riviera - Summer 2027", dt.date(2027, 5, 23)),
        "Paris And Swiss, customised 6 nights, land only": ("Paris And Swiss", None)}
for row in rows:
    cells = [c.strip() for c in row.strip("|").split("|")]
    for key, (name, date) in want.items():
        if cells[0].startswith(key):
            nums = [int(x.replace(",", "")) for x in re.findall(r"₹([\d,]+)", " ".join(cells[1:]))]
            q = k.quote(k.find_package(name), date, 2)
            check(f"{name}: total {q['total']:,} vs guide {nums[0]:,}", abs(q["total"] - nums[0]) / nums[0] < 0.005)
            if len(nums) > 1:
                check(f"{name}: pay now {q['pay_now']:,} vs guide {nums[1]:,}", abs(q["pay_now"] - nums[1]) / nums[1] < 0.05)

# 2. the payment guard
good = {"package_name": "europe for all", "departure_date": "2027-05-16", "travellers": 2, "amount_now_inr": 206000, "total_trip_inr": 459062}
fixed, errs = k.check_payment(good, LEAD)
check("guard accepts a correct link and canonicalises the name", not errs and fixed["package_name"] == "Europe for All - Summer 2027")
check("guard replaces approximate totals with exact ones", k.check_payment(dict(good, total_trip_inr=459000), LEAD)[0]["total_trip_inr"] == 459062)
check("guard rejects an invented amount", bool(k.check_payment(dict(good, total_trip_inr=300000), LEAD)[1]))
check("guard rejects a date with no departure", bool(k.check_payment(dict(good, departure_date="2027-05-15"), LEAD)[1]))
check("guard rejects an unknown package", bool(k.check_payment(dict(good, package_name="Banana Tour"), LEAD)[1]))
check("guard rejects paying online for a customised package", bool(k.check_payment(dict(good, package_name="Paris And Swiss"), LEAD)[1]))

# 3. other leads: nothing is Rohan-specific
other = dict(LEAD, **{"Travellers": "4 adults, 2 rooms", "Budget typed": "Rs 12,00,000", "Builder trip": "Delhi -> Paris 2N (10-12 June 2027) -> Zurich 4N (12-16 June 2027) -> Delhi",
                      "Call time": "Monday 7 December 2026, 11:15 AM IST"})
info = k.parse_lead(other)
check("parses 4 travellers, 12 lakh, 10 June, Delhi", (info["adults"], info["budget"], info["start"], info["origin"]) == (4, 1200000, dt.date(2027, 6, 10), "Delhi"), str(info))
text = k.render_options(other)
check("options are for 4 travellers and warn that prices are Mumbai departures", "4 traveller" in text and "Mumbai departures" in text and "Delhi" in text)
check("pay-now scales with party size (4 x 1,03,000 = 4.12 lakh)", "4.12 lakh" in text)
check("lead with no parsable fields still renders options", "No catalogue" not in k.render_options({"Customer first name": "Asha"}))
check("lead from outside the catalogue never crashes", isinstance(k.render_options({}), str))
check("canonical names come from the data", all(k.canonical_name(p.name) == p.name for p in k.catalogue()))
check("get_details answers from the data", "non-refundable" in k.get_details("Europe for All", "cancellation").lower() or "50%" in k.get_details("Europe for All", "cancellation"))
check("get_details says nothing when the data is silent", k.get_details("Europe for All", "swimming pool") == "")
japan = dict(LEAD, **{"Builder trip": "Mumbai -> Tokyo 4N -> Kyoto 3N -> Mumbai", "Builder auto-picked": "JAL nonstop; Hotel Gracery Shinjuku"})
check("a Japan lead gets no Paris/Swiss packages", "No catalogue package matches" in k.render_options(japan))
check("an Italy-only lead gets none either", "No catalogue package matches" in k.render_options(dict(LEAD, **{"Builder trip": "Mumbai -> Rome 3N -> Venice 2N", "Builder auto-picked": "Hotel Roma"})))
a, e = k.resolve_callback({"days_from_now": 1, "time": "18:00", "with_human_expert": True}, LEAD)
check("callback 'tomorrow 18:00' resolves from the lead's call time (16 Dec 19:40)", a == {"when": "2026-12-17T18:00:00+05:30", "with_human_expert": True} and not e, str(a))
check("callback 'today 18:00' (already past at 19:40) is refused", bool(k.resolve_callback({"days_from_now": 0, "time": "18:00", "with_human_expert": False}, LEAD)[1]))
check("callback 'today 21:00' is accepted", not k.resolve_callback({"days_from_now": 0, "time": "21:00", "with_human_expert": False}, LEAD)[1])
check("callback with a bad time or 90 days is refused", bool(k.resolve_callback({"days_from_now": 1, "time": "6pm"}, LEAD)[1]) and bool(k.resolve_callback({"days_from_now": 90, "time": "10:00"}, LEAD)[1]))
v = lambda **a: k.verify_caller(a, LEAD)
check("verify: the real caller (places + month + party) is verified", v(places="Paris and Switzerland", month="May", travellers=2)["verified"])
check("verify: two of three right is enough", v(places="Paris", month="May")["verified"])
check("verify: one fact only asks for more", not v(places="Paris")["verified"] and v(places="Paris")["need_more"])
check("verify: nothing given asks for more", v()["need_more"])
check("verify: a stranger guessing wrong places and month fails", not v(places="London", month="December", travellers=6)["verified"])
check("verify: one right guess among wrong ones fails", not v(places="Paris", month="December", travellers=6)["verified"])
check("verify: a family that grew from 2 to 4 still passes on places + month", v(places="Paris Switzerland", month="May", travellers=4)["verified"])
check("verify: a lead with nothing to check against does not lock everyone out", k.verify_caller({"places": "x"}, {"Customer first name": "Asha"})["verified"])
print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
