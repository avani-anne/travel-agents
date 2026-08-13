#!/usr/bin/env python3
"""
Personalized Travel Agent — web app.

Same functionality as travel-agent.py (plan, iterate, log, view history),
but as a small Flask site so family members on the same WiFi can each use
it from their own phone/laptop with their own trip history. Completed
trips are visible to the whole family; in-progress/finalized plans stay
private to whoever made them until logged as completed.

Run:
    python3 app.py
Then visit http://<your-LAN-IP>:5050 from any device on the same network.
"""

import os
import uuid

from flask import Flask, abort, redirect, render_template, request, session, url_for
from werkzeug.utils import secure_filename

import memory
import planner

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25MB per request, plenty for a few photos

UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
ALLOWED_PHOTO_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "heic"}

_secret_path = os.path.join(os.path.dirname(__file__), ".flask_secret")
if not os.path.exists(_secret_path):
    with open(_secret_path, "wb") as f:
        f.write(os.urandom(32))
with open(_secret_path, "rb") as f:
    app.secret_key = f.read()

memory.init_db()

# In-memory store for active plan-and-iterate conversations, keyed by a
# per-browser-session plan id. Lost on server restart — fine for a small
# local app; anything finalized is already saved to SQLite by then.
PLAN_SESSIONS: dict[str, dict] = {}


def current_user_id():
    return session.get("user_id")


@app.context_processor
def inject_user():
    return {"current_user_name": session.get("user_name")}


@app.before_request
def require_login():
    if request.endpoint in ("login", "static") or current_user_id():
        return
    return redirect(url_for("login"))


def _save_photos(trip_id: int):
    """Save any uploaded photos from request.files['photos'] and attach them to trip_id."""
    for file in request.files.getlist("photos"):
        if not file or not file.filename:
            continue
        ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
        if ext not in ALLOWED_PHOTO_EXTENSIONS:
            continue
        filename = f"{trip_id}_{uuid.uuid4().hex}.{ext}"
        file.save(os.path.join(UPLOAD_FOLDER, secure_filename(filename)))
        memory.add_photo(trip_id, filename)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            return render_template("login.html", error="Please enter a name.")
        session["user_id"] = memory.get_or_create_user(name)
        session["user_name"] = name
        return redirect(url_for("home"))
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def home():
    user_id = current_user_id()
    finalized_plans = memory.get_planned_trips(user_id, status="finalized")
    family_trips = memory.get_family_trips()[:6]
    return render_template("home.html", finalized_plans=finalized_plans, family_trips=family_trips)


@app.route("/plan", methods=["GET"])
def plan():
    # Always a fresh form — the nav's Make a Plan link should never show stale results.
    if not planner.OPENAI_API_KEY:
        return render_template("plan.html", error="OPENAI_API_KEY is not set on the server.", itinerary=None)
    return render_template("plan.html", itinerary=None, error=None)


def _destinations_from_form():
    names = request.form.getlist("dest_name")
    days = request.form.getlist("dest_days")
    destinations = []
    for i, name in enumerate(names):
        name = name.strip()
        if not name:
            continue
        try:
            d = int(days[i]) if i < len(days) and days[i].strip() else 1
        except ValueError:
            d = 1
        destinations.append({"name": name, "days": max(d, 1)})
    return destinations


def _stash_plan(itinerary, messages, start_date, total_days):
    plan_id = str(uuid.uuid4())
    end_date = planner.compute_end_date(start_date, total_days)
    PLAN_SESSIONS[plan_id] = {
        "messages": messages,
        "itinerary": itinerary,
        "start_date": start_date,
        "end_date": end_date,
    }
    session["plan_id"] = plan_id


@app.route("/plan/generate", methods=["POST"])
def plan_generate():
    destinations = _destinations_from_form()
    interests = request.form.get("interests", "").strip() or None
    start_date = request.form.get("start_date", "").strip() or None
    hotel = request.form.get("hotel", "").strip() or None
    comments = request.form.get("comments", "").strip() or None

    if not destinations:
        return render_template("plan.html", error="Please enter at least one destination.", itinerary=None)

    itinerary, messages = planner.generate_itinerary(
        current_user_id(), destinations, interests, start_date, hotel, comments
    )
    _stash_plan(itinerary, messages, start_date, sum(d["days"] for d in destinations))

    return render_template("plan.html", itinerary=itinerary, error=None, can_finalize=True)


