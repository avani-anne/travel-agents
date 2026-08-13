#!/usr/bin/env python3
"""
Personalized Travel Agent (V1 + V3 — basic agent with episodic memory)

Plan trips with an LLM, then log how they actually went. Past trips and
ratings are pulled back in as context for future planning. See app.py for
the web version (multi-user, for sharing with family over the LAN).

Usage:
    python3 travel-agent.py plan "Tokyo" --days 5
    python3 travel-agent.py plan "London" --days 3 --interests "museums,food"
    python3 travel-agent.py plan "Tokyo:5,Kyoto:3,Osaka:2" --start-date 2027-03-10
    python3 travel-agent.py plan "Tokyo" --days 5 --hotel "Shinjuku" --comments "traveling with a toddler"
    # After an itinerary prints, you'll be prompted for changes ("make day 2 lighter", etc.)
    # — keep entering them to iterate, or press Enter to finish.
    python3 travel-agent.py log
    python3 travel-agent.py history
    python3 travel-agent.py history --destination Tokyo
    python3 travel-agent.py history --detail 1

All commands accept --user (default: your OS username) to keep separate
trip histories, matching how the web app separates family members.
"""

import argparse
import getpass
import sys

import memory
import planner
from planner import OPENAI_API_KEY


def cmd_plan(args):
    if not OPENAI_API_KEY:
        print("Error: OPENAI_API_KEY must be set (see .env.example).")
        sys.exit(1)

    user_id = memory.get_or_create_user(args.user)
    destinations = planner.parse_destinations(args.destination, args.days)
    label = ", ".join(f"{d['name']} ({d['days']}d)" for d in destinations)
    print(f"Planning: {label}...")
    itinerary, messages = planner.generate_itinerary(
        user_id, destinations, args.interests, args.start_date, args.hotel, args.comments
    )
    print("\n" + planner.format_itinerary(itinerary))

    while True:
        try:
            adjustment = input("\nAny changes? (describe them, or press Enter to finish): ").strip()
        except EOFError:
            break
        if not adjustment:
            break
        print("\nUpdating itinerary...")
        itinerary, messages = planner.revise_itinerary(messages, adjustment)
        print("\n" + planner.format_itinerary(itinerary))


def _prompt(label: str, required: bool = True) -> str:
    while True:
        value = input(f"{label}: ").strip()
        if value or not required:
            return value


def _prompt_rating(label: str) -> float | None:
    raw = input(f"{label} (0-5, blank to skip): ").strip()
    if not raw:
        return None
    return float(raw)


def cmd_log(args):
    user_id = memory.get_or_create_user(args.user)
    print("Log a completed trip. Leave a name blank to move to the next section.\n")

    destination = _prompt("Destination")
    start_date = _prompt("Start date (YYYY-MM-DD)")
    end_date = _prompt("End date (YYYY-MM-DD)")
    overall_rating = _prompt_rating("Overall trip rating")
    notes = _prompt("Overall notes", required=False)

    trip_id = memory.add_trip(user_id, destination, start_date, end_date, overall_rating, notes)
    print(f"\nSaved trip #{trip_id}.")

    print("\nPlaces visited (blank name to stop):")
    while True:
        name = _prompt("  Place name", required=False)
        if not name:
            break
        category = _prompt("  Category (e.g. museum, temple, neighborhood)", required=False)
        date = _prompt("  Date visited", required=False)
        rating = _prompt_rating("  Rating")
        notes = _prompt("  Notes", required=False)
        memory.add_visit(trip_id, name, destination, category, date, rating, notes)

    print("\nRestaurants visited (blank name to stop):")
    while True:
        name = _prompt("  Restaurant name", required=False)
        if not name:
            break
        cuisine = _prompt("  Cuisine", required=False)
        date = _prompt("  Date visited", required=False)
        rating = _prompt_rating("  Rating")
        notes = _prompt("  Notes", required=False)
        memory.add_restaurant_visit(trip_id, name, destination, cuisine, date, rating, notes)

    print(f"\nDone. Trip #{trip_id} to {destination} is saved.")


def cmd_history(args):
    user_id = memory.get_or_create_user(args.user)

    if args.detail is not None:
        detail = memory.get_trip_detail(args.detail)
        t = detail["trip"]
        print(f"Trip #{t['trip_id']}: {t['destination']} ({t['start_date']} to {t['end_date']})")
        if t["overall_rating"] is not None:
            print(f"Overall rating: {t['overall_rating']}/5")
        if t["notes"]:
            print(f"Notes: {t['notes']}")

        if detail["places"]:
            print("\nPlaces:")
            for p in detail["places"]:
                rating_str = f" — {p['rating']}/5" if p["rating"] is not None else ""
                print(f"  {p['name']} ({p['category']}){rating_str}")

        if detail["restaurants"]:
            print("\nRestaurants:")
            for r in detail["restaurants"]:
                rating_str = f" — {r['rating']}/5" if r["rating"] is not None else ""
                print(f"  {r['name']} ({r['cuisine']}){rating_str}")
        return

    trips = memory.get_trips(user_id, args.destination)
    if not trips:
        print("No trips logged yet. Use `log` to record one.")
        return

    for t in trips:
        rating_str = f" — {t['overall_rating']}/5" if t["overall_rating"] is not None else ""
        print(f"#{t['trip_id']}: {t['destination']} ({t['start_date']} to {t['end_date']}){rating_str}")


def main():
    parser = argparse.ArgumentParser(description="Personalized travel agent with memory.")
    parser.add_argument("--user", default=getpass.getuser(),
                         help="Name to scope trip history to (default: your OS username)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="Generate a new itinerary.")
    plan_parser.add_argument("destination", help="e.g. 'Tokyo' or 'Tokyo:5,Kyoto:3,Osaka:2' for per-city day counts")
    plan_parser.add_argument("--days", type=int, default=3,
                              help="Trip length in days; used as total for destinations without an explicit count (default: 3)")
    plan_parser.add_argument("--interests", help="Comma-separated interests, e.g. 'museums,food,hiking'")
    plan_parser.add_argument("--start-date", help="Trip start date, YYYY-MM-DD, for seasonal advice and dated planning")
    plan_parser.add_argument("--hotel", help="Hotel name or neighborhood, for airport-transfer advice")
    plan_parser.add_argument("--comments", help="Anything else to factor in, e.g. 'traveling with a toddler, avoid early mornings'")
    plan_parser.set_defaults(func=cmd_plan)

    log_parser = subparsers.add_parser("log", help="Log a completed trip and how it went.")
    log_parser.set_defaults(func=cmd_log)

    history_parser = subparsers.add_parser("history", help="View logged trips.")
    history_parser.add_argument("--destination", help="Filter by destination")
    history_parser.add_argument("--detail", type=int, metavar="TRIP_ID", help="Show full detail for a trip")
    history_parser.set_defaults(func=cmd_history)

    args = parser.parse_args()
    memory.init_db()
    args.func(args)


if __name__ == "__main__":
    main()
