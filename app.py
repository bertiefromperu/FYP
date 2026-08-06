# FLASK SETUP
import os
from flask import Flask, request, render_template, redirect, url_for, session, flash, jsonify
import uuid
from datetime import datetime
from datetime import timedelta
from services.openai_coach import answer_as_coach
import json

# FIREBASE SETUP (ADMIN + AUTH)
import firebase_admin
from firebase_admin import credentials, firestore

import pyrebase
from firebase_config import firebase_config

app = Flask(__name__, static_folder="public/static")
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-only-not-for-production")


# FIREBASE ADMIN (FIRESTORE)
firebase_creds_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT")
if firebase_creds_json:
    cred = credentials.Certificate(json.loads(firebase_creds_json))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    cred = credentials.Certificate(os.path.join(BASE_DIR, "ServiceAccountKey.json"))

firebase_admin.initialize_app(cred)
db = firestore.client()


# FIREBASE AUTHENTICATION (PYREBASE)
firebase = pyrebase.initialize_app(firebase_config)
auth = firebase.auth()

# Allows one ongoing conversation per user
AI_CHAT_ID = "default"

# HELPER: SIMPLE LOGIN CHECK
def login_required():
    if "user" not in session:
        flash("Please log in first.", "warning")
        return False
    return True


def get_user_profile(uid):
    doc = db.collection("users").document(uid).get()
    return doc.to_dict() if doc.exists else None


def require_role(required_role):
    if not login_required():
        return False

    uid = session["user"]
    profile = get_user_profile(uid)

    if not profile:
        session.clear()
        flash("Session expired. Please log in again.", "warning")
        return False

    if profile.get("role", "boxer") != required_role:
        flash("You do not have access to that page.", "danger")
        return False

    return True

def find_user_by_email(email):
    matches = db.collection("users").where("email", "==", email).limit(1).get()
    if not matches:
        return None, None
    doc = matches[0]
    return doc.id, doc.to_dict()

def get_current_user():
    if "user" not in session:
        return None

    uid = session["user"]
    return get_user_profile(uid) or {}

# PROGRESS METRICS HELPERS (DERIVED FROM WEIGHT LOGS)
def calculate_trend_direction(change):
    if change is None:
        return "insufficient_data"
    if change < -0.2:
        return "cutting"
    if change > 0.2:
        return "gaining"
    return "maintaining"


def classify_cut_pace(avg_daily_change):
    if avg_daily_change is None:
        return None

    abs_change = abs(avg_daily_change)

    if abs_change <= 0.1:
        return "slow"
    elif abs_change <= 0.25:
        return "moderate"
    else:
        return "aggressive"


def calculate_logging_consistency(weight_logs):
    if len(weight_logs) < 2:
        return "low"

    timestamps = [log.get("timestamp") for log in weight_logs if log.get("timestamp")]
    if len(timestamps) < 2:
        return "low"

    delta_days = (timestamps[0] - timestamps[-1]).total_seconds() / 86400
    if delta_days <= 7:
        return "high"
    elif delta_days <= 21:
        return "medium"
    return "low"


def prepare_graph_data(weight_logs, projected_weight=None):
    ordered_logs = sorted(weight_logs, key=lambda x: x.get("timestamp"))
    clean_dates = []
    clean_weights = []

    for log in ordered_logs:
        ts = log.get("timestamp")
        w = log.get("weight")
        if ts and w is not None:
            clean_dates.append(ts.strftime("%Y-%m-%d"))
            clean_weights.append(float(w))

    return {
        "dates": clean_dates,
        "weights": clean_weights,
        "projected_7d": projected_weight
    }

# COACH RECOMMENDATIONS (aligned with trend banner)
def generate_coach_recommendations(metrics, latest_cut, trend_insight=None):
    if not metrics or not latest_cut:
        return None

    recommendations = []
    tone = "neutral"
    label = "Monitor"

    pace = metrics.get("pace")
    projected = metrics.get("projected_7d")
    target = latest_cut.get("target_weight")
    consistency = metrics.get("consistency")
    weekly_change = metrics.get("weekly_change")
    avg_daily = metrics.get("avg_daily_change")

    # If trend banner exists, use it as the "source of truth" for top-level state
    banner_label = (trend_insight or {}).get("label", "").lower()
    banner_tone = (trend_insight or {}).get("tone", None)

    # 1) Data quality first (match banner)
    if consistency in ("low", "medium") or "not enough data" in banner_label or "data quality" in banner_label:
        label = "Improve Data Consistency"
        tone = "warning" if consistency == "low" else "info"
        recommendations.append("Aim for 4–7 weigh-ins per week (same time each day if possible).")
        recommendations.append("Avoid changing training load aggressively until the trend is clearer.")
        recommendations.append("Reassess pacing once the next few logs come in.")
        return {"label": label, "tone": tone, "recommendations": recommendations}

    # 2) If banner says aggressive, coach card must follow (no 'On Track' here)
    if "aggressive" in banner_label or pace == "aggressive" or (weekly_change is not None and weekly_change < -1.2):
        label = "High Fatigue Risk"
        tone = "danger" if banner_tone else "danger"
        recommendations.append("Reduce conditioning volume by 10–20% this week.")
        recommendations.append("Keep sparring sharp but cap overall intensity to protect recovery.")
        recommendations.append("Push carbs around training and prioritise hydration.")
        recommendations.append("If performance dips, hold the deficit steady for 2–3 days.")
        return {"label": label, "tone": tone, "recommendations": recommendations}

    # 3) If banner says trending up, coach focuses on compliance + water swings
    if "trending up" in banner_label or metrics.get("trend") == "gaining":
        label = "Weight Trending Up"
        tone = "warning"
        recommendations.append("Check sodium/carb swings and late meals (water can mask fat loss).")
        recommendations.append("Keep steps/cardio consistent for 3–4 days before making big changes.")
        recommendations.append("If trend continues, adjust deficit slightly (5–8%) or add light LISS.")
        return {"label": label, "tone": tone, "recommendations": recommendations}

    # 4) Slow pace: only escalate if projected suggests risk
    if "slow" in banner_label or pace == "slow":
        label = "Slow Pace"
        tone = "info"
        recommendations.append("Maintain training quality and tighten day-to-day consistency.")
        recommendations.append("If weigh-in is approaching, consider a small deficit increase (5%) or extra light cardio.")
        if projected and target and projected > target:
            recommendations.append("Projection suggests the boxer may fall behind if nothing changes.")
            tone = "warning"
        return {"label": label, "tone": tone, "recommendations": recommendations}

    # 5) Plateau (only if banner didn't already call something else)
    if avg_daily is not None and abs(avg_daily) < 0.03:
        label = "Potential Plateau"
        tone = "warning"
        recommendations.append("Add one light conditioning session or increase daily steps slightly.")
        recommendations.append("Consider a short 5% calorie reduction, then reassess after 3–4 logs.")
        recommendations.append("Keep recovery high to avoid compensating with fatigue eating.")
        return {"label": label, "tone": tone, "recommendations": recommendations}

    # 6) On track (only if banner is also effectively 'on track')
    label = "On Track"
    tone = "positive"
    recommendations.append("Maintain current training intensity and recovery routine.")
    recommendations.append("Keep nutrition consistent, avoid unnecessary changes.")
    recommendations.append("Start taper planning about 7 days out.")
    return {"label": label, "tone": tone, "recommendations": recommendations}


