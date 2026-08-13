"""
Itinerary planning logic shared by the CLI (travel-agent.py) and the web
app (app.py). Talks to OpenAI and to memory.py for personalization.
"""

import json
import os
from datetime import datetime, timedelta

import openai
from dotenv import load_dotenv

import memory

load_dotenv()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")

MODEL = "gpt-4o-mini"


def parse_destinations(raw: str, total_days: int) -> list[dict]:
    """Parse a destination string into [{"name":.., "days":..}, ...].

    Accepts 'Tokyo:3, Kyoto:2' (explicit per-destination days) or plain
    'Tokyo, Kyoto' (total_days split evenly across entries without a count).
    Used by the CLI; the web app builds this list directly from form rows."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    entries = []
    explicit_total = 0
    unspecified = []
    for p in parts:
        if ":" in p:
            name, days_str = p.split(":", 1)
            try:
                days = int(days_str.strip())
            except ValueError:
                days = 0
            entries.append({"name": name.strip(), "days": days})
            explicit_total += days
        else:
            entries.append({"name": p, "days": None})
            unspecified.append(entries[-1])

    if unspecified:
        remaining = max(total_days - explicit_total, len(unspecified))
        share, extra = divmod(remaining, len(unspecified))
        for i, e in enumerate(unspecified):
            e["days"] = share + (1 if i < extra else 0)

    return entries


def compute_end_date(start_date: str | None, total_days: int) -> str | None:
    if not start_date:
        return None
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        return None
    return (start + timedelta(days=max(total_days - 1, 0))).strftime("%Y-%m-%d")


def _history_hint(user_id: int, destinations: list[dict]) -> str:
    """Pull past trips/ratings into a short block of context for the prompt."""
    lines = []
    for d in destinations:
        destination = d["name"]
        past_trips = memory.get_trips(user_id, destination)
        if past_trips:
            lines.append(f"The traveler has been to {destination} before:")
            for t in past_trips:
                rating = t["overall_rating"]
                rating_str = f", rated {rating}/5 overall" if rating is not None else ""
                lines.append(f"- {t['start_date']} to {t['end_date']}{rating_str}. Notes: {t['notes'] or 'none'}")
            lines.append("Avoid re-suggesting the same places unless they're worth repeating.")

    top_rated = memory.get_top_rated(user_id, min_rating=4.0)
    if top_rated:
        lines.append("\nThings the traveler has rated highly on past trips (use as a signal for taste, not a checklist):")
        for p in top_rated[:8]:
            lines.append(f"- {p['name']} ({p['category']}, {p['destination']}) — {p['rating']}/5")

    return "\n".join(lines)


def _call_model(client: "openai.OpenAI", messages: list[dict]) -> dict:
    """Send the conversation so far to the model and return the parsed itinerary.
    Appends the assistant's raw reply to `messages` so the next call can build on it."""
    response = client.chat.completions.create(
        model=MODEL,
        max_tokens=4096,
        response_format={"type": "json_object"},
        messages=messages,
    )
    raw = response.choices[0].message.content.strip()
    messages.append({"role": "assistant", "content": raw})
    return json.loads(raw)


def generate_random_itinerary(user_id: int, country: str, days: int
                               ) -> tuple[dict, list[dict]]:
    """Surprise-me mode: give the model just a country and a length, and let
    it pick a specific city/region and plan the trip. Same JSON schema as
    generate_itinerary so the result renders and can be adjusted/finalized
    the same way."""
    client = openai.OpenAI(api_key=OPENAI_API_KEY or None)

    history_hint = _history_hint(user_id, [{"name": country, "days": days}])

    prompt = f"""Surprise the traveler with a {days}-day trip somewhere in {country}.

Pick one specific city or region within {country} yourself — be creative, don't just
default to the most obvious capital every time. Optimize for "this will be a great trip",
not novelty for its own sake. Use a well-rounded mix of sights, food, and culture.

{history_hint}

Reply with ONLY valid JSON — no explanation, no markdown fences, just the JSON object:
{{
  "destination": "<the specific city/region you picked, plus country>",
  "season_notes": "<general seasonal advice for visiting now, or empty string if none>",
  "airport_transfer": "<2-3 realistic options to get from the main airport to a central hotel area, with rough cost/time>",
  "days": [
    {{
      "day": 1,
      "location": "<the city/region you picked>",
      "theme": "<short theme for the day, e.g. 'Old Town & History'>",
      "morning": "<activity or place>",
      "afternoon": "<activity or place>",
      "evening": "<restaurant recommendation for dinner>",
      "evening_cost": "<cost tier for that restaurant: $, $$, $$$, or $$$$>",
      "notes": "<any practical tip: booking ahead, opening hours, seasonal notes, etc.>"
    }}
  ]
}}

Make each day geographically sensible (don't zigzag across the city) and vary the
pace — not every day should be packed."""

    messages = [{"role": "user", "content": prompt}]
    itinerary = _call_model(client, messages)
    return itinerary, messages