@app.route("/plan/surprise", methods=["POST"])
def plan_surprise():
    country = request.form.get("country", "").strip()
    try:
        days = max(int(request.form.get("days", "3")), 1)
    except ValueError:
        days = 3

    if not country:
        return render_template("plan.html", error="Please enter a country.", itinerary=None)

    itinerary, messages = planner.generate_random_itinerary(current_user_id(), country, days)
    _stash_plan(itinerary, messages, None, days)

    return render_template("plan.html", itinerary=itinerary, error=None, can_finalize=True)


@app.route("/plan/adjust", methods=["POST"])
def plan_adjust():
    plan_id = session.get("plan_id")
    state = PLAN_SESSIONS.get(plan_id) if plan_id else None
    if not state:
        return redirect(url_for("plan"))

    instruction = request.form.get("instruction", "").strip()
    if instruction:
        itinerary, messages = planner.revise_itinerary(state["messages"], instruction)
        state["itinerary"] = itinerary
        state["messages"] = messages

    return render_template("plan.html", itinerary=state["itinerary"], error=None, can_finalize=True)


@app.route("/plan/finalize", methods=["POST"])
def plan_finalize():
    plan_id = session.get("plan_id")
    state = PLAN_SESSIONS.get(plan_id) if plan_id else None
    if not state:
        return redirect(url_for("plan"))

    destination_label = state["itinerary"]["destination"]
    saved_id = memory.save_planned_trip(
        current_user_id(), destination_label, state["start_date"], state["end_date"], state["itinerary"]
    )
    session.pop("plan_id", None)
    PLAN_SESSIONS.pop(plan_id, None)

    return redirect(url_for("plan_detail", plan_id=saved_id))


@app.route("/plans")
def plans():
    user_id = current_user_id()
    finalized = memory.get_planned_trips(user_id, status="finalized")
    completed = memory.get_planned_trips(user_id, status="completed")
    return render_template("plans.html", finalized=finalized, completed=completed)


@app.route("/plans/<int:plan_id>")
def plan_detail(plan_id):
    user_id = current_user_id()
    try:
        p = memory.get_planned_trip(plan_id, user_id)
    except ValueError:
        return redirect(url_for("plans"))
    return render_template("plan_detail.html", plan=p)


@app.route("/plans/<int:plan_id>/complete")
def plan_complete(plan_id):
    user_id = current_user_id()
    try:
        p = memory.get_planned_trip(plan_id, user_id)
    except ValueError:
        return redirect(url_for("plans"))
    return redirect(url_for(
        "log", destination=p["destination"], start_date=p["start_date"] or "",
        end_date=p["end_date"] or "", plan_id=plan_id,
    ))


@app.route("/log", methods=["GET"])
def log():
    return render_template(
        "log.html",
        destination=request.args.get("destination", ""),
        start_date=request.args.get("start_date", ""),
        end_date=request.args.get("end_date", ""),
        plan_id=request.args.get("plan_id", ""),
    )


@app.route("/log", methods=["POST"])
def log_submit():
    user_id = current_user_id()

    destination = request.form.get("destination", "").strip()
    start_date = request.form.get("start_date", "").strip()
    end_date = request.form.get("end_date", "").strip()
    overall_rating = request.form.get("overall_rating") or None
    notes = request.form.get("notes", "").strip()
    plan_id = request.form.get("plan_id", "").strip()

    trip_id = memory.add_trip(
        user_id, destination, start_date, end_date,
        float(overall_rating) if overall_rating else None, notes,
        source_plan_id=int(plan_id) if plan_id else None,
    )

    place_names = request.form.getlist("place_name")
    place_categories = request.form.getlist("place_category")
    place_dates = request.form.getlist("place_date")
    place_ratings = request.form.getlist("place_rating")
    place_notes = request.form.getlist("place_notes")
    for i, name in enumerate(place_names):
        if not name.strip():
            continue
        rating = place_ratings[i] if i < len(place_ratings) else ""
        memory.add_visit(
            trip_id, name.strip(), destination,
            place_categories[i] if i < len(place_categories) else "",
            place_dates[i] if i < len(place_dates) else "",
            float(rating) if rating else None,
            place_notes[i] if i < len(place_notes) else "",
        )

    rest_names = request.form.getlist("restaurant_name")
    rest_cuisines = request.form.getlist("restaurant_cuisine")
    rest_dates = request.form.getlist("restaurant_date")
    rest_ratings = request.form.getlist("restaurant_rating")
    rest_notes = request.form.getlist("restaurant_notes")
    for i, name in enumerate(rest_names):
        if not name.strip():
            continue
        rating = rest_ratings[i] if i < len(rest_ratings) else ""
        memory.add_restaurant_visit(
            trip_id, name.strip(), destination,
            rest_cuisines[i] if i < len(rest_cuisines) else "",
            rest_dates[i] if i < len(rest_dates) else "",
            float(rating) if rating else None,
            rest_notes[i] if i < len(rest_notes) else "",
        )

    _save_photos(trip_id)

    if plan_id:
        try:
            memory.mark_planned_trip_completed(int(plan_id), user_id, trip_id)
        except (ValueError, TypeError):
            pass

    return redirect(url_for("history_detail", trip_id=trip_id))