def get_boxer_dashboard_context(uid):
    profile = get_user_profile(uid) or {}

    active_cut = get_active_weight_cut(uid)
    active_cut_id = active_cut["id"] if active_cut else None

    # Latest 7 weight logs for the ACTIVE cut (newest first)
    logs_query = db.collection("users").document(uid).collection("weight_logs")
    if active_cut_id:
        logs_query = logs_query.where("cut_id", "==", active_cut_id)

    logs_ref = (
        logs_query
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .limit(7)
        .stream()
    )

    weight_logs = []
    for doc in logs_ref:
        d = doc.to_dict() or {}
        d["id"] = doc.id
        weight_logs.append(d)

    # Advanced Metrics (Weight log progress calculations)
    metrics = {
        "weekly_change": None,
        "avg_daily_change": None,
        "projected_7d": None,
        "trend": None,
        "pace": None,
        "consistency": calculate_logging_consistency(weight_logs)
    }

    if len(weight_logs) >= 2:
        newest = float(weight_logs[0].get("weight", 0))
        oldest = float(weight_logs[-1].get("weight", 0))

        # Use time difference if available, fall back to number of entries
        newest_ts = weight_logs[0].get("timestamp")
        oldest_ts = weight_logs[-1].get("timestamp")

        days = None
        if newest_ts and oldest_ts:
            try:
                delta = newest_ts - oldest_ts
                days = max(delta.total_seconds() / 86400.0, 1.0)
            except Exception:
                days = None

        if not days:
            days = max(len(weight_logs) - 1, 1)

        # Calculations for Weight Log Progress Trends
        change = newest - oldest
        avg_daily = change / days
        projected = newest + (avg_daily * 7)

        # Weight Log Progress Trends (only available on Coach's side)
        metrics.update({
            "weekly_change": round(change, 2),
            "avg_daily_change": round(avg_daily, 3),
            "projected_7d": round(projected, 2),
            "trend": calculate_trend_direction(change),
            "pace": classify_cut_pace(avg_daily),
            "consistency": calculate_logging_consistency(weight_logs)
        })

    # Graph-ready data for later (Angular/interactive chart)
    graph_data = prepare_graph_data(weight_logs, metrics.get("projected_7d"))

    # Pending coach requests for boxer
    requests_ref = (
        db.collection("users").document(uid).collection("coach_requests")
        .order_by("requested_at", direction=firestore.Query.DESCENDING)
        .stream()
    )
    coach_requests = [{"coach_uid": doc.id, **doc.to_dict()} for doc in requests_ref]

    # Linked coaches (optional display)
    linked_ref = db.collection("users").document(uid).collection("coaches").stream()
    linked_coaches = [{"coach_uid": doc.id, **doc.to_dict()} for doc in linked_ref]


    trend_insight = build_trend_interpretation(metrics, role="boxer")

    return {
        "profile": profile,
        "metrics": metrics,
        "graph_data": graph_data,
        "weight_logs": weight_logs,
        "coach_requests": coach_requests,
        "linked_coaches": linked_coaches,
        "trend_insight": trend_insight
    }


# ACTIVE WEIGHT CUT HELPER
def _get_active_weight_cut_legacy(uid):
    cuts = (
        db.collection("users")
        .document(uid)
        .collection("calculations")
        .where("status", "==", "active")
        .limit(1)
        .stream()
    )

    for doc in cuts:
        data = doc.to_dict()
        data["id"] = doc.id
        return data

    return None

# WEIGHT LOG HELPER (TRACKS STARTING WEIGHT AND DAYS TO FIGHT FOR EFFECTIVE WEIGHT LOGS)
def build_planned_series(start_weight, target_weight, days):
    if days <= 0:
        return []

    daily_change = (start_weight - target_weight) / days
    return [
        round(start_weight - (daily_change * d), 2)
        for d in range(days + 1)
    ]

# ENSURES USER EXISTS WITHIN EVERY TEMPLATE
@app.context_processor
def inject_user():
    uid = session.get("user")
    if not uid:
        return {"user": None}

    try:
        doc = db.collection("users").document(uid).get()
        if doc.exists:
            return {"user": doc.to_dict()}
    except Exception:
        pass

    return {"user": None}

# LANDING PAGE (INDEX)
@app.route('/')
def home():
    return render_template('index.html')


# SIGNUP PAGE
@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':

        email = request.form['email']
        password = request.form['password']

        try:
            # Create Firebase auth user
            user = auth.create_user_with_email_and_password(email, password)
            uid = user['localId']

            # Save user profile in Firestore
            db.collection("users").document(uid).set({
                "name": request.form.get("name", "").strip(),
                "email": email,
                "gender": request.form.get("gender"),
                "role": request.form.get("role", "boxer"),
                "created_at": datetime.now()
            })

            flash("Account created! Please log in.", "success")
            return redirect(url_for('login'))

        except Exception as e:
            error_message = str(e)

            if "EMAIL_EXISTS" in error_message:
                flash("An account with this email already exists. Please log in instead.", "danger")
            elif "WEAK_PASSWORD" in error_message:
                flash("Your password is too weak. Please use at least 6 characters.", "danger")
            elif "INVALID_EMAIL" in error_message:
                flash("Invalid email format. Please enter a valid email.", "danger")
            else:
                flash("Error creating account. Please try again.", "danger")

            return redirect(url_for('signup'))

    return render_template('signup.html')


# LOGIN PAGE
@app.route('/login', methods=['GET', 'POST'])
def login():

    if request.method == 'POST':

        email = request.form['email']
        password = request.form['password']

        try:
            # Verify user credentials
            user = auth.sign_in_with_email_and_password(email, password)

            # Store user ID in session
            session['user'] = user['localId']

            flash("Logged in successfully!", "success")

            uid = user['localId']
            profile = get_user_profile(uid) or {}
            if profile.get("role") == "coach":
                return redirect(url_for('coach_dashboard'))

            return redirect(url_for('calculator'))

        except:
            flash("Invalid email or password.", "danger")

    return render_template('login.html')


# LOGOUT
@app.route('/logout')
def logout():
    session.pop('user', None)
    flash("Logged out successfully.", "info")
    return redirect(url_for('home'))


