"""TaskMate MVP - run with:  python app.py   then open http://127.0.0.1:5000"""
import os

from dotenv import load_dotenv

if os.environ.get("TASKMATE_TESTING") != "1":
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import calendar as cal
import json
import secrets
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import ai_planner
import db
import services as S
from services import RuleError

app = Flask(__name__)
# Behind a tunnel or host (e.g. Cloudflare Quick Tunnel) use the public https address in links.
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["DEMO"] = os.environ.get("TASKMATE_DEMO", "1") == "1"
app.config["MAX_CONTENT_LENGTH"] = 11 * 1024 * 1024
app.teardown_appcontext(db.close_db)

COLORS = ["#5B74D6", "#3FA79B", "#8E6CC9", "#C9567A", "#D98A3D", "#4A90C2"]


def _ensure_db():
    """First run: create the database and, in demo mode, the synthetic demo team."""
    con = db.connect()
    db.init_db(con)
    empty = con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    con.close()
    if empty and app.config["DEMO"]:
        import seed
        seed.main()


_ensure_db()


def _secret_key():
    env = os.environ.get("TASKMATE_SECRET")
    if env:
        return env
    con = db.connect()
    db.init_db(con)
    row = con.execute("SELECT value FROM meta WHERE key='secret'").fetchone()
    if not row:
        key = secrets.token_hex(32)
        con.execute("INSERT INTO meta(key, value) VALUES('secret', ?)", (key,))
        con.commit()
    else:
        key = row["value"]
    con.close()
    return key


app.secret_key = _secret_key()


# ---------------------------------------------------------------- helpers
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    return db.get_db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return wrapper


def project_page(fn):
    """Loads the project, checks membership and runs the 24 h / 48 h timers."""
    @wraps(fn)
    @login_required
    def wrapper(pid, *a, **kw):
        con = db.get_db()
        try:
            S.require_member(con, pid, session["uid"])
            S.process_timers(con, pid)
        except RuleError:
            abort(404)
        return fn(pid, *a, **kw)
    return wrapper


def initials(name):
    return "".join(w[0] for w in name.split()[:2]).upper()


@app.context_processor
def inject():
    con = db.get_db()
    u = current_user()
    ctx = {"me": u, "SKILLS": S.SKILLS, "STAGE_LABEL": S.STAGE_LABEL, "demo": app.config["DEMO"],
           "clock": db.now(con), "clock_offset": db.clock_offset_hours(con), "initials": initials,
           "planner_name": ai_planner.provider_name(),
           "assistant_name": "Gemini agent" if os.environ.get("GEMINI_API_KEY") else "Offline assistant",
           "agent_enabled": bool(os.environ.get("GEMINI_API_KEY"))}
    if u:
        ctx["my_projects"] = S.user_projects(con, u["id"])
        if app.config["DEMO"]:
            ctx["demo_users"] = con.execute("SELECT id, name, color FROM users WHERE email LIKE '%@taskmate.demo' "
                                            "ORDER BY id").fetchall()
    return ctx


def fmt_date(d):
    if isinstance(d, str):
        d = datetime.strptime(d[:10], "%Y-%m-%d")
    return d.strftime("%b %d").replace(" 0", " ")


def fmt_dt(ts):
    if not ts:
        return ""
    d = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    return d.strftime("%b %d, %H:%M").replace(" 0", " ", 1)


def pct(x):
    return f"{x * 100:+.0f}%"


def details(raw):
    """Audit before/after JSON -> short readable text."""
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(data, dict):
        return str(data)
    names = {r["id"]: r["name"].split()[0] for r in db.get_db().execute("SELECT id, name FROM users")}
    parts = []
    for k, v in data.items():
        if v is None:
            v = "none"
        elif k in ("owner", "to", "offered_task_owner", "requested_task_owner") and isinstance(v, int):
            v = names.get(v, v)
        elif k == "stage":
            v = S.STAGE_LABEL.get(v, v)
        elif isinstance(v, dict):
            v = ", ".join(f"{a} {b}" for a, b in v.items())
        parts.append(f"{k.replace('_', ' ')}: {v}")
    return " · ".join(parts)


