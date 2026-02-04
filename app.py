# FLASK SETUP
import os
from flask import Flask, request, render_template, redirect, url_for, session, flash
from datetime import datetime
from datetime import timedelta

# FIREBASE SETUP (ADMIN + AUTH)
import firebase_admin
from firebase_admin import credentials, firestore

import pyrebase
from firebase_config import firebase_config

app = Flask(__name__)
app.secret_key = "super_secret_key_123"   # REQUIRED for login sessions


# FIREBASE ADMIN (FIRESTORE)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CRED_PATH = os.path.join(BASE_DIR, "serviceAccountKey.json")

cred = credentials.Certificate(CRED_PATH)
firebase_admin.initialize_app(cred)
db = firestore.client()


# FIREBASE AUTHENTICATION (PYREBASE)
firebase = pyrebase.initialize_app(firebase_config)
auth = firebase.auth()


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
    """Returns True if the logged-in user matches the required_role."""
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
    """Return (uid, profile_dict) for the first matching user email, else (None, None)."""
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


def get_boxer_dashboard_context(uid):
    profile = get_user_profile(uid) or {}

    # Latest 7 weight logs (newest first)
    logs_ref = (
        db.collection("users").document(uid).collection("weight_logs")
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .limit(7)
        .stream()
    )
    weight_logs = [doc.to_dict() for doc in logs_ref]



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

        change = newest - oldest
        avg_daily = change / days
        projected = newest + (avg_daily * 7)

        # IMPORTANT: update existing metrics (do NOT overwrite and lose keys)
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

    return {
        "profile": profile,
        "metrics": metrics,
        "graph_data": graph_data,
        "weight_logs": weight_logs,
        "coach_requests": coach_requests,
        "linked_coaches": linked_coaches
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

    if active_cut:
        try:
            weight_to_lose = round(
                float(active_cut["current_weight"]) - float(active_cut["target_weight"]),
                2
            )

            calories = active_cut.get("result", {}).get("daily_intake_kcal")
            if calories:
                macros = calculate_macros(int(calories))

            training = training_recommendations(weight_to_lose)
            recovery = recovery_recommendations()

        except Exception:
            pass

        fight_date = None

        if active_cut:
            created_at = active_cut.get("timestamp")
            days = active_cut.get("days_to_fight")

            if created_at and days is not None:
                fight_date = (created_at + timedelta(days=int(days))).strftime("%d %b %Y")

    # PROGRESS DATA FOR GRAPH
    progress_data = {
        "labels": [],
        "actual": [],
        "planned": []
    }

    if active_cut:
        start_weight = float(active_cut["current_weight"])
        target_weight = float(active_cut["target_weight"])
        days = int(active_cut.get("days_to_fight", 0))

        progress_data["labels"] = [f"Day {i}" for i in range(days + 1)]
        progress_data["planned"] = build_planned_series(
            start_weight,
            target_weight,
            days
        )

        logs_ref = (
            db.collection("users")
            .document(uid)
            .collection("weight_logs")
            .order_by("timestamp", direction=firestore.Query.ASCENDING)
            .stream()
        )

        actual_weights = [float(doc.to_dict()["weight"]) for doc in logs_ref]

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
        except Exception:
            pass

    db.collection("users").document(uid).collection("calculations").add({
        "current_weight": current_weight,
        "target_weight": target_weight,
        "gender": gender,
        "days_to_fight": days_to_fight,
        "result": result,
        "timestamp": datetime.now(),
        "status": "active",
        "created_at": firestore.SERVER_TIMESTAMP,
        "completed_at": None
    })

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

# MACRO CALCULATIONS
def calculate_macros(calories):
    protein_g = round(2.2 * 67)
    fat_g = round((calories * 0.25) / 9)
    carbs_g = round((calories - (protein_g * 4 + fat_g * 9)) / 4)

    return {
        "protein": protein_g,
        "carbs": carbs_g,
        "fats": fat_g
    }


def training_recommendations(weight_to_lose):
    return {
        "sessions": 5,
        "intensity": "moderate" if weight_to_lose <= 1.5 else "high"
    }


def recovery_recommendations():
    return {
        "sleep": "7–9 hours",
        "rest_days": "1–2",
        "mobility": "daily mobility work"
    }


# WEIGHT LOG (Data projected in table)
@app.route('/log_weight', methods=['POST'])
def log_weight():
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']
    weight = float(request.form['weight'])

    db.collection("users").document(uid).collection("weight_logs").add({
        "weight": weight,
        "timestamp": datetime.now()
    })

    flash("Weight logged successfully.", "success")
    return redirect(url_for('dashboard'))



# DELETE WEIGHT LOG ITEM
@app.route('/delete_weight/<log_id>')
def delete_weight(log_id):

    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']
    db.collection("users").document(uid).collection("weight_logs").document(log_id).delete()

    return redirect(url_for('log_weight'))


# VIEW SAVED WEIGHT CUT CALCULATIONS
@app.route('/saved_cuts')
def saved_cuts():
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']

    cuts_ref = db.collection("users").document(uid).collection("calculations")
    cuts = cuts_ref.order_by("timestamp", direction=firestore.Query.DESCENDING).stream()

    saved = []
    for c in cuts:
        cut = c.to_dict()
        cut['id'] = c.id
        saved.append(cut)

    return render_template("saved_cuts.html", cuts=saved)


# DELETE SAVED WEIGHT CUT
@app.route('/delete_cut/<cut_id>')
def delete_cut(cut_id):
    if not login_required():
        return redirect(url_for('login'))

    uid = session['user']
    db.collection("users").document(uid).collection("calculations").document(cut_id).delete()

    flash("Saved weight cut deleted successfully.", "info")
    return redirect(url_for('saved_cuts'))


# BOXER: VIEW COACH REQUESTS (OPTIONAL PAGE)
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


# COACH: REQUEST LINK BY BOXER EMAIL
# COACH: REQUEST LINK BY BOXER EMAIL (ACTION ONLY)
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

    logs_ref = (
        db.collection("users").document(boxer_uid).collection("weight_logs")
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .limit(14)
        .stream()
    )
    logs = [{"id": doc.id, **doc.to_dict()} for doc in logs_ref]

    cuts_ref = (
        db.collection("users").document(boxer_uid).collection("calculations")
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .limit(1)
        .stream()
    )
    cuts = [doc.to_dict() for doc in cuts_ref]
    latest_cut = cuts[0] if cuts else None

    metrics_ctx = get_boxer_dashboard_context(boxer_uid)
    metrics = metrics_ctx.get("metrics")

    return render_template("coach_boxer_view.html", boxer=boxer_profile, user=get_current_user(), logs=logs, latest_cut=latest_cut,metrics=metrics)

# HELPER: ENFORCE ONE ACTIVE CUT
def get_active_weight_cut(uid):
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

    flash("Weight cut completed. You can now start a new one.", "success")
    return redirect(url_for("dashboard"))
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

    if request.method == "POST":
        display_name = request.form.get("display_name", "").strip()

        if display_name:
            profile_ref.update({"name": display_name})
            flash("Account updated successfully.", "success")

        return redirect(url_for("account_settings"))

    return render_template("account.html", user=user)


# RUN FLASK APP
if __name__ == "__main__":
    app.run(debug=True)