# DASHBOARD
@app.route('/dashboard')
def dashboard():
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']
    profile = get_user_profile(uid) or {}

    if profile.get("role") == "coach":
        return redirect(url_for("coach_dashboard"))

    ctx = get_boxer_dashboard_context(uid)
    ctx["user"] = get_current_user()
    ctx["today_date"] = datetime.now().strftime("%d/%m/%Y")

    # Active cut
    active_cut = get_active_weight_cut(uid)

    weight_to_lose = None
    macros = None
    training = None
    recovery = None
    fight_date = None
    fight_date_iso = None

    if active_cut:
        try:
            weight_to_lose = round(
                float(active_cut["current_weight"]) - float(active_cut["target_weight"]),
                2
            )
            # avoids negative values if someone enters a higher target than current
            weight_to_lose = max(weight_to_lose, 0)
        except Exception:
            weight_to_lose = None


        if weight_to_lose is not None:
            training = training_recommendations(active_cut, ctx.get("metrics"))
            recovery = recovery_recommendations(active_cut, ctx.get("metrics"))

        # Macros
        calories = active_cut.get("result", {}).get("daily_intake_kcal")

        if calories:
            try:
                pace = ctx.get("metrics", {}).get("pace")

                macros = calculate_macros(
                    int(calories),
                    float(active_cut.get("current_weight")),
                    pace
                )

            except (TypeError, ValueError):
                macros = None

    # Fight date (display + ISO for JS countdown)
    fight_date = None
    fight_date_iso = None

    created_at = None
    days_to_fight = None

    if active_cut:
        created_at = active_cut.get("timestamp") or active_cut.get("created_at")
        days_to_fight = active_cut.get("days_to_fight")

    if created_at and days_to_fight is not None:
        try:
            fight_dt = created_at + timedelta(days=int(days_to_fight))
            fight_date = fight_dt.strftime("%d %b %Y")
            fight_date_iso = fight_dt.strftime("%Y-%m-%d")
        except Exception:
            fight_date = None
            fight_date_iso = None

    # PROGRESS DATA FOR GRAPH
    progress_data = {
        "labels": [],
        "actual": [],
        "planned": []
    }

    if active_cut and active_cut.get("id"):
        active_cut_id = active_cut["id"]

        start_weight = float(active_cut["current_weight"])
        target_weight = float(active_cut["target_weight"])
        days = int(active_cut.get("days_to_fight", 0))

        progress_data["labels"] = [f"Day {i}" for i in range(days + 1)]
        progress_data["planned"] = build_planned_series(start_weight, target_weight, days)

        # Query logs for THIS active cut only, ordered newest -> oldest (uses your existing index)
        logs_stream = (
            db.collection("users").document(uid)
              .collection("weight_logs")
              .where("cut_id", "==", active_cut_id)
              .order_by("timestamp", direction=firestore.Query.DESCENDING)
              .stream()
        )

        # Convert to list once, then reverse so chart shows oldest -> newest
        logs_docs = list(logs_stream)
        logs_docs.reverse()

        actual_weights = []
        for doc in logs_docs:
            data = doc.to_dict() or {}
            w = data.get("weight")
            if w is None:
                continue
            try:
                actual_weights.append(float(w))
            except (TypeError, ValueError):
                continue

        # Pad with None so your JS graph doesn't break
        while len(actual_weights) < len(progress_data["labels"]):
            actual_weights.append(None)

        progress_data["actual"] = actual_weights

    ctx.update({
        "active_cut": active_cut,
        "weight_to_lose": weight_to_lose,
        "macros": macros,
        "training": training,
        "recovery": recovery,
        "progress_data": progress_data,
        "weight_logs": ctx.get("weight_logs", []),
        "fight_date": fight_date,
        "fight_date_iso": fight_date_iso,
    })

    return render_template("dashboard.html", **ctx)

# CALCULATOR ROUTE
@app.route('/calculator')
def calculator():
    if not login_required():
        return redirect(url_for('login'))

    user = get_current_user()

    if user.get("role") == "coach":
        return redirect(url_for("coach_dashboard"))

    return render_template(
        "calculator.html",
        user=user
    )


# CALCULATOR ROUTE
@app.route('/calculate', methods=['POST'])
def calculate():

    if not login_required():
        return redirect(url_for('login'))

    data = request.form

    current_weight = float(data['current_weight'])
    target_weight = float(data['target_weight'])
    fight_date = datetime.strptime(data['fight_date'], "%Y-%m-%d").date()
    days_to_fight = (fight_date - datetime.today().date()).days or 1
    gender = data['gender']

    # Perform calculation
    result = weight_cut_calculator(current_weight, target_weight, days_to_fight)
    result['gender'] = gender

    # Save calculation under user
    uid = session['user']

    # Iteration 4: enforce one active cut (complete previous if present)
    existing_active = get_active_weight_cut(uid)
    if existing_active:
        try:
            db.collection("users").document(uid).collection("calculations").document(existing_active["id"]).update({
                "status": "completed",
                "completed_at": firestore.SERVER_TIMESTAMP
            })
            try:
                db.collection("users").document(uid).update({"active_cut_id": None})
            except Exception:
                pass
        except Exception:
            pass

    doc_ref, _ = db.collection("users").document(uid).collection("calculations").add({
        "current_weight": current_weight,
        "target_weight": target_weight,
        "days_to_fight": days_to_fight,
        "result": result,
        "timestamp": datetime.now(),
        "status": "active",
        "created_at": firestore.SERVER_TIMESTAMP,
        "completed_at": None
    })

    # Active cut mode applies immediately
    try:
        db.collection("users").document(uid).update({"active_cut_id": doc_ref.id})
    except Exception:
        pass

    ctx = get_boxer_dashboard_context(uid)
    ctx['result'] = result
    ctx["today_date"] = datetime.now().strftime("%d/%m/%Y")
    ctx["view_mode"] = request.args.get("view", "my_cut")

    return redirect(url_for('dashboard'))


# WEIGHT CUT CALCULATION LOGIC
def weight_cut_calculator(current, target, days):

    total_loss = current - target
    weeks = days / 7
    weekly_loss = total_loss / weeks if weeks else 0

    daily_deficit = (total_loss * 7700) / days if days else 0
    maintenance_intake = 2500
    daily_intake = maintenance_intake - daily_deficit

    # SAFETY RATING
    if weeks >= 8 and weekly_loss <= 0.75:
        rating = "safe"
        message = "This is a safe and gradual weight cut. Keep following best training and nutrition practices."
    elif 4 <= weeks < 8 and weekly_loss <= 1.25:
        rating = "moderate"
        message = "This weight cut is manageable but requires discipline. Monitor hydration and recovery."
    else:
        rating = "unsafe"
        message = "This weight cut may be unsafe. Consult your coach before moving forward."

    return {
        "total_loss_kg": round(total_loss, 2),
        "weekly_loss_kg": round(weekly_loss, 2),
        "daily_deficit_kcal": int(daily_deficit),
        "estimated_maintenance_kcal": int(maintenance_intake),
        "daily_intake_kcal": int(daily_intake) if daily_intake > 0 else 0,
        "rating": rating,
        "message": message
    }