app.jinja_env.globals.update(initials=initials, STAGE_LABEL=S.STAGE_LABEL)
app.jinja_env.filters.update(details=details, date=fmt_date, dt=fmt_dt, pct=pct,
                             fromjson=lambda s: json.loads(s) if s else None)


def join_url(token):
    base = os.environ.get("TASKMATE_PUBLIC_URL") or app.config.get("PUBLIC_BASE") or request.host_url.rstrip("/")
    return f"{base}/join/{token}"


def share_message(p):
    return (f"Hi! Join our team for \"{p['title']}\" on TaskMate: {join_url(p['join_token'])}\n"
            "Sign up (1 minute), upload your CV, check your skills - that's it. "
            "Then we agree on a fair split of the tasks.")


def project_ctx(pid):
    con = db.get_db()
    uid = session["uid"]
    p = S.project(con, pid)
    ms = S.members(con, pid)
    notes = con.execute("SELECT * FROM notifications WHERE user_id=? AND project_id=? ORDER BY id DESC LIMIT 12",
                        (uid, pid)).fetchall()
    unread = sum(1 for n in notes if not n["is_read"])
    rem = S.reminders(con, pid, uid)
    return {"p": p, "join_link": join_url(p["join_token"]), "share_text": share_message(p),
            "local_only": request.host.startswith(("127.0.0.1", "localhost")) and not app.config.get("PUBLIC_BASE"),
            "members": ms, "by_id": {m["id"]: m for m in ms}, "notes": notes,
            "unread": unread + len(rem), "reminders": rem, "is_creator": p["creator_id"] == uid,
            "bal": S.balance(con, pid), "me_member": next((m for m in ms if m["id"] == uid), None)}


# ---------------------------------------------------------------- auth
@app.route("/")
def home():
    u = current_user()
    if not u:
        return redirect(url_for("login"))
    projects = S.user_projects(db.get_db(), u["id"])
    if not projects:
        return redirect(url_for("new_project"))
    pid = session.get("pid") or projects[-1]["id"]
    if pid not in [p["id"] for p in projects]:
        pid = projects[-1]["id"]
    return redirect(url_for("dashboard", pid=pid))


@app.route("/login", methods=["GET", "POST"])
def login():
    con = db.get_db()
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        u = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if u and check_password_hash(u["pw_hash"], request.form.get("password", "")):
            session.clear()
            session["uid"] = u["id"]
            if request.args.get("invite"):
                return redirect(url_for("join", token=request.args["invite"]))
            nxt = request.args.get("next") or ""
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home"))
        flash("Wrong email or password", "error")
    demo_users = con.execute("SELECT name, email, color FROM users WHERE email LIKE '%@taskmate.demo' ORDER BY id"
                             ).fetchall() if app.config["DEMO"] else []
    return render_template("login.html", demo_users=demo_users, invite=request.args.get("invite"))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    con = db.get_db()
    invite = request.values.get("invite")
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        pw = request.form.get("password", "")
        if len(name) < 2 or "@" not in email or len(pw) < 6:
            flash("Enter your name, a valid email and a password of at least 6 characters", "error")
        elif con.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            flash("An account with this email already exists. Sign in instead.", "error")
        else:
            n = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            cur = con.execute("INSERT INTO users(name, email, pw_hash, color, created_at) VALUES (?,?,?,?,?)",
                              (name, email, generate_password_hash(pw), COLORS[n % len(COLORS)],
                               db.iso(db.now(con))))
            con.commit()
            session.clear()
            session["uid"] = cur.lastrowid
            if invite:
                return redirect(url_for("join", token=invite))
            return redirect(url_for("new_project"))
    joining = S.project_for_token(con, invite) if invite else None
    return render_template("signup.html", invite=invite, joining=joining)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/join/<token>")
def join(token):
    if not current_user():
        return redirect(url_for("signup", invite=token))
    try:
        pid = S.accept_invite(db.get_db(), token, session["uid"])
    except RuleError as e:
        flash(str(e), "error")
        return redirect(url_for("home"))
    session["pid"] = pid
    flash("You're in! Last step: upload your CV.", "ok")
    return redirect(url_for("skills", pid=pid))


