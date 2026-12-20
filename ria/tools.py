"""Function declarations Ria can call: the four INTERFACE.md actions plus end_call.

Descriptions state the argument formats ria/protocol.py enforces, so the model
gets them right first time; anything invalid is refused and the error goes back
to the model.
"""
from __future__ import annotations

from . import knowledge
from .protocol import OUTCOMES

INTEGER_ARGS = {"travellers", "amount_now_inr", "total_trip_inr"}


DECLARATIONS = [
    {
        "name": "send_payment_link",
        "description": "Send the customer a payment link on WhatsApp to book a package. Use only after the customer agrees to book.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "package_name": {"type": "STRING", "description": "Exact package name as written in the package information."},
                "departure_date": {"type": "STRING", "description": "Departure date as YYYY-MM-DD."},
                "travellers": {"type": "INTEGER", "description": "Number of people travelling."},
                "amount_now_inr": {"type": "INTEGER", "description": "Rupees charged by this link now, whole number."},
                "total_trip_inr": {"type": "INTEGER", "description": "Total trip price in rupees, whole number."},
            },
            "required": ["package_name", "departure_date", "travellers", "amount_now_inr", "total_trip_inr"],
        },
    },
    {
        "name": "send_whatsapp_details",
        "description": "Send the customer the details of a package on WhatsApp.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"package_name": {"type": "STRING", "description": "Exact package name as written in the package information."}},
            "required": ["package_name"],
        },
    },
    {
        "name": "request_callback",
        "description": "Schedule a call back to the customer. You give the day and time; the system works out the exact timestamp.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "days_from_now": {"type": "INTEGER", "description": "0 = today, 1 = tomorrow, 2 = day after, and so on (max 30)."},
                "time": {"type": "STRING", "description": "Time of day in India, 24-hour HH:MM, e.g. 18:00."},
                "with_human_expert": {"type": "BOOLEAN", "description": "true if a human travel expert should call."},
            },
            "required": ["days_from_now", "time", "with_human_expert"],
        },
    },
    {
        "name": "mark_do_not_call",
        "description": "Record that the customer must not be called again.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"reason": {"type": "STRING", "description": "Why, in a few words."}},
            "required": ["reason"],
        },
    },
    {
        "name": "get_details",
        "description": "Look up a fact in Thomas Cook's package data. Returns text, or nothing if the data does not say.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "package_name": {"type": "STRING", "description": "Package name from OPTIONS; leave empty for general policy."},
                "topic": {"type": "STRING", "enum": ["itinerary", "inclusions", "exclusions", "hotels", "meals", "visa", "tour_manager",
                                                        "optional", "notes", "dates", "transfers", "sightseeing", "cancellation", "payment",
                                                        "taxes", "offers", "insurance", "forex"]},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "find_options",
        "description": "Recompute OPTIONS when the caller's party size, budget or start date differs from the lead. Returns packages with totals for that party.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "travellers": {"type": "INTEGER", "description": "Total number of travellers."},
                "budget_inr": {"type": "INTEGER", "description": "Total budget in rupees, whole number."},
                "start_date": {"type": "STRING", "description": "Preferred departure date, YYYY-MM-DD."},
            },
        },
    },
    {
        "name": "verify_caller",
        "description": "Check that the caller is the person who built the trip, from what THEY said unprompted. Call it once they have named two of: the places, the month, how many are travelling.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "places": {"type": "STRING", "description": "The places the caller named, in their words."},
                "month": {"type": "STRING", "description": "The month the caller named."},
                "travellers": {"type": "INTEGER", "description": "How many travellers the caller said."},
            },
        },
    },
    {
        "name": "end_call",
        "description": "Hang up the phone. Say goodbye before calling this; the line closes once you finish speaking.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"outcome": {"type": "STRING", "enum": list(OUTCOMES), "description": "How the call ended."}},
            "required": ["outcome"],
        },
    },
]


def normalise_args(args: dict) -> dict:
    """Models sometimes send whole numbers as 2.0; the interface wants 2."""
    out = dict(args)
    if isinstance(out.get("package_name"), str):
        out["package_name"] = knowledge.canonical_name(out["package_name"])  # exact catalogue name
    for k in INTEGER_ARGS & out.keys():
        v = out[k]
        if isinstance(v, float) and v.is_integer():
            out[k] = int(v)
    return out