# MACRO CALCULATIONS (dynamic macro calculations, that adjust based off of cut pace)
def calculate_macros(calories, target_weight, pace=None):

    # Default science-based ranges
    protein_per_kg = 2.2
    fat_ratio = 0.30
    strategy_label = "Nutrition Adjustments Based from Cut Pace"
    strategy_label2 = "Balanced Cut:"
    strategy_message = "Macros are balanced for steady fat loss and performance maintenance."

    # Adjust based on cut pace
    if pace == "aggressive":
        protein_per_kg = 2.4
        fat_ratio = 0.30
        strategy_label = "Nutrition Adjustments Based from Cut Pace"
        strategy_label2 = "High Protein Preservation Phase:"
        strategy_message = (
            "Protein has been increased to help preserve lean mass during a rapid weight cut. "
            "Monitor fatigue and recovery closely."
        )

    elif pace == "slow":
        protein_per_kg = 2.0
        fat_ratio = 0.35
        strategy_label = "Nutrition Adjustments Based from Cut Pace"
        strategy_label2 = "Gradual Cut Phase:"
        strategy_message = (
            "Macros support a slower rate of weight loss, prioritising training performance and hormonal balance."
        )

    # Calculate grams
    protein_g = round(protein_per_kg * target_weight)
    fat_g = round((calories * fat_ratio) / 9)
    carbs_g = round((calories - (protein_g * 4 + fat_g * 9)) / 4)

    return {
        "protein": protein_g,
        "carbs": carbs_g,
        "fats": fat_g,
        "strategy_label": strategy_label,
        "strategy_label2": strategy_label2,
        "strategy_message": strategy_message,
        "protein_per_kg": protein_per_kg,
        "fat_ratio_pct": int(fat_ratio * 100),
        "carb_ratio_pct": round((carbs_g * 4 / calories) * 100)

    }


def _safe_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

# DYNAMIC TRAINING RECOMMENDATIONS (BASED OFF BOTH CUT PACE AND OVERALL WEIGHT TO LOSE)
def training_recommendations(active_cut, metrics):
    if not active_cut:
        return None

    current_w = _safe_float(active_cut.get("current_weight"))
    target_w = _safe_float(active_cut.get("target_weight"))
    days_to_fight = int(active_cut.get("days_to_fight") or 0)

    if current_w is None or target_w is None:
        return None

    kg_to_lose = max(round(current_w - target_w, 2), 0)
    pct_to_lose = (kg_to_lose / current_w * 100) if current_w > 0 else 0

    weeks_to_fight = max(days_to_fight / 7.0, 0.1)
    required_weekly = (kg_to_lose / weeks_to_fight) if kg_to_lose > 0 else 0

    avg_daily = (metrics or {}).get("avg_daily_change")
    actual_weekly = None
    if avg_daily is not None:
        try:
            actual_weekly = round((-float(avg_daily)) * 7.0, 2)
        except Exception:
            actual_weekly = None

    consistency = (metrics or {}).get("consistency")
    pace = (metrics or {}).get("pace")

    # If data quality is weak, recommendations are not as dynamic, suggests prioritising logging.
    if consistency in ("low", "medium"):
        return {
            "headline": "Log more weigh-ins first",
            "sessions": "4–6",
            "intensity": "Moderate",
            "focus": "Keep training consistent while you build a clearer trend (same time each day if possible).",
            "conditioning": "Keep cardio steady, avoid sudden jumps in volume.",
            "sparring": "Keep sparring normal, but don’t add extra hard rounds just to chase the scale.",
            "strength": "2 sessions (full-body), focus on quality reps.",
            "note": "Once you have 4–7 weight logs, BoxCut can adjust advice based on your real pace."
        }

    fight_week = days_to_fight <= 7 and kg_to_lose > 0

    pace_ratio = None
    if required_weekly > 0 and actual_weekly is not None:
        pace_ratio = actual_weekly / required_weekly

    behind = (pace_ratio is not None and pace_ratio < 0.8)
    aggressive = (pace == "aggressive") or (pace_ratio is not None and pace_ratio > 1.2) or (required_weekly >= 1.2)
    high_cut = pct_to_lose >= 6.0
    short_notice = days_to_fight <= 21

    # recommendations
    headline = "On track"
    sessions = "5–6"
    intensity = "High Intensity with close monitoring"
    focus = "Maintain technical boxing work and keep training quality high."
    conditioning = "2 conditioning sessions, keep output consistent."
    sparring = "Keep sparring sharp, taper volume as you get closer to weigh-in."
    strength = "2 sessions (full-body), avoid chasing maxes late in camp."
    note = None

    if fight_week:
        headline = "Fight week focus"
        sessions = "3–5"
        intensity = "Low – Moderate Intensity"
        focus = "Sharp skills, speed, and movement. Keep sessions short and clean."
        conditioning = "Light work only (easy tempo/steps). Avoid hard conditioning that spikes fatigue."
        sparring = "No heavy sparring. Prioritise timing and confidence."
        strength = "Optional light maintenance (mobility + activation)."
        note = "Keep weight predictable. Don’t introduce anything new this week."

    elif aggressive or (high_cut and short_notice):
        headline = "High fatigue risk"
        sessions = "4–5"
        intensity = "Slightly reduce intensity"
        focus = "Protect performance. Keep key sessions, reduce extra volume."
        conditioning = "Reduce conditioning volume by about 10–20%. Keep it controlled."
        sparring = "Keep intensity, cap rounds. Avoid back-to-back hard days."
        strength = "1–2 sessions, stay away from failure and heavy eccentrics."
        note = "If energy drops or sleep worsens, hold the deficit steady for 2–3 days."

    elif behind and not fight_week:
        headline = "Behind schedule"
        sessions = "5–6"
        intensity = "Moderate"
        focus = "Tighten day-to-day consistency, don’t panic cut."
        conditioning = "Add 1 extra light session or increase daily steps for 4–5 days, then reassess."
        sparring = "Keep sparring quality high, avoid adding extra hard rounds late week."
        strength = "2 sessions, keep it crisp and time-efficient."
        note = "If the trend doesn’t improve after a few logs, BoxCut can suggest a small adjustment."

    if kg_to_lose > 0 and days_to_fight > 0:
        pace_line = f"Target: ~{round(required_weekly, 2)} kg/week"
        if actual_weekly is not None:
            pace_line += f" (recent: ~{round(actual_weekly, 2)} kg/week)"
        note = (note + " " if note else "") + pace_line

    return {
        "headline": headline,
        "sessions": sessions,
        "intensity": intensity,
        "focus": focus,
        "conditioning": conditioning,
        "sparring": sparring,
        "strength": strength,
        "note": note
    }

# DYNAMIC RECOVERY RECOMMENDATIONS (BASED OFF CUT PACE)
def recovery_recommendations(active_cut, metrics):
    if not active_cut:
        return None

    days_to_fight = int(active_cut.get("days_to_fight") or 0)
    pace = (metrics or {}).get("pace")
    consistency = (metrics or {}).get("consistency")

    fight_week = days_to_fight <= 7

    sleep = "7–9 hours"
    rest_days = "1–2"
    mobility = "10–15 mins daily"
    hydration = "Keep fluids + salt consistent day to day"
    fuel = "Carbs 60–90 mins pre-session, protein + carbs within 1–2 hours after"
    warning = None

    if consistency in ("low", "medium"):
        warning = "Log weight consistently (4–7 per week) so recovery and pacing can be adjusted accurately."

    if pace == "aggressive":
        sleep = "8–9 hours"
        rest_days = "2"
        mobility = "15 mins daily + extra shoulder/hip work"
        warning = warning or "If sleep worsens or cramps increase, reduce conditioning volume and stabilise caloric intake for 48–72 hours."

    if fight_week:
        sleep = "8–9 hours"
        rest_days = "2"
        mobility = "Light mobility daily, keep it relaxing"
        hydration = "Avoid big fluid swings. Keep intake steady."
        fuel = "Keep meals familiar. Don’t experiment with new foods or supplements."

    return {
        "sleep": sleep,
        "rest_days": rest_days,
        "mobility": mobility,
        "hydration": hydration,
        "fuel": fuel,
        "warning": warning
    }