# ---------------------------------------------------------------- demo helpers
@app.route("/demo/switch/<int:uid>")
def demo_switch(uid):
    if not app.config["DEMO"]:
        abort(404)
    u = db.get_db().execute("SELECT * FROM users WHERE id=? AND email LIKE '%@taskmate.demo'", (uid,)).fetchone()
    if not u:
        abort(404)
    pid = session.get("pid")
    session.clear()
    session["uid"] = uid
    if pid:
        session["pid"] = pid
    back = request.args.get("next", "/")
    return redirect(back if back.startswith("/") and not back.startswith("//") else "/")


@app.route("/demo/clock", methods=["POST"])
def demo_clock():
    if not app.config["DEMO"]:
        abort(404)
    con = db.get_db()
    step = request.form.get("step")
    offset = db.clock_offset_hours(con)
    offset = 0 if step == "reset" else offset + float(step or 0)
    db.set_clock_offset(con, offset)
    back = request.form.get("next", "/")
    return redirect(back if back.startswith("/") and not back.startswith("//") else "/")


# ---------------------------------------------------------------- setup screens
@app.route("/projects/new", methods=["GET", "POST"])
@login_required
def new_project():
    con = db.get_db()
    if request.method == "POST":
        try:
            pid = S.create_project(con, session["uid"], request.form.get("title", ""), request.form.get("brief", ""),
                                   request.form.get("deliverables", ""), request.form.get("deadline", ""))
        except RuleError as e:
            flash(str(e), "error")
            return render_template("new_project.html", form=request.form)
        session["pid"] = pid
        flash("Project created. Upload your CV, then share the team link.", "ok")
        return redirect(url_for("skills", pid=pid, new=1))
    default_deadline = (db.now(con).date() + timedelta(days=60)).isoformat()
    return render_template("new_project.html", form={"deadline": default_deadline})


@app.route("/p/<int:pid>/skills")
@project_page
def skills(pid):
    con = db.get_db()
    ctx = project_ctx(pid)
    cv_file = con.execute("SELECT * FROM files WHERE project_id=? AND owner_id=? AND kind='cv'",
                          (pid, session["uid"])).fetchone()
    return render_template("skills.html", page="skills", cv_file=cv_file, **ctx)


@app.route("/p/<int:pid>/skills/cv", methods=["POST"])
@project_page
def skills_from_cv(pid):
    """Upload = profile (cv.py). Stored privately, never sent to the AI."""
    import cv
    f = request.files.get("cv")
    try:
        if not f or not f.filename:
            raise RuleError("Choose your CV file first")
        cv.save_cv(db.get_db(), pid, session["uid"], f)
        flash("CV uploaded. Here is what TaskMate found.", "ok")
    except RuleError as e:
        flash(str(e), "error")
    return redirect(url_for("skills", pid=pid))


@app.route("/p/<int:pid>/invite", methods=["POST"])
@project_page
def invite(pid):
    try:
        S.invite(db.get_db(), pid, session["uid"], request.form.get("email", ""))
        flash("Invite link created", "ok")
    except RuleError as e:
        flash(str(e), "error")
    return redirect(request.form.get("next") or url_for("team", pid=pid))


# ---------------------------------------------------------------- main screens
@app.route("/p/<int:pid>/plan")
@project_page
def plan(pid):
    session["pid"] = pid
    con = db.get_db()
    ctx = project_ctx(pid)
    invites = con.execute("SELECT * FROM invites WHERE project_id=? AND accepted=0", (pid,)).fetchall()
    all_tasks = S.tasks(con, pid)
    return render_template("plan.html", page="plan", tasks=[t for t in all_tasks if not t["agreed"]],
                           agreed=[t for t in all_tasks if t["agreed"]], confirmed=S.confirmed_ids(con, pid),
                           active=S.active_members(con, pid), invites=invites, **ctx)


@app.route("/p/<int:pid>/dashboard")
@project_page
def dashboard(pid):
    session["pid"] = pid
    con = db.get_db()
    ctx = project_ctx(pid)
    uid = session["uid"]
    ts = [t for t in S.tasks(con, pid) if t["agreed"]]
    mine = [t for t in ts if t["owner_id"] == uid]
    to_review = [t for t in ts if t["stage"] == "submitted" and t["owner_id"] != uid]
    trades_in = con.execute("SELECT * FROM trades WHERE project_id=? AND to_user=? AND status='pending'",
                            (pid, uid)).fetchall()
    wreqs = [r for r in con.execute("SELECT * FROM weight_requests WHERE project_id=? AND status='pending'",
                                    (pid,)).fetchall() if uid not in json.loads(r["approvals"])]
    done_w = sum(t["weight"] for t in ts if t["stage"] == "done")
    total_w = sum(t["weight"] for t in ts) or 1
    return render_template("dashboard.html", page="dashboard", mine=mine, to_review=to_review, trades_in=trades_in,
                           wreqs=wreqs, progress=done_w / total_w, tasks_by_id={t["id"]: t for t in ts}, **ctx)