def generate_itinerary(user_id: int, destinations: list[dict], interests: str | None,
                        start_date: str | None, hotel: str | None, comments: str | None
                        ) -> tuple[dict, list[dict]]:
    """Ask the model for a day-by-day itinerary across one or more destinations,
    each with its own explicit day count: destinations = [{"name": "Tokyo", "days": 3}, ...].

    Returns the itinerary plus the running `messages` list, so the caller can
    send follow-up adjustment requests (via revise_itinerary) in the same
    conversation."""
    client = openai.OpenAI(api_key=OPENAI_API_KEY or None)

    total_days = sum(d["days"] for d in destinations)
    destination_label = ", ".join(d["name"] for d in destinations)
    multi_city = len(destinations) > 1

    interests_hint = (
        f"The traveler is especially interested in: {interests}."
        if interests
        else "No specific interests given — use a well-rounded mix of sights, food, and culture."
    )

    history_hint = _history_hint(user_id, destinations)

    end_date = compute_end_date(start_date, total_days)
    if start_date:
        month_name = datetime.strptime(start_date, "%Y-%m-%d").strftime("%B")
        season_hint = (
            f"The trip runs from {start_date} to {end_date} (starting in {month_name}). "
            f"Factor in weather, seasonal events/festivals, crowd levels, and any seasonal "
            f"closures or must-sees (e.g. cherry blossoms, monsoon season, ski season) for "
            f"{destination_label} at that time. Call out anything seasonally important in "
            f"the notes or in `season_notes`."
        )
    else:
        season_hint = (
            "No start date was given — don't assume a season, but flag in `season_notes` "
            "if the destination has a notably better or worse time of year to visit."
        )

    if multi_city:
        breakdown = ", ".join(f"{d['name']} ({d['days']} day{'s' if d['days'] != 1 else ''})" for d in destinations)
        multi_city_hint = (
            f"This is a multi-city trip with an exact day allocation the traveler chose — "
            f"follow it precisely, do not rebalance it: {breakdown}, in that order. Keep each "
            f"city's days contiguous (no bouncing back and forth), and set each day's "
            f"`location` to the city it belongs to. Note transit between cities (e.g. train, "
            f"flight) in that transition day's notes."
        )
    else:
        multi_city_hint = f"Set every day's `location` to \"{destination_label}\"."

    arrival_city = destinations[0]["name"]
    hotel_hint = f"The traveler is staying near/at: {hotel}." if hotel else (
        "No hotel or neighborhood was given — suggest options for a typically central/convenient area to stay."
    )
    airport_hint = (
        f"Also give arrival advice for {arrival_city}: 2-3 realistic ways to get from its main "
        f"airport to the hotel area (e.g. train/metro, taxi/rideshare, airport bus/limousine), "
        f"each with a rough cost and travel time. {hotel_hint} Put this in `airport_transfer`."
    )

    comments_hint = f"Additional requests from the traveler — treat these as important constraints: {comments}" if comments else ""

    prompt = f"""Plan a {total_days}-day trip to {destination_label}.

{interests_hint}

{season_hint}

{multi_city_hint}

{airport_hint}

{comments_hint}

{history_hint}

Reply with ONLY valid JSON — no explanation, no markdown fences, just the JSON object:
{{
  "destination": "{destination_label}",
  "season_notes": "<general seasonal advice for this trip, or empty string if none>",
  "airport_transfer": "<2-3 realistic options to get from the airport to the hotel area, with rough cost/time>",
  "days": [
    {{
      "day": 1,
      "location": "<city this day takes place in>",
      "theme": "<short theme for the day, e.g. 'Old Town & History'>",
      "morning": "<activity or place>",
      "afternoon": "<activity or place>",
      "evening": "<restaurant recommendation for dinner>",
      "evening_cost": "<cost tier for that restaurant: $, $$, $$$, or $$$$>",
      "notes": "<any practical tip: booking ahead, opening hours, seasonal notes, transit, etc.>"
    }}
  ]
}}

Make each day geographically sensible (don't zigzag across the city) and vary the
pace — not every day should be packed."""

    messages = [{"role": "user", "content": prompt}]
    itinerary = _call_model(client, messages)
    return itinerary, messages


def revise_itinerary(messages: list[dict], instruction: str) -> tuple[dict, list[dict]]:
    """Send a follow-up adjustment request in the same conversation and return
    the updated itinerary. Rebuilds the client fresh (cheap) so callers don't
    need to keep an OpenAI client object around between requests."""
    client = openai.OpenAI(api_key=OPENAI_API_KEY or None)
    messages.append({
        "role": "user",
        "content": f"""Update the itinerary based on this request: {instruction}

Keep everything else the same unless the change requires adjusting it (e.g. moving days
around, updating themes). Reply with ONLY the full updated JSON object, same schema as
before — no explanation, no markdown fences.""",
    })
    itinerary = _call_model(client, messages)
    return itinerary, messages


def format_itinerary(itinerary: dict) -> str:
    """Plain-text rendering for the CLI."""
    lines = [f"Itinerary: {itinerary['destination']}", "=" * 40]
    if itinerary.get("season_notes"):
        lines.append(f"Season notes: {itinerary['season_notes']}")
    airport_transfer = itinerary.get("airport_transfer")
    if airport_transfer:
        if isinstance(airport_transfer, list):
            lines.append("Airport → hotel:")
            for option in airport_transfer:
                lines.append(f"  - {option}")
        else:
            lines.append(f"Airport → hotel: {airport_transfer}")
    last_location = None
    for day in itinerary["days"]:
        location = day.get("location")
        header = f"\nDay {day['day']}: {day['theme']}"
        if location and location != last_location:
            header += f"  [{location}]"
            last_location = location
        lines.append(header)
        lines.append(f"  Morning:   {day['morning']}")
        lines.append(f"  Afternoon: {day['afternoon']}")
        evening_cost = f" ({day['evening_cost']})" if day.get("evening_cost") else ""
        lines.append(f"  Evening:   {day['evening']}{evening_cost}")
        if day.get("notes"):
            lines.append(f"  Note:      {day['notes']}")
    return "\n".join(lines)