# WEIGHT LOG (Data projected in table)
@app.route('/log_weight', methods=['POST'])
def log_weight():
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']
    weight = float(request.form['weight'])

    active_cut = get_active_weight_cut(uid)
    cut_id = active_cut["id"] if active_cut else None

    db.collection("users").document(uid).collection("weight_logs").add({
        "weight": weight,
        "timestamp": datetime.now(),
        "cut_id": cut_id
    })

    flash("Weight logged successfully.", "success")
    return redirect(url_for('dashboard'))

# DELETE WEIGHT LOG ITEM
@app.route('/delete_weight_log/<log_id>')
def delete_weight_log(log_id):
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']

    # delete the log
    db.collection("users").document(uid).collection("weight_logs").document(log_id).delete()

    flash("Weight log deleted.", "info")

    # go back to where the user came from, fallback to dashboard
    return redirect(request.referrer or url_for('dashboard'))


# VIEW COMPLETED AND CURRENT WEIGHT CUTS
@app.route('/saved_cuts')
def saved_cuts():
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']

    # get active cut id from user doc
    user_doc = db.collection("users").document(uid).get()
    user_data = user_doc.to_dict() if user_doc.exists else {}
    active_cut_id = user_data.get("active_cut_id")

    cuts_ref = db.collection("users").document(uid).collection("calculations")
    cuts = cuts_ref.order_by("timestamp", direction=firestore.Query.DESCENDING).stream()

    saved = []
    for c in cuts:
        cut = c.to_dict()
        cut['id'] = c.id

        # label active cut (supports pointer and status)
        is_active_by_pointer = (c.id == active_cut_id)
        is_active_by_status = (cut.get("status") == "active")
        cut['is_active'] = is_active_by_pointer or is_active_by_status

        # keep status consistent even if older docs don’t have it yet
        cut['status'] = cut.get("status") or ("active" if cut['is_active'] else "saved")

        saved.append(cut)

    return render_template("saved_cuts.html", cuts=saved)


# DELETE SAVED CUT FUNCTION
@app.route('/delete_cut/<cut_id>')
def delete_cut(cut_id):
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']
    user_ref = db.collection("users").document(uid)
    cut_ref = user_ref.collection("calculations").document(cut_id)

    # If this cut is active, clear active_cut_id
    user_doc = user_ref.get()
    user_data = user_doc.to_dict() if user_doc.exists else {}
    if user_data.get("active_cut_id") == cut_id:
        user_ref.update({"active_cut_id": None})

    # Delete associated weight logs
    logs = user_ref.collection("weight_logs").where("cut_id", "==", cut_id).stream()
    for log in logs:
        log.reference.delete()

    # Delete the cut
    cut_ref.delete()

    flash("Saved weight cut deleted successfully.", "info")
    return redirect(url_for('saved_cuts'))

# BOXER: VIEW COACH REQUESTS
@app.route('/boxer/coach_requests')
def boxer_coach_requests():
    if not require_role("boxer"):
        return redirect(url_for('dashboard'))

    uid = session["user"]
    ctx = get_boxer_dashboard_context(uid)
    return render_template("boxer_coach_requests.html", **ctx)


# BOXER: ACCEPT COACH REQUEST
@app.route('/boxer/coach_requests/accept/<coach_uid>')
def accept_coach_request(coach_uid):
    if not require_role("boxer"):
        return redirect(url_for('dashboard'))

    boxer_uid = session["user"]

    req_doc = db.collection("users").document(boxer_uid).collection("coach_requests").document(coach_uid).get()
    if not req_doc.exists:
        flash("Coach request not found.", "warning")
        return redirect(url_for("dashboard"))

    coach_profile = get_user_profile(coach_uid) or {}
    boxer_profile = get_user_profile(boxer_uid) or {}

    db.collection("users").document(coach_uid).collection("boxers").document(boxer_uid).set({
        "boxer_uid": boxer_uid,
        "boxer_email": boxer_profile.get("email"),
        "boxer_name": boxer_profile.get("name"),
        "linked_at": datetime.now()
    })

    db.collection("users").document(boxer_uid).collection("coaches").document(coach_uid).set({
        "coach_uid": coach_uid,
        "coach_email": coach_profile.get("email"),
        "coach_name": coach_profile.get("name"),
        "linked_at": datetime.now()
    })

    db.collection("users").document(boxer_uid).collection("coach_requests").document(coach_uid).delete()

    flash("Coach linked successfully.", "success")
    return redirect(url_for("dashboard"))


# BOXER: DECLINE COACH REQUEST
@app.route('/boxer/coach_requests/decline/<coach_uid>')
def decline_coach_request(coach_uid):
    if not require_role("boxer"):
        return redirect(url_for('dashboard'))

    boxer_uid = session["user"]
    db.collection("users").document(boxer_uid).collection("coach_requests").document(coach_uid).delete()

    flash("Coach request declined.", "info")
    return redirect(url_for("dashboard"))


# COACH'S DASHBOARD
@app.route('/coach/dashboard')
def coach_dashboard():
    if not require_role("coach"):
        return redirect(url_for("dashboard"))

    coach_uid = session["user"]
    profile = get_user_profile(coach_uid) or {}

    boxer_docs = (
        db.collection("users").document(coach_uid).collection("boxers")
        .order_by("linked_at", direction=firestore.Query.DESCENDING)
        .stream()
    )
    boxers = [{"boxer_uid": doc.id, **doc.to_dict()} for doc in boxer_docs]

    return render_template("coach_dashboard.html", user=profile, boxers=boxers)


# COACH REQUESTS TO LINK WITH BOXER
@app.route('/coach/request_link', methods=['POST'])
def coach_request_link():
    if not require_role("coach"):
        return redirect(url_for("dashboard"))

    coach_uid = session["user"]
    coach_profile = get_user_profile(coach_uid) or {}

    boxer_email = request.form.get("boxer_email", "").strip().lower()

    if not boxer_email:
        flash("Please enter a boxer email.", "danger")
        return redirect(url_for("coach_dashboard"))

    boxer_uid, boxer_profile = find_user_by_email(boxer_email)

    if not boxer_uid or not boxer_profile:
        flash("No boxer account found with that email.", "danger")
        return redirect(url_for("coach_dashboard"))

    if boxer_profile.get("role") != "boxer":
        flash("That email does not belong to a boxer account.", "danger")
        return redirect(url_for("coach_dashboard"))

    db.collection("users").document(boxer_uid).collection("coach_requests").document(coach_uid).set({
        "coach_uid": coach_uid,
        "coach_email": coach_profile.get("email"),
        "coach_name": coach_profile.get("name"),
        "requested_at": datetime.now()
    })

    flash("Link request sent to boxer.", "success")
    return redirect(url_for("coach_dashboard"))