@app.route("/p/<int:pid>/tasks")
@project_page
def board(pid):
    session["pid"] = pid
    con = db.get_db()
    ctx = project_ctx(pid)
    uid = session["uid"]
    ts = [t for t in S.tasks(con, pid) if t["agreed"]]
    trades = con.execute("SELECT * FROM trades WHERE project_id=? AND status='pending' AND (to_user=? OR from_user=?)",
                         (pid, uid, uid)).fetchall()
    wreqs = con.execute("SELECT * FROM weight_requests WHERE project_id=? AND status='pending'", (pid,)).fetchall()
    files = {f["task_id"]: f for f in con.execute("SELECT * FROM files WHERE project_id=? AND task_id IS NOT NULL "
                                                  "ORDER BY id", (pid,)).fetchall()}
    view = request.args.get("view", "team")
    return render_template("board.html", page="tasks", tasks=ts, tasks_by_id={t["id"]: t for t in ts},
                           trades=trades, wreqs=wreqs, files=files, view=view, uid=uid,
                           active=S.active_members(con, pid), highlight=request.args.get("task", type=int), **ctx)


@app.route("/p/<int:pid>/calendar")
@project_page
def calendar_view(pid):
    session["pid"] = pid
    con = db.get_db()
    ctx = project_ctx(pid)
    today = db.now(con).date()
    month = request.args.get("m")
    first = datetime.strptime(month, "%Y-%m").date() if month else today.replace(day=1)
    weeks = cal.Calendar(firstweekday=6).monthdatescalendar(first.year, first.month)
    by_day = {}
    for t in S.tasks(con, pid):
        by_day.setdefault(t["due"], []).append(t)
    prev_m = (first - timedelta(days=1)).strftime("%Y-%m")
    next_m = (first + timedelta(days=32)).strftime("%Y-%m")
    return render_template("calendar.html", page="calendar", weeks=weeks, first=first, today=today, by_day=by_day,
                           prev_m=prev_m, next_m=next_m, **ctx)


@app.route("/p/<int:pid>/team")
@project_page
def team(pid):
    session["pid"] = pid
    con = db.get_db()
    ctx = project_ctx(pid)
    files = con.execute("SELECT * FROM files WHERE project_id=? AND kind='work' ORDER BY uploaded_at DESC",
                        (pid,)).fetchall()
    invites = con.execute("SELECT * FROM invites WHERE project_id=? AND accepted=0", (pid,)).fetchall()
    return render_template("team.html", page="team", rep=S.contribution_report(con, pid), files=files,
                           invites=invites, print_mode=False, **ctx)


@app.route("/p/<int:pid>/report")
@project_page
def report(pid):
    con = db.get_db()
    ctx = project_ctx(pid)
    return render_template("report.html", rep=S.contribution_report(con, pid), **ctx)


@app.route("/files/<int:fid>")
@login_required
def download(fid):
    con = db.get_db()
    f = con.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    if not f:
        abort(404)
    try:
        S.require_member(con, f["project_id"], session["uid"])  # teammates may view and download (BR-12)
    except RuleError:
        abort(403)
    if f["kind"] == "cv" and f["owner_id"] != session["uid"]:
        abort(403)  # a CV is private to its owner
    folder = os.path.join(S.UPLOAD_DIR, str(f["project_id"]), str(f["owner_id"]))
    return send_from_directory(folder, f["stored_name"], download_name=f["filename"],
                               as_attachment=request.args.get("dl") == "1")