@app.route("/history")
def history():
    user_id = current_user_id()
    destination = request.args.get("destination") or None
    trips = memory.get_trips(user_id, destination)
    return render_template("history.html", trips=trips, destination=destination or "")


@app.route("/history/<int:trip_id>")
def history_detail(trip_id):
    try:
        detail = memory.get_trip_detail(trip_id)
    except ValueError:
        return redirect(url_for("history"))
    is_owner = detail["trip"]["user_id"] == current_user_id()
    return render_template("history_detail.html", detail=detail, is_owner=is_owner)


@app.route("/history/<int:trip_id>/edit", methods=["GET"])
def history_edit(trip_id):
    if memory.get_trip_owner(trip_id) != current_user_id():
        abort(403)
    detail = memory.get_trip_detail(trip_id)
    return render_template("history_edit.html", detail=detail)


@app.route("/history/<int:trip_id>/edit", methods=["POST"])
def history_edit_submit(trip_id):
    if memory.get_trip_owner(trip_id) != current_user_id():
        abort(403)

    destination = request.form.get("destination", "").strip()
    start_date = request.form.get("start_date", "").strip()
    end_date = request.form.get("end_date", "").strip()
    overall_rating = request.form.get("overall_rating") or None
    notes = request.form.get("notes", "").strip()

    memory.update_trip(
        trip_id, destination, start_date, end_date,
        float(overall_rating) if overall_rating else None, notes,
    )

    memory.replace_visits(trip_id)

    place_names = request.form.getlist("place_name")
    place_categories = request.form.getlist("place_category")
    place_dates = request.form.getlist("place_date")
    place_ratings = request.form.getlist("place_rating")
    place_notes = request.form.getlist("place_notes")
    for i, name in enumerate(place_names):
        if not name.strip():
            continue
        rating = place_ratings[i] if i < len(place_ratings) else ""
        memory.add_visit(
            trip_id, name.strip(), destination,
            place_categories[i] if i < len(place_categories) else "",
            place_dates[i] if i < len(place_dates) else "",
            float(rating) if rating else None,
            place_notes[i] if i < len(place_notes) else "",
        )

    rest_names = request.form.getlist("restaurant_name")
    rest_cuisines = request.form.getlist("restaurant_cuisine")
    rest_dates = request.form.getlist("restaurant_date")
    rest_ratings = request.form.getlist("restaurant_rating")
    rest_notes = request.form.getlist("restaurant_notes")
    for i, name in enumerate(rest_names):
        if not name.strip():
            continue
        rating = rest_ratings[i] if i < len(rest_ratings) else ""
        memory.add_restaurant_visit(
            trip_id, name.strip(), destination,
            rest_cuisines[i] if i < len(rest_cuisines) else "",
            rest_dates[i] if i < len(rest_dates) else "",
            float(rating) if rating else None,
            rest_notes[i] if i < len(rest_notes) else "",
        )

    _save_photos(trip_id)

    return redirect(url_for("history_detail", trip_id=trip_id))


@app.route("/family")
def family():
    destination = request.args.get("destination") or None
    trips = memory.get_family_trips(destination)
    return render_template("family.html", trips=trips, destination=destination or "")


if __name__ == "__main__":
    # 5000 collides with macOS AirPlay Receiver on many Macs, so default to 5050.
    app.run(host="0.0.0.0", port=5050, debug=False)