# COACH: VIEW BOXER PROGRESS
@app.route('/coach/boxer/<boxer_uid>')
def coach_view_boxer(boxer_uid):
    if not require_role("coach"):
        return redirect(url_for("dashboard"))

    coach_uid = session["user"]

    link_doc = db.collection("users").document(coach_uid).collection("boxers").document(boxer_uid).get()
    if not link_doc.exists:
        flash("You do not have access to this boxer.", "danger")
        return redirect(url_for("coach_dashboard"))

    boxer_profile = get_user_profile(boxer_uid) or {}

    active_cut = get_active_weight_cut(boxer_uid)
    active_cut_id = active_cut["id"] if active_cut else None

    logs_query = db.collection("users").document(boxer_uid).collection("weight_logs")
    if active_cut_id:
        logs_query = logs_query.where("cut_id", "==", active_cut_id)

    logs_ref = (
        logs_query
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .limit(14)
        .stream()
    )
    logs = [{"id": doc.id, **doc.to_dict()} for doc in logs_ref]

    latest_cut = active_cut

    metrics_ctx = get_boxer_dashboard_context(boxer_uid)
    metrics = metrics_ctx.get("metrics")
    coach_adjustment = generate_coach_recommendations(metrics, latest_cut)

    trend_insight = build_trend_interpretation(metrics, role="coach")

    # CHART DATA
    # (1) Planned vs Actual (line graph)
    # (2) Weekly Weight Change Rate (bar chart)
    progress_data = {"labels": [], "actual": [], "planned": []}
    weekly_rate = {"labels": [], "values": []}

    if active_cut and active_cut_id:
        try:
            start_weight = float(active_cut["current_weight"])
            target_weight = float(active_cut["target_weight"])
            days = int(active_cut.get("days_to_fight", 0))

            # Labels + planned series (same as boxer dashboard)
            progress_data["labels"] = [f"Day {i}" for i in range(days + 1)]
            progress_data["planned"] = build_planned_series(start_weight, target_weight, days)

            logs_stream = (
                db.collection("users").document(boxer_uid)
                  .collection("weight_logs")
                  .where("cut_id", "==", active_cut_id)
                  .order_by("timestamp", direction=firestore.Query.DESCENDING)
                  .stream()
            )

            logs_docs = list(logs_stream)
            logs_docs.reverse()

            actual_weights = []
            for doc in logs_docs:
                data = doc.to_dict() or {}
                w = data.get("weight")
                if w is None:
                    continue
                try:
                    actual_weights.append(float(w))
                except (TypeError, ValueError):
                    continue

            while len(actual_weights) < len(progress_data["labels"]):
                actual_weights.append(None)


            actual_weights = actual_weights[:len(progress_data["labels"])]

            progress_data["actual"] = actual_weights

            # WEEKLY RATE (bar chart)
            num_weeks = max((days + 6) // 7, 1)   # 1..N weeks based on camp length
            weekly_rate["labels"] = [f"Week {i}" for i in range(1, num_weeks + 1)]
            weekly_rate["values"] = [0] * num_weeks

            clean_weights = [w for w in actual_weights if w is not None]

            if len(clean_weights) >= 2:
                # chunk into weeks (7 logs per chunk)
                week_chunks = [clean_weights[i:i+7] for i in range(0, len(clean_weights), 7)]

                for i, wk in enumerate(week_chunks):
                    if i >= num_weeks:
                        break

                    # If only 1 log in that week, show 0 change
                    if len(wk) < 2:
                        weekly_rate["values"][i] = 0
                    else:
                        weekly_rate["values"][i] = round(wk[-1] - wk[0], 2)

        except Exception:
            pass

    return render_template(
        "coach_boxer_view.html",
        boxer=boxer_profile,
        user=get_current_user(),
        logs=logs,
        latest_cut=latest_cut,
        metrics=metrics,
        trend_insight=trend_insight,
        coach_adjustment=coach_adjustment,
        progress_data=progress_data,
        weekly_rate=weekly_rate
    )

# HELPER: ENFORCE ONE ACTIVE CUT
def get_active_weight_cut(uid):
    profile = get_user_profile(uid) or {}
    active_cut_id = profile.get("active_cut_id")

    if active_cut_id:
        doc = (
            db.collection("users")
            .document(uid)
            .collection("calculations")
            .document(active_cut_id)
            .get()
        )
        if doc.exists:
            data = doc.to_dict()
            data["id"] = doc.id
            # if something went out of sync, fix it quietly
            if data.get("status") != "active":
                try:
                    db.collection("users").document(uid).update({"active_cut_id": None})
                except Exception:
                    pass
            else:
                return data

    # fallback
    return _get_active_weight_cut_legacy(uid)

# Trend interpretation (both Boxer and Coach accounts)
def build_trend_interpretation(metrics, role="boxer"):
    if not metrics:
        return None

    consistency = metrics.get("consistency")
    trend = metrics.get("trend")
    pace = metrics.get("pace")
    weekly_change = metrics.get("weekly_change")
    avg_daily = metrics.get("avg_daily_change")

    # Not enough data / low quality first
    if consistency == "low" or trend == "insufficient_data":
        return {
            "tone": "info",
            "label": "Not enough data yet",
            "message": "Log weight a few more times to make trends and projections reliable."
        }

    if consistency == "medium":
        return {
            "tone": "info",
            "label": "Data quality: Medium",
            "message": "Logging is a bit inconsistent. Daily logs will make trends more accurate."
        }

    # Consistency high: now interpret pace + trend
    if pace == "aggressive":
        return {
            "tone": "warning" if role == "boxer" else "danger",
            "label": "Aggressive pace",
            "message": "Your rate of change is quite fast. Keep an eye on recovery, hydration, and energy levels. Consult with coach." if role == "boxer"
                       else "Rate of change is fast. Keep an eye on recovery and consider adjusting the plan if needed."
        }

    if pace == "slow":
        return {
            "tone": "info",
            "label": "Slow pace",
            "message": "Progress is gradual. If you’re close to weigh-in, you may need more consistency." if role == "boxer"
                       else "Progress is slow. If weigh-in is close, consider whether adjustments are needed."
        }

    # Trend direction
    if trend == "gaining":
        return {
            "tone": "warning",
            "label": "Weight trending up",
            "message": "Your recent logs are moving up. This can happen with food/salt/water swings, but keep tracking closely." if role == "boxer"
                       else "Recent logs are trending up. Could be water swings, but worth monitoring closely."
        }

    if trend == "maintaining":
        return {
            "tone": "info",
            "label": "Holding steady",
            "message": "Your weight is fairly stable lately. Keep logging and the plan will stay accurate."
        }

    # Default (cutting + moderate pace etc.)
    if weekly_change is not None and avg_daily is not None:
        return {
            "tone": "info",
            "label": "On track",
            "message": f"Trend looks positive. Average change is {avg_daily} kg/day (about {weekly_change} kg over the recent window)."
        }

    return {
        "tone": "info",
        "label": "On track",
        "message": "Trend looks positive. Keep logging consistently to stay accurate."
    }

# COMPLETE BOXER WEIGHT CUT
@app.route("/complete_cut/<cut_id>", methods=["POST"])
def complete_cut(cut_id):
    uid = session.get("user")
    if not uid:
        return redirect(url_for("login"))

    db.collection("users") \
      .document(uid) \
      .collection("calculations") \
      .document(cut_id) \
      .update({
          "status": "completed",
          "completed_at": firestore.SERVER_TIMESTAMP
      })

    # Clear active cut pointer
    try:
        db.collection("users").document(uid).update({"active_cut_id": None})
    except Exception:
        pass

    flash("Weight cut completed. You can now start a new one.", "success")
    return redirect(url_for("dashboard"))

# ACCOUNT SETTINGS
@app.route("/account", methods=["GET", "POST"])
def account_settings():
    if not login_required():
        return redirect(url_for("login"))

    uid = session["user"]
    user = get_current_user()

    if not user:
        session.clear()
        flash("Session expired. Please log in again.", "warning")
        return redirect(url_for("login"))

    profile_ref = db.collection("users").document(uid)

    # Update display name
    if request.method == "POST":
        display_name = request.form.get("display_name", "").strip()

        if display_name:
            profile_ref.update({"name": display_name})
            flash("Account updated successfully.", "success")
        else:
            flash("Display name cannot be empty.", "warning")

        return redirect(url_for("account_settings"))

    # Load profile (role)
    profile = get_user_profile(uid) or {}
    role = profile.get("role")

    # Connections data (role-aware)
    coach_requests = []
    linked_coaches = []
    linked_boxers = []

    if role == "boxer":
        dash_ctx = get_boxer_dashboard_context(uid) or {}
        coach_requests = dash_ctx.get("coach_requests") or []
        linked_coaches = dash_ctx.get("linked_coaches") or []

    elif role == "coach":
        boxer_docs = (
            db.collection("users").document(uid).collection("boxers")
              .order_by("linked_at", direction=firestore.Query.DESCENDING)
              .stream()
        )
        linked_boxers = [{"boxer_uid": doc.id, **(doc.to_dict() or {})} for doc in boxer_docs]

    return render_template(
        "account.html",
        user=user,
        coach_requests=coach_requests,
        linked_coaches=linked_coaches,
        linked_boxers=linked_boxers
    )

# UNLINK COACH
@app.route("/boxer/unlink_coach/<coach_uid>", methods=["POST"])
def unlink_coach(coach_uid):
    if not require_role("boxer"):
        return redirect(url_for("dashboard"))

    boxer_uid = session["user"]

    # Delete link on both sides
    db.collection("users").document(boxer_uid).collection("coaches").document(coach_uid).delete()
    db.collection("users").document(coach_uid).collection("boxers").document(boxer_uid).delete()

    flash("Coach unlinked successfully.", "info")
    return redirect(url_for("account_settings"))

# UNLINK BOXER
@app.route("/coach/unlink_boxer/<boxer_uid>", methods=["POST"])
def unlink_boxer(boxer_uid):
    if not require_role("coach"):
        return redirect(url_for("dashboard"))

    coach_uid = session["user"]

    db.collection("users").document(coach_uid).collection("boxers").document(boxer_uid).delete()
    db.collection("users").document(boxer_uid).collection("coaches").document(coach_uid).delete()

    flash("Boxer unlinked successfully.", "info")
    return redirect(url_for("account_settings"))


# HELPER: USES CONTEXT FROM BOXERS ACTIVE CUT FOR A SMARTER AI
def build_ai_boxer_context(uid):

    user_profile = get_user_profile(uid) or {}
    role = user_profile.get("role", "boxer")

    active_cut = get_active_weight_cut(uid)

    # Reuses dashboard context because it already:
    # - scopes logs to the active cut
    # - calculates metrics (pace, weekly_change, projections, consistency)
    dash_ctx = get_boxer_dashboard_context(uid)
    metrics = dash_ctx.get("metrics") or {}
    logs = dash_ctx.get("weight_logs") or []
    trend_insight = dash_ctx.get("trend_insight") or {}

    latest_weight = None
    latest_log_date = None
    if logs:
        latest_weight = logs[0].get("weight")
        ts = logs[0].get("timestamp")
        if ts:
            try:
                latest_log_date = ts.strftime("%d %b %Y")
            except Exception:
                latest_log_date = None

    # Fight / weigh-in date (based on existing cut timestamp + days_to_fight)
    weigh_in_date = None
    if active_cut:
        created_at = active_cut.get("timestamp")
        days_to_fight = active_cut.get("days_to_fight")
        if created_at and days_to_fight is not None:
            try:
                weigh_in_date = (created_at + timedelta(days=int(days_to_fight))).strftime("%d %b %Y")
            except Exception:
                weigh_in_date = None

    # Dynamic macros (same as dashboard)
    macros = None
    calories = None
    if active_cut:
        calories = active_cut.get("result", {}).get("daily_intake_kcal")

        if calories and active_cut.get("current_weight") is not None:
            try:
                pace = metrics.get("pace")
                macros = calculate_macros(
                    int(calories),
                    float(active_cut.get("current_weight")),
                    pace
                )
            except Exception:
                macros = None

    # Context pack (keep it short so prompts stay stable)
    context = {
        "role": role,
        "active_cut": bool(active_cut),
        "latest_weight": latest_weight,
        "latest_log_date": latest_log_date,
        "current_weight_at_cut_start": active_cut.get("current_weight") if active_cut else None,
        "target_weight": active_cut.get("target_weight") if active_cut else None,
        "weigh_in_date": weigh_in_date,
        "days_to_fight": active_cut.get("days_to_fight") if active_cut else None,
        "calories_target": calories,
        "macros_g": {
            "protein": macros.get("protein"),
            "carbs": macros.get("carbs"),
            "fats": macros.get("fats"),
        } if macros else None,
        "metrics": {
            "weekly_change": metrics.get("weekly_change"),
            "avg_daily_change": metrics.get("avg_daily_change"),
            "projected_7d": metrics.get("projected_7d"),
            "pace": metrics.get("pace"),
            "consistency": metrics.get("consistency"),
            "trend": metrics.get("trend"),
        },
        "trend_banner": {
            "label": trend_insight.get("label"),
            "message": trend_insight.get("message"),
            "tone": trend_insight.get("tone"),
        } if trend_insight else None,
        "notes_for_ai": (
            "If active_cut is false or latest_weight is missing, ask the user to set up a cut / log weight. "
            "Do not guess missing numbers."
        ),
    }

    # Readable text block (simple + stable)
    lines = []
    lines.append(f"Role: {context['role']}")
    lines.append(f"Active cut: {context['active_cut']}")
    lines.append(f"Latest weight: {context['latest_weight']} (logged: {context['latest_log_date']})")
    lines.append(f"Cut start weight: {context['current_weight_at_cut_start']}")
    lines.append(f"Target weight: {context['target_weight']}")
    lines.append(f"Weigh-in date: {context['weigh_in_date']} (days to fight: {context['days_to_fight']})")
    lines.append(f"Calories target: {context['calories_target']}")
    if context["macros_g"]:
        m = context["macros_g"]
        lines.append(f"Macros (g): protein {m['protein']}, carbs {m['carbs']}, fats {m['fats']}")
    met = context["metrics"]
    lines.append(
        f"Metrics: weekly_change {met['weekly_change']}, avg_daily_change {met['avg_daily_change']}, "
        f"projected_7d {met['projected_7d']}, pace {met['pace']}, consistency {met['consistency']}, trend {met['trend']}"
    )
    if context["trend_banner"]:
        b = context["trend_banner"]
        lines.append(f"Trend banner: {b['label']} | {b['message']}")

    return "\n".join(lines)

# HELPER: AI Coach Chats
def _ai_chat_ref(uid, chat_id):
    return db.collection("users").document(uid).collection("ai_chats").document(chat_id)

def _ai_messages_ref(uid, chat_id):
    return _ai_chat_ref(uid, chat_id).collection("messages")

def ensure_ai_chat_exists(uid, chat_id, title=None):
    chat_ref = _ai_chat_ref(uid, chat_id)
    snap = chat_ref.get()
    if not snap.exists:
        chat_ref.set({
            "title": title or "New chat",
            "created_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
            "last_message_preview": ""
        })

def save_ai_message(uid, chat_id, role, content):
    ensure_ai_chat_exists(uid, chat_id)

    _ai_messages_ref(uid, chat_id).add({
        "role": role,  # "user" or "assistant"
        "content": content,
        "created_at": firestore.SERVER_TIMESTAMP,
    })

    # Keeps chat documents fresh for ordering in a chat list
    update_data = {
        "updated_at": firestore.SERVER_TIMESTAMP,
    }

    if role == "assistant":
        update_data["last_message_preview"] = (content[:60] + "...") if len(content) > 60 else content

    _ai_chat_ref(uid, chat_id).update(update_data)

def load_ai_history(uid, chat_id, limit=30):
    ensure_ai_chat_exists(uid, chat_id)

    docs = (
        _ai_messages_ref(uid, chat_id)
        .order_by("created_at", direction=firestore.Query.ASCENDING)
        .limit(limit)
        .stream()
    )

    history = []
    for d in docs:
        data = d.to_dict() or {}
        history.append({
            "role": data.get("role"),
            "content": data.get("content"),
        })
    return history

# HELPER: SET TITLE FOR AI CHAT
def maybe_set_chat_title(uid, chat_id, first_user_text):
    chat_ref = _ai_chat_ref(uid, chat_id)
    snap = chat_ref.get()
    if not snap.exists:
        return

    data = snap.to_dict() or {}
    current_title = (data.get("title") or "").strip()

    # Only auto-title if it's still generic
    if current_title.lower() in ["", "new chat", "chat"]:
        title = first_user_text.strip()
        if len(title) > 32:
            title = title[:32] + "..."
        chat_ref.update({"title": title})

@app.route("/ai-coach")
def ai_coach_page():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("ai_coach.html")

# AI COACH (OPENAI API)
@app.route("/api/ai-coach", methods=["POST"])
def ai_coach():
    if "user" not in session:
        return jsonify({"error": "Unauthorized"}), 401

    uid = session["user"]
    data = request.get_json(silent=True) or {}

    question = (data.get("question") or "").strip()
    chat_id = (data.get("chat_id") or "").strip()

    if not question:
        return jsonify({"error": "Empty question"}), 400

    # If no chat_id, create a new chat automatically using the first message as title
    if not chat_id:
        chat_id = uuid.uuid4().hex[:12]
        title = question if len(question) <= 32 else (question[:32] + "...")
        ensure_ai_chat_exists(uid, chat_id, title=title)

    # Save user message in this chat thread
    save_ai_message(uid, chat_id, "user", question)
    maybe_set_chat_title(uid, chat_id, question)

    # Build context + get AI reply
    boxer_context = build_ai_boxer_context(uid)
    reply = answer_as_coach(boxer_context, question)

    # Save assistant message in this chat thread
    save_ai_message(uid, chat_id, "assistant", reply)

    # Return reply + chat_id so frontend can keep track of the thread
    return jsonify({"reply": reply, "chat_id": chat_id})

# STORE MULTIPLE AI CONVERSATIONS ON FIRESTORE
@app.route("/api/ai-coach/chats", methods=["GET"])
def ai_list_chats():
    if "user" not in session:
        return jsonify({"error": "Unauthorized"}), 401

    uid = session["user"]

    chats = (
        db.collection("users").document(uid).collection("ai_chats")
        .order_by("updated_at", direction=firestore.Query.DESCENDING)
        .limit(30)
        .stream()
    )

    out = []
    for c in chats:
        d = c.to_dict() or {}

        created_at = d.get("created_at")
        updated_at = d.get("updated_at")

        # Firestore timestamps are often "DatetimeWithNanoseconds" which supports isoformat()
        created_iso = created_at.isoformat() if created_at else None
        updated_iso = updated_at.isoformat() if updated_at else None

        out.append({
            "chat_id": c.id,
            "title": d.get("title") or "Chat",
            "last_message_preview": d.get("last_message_preview", ""),
            "created_at": created_iso,
            "updated_at": updated_iso,
        })

    return jsonify({"chats": out})

# CREATE NEW AI CHATS
@app.route("/api/ai-coach/chats", methods=["POST"])
def ai_create_chat():
    if "user" not in session:
        return jsonify({"error": "Unauthorized"}), 401

    uid = session["user"]
    data = request.get_json(silent=True) or {}

    title = (data.get("title") or "New chat").strip()
    chat_id = uuid.uuid4().hex[:12]

    ensure_ai_chat_exists(uid, chat_id, title=title)

    return jsonify({"chat_id": chat_id, "title": title})

# LOAD AI CONVERSATION
@app.route("/api/ai-coach/chats/<chat_id>/messages", methods=["GET"])
def ai_get_chat_messages(chat_id):
    if "user" not in session:
        return jsonify({"error": "Unauthorized"}), 401

    uid = session["user"]

    history = load_ai_history(uid, chat_id, limit=50)
    return jsonify({"history": history})

# AI Chat History
@app.route("/api/ai-coach/history", methods=["GET"])
def ai_coach_history():
    if "user" not in session:
        return jsonify({"error": "Unauthorized"}), 401

    uid = session["user"]
    history = load_ai_history(uid, limit=30)
    return jsonify({"history": history})

# Information Pages
@app.route("/learn/iaba")
def learn_iaba():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("learn_iaba.html")


@app.route("/learn/science")
def learn_science():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("learn_science.html")


@app.route("/learn/weight-classes")
def learn_weight_classes():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("learn_weight_classes.html")


# RUN FLASK APP
if __name__ == "__main__":
    app.run(debug=True)