# ---------------------------------------------------------------- one action endpoint (JSON)
ACTIONS = {
    "generate": lambda con, pid, uid, f, files: "Plan ready from {} ({} tasks)".format(
        *S.generate_plan(con, pid, uid)),
    "add_task": lambda con, pid, uid, f, files: S.add_task(con, pid, uid, f.get("title", ""), f.get("skill"),
                                                          f.get("weight"), f.get("due"), f.get("description", "")),
    "edit_draft": lambda con, pid, uid, f, files: S.edit_draft_task(con, pid, uid, int(f["task"]), f.get("title", ""),
                                                                   f.get("skill"), f.get("weight"), f.get("due")),
    "delete_draft": lambda con, pid, uid, f, files: S.delete_draft_task(con, pid, uid, int(f["task"])),
    "assign": lambda con, pid, uid, f, files: S.run_assignment(con, pid, uid) and None,
    "confirm_weights": lambda con, pid, uid, f, files: S.confirm_weights(con, pid, uid),
    "next_part": lambda con, pid, uid, f, files: "Part {} opened. Generate or add its tasks.".format(
        S.next_part(con, pid, uid, f.get("deliverables", ""), f.get("deadline") or None)),
    "split": lambda con, pid, uid, f, files: S.split_task(con, pid, uid, int(f["task"]), f.get("title", ""),
                                                         f.get("weight")) and None,
    "lock": lambda con, pid, uid, f, files: S.lock_plan(con, pid, uid),
    "start": lambda con, pid, uid, f, files: S.start_task(con, pid, uid, int(f["task"])),
    "edit_own": lambda con, pid, uid, f, files: S.edit_own_task(con, pid, uid, int(f["task"]), f.get("title", ""),
                                                               f.get("description", ""), f.get("due")),
    "reject": lambda con, pid, uid, f, files: S.reject_task(con, pid, uid, int(f["task"])),
    "claim": lambda con, pid, uid, f, files: S.claim_task(con, pid, uid, int(f["task"])),
    "upload": lambda con, pid, uid, f, files: S.upload(con, pid, uid, files["file"],
                                                       int(f["task"]) if f.get("task") else None),
    "confirm_task": lambda con, pid, uid, f, files: S.confirm_task(con, pid, uid, int(f["task"])),
    "send_back": lambda con, pid, uid, f, files: S.send_back(con, pid, uid, int(f["task"]), f.get("comment")),
    "propose_trade": lambda con, pid, uid, f, files: S.propose_trade(con, pid, uid, int(f["task"]), f.get("to_user"),
                                                                     int(f["requested"]) if f.get("requested") else None),
    "accept_trade": lambda con, pid, uid, f, files: S.answer_trade(con, pid, uid, int(f["trade"]), True),
    "decline_trade": lambda con, pid, uid, f, files: S.answer_trade(con, pid, uid, int(f["trade"]), False),
    "request_weight": lambda con, pid, uid, f, files: S.request_weight_change(con, pid, uid, int(f["task"]),
                                                                             f.get("weight")),
    "approve_weight": lambda con, pid, uid, f, files: S.approve_weight_change(con, pid, uid, int(f["request"])),
    "read_notes": lambda con, pid, uid, f, files: con.execute(
        "UPDATE notifications SET is_read=1 WHERE user_id=? AND project_id=?", (uid, pid)) and con.commit(),
}

MESSAGES = {
    "add_task": "Task added", "edit_draft": "Draft updated - confirmations reset", "delete_draft": "Task removed",
    "assign": "Owners assigned", "confirm_weights": "You confirmed the weights", "lock": "Plan locked",
    "start": "Moved to In Progress", "edit_own": "Task updated", "reject": "Task moved to Unassigned",
    "claim": "Task is yours", "upload": "File uploaded", "split": "Task split in two. Trade a part if you need help", "confirm_task": "Confirmed as Done",
    "send_back": "Sent back to In Progress", "propose_trade": "Trade request sent",
    "accept_trade": "Trade accepted - owners swapped", "decline_trade": "Trade declined",
    "request_weight": "Weight change requested", "approve_weight": "Approval recorded", "read_notes": "",
}


@app.route("/api/p/<int:pid>/act", methods=["POST"])
def act(pid):
    u = current_user()
    if not u:
        return jsonify(ok=False, error="Please sign in again"), 401
    con = db.get_db()
    action = request.form.get("action")
    if action not in ACTIONS:
        return jsonify(ok=False, error="Unknown action"), 400
    try:
        S.require_member(con, pid, u["id"])
        S.process_timers(con, pid)
        result = ACTIONS[action](con, pid, u["id"], request.form, request.files)
        if app.config["DEMO"] and action == "confirm_weights":
            S.auto_confirm_demo_bots(con, pid)
            if S.project(con, pid)["status"] == "locked":
                result = "Everyone confirmed. The tasks are now on the board."
    except RuleError as e:
        con.rollback()
        return jsonify(ok=False, error=str(e)), 403
    except ai_planner.PlannerError as e:
        con.rollback()
        return jsonify(ok=False, error=str(e), ai_failed=True), 502
    except (KeyError, ValueError):
        con.rollback()
        return jsonify(ok=False, error="Some information was missing"), 400
    extra = {}
    if isinstance(result, dict):
        extra = {k: v for k, v in result.items() if k == "review"}
        result = (result.get("review") or {}).get("headline")
    msg = result if isinstance(result, str) else MESSAGES.get(action, "Done")
    return jsonify(ok=True, message=msg, **extra)


@app.route("/api/p/<int:pid>/chat", methods=["GET", "POST"])
def chat(pid):
    import assistant
    u = current_user()
    if not u:
        return jsonify(ok=False, error="Please sign in again"), 401
    con = db.get_db()
    try:
        S.require_member(con, pid, u["id"])
        if request.method == "GET":
            return jsonify(ok=True, messages=assistant.history(con, pid, u["id"]), provider=assistant.provider())
        S.process_timers(con, pid)
        answer, used = assistant.ask(con, pid, u["id"], request.form.get("q", ""))
    except RuleError as e:
        return jsonify(ok=False, error=str(e)), 403
    return jsonify(ok=True, answer=answer, provider=used)


@app.route("/api/p/<int:pid>/agent", methods=["POST"])
def agent_chat(pid):
    import taskmate_agent
    u = current_user()
    if not u:
        return jsonify(ok=False, error="Please sign in again"), 401
    con = db.get_db()
    try:
        S.require_member(con, pid, u["id"])
        S.process_timers(con, pid)
        if not os.environ.get("GEMINI_API_KEY"):
            import assistant
            answer, used = assistant.ask(con, pid, u["id"], request.form.get("q", ""))
            return jsonify(ok=True, answer=answer, provider=used, changed=False)

        answer, state, changed = taskmate_agent.ask(con, pid, u["id"], request.form.get("q", ""))
    except RuleError as e:
        return jsonify(ok=False, error=str(e)), 403
    except taskmate_agent.MissingGeminiKey as e:
        return jsonify(ok=False, error=str(e)), 503
    except taskmate_agent.GeminiAPIError as e:
        app.logger.exception("TaskMate Gemini agent failed for project %s and user %s", pid, u["id"])
        return jsonify(ok=False, error=str(e)), 502
    except taskmate_agent.AgentDatabaseError as e:
        app.logger.exception("TaskMate agent database failure for project %s and user %s", pid, u["id"])
        return jsonify(ok=False, error=str(e)), 500
    except taskmate_agent.AgentError as e:
        app.logger.exception("TaskMate agent failed for project %s and user %s", pid, u["id"])
        return jsonify(ok=False, error=str(e)), 502
    return jsonify(ok=True, answer=answer, provider="Gemini agent", state=state, changed=changed)


@app.errorhandler(413)
def too_large(_e):
    return jsonify(ok=False, error="The file is larger than 10 MB"), 413


with app.app_context():
    _con = db.connect()
    db.init_db(_con)
    _con.close()

def _lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    import sys
    port = int(os.environ.get("PORT", 5000))
    share = "--share" in sys.argv
    print(f"\n  TaskMate is running:  http://127.0.0.1:{port}")
    if share:
        ip = _lan_ip()
        app.config["PUBLIC_BASE"] = f"http://{ip}:{port}"
        print(f"  Teammates on the same Wi-Fi open:  http://{ip}:{port}")
        print("  (If Windows asks about the firewall, click Allow.)")
    else:
        print("  Only this computer can open it. To let teammates on the same Wi-Fi join: python app.py --share")
    print(f"  AI planner: {ai_planner.provider_name()}\n")
    app.run(host="0.0.0.0" if share else "127.0.0.1", port=port, debug=False)
