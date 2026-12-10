"""TaskMate business rules (BR-1 .. BR-15). Every write goes through here,
so the screens and the API enforce exactly the same rules."""
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta

import ai_planner
import allocation
from db import due_end, iso, log, notify, now, parse

SKILLS = ai_planner.SKILLS
STAGES = ["todo", "in_progress", "submitted", "done"]
STAGE_LABEL = {"todo": "To Do", "in_progress": "In Progress", "submitted": "Submitted", "done": "Done"}
ALLOWED_EXT = {"pdf", "docx", "pptx", "xlsx", "txt", "png", "jpg", "jpeg", "zip"}
MAX_FILE = 10 * 1024 * 1024
MAX_MEMBERS = 6
TRADE_HOURS = 24
CONFIRM_HOURS = 48
UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
DEMO_BOT_EMAILS = frozenset({
    "lior@taskmate.demo",
    "noa@taskmate.demo",
    "omar@taskmate.demo",
    "yael@taskmate.demo",
})


class RuleError(Exception):
    """A business rule refused the action. The message is shown to the user."""


# ---------------------------------------------------------------- reads
def project(con, pid):
    p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not p:
        raise RuleError("Project not found")
    return p


def members(con, pid):
    rows = con.execute(
        "SELECT u.id, u.name, u.email, u.color, m.role, m.skills, m.skill_evidence FROM members m "
        "JOIN users u ON u.id=m.user_id WHERE m.project_id=? ORDER BY m.role='creator' DESC, u.name",
        (pid,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["skills"] = json.loads(r["skills"]) if r["skills"] else None
        d["evidence"] = json.loads(r["skill_evidence"]) if r["skill_evidence"] else {}
        d["initials"] = "".join(w[0] for w in r["name"].split()[:2]).upper()
        out.append(d)
    return out


def active_members(con, pid):
    """BR-2: only members who uploaded a CV take part."""
    return [m for m in members(con, pid) if m["skills"]]


def require_member(con, pid, uid):
    if not con.execute("SELECT 1 FROM members WHERE project_id=? AND user_id=?", (pid, uid)).fetchone():
        raise RuleError("You are not a member of this project")


def task(con, tid, pid=None):
    t = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t or (pid and t["project_id"] != pid):
        raise RuleError("Task not found")
    return t


def tasks(con, pid):
    return con.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY due, id", (pid,)).fetchall()


def user_projects(con, uid):
    return con.execute(
        "SELECT p.* FROM projects p JOIN members m ON m.project_id=p.id WHERE m.user_id=? ORDER BY p.id",
        (uid,)).fetchall()


def balance(con, pid):
    act = active_members(con, pid)
    loads = {m["id"]: 0 for m in act}
    unassigned = 0
    for t in tasks(con, pid):
        if t["owner_id"] in loads:
            loads[t["owner_id"]] += t["weight"]
        elif t["owner_id"] is None:
            unassigned += t["weight"]
    rep = allocation.balance_report(loads, unassigned)
    names = {m["id"]: m for m in act}
    for m in rep["members"]:
        m["name"] = names[m["member_id"]]["name"]
        m["initials"] = names[m["member_id"]]["initials"]
        m["color"] = names[m["member_id"]]["color"]
    return rep


# ---------------------------------------------------------------- timers (24 h trades, 48 h confirm)
def process_timers(con, pid):
    t_now = now(con)
    for tr in con.execute("SELECT * FROM trades WHERE project_id=? AND status='pending'", (pid,)).fetchall():
        expires = parse(tr["created_at"]) + timedelta(hours=TRADE_HOURS)
        if t_now >= expires:
            con.execute("UPDATE trades SET status='expired', resolved_at=? WHERE id=?", (iso(expires), tr["id"]))
            log(con, pid, "system", "trade_expired", tr["offered_task"],
                {"trade": tr["id"]}, {"status": "expired, owners unchanged"}, ts=iso(expires))
            notify(con, tr["from_user"], pid, "Your trade request expired after 24 h. Nothing changed.",
                   f"/p/{pid}/tasks")
    for t in con.execute("SELECT * FROM tasks WHERE project_id=? AND stage='submitted'", (pid,)).fetchall():
        when = parse(t["submitted_at"]) + timedelta(hours=CONFIRM_HOURS)
        if t_now >= when:
            con.execute("UPDATE tasks SET stage='done', done_at=?, auto_confirmed=1 WHERE id=?",
                        (iso(when), t["id"]))
            log(con, pid, "system", "auto_confirmed", t["id"], {"stage": "submitted"},
                {"stage": "done", "note": "no teammate response in 48 h"}, ts=iso(when))
    con.commit()


def reminders(con, pid, uid):
    """BR-13: 48 h and 12 h reminders for the owner's open tasks."""
    t_now = now(con)
    out = []
    for t in con.execute("SELECT * FROM tasks WHERE project_id=? AND owner_id=? AND stage IN ('todo','in_progress')",
                         (pid, uid)).fetchall():
        left = due_end(t["due"]) - t_now
        hours = left.total_seconds() / 3600
        if hours <= 12:
            out.append({"task": t, "level": "12h", "hours": hours})
        elif hours <= 48:
            out.append({"task": t, "level": "48h", "hours": hours})
    return out


# ---------------------------------------------------------------- setup (J1)
def create_project(con, uid, title, brief, deliverables, deadline):
    title, brief, deliverables = title.strip(), brief.strip(), deliverables.strip()
    if not title or not deliverables:
        raise RuleError("Title and at least one deliverable are required")
    try:
        dl = datetime.strptime(deadline, "%Y-%m-%d")
    except ValueError:
        raise RuleError("Choose a deadline date")
    if dl.date() <= now(con).date():
        raise RuleError("The deadline must be in the future")
    t = iso(now(con))
    cur = con.execute("INSERT INTO projects(title, brief, deliverables, deadline, creator_id, created_at, join_token) "
                      "VALUES (?,?,?,?,?,?,?)", (title, brief, deliverables, deadline, uid, t, secrets.token_urlsafe(9)))
    pid = cur.lastrowid
    con.execute("INSERT INTO members(project_id, user_id, role, joined_at) VALUES (?,?, 'creator', ?)", (pid, uid, t))
    log(con, pid, uid, "project_created", after={"title": title, "deadline": deadline})
    con.commit()
    return pid


def invite(con, pid, uid, email):
    p = project(con, pid)
    if p["creator_id"] != uid:
        raise RuleError("Only the Team Creator can invite")
    email = email.strip().lower()
    if "@" not in email:
        raise RuleError("Enter a valid email address")
    count = con.execute("SELECT COUNT(*) FROM members WHERE project_id=?", (pid,)).fetchone()[0]
    pending = con.execute("SELECT COUNT(*) FROM invites WHERE project_id=? AND accepted=0", (pid,)).fetchone()[0]
    if count + pending >= MAX_MEMBERS:
        raise RuleError(f"A team has at most {MAX_MEMBERS} members (BR-1)")
    existing = con.execute("SELECT token FROM invites WHERE project_id=? AND email=? AND accepted=0",
                           (pid, email)).fetchone()
    if existing:
        return existing["token"]
    token = secrets.token_urlsafe(12)
    con.execute("INSERT INTO invites(project_id, email, token, created_at) VALUES (?,?,?,?)",
                (pid, email, token, iso(now(con))))
    log(con, pid, uid, "member_invited", after={"email": email})
    con.commit()
    return token


def project_for_token(con, token):
    """A team join link (projects.join_token) or a personal invite (invites.token)."""
    p = con.execute("SELECT * FROM projects WHERE join_token=?", (token,)).fetchone()
    if p:
        return p
    inv = con.execute("SELECT project_id FROM invites WHERE token=?", (token,)).fetchone()
    return project(con, inv["project_id"]) if inv else None


def accept_invite(con, token, uid):
    p = project_for_token(con, token)
    if not p:
        raise RuleError("This join link is not valid")
    pid = p["id"]
    inv = con.execute("SELECT * FROM invites WHERE token=?", (token,)).fetchone()
    if not con.execute("SELECT 1 FROM members WHERE project_id=? AND user_id=?", (pid, uid)).fetchone():
        count = con.execute("SELECT COUNT(*) FROM members WHERE project_id=?", (pid,)).fetchone()[0]
        if count >= MAX_MEMBERS:
            raise RuleError("This team is already full")
        con.execute("INSERT INTO members(project_id, user_id, role, joined_at) VALUES (?,?, 'member', ?)",
                    (pid, uid, iso(now(con))))
        log(con, pid, uid, "member_joined", after={"via": "invite" if inv else "team link"})
        if p["creator_id"] != uid:
            notify(con, p["creator_id"], pid, "A new teammate joined the project.", f"/p/{pid}/team")
    if inv:
        con.execute("UPDATE invites SET accepted=1 WHERE id=?", (inv["id"],))
    con.commit()
    return pid


def save_skills(con, pid, uid, ratings):
    require_member(con, pid, uid)
    clean = {}
    for s in SKILLS:
        try:
            v = int(ratings.get(s, 0))
        except ValueError:
            v = 0
        if not 1 <= v <= 5:
            raise RuleError(f"Rate every skill from 1 to 5 (missing: {s})")
        clean[s] = v
    old = con.execute("SELECT skills FROM members WHERE project_id=? AND user_id=?", (pid, uid)).fetchone()["skills"]
    con.execute("UPDATE members SET skills=? WHERE project_id=? AND user_id=?", (json.dumps(clean), pid, uid))
    log(con, pid, uid, "skills_saved", before=json.loads(old) if old else None, after=clean)
    con.commit()


# ---------------------------------------------------------------- draft plan (J2)
def _require_draft(p):
    if p["status"] != "draft":
        raise RuleError("Nothing is being planned right now. Click “Add the next part” to plan new work.")


def _bump_draft(con, pid):
    """BR-5: any draft edit clears every confirmation."""
    con.execute("UPDATE projects SET draft_version = draft_version + 1 WHERE id=?", (pid,))


def _draft_task(con, pid, tid):
    t = task(con, tid, pid)
    if t["agreed"]:
        raise RuleError("This task is already agreed. Its owner edits it on the board; weight changes need team "
                        "approval.")
    return t


def _spread_due_dates(con, p, n):
    start = now(con).date() + timedelta(days=3)
    end = datetime.strptime(p["deadline"], "%Y-%m-%d").date() - timedelta(days=1)
    if end <= start:
        return [p["deadline"]] * n
    span = (end - start).days
    return [(start + timedelta(days=round(span * (i + 1) / n))).isoformat() for i in range(n)]


def _start_part(con, p, uid, deliverables):
    """C5: the plan is never frozen. A new part opens a new draft on top of the agreed work."""
    new_part = p["part"] + 1
    con.execute("UPDATE projects SET status='draft', part=?, part_deliverables=? WHERE id=?",
                (new_part, deliverables, p["id"]))
    _bump_draft(con, p["id"])
    log(con, p["id"], uid, "part_started", after={"part": new_part, "deliverables": deliverables or "(added by hand)"})
    return new_part


def next_part(con, pid, uid, deliverables, new_deadline=None):
    p = project(con, pid)
    require_member(con, pid, uid)
    if p["status"] == "draft":
        raise RuleError("A part is already being planned. Finish it on the Plan page first.")
    deliverables = (deliverables or "").strip()
    if not deliverables:
        raise RuleError("Paste the new deliverables from the professor (one per line)")
    if new_deadline:
        try:
            nd = datetime.strptime(new_deadline, "%Y-%m-%d")
        except ValueError:
            raise RuleError("Choose a valid deadline")
        if nd.date() < datetime.strptime(p["deadline"], "%Y-%m-%d").date():
            raise RuleError("The new deadline cannot be earlier than the current one")
        if new_deadline != p["deadline"]:
            con.execute("UPDATE projects SET deadline=? WHERE id=?", (new_deadline, pid))
            log(con, pid, uid, "deadline_changed", before={"deadline": p["deadline"]}, after={"deadline": new_deadline})
    part = _start_part(con, project(con, pid), uid, deliverables)
    for m in active_members(con, pid):
        if m["id"] != uid:
            notify(con, m["id"], pid, f"Part {part} was added. Review the new tasks on the Plan page.", f"/p/{pid}/plan")
    con.commit()
    return part


def update_project_plan(con, pid, uid, brief=None, deliverables=None, deadline=None):
    p = project(con, pid)
    require_member(con, pid, uid)
    updates = {}
    if brief is not None:
        value = str(brief).strip()
        if value != p["brief"]:
            updates["brief"] = value
    if deadline is not None:
        value = str(deadline).strip()
        try:
            new_date = datetime.strptime(value, "%Y-%m-%d").date()
            old_date = datetime.strptime(p["deadline"], "%Y-%m-%d").date()
        except ValueError:
            raise RuleError("Choose a valid project deadline")
        if new_date < old_date:
            raise RuleError("The project deadline cannot be moved earlier")
        if value != p["deadline"]:
            updates["deadline"] = value

    plan_text = None
    if deliverables is not None:
        if isinstance(deliverables, (list, tuple)):
            plan_text = "\n".join(str(item).strip() for item in deliverables if str(item).strip())
        else:
            plan_text = str(deliverables).strip()
        if not plan_text:
            raise RuleError("Project deliverables cannot be empty")
        if p["status"] == "draft":
            column = "deliverables" if p["part"] == 1 else "part_deliverables"
            if plan_text != (p[column] or ""):
                updates[column] = plan_text

    starts_part = p["status"] == "locked" and plan_text is not None
    if not updates and not starts_part:
        return {"changed": False, "part": p["part"], "updated": []}

    before = {column: p[column] for column in updates}
    part = p["part"]
    if starts_part:
        part = _start_part(con, p, uid, plan_text)
        for member in active_members(con, pid):
            if member["id"] != uid:
                notify(con, member["id"], pid,
                       f"Part {part} was added. Review the new tasks on the Plan page.",
                       f"/p/{pid}/plan")
        updates["part"] = part
        updates["part_deliverables"] = plan_text

    if updates:
        columns = list(updates)
        assignments = ", ".join(f"{column}=?" for column in columns)
        con.execute(f"UPDATE projects SET {assignments} WHERE id=?",
                    tuple(updates[column] for column in columns) + (pid,))
        if p["status"] == "draft" and not starts_part:
            _bump_draft(con, pid)
        log(con, pid, uid, "project_plan_updated", before=before, after=updates)
    con.commit()
    return {"changed": True, "part": part, "updated": list(updates)}


def generate_plan(con, pid, uid):
    p = project(con, pid)
    _require_draft(p)
    if uid not in [m["id"] for m in active_members(con, pid)]:  # C4: any member with a CV may (re)generate
        raise RuleError("Upload your CV before generating the plan")
    profiles = [m["skills"] for m in active_members(con, pid)]
    deliverables = p["part_deliverables"] or (p["deliverables"] if p["part"] == 1 else "")
    if not deliverables.strip():
        raise RuleError("This part has no deliverables to plan from. Add tasks by hand below.")
    suggestions, provider = ai_planner.generate(p["brief"], deliverables, profiles, first_part=p["part"] == 1)  # may raise PlannerError
    con.execute("DELETE FROM tasks WHERE project_id=? AND ai_suggested=1 AND agreed=0", (pid,))
    dues = _spread_due_dates(con, p, len(suggestions))
    t = iso(now(con))
    for s, due in zip(suggestions, dues):
        con.execute("INSERT INTO tasks(project_id, title, description, skill, weight, due, ai_suggested, "
                    "ai_title, ai_weight, created_at, agreed, part) VALUES (?,?,?,?,?,?,1,?,?,?,0,?)",
                    (pid, s["title"], s["description"], s["skill"], s["weight"], due, s["title"], s["weight"], t,
                     p["part"]))
    con.execute("UPDATE projects SET planner=? WHERE id=?", (provider, pid))
    _bump_draft(con, pid)
    log(con, pid, uid, "plan_generated", after={"provider": provider, "tasks": len(suggestions), "part": p["part"],
                                               "note": "AI suggestions replaced; confirmations reset"})
    run_assignment(con, pid, commit=False)
    con.commit()
    return provider, len(suggestions)


def add_task(con, pid, uid, title, skill, weight, due, description="", owner_id=None):
    p = project(con, pid)
    require_member(con, pid, uid)
    title = title.strip()
    if not title:
        raise RuleError("Give the task a title")
    _check_task_fields(p, skill, weight, due)
    if owner_id is not None and owner_id not in [m["id"] for m in active_members(con, pid)]:
        raise RuleError("The assignee must be an active project member")
    if p["status"] != "draft":  # adding to an agreed plan opens a new part (C5)
        _start_part(con, p, uid, "")
        p = project(con, pid)
    cur = con.execute("INSERT INTO tasks(project_id, title, description, skill, weight, due, owner_id, created_at, "
                      "agreed, part) VALUES (?,?,?,?,?,?,?,?,0,?)",
                      (pid, title[:120], description[:300], skill, int(weight), due, owner_id, iso(now(con)),
                       p["part"]))
    _bump_draft(con, pid)
    log(con, pid, uid, "task_created", cur.lastrowid,
        after={"title": title, "weight": int(weight), "owner": owner_id})
    con.commit()
    return cur.lastrowid


def _check_task_fields(p, skill, weight, due):
    if skill not in SKILLS:
        raise RuleError("Pick a work type")
    try:
        w = int(weight)
    except (TypeError, ValueError):
        raise RuleError("Weight must be a whole number from 1 to 10")
    if not 1 <= w <= 10:
        raise RuleError("Weight must be from 1 to 10")
    try:
        d = datetime.strptime(due, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise RuleError("Choose a due date")
    if d > datetime.strptime(p["deadline"], "%Y-%m-%d"):
        raise RuleError("A due date cannot be after the project deadline")


def edit_draft_task(con, pid, uid, tid, title, skill, weight, due):
    p = project(con, pid)
    require_member(con, pid, uid)
    _require_draft(p)
    t = _draft_task(con, pid, tid)
    _check_task_fields(p, skill, weight, due)
    before = {"title": t["title"], "skill": t["skill"], "weight": t["weight"], "due": t["due"]}
    after = {"title": title.strip()[:120] or t["title"], "skill": skill, "weight": int(weight), "due": due}
    if before == after:
        return
    con.execute("UPDATE tasks SET title=?, skill=?, weight=?, due=? WHERE id=?",
                (after["title"], skill, int(weight), due, tid))
    _bump_draft(con, pid)
    log(con, pid, uid, "draft_task_edited", tid, before, after)
    con.commit()


def assign_draft_task(con, pid, uid, tid, owner_id):
    p = project(con, pid)
    require_member(con, pid, uid)
    _require_draft(p)
    t = _draft_task(con, pid, tid)
    if owner_id not in [m["id"] for m in active_members(con, pid)]:
        raise RuleError("The assignee must be an active project member")
    if t["owner_id"] == owner_id:
        return
    con.execute("UPDATE tasks SET owner_id=? WHERE id=?", (owner_id, tid))
    _bump_draft(con, pid)
    log(con, pid, uid, "draft_task_assigned", tid, {"owner": t["owner_id"]}, {"owner": owner_id})
    con.commit()


def delete_draft_task(con, pid, uid, tid):
    p = project(con, pid)
    require_member(con, pid, uid)
    _require_draft(p)
    t = _draft_task(con, pid, tid)
    con.execute("DELETE FROM tasks WHERE id=?", (tid,))
    _bump_draft(con, pid)
    log(con, pid, uid, "draft_task_removed", tid,
        {"title": t["title"], "weight": t["weight"], "ai_suggested": bool(t["ai_suggested"])})
    con.commit()


def run_assignment(con, pid, uid=None, commit=True):
    """Assigns only the tasks being planned; agreed work from earlier parts counts as a starting load."""
    p = project(con, pid)
    _require_draft(p)
    act = active_members(con, pid)
    if not act:
        raise RuleError("No member has uploaded a CV yet")
    missing = len(members(con, pid)) - len(act)
    missing += con.execute("SELECT COUNT(*) FROM invites WHERE project_id=? AND accepted=0", (pid,)).fetchone()[0]
    all_tasks = tasks(con, pid)
    new = [{"id": t["id"], "weight": t["weight"], "skill": t["skill"]} for t in all_tasks if not t["agreed"]]
    initial = {m["id"]: sum(t["weight"] for t in all_tasks if t["agreed"] and t["owner_id"] == m["id"]) for m in act}
    result = allocation.assign(new, [{"id": m["id"], "skills": m["skills"]} for m in act], missing,
                               initial_loads=initial)
    for tid, owner in result["assignment"].items():
        con.execute("UPDATE tasks SET owner_id=? WHERE id=?", (owner, tid))
    _bump_draft(con, pid)
    log(con, pid, "algorithm", "owners_assigned",
        after={"balanced": result["report"]["all_balanced"], "unassigned_weight": result["report"]["unassigned"],
               "part": p["part"]})
    if commit:
        con.commit()
    return result["report"]


def confirm_weights(con, pid, uid):
    """BR-5; C6: when the last active member confirms, the part is agreed automatically."""
    p = project(con, pid)
    _require_draft(p)
    if uid not in [m["id"] for m in active_members(con, pid)]:
        raise RuleError("Upload your CV before confirming")
    if not [t for t in tasks(con, pid) if not t["agreed"]]:
        raise RuleError("There are no new tasks to confirm yet")
    con.execute("INSERT INTO confirmations(project_id, user_id, draft_version) VALUES (?,?,?) "
                "ON CONFLICT(project_id, user_id) DO UPDATE SET draft_version=excluded.draft_version",
                (pid, uid, p["draft_version"]))
    log(con, pid, uid, "weights_confirmed", after={"draft_version": p["draft_version"], "part": p["part"]})
    if {m["id"] for m in active_members(con, pid)} <= confirmed_ids(con, pid):
        _agree_part(con, pid, "team")
        con.commit()
        return "Everyone confirmed. The tasks are now on the board."
    con.commit()
    return None


def auto_confirm_demo_bots(con, pid):
    p = project(con, pid)
    if p["status"] != "draft" or not any(not task["agreed"] for task in tasks(con, pid)):
        return False

    active = active_members(con, pid)
    active_ids = {member["id"] for member in active}
    bot_ids = {
        member["id"] for member in active
        if str(member["email"]).casefold() in DEMO_BOT_EMAILS
    }
    if not bot_ids:
        return False

    confirmed = confirmed_ids(con, pid)
    changed = False
    for member in active:
        if member["id"] not in bot_ids or member["id"] in confirmed:
            continue
        con.execute("INSERT INTO confirmations(project_id, user_id, draft_version) VALUES (?,?,?) "
                    "ON CONFLICT(project_id, user_id) DO UPDATE SET draft_version=excluded.draft_version",
                    (pid, member["id"], p["draft_version"]))
        log(con, pid, "demo", "demo_auto_confirmed",
            after={"member_id": member["id"], "draft_version": p["draft_version"], "simulated": True})
        confirmed.add(member["id"])
        changed = True

    if active_ids <= confirmed_ids(con, pid):
        _agree_part(con, pid, "demo")
        con.commit()
        return True
    if changed:
        con.commit()
        return True
    return False


def confirmed_ids(con, pid):
    p = project(con, pid)
    return {r["user_id"] for r in con.execute(
        "SELECT user_id FROM confirmations WHERE project_id=? AND draft_version=?", (pid, p["draft_version"]))}


def _agree_part(con, pid, actor):
    p = project(con, pid)
    n = con.execute("UPDATE tasks SET agreed=1 WHERE project_id=? AND agreed=0", (pid,)).rowcount
    con.execute("UPDATE projects SET status='locked', locked_at=? WHERE id=?", (iso(now(con)), pid))
    rep = balance(con, pid)
    log(con, pid, actor, "plan_locked", after={"part": p["part"], "tasks_added": n,
                                               "all_balanced": rep["all_balanced"]})
    for m in active_members(con, pid):
        notify(con, m["id"], pid, f"Part {p['part']} is agreed. The tasks are on the board.", f"/p/{pid}/tasks")


def lock_plan(con, pid, uid):
    """Kept for the API: same as the automatic agreement, any member may trigger it once all confirmed."""
    p = project(con, pid)
    require_member(con, pid, uid)
    _require_draft(p)
    act = {m["id"] for m in active_members(con, pid)}
    if act - confirmed_ids(con, pid):
        raise RuleError("Every active member must confirm the current weights first (BR-5)")
    _agree_part(con, pid, uid)
    con.commit()


# ---------------------------------------------------------------- agreed tasks (J3, J4)
def _require_agreed(t):
    if not t["agreed"]:
        raise RuleError("This task is still being planned. Confirm it on the Plan page first.")


def _require_owner(t, uid):
    if t["owner_id"] != uid:
        raise RuleError("You can only change your own tasks. Use a trade to swap tasks (BR-8).")


def start_task(con, pid, uid, tid):
    t = task(con, tid, pid)
    _require_agreed(t)
    _require_owner(t, uid)
    if t["stage"] != "todo":
        raise RuleError("Only To Do tasks can be started")
    con.execute("UPDATE tasks SET stage='in_progress' WHERE id=?", (tid,))
    log(con, pid, uid, "stage_changed", tid, {"stage": "todo"}, {"stage": "in_progress"})
    con.commit()


def edit_own_task(con, pid, uid, tid, title, description, due):
    p = project(con, pid)
    t = task(con, tid, pid)
    _require_agreed(t)
    _require_owner(t, uid)
    _check_task_fields(p, t["skill"], t["weight"], due)
    before = {"title": t["title"], "description": t["description"], "due": t["due"]}
    after = {"title": title.strip()[:120] or t["title"], "description": description.strip()[:300], "due": due}
    if before == after:
        return
    con.execute("UPDATE tasks SET title=?, description=?, due=? WHERE id=?",
                (after["title"], after["description"], due, tid))
    log(con, pid, uid, "task_edited", tid, before, after)
    con.commit()


def split_task(con, pid, uid, tid, new_title, new_weight):
    """C5: 'I can't do it all' - split your own task in two; the total weight stays the same,
    so balance is unchanged until you hand one half to a teammate."""
    t = task(con, tid, pid)
    _require_agreed(t)
    _require_owner(t, uid)
    if t["stage"] not in ("todo", "in_progress"):
        raise RuleError("Only open tasks can be split")
    try:
        w2 = int(new_weight)
    except (TypeError, ValueError):
        raise RuleError("Give the new part a weight")
    if t["weight"] < 2 or not 1 <= w2 <= t["weight"] - 1:
        raise RuleError(f"The new part needs a weight from 1 to {t['weight'] - 1}")
    new_title = (new_title or "").strip()
    if not new_title:
        raise RuleError("Give the new part a title")
    if _pending_trade_with(con, tid):
        raise RuleError("This task is in a pending trade")
    con.execute("UPDATE tasks SET weight=? WHERE id=?", (t["weight"] - w2, tid))
    cur = con.execute("INSERT INTO tasks(project_id, title, description, skill, weight, due, owner_id, created_at, "
                      "agreed, part) VALUES (?,?,?,?,?,?,?,?,1,?)",
                      (pid, new_title[:120], f"Split from “{t['title']}”", t["skill"], w2, t["due"], uid,
                       iso(now(con)), t["part"]))
    log(con, pid, uid, "task_split", tid, {"weight": t["weight"]},
        {"weight": t["weight"] - w2, "new_task": new_title, "new_weight": w2})
    con.commit()
    return cur.lastrowid


def reject_task(con, pid, uid, tid):
    t = task(con, tid, pid)
    _require_agreed(t)
    _require_owner(t, uid)
    if t["stage"] not in ("todo", "in_progress"):
        raise RuleError("Submitted or Done tasks cannot be rejected")
    _cancel_trades_for(con, pid, tid)
    con.execute("UPDATE tasks SET owner_id=NULL, stage='todo' WHERE id=?", (tid,))
    log(con, pid, uid, "task_rejected", tid, {"owner": uid}, {"owner": None, "note": "moved to Unassigned"})
    con.commit()


def claim_task(con, pid, uid, tid):
    if uid not in [m["id"] for m in active_members(con, pid)]:
        raise RuleError("Upload your CV before taking tasks")
    t = task(con, tid, pid)
    _require_agreed(t)
    if t["owner_id"] is not None:
        raise RuleError("This task already has an owner")
    con.execute("UPDATE tasks SET owner_id=? WHERE id=?", (uid, tid))
    log(con, pid, uid, "task_claimed", tid, {"owner": None}, {"owner": uid})
    con.commit()


def upload(con, pid, uid, file_storage, tid=None):
    """BR-10/BR-12: upload to your own folder. A task upload is reviewed by the AI (C7):
    not enough information -> confirmed because the file is not empty; enough -> feedback,
    and Done if complete or Submitted (needs work) if not. Teammates can override."""
    require_member(con, pid, uid)
    name = os.path.basename(file_storage.filename or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_EXT:
        raise RuleError("Unsupported file type. Allowed: PDF, DOCX, PPTX, XLSX, TXT, PNG, JPG, ZIP")
    data = file_storage.read()
    if len(data) == 0:
        raise RuleError("The file is empty. Upload the real deliverable.")
    if len(data) > MAX_FILE:
        raise RuleError("The file is larger than 10 MB")
    t = None
    if tid:
        t = task(con, tid, pid)
        _require_agreed(t)
        _require_owner(t, uid)
        if t["stage"] not in ("todo", "in_progress"):
            raise RuleError("This task is already submitted")
    folder = os.path.join(UPLOAD_DIR, str(pid), str(uid))
    os.makedirs(folder, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(folder, stored), "wb") as fh:
        fh.write(data)
    ts = iso(now(con))
    cur = con.execute("INSERT INTO files(project_id, owner_id, task_id, filename, stored_name, size, uploaded_at) "
                      "VALUES (?,?,?,?,?,?,?)", (pid, uid, tid, name, stored, len(data), ts))
    log(con, pid, uid, "file_uploaded", tid, after={"file": name, "bytes": len(data)})
    review = None
    if t:
        import reviewer
        con.execute("UPDATE tasks SET stage='submitted', submitted_at=?, sendback_comment=NULL WHERE id=?", (ts, tid))
        log(con, pid, uid, "stage_changed", tid, {"stage": t["stage"]}, {"stage": "submitted", "file": name})
        review = reviewer.review(t, name, data)
        con.execute("UPDATE tasks SET ai_review=? WHERE id=?", (json.dumps(review), tid))
        if review["decision"] == "done":
            con.execute("UPDATE tasks SET stage='done', done_at=?, ai_confirmed=1 WHERE id=?", (ts, tid))
            log(con, pid, "AI reviewer", "ai_confirmed", tid, {"stage": "submitted"},
                {"stage": "done", "enough_information": review["enough_info"], "provider": review["provider"]})
            for m in active_members(con, pid):
                if m["id"] != uid:
                    notify(con, m["id"], pid, f"“{t['title']}” was confirmed by the AI. You can still "
                           "send it back if something is wrong.", f"/p/{pid}/tasks?task={tid}")
        else:
            log(con, pid, "AI reviewer", "ai_needs_work", tid, after={"feedback": review["feedback"][:200],
                                                                     "provider": review["provider"]})
            for m in active_members(con, pid):
                if m["id"] != uid:
                    notify(con, m["id"], pid, f"“{t['title']}” needs a look: the AI found gaps.",
                           f"/p/{pid}/tasks?task={tid}")
    con.commit()
    return {"file_id": cur.lastrowid, "review": review}


def confirm_task(con, pid, uid, tid):
    require_member(con, pid, uid)
    t = task(con, tid, pid)
    _require_agreed(t)
    if t["stage"] != "submitted":
        raise RuleError("Only Submitted tasks can be confirmed")
    if t["owner_id"] == uid:
        raise RuleError("You cannot confirm your own task. A teammate must review it (BR-11).")
    con.execute("UPDATE tasks SET stage='done', done_at=?, confirmed_by=? WHERE id=?", (iso(now(con)), uid, tid))
    log(con, pid, uid, "task_confirmed", tid, {"stage": "submitted"}, {"stage": "done"})
    notify(con, t["owner_id"], pid, f"“{t['title']}” was confirmed as Done.", f"/p/{pid}/tasks")
    con.commit()


def send_back(con, pid, uid, tid, comment):
    """A teammate can send back a Submitted task, or overrule an AI confirmation (C7)."""
    require_member(con, pid, uid)
    t = task(con, tid, pid)
    _require_agreed(t)
    if not (t["stage"] == "submitted" or (t["stage"] == "done" and (t["ai_confirmed"] or t["auto_confirmed"]))):
        raise RuleError("Only Submitted tasks, or tasks confirmed by the AI or the 48 h rule, can be sent back")
    if t["owner_id"] == uid:
        raise RuleError("You cannot review your own task")
    comment = (comment or "").strip()
    if len(comment) < 3:
        raise RuleError("Write a short comment explaining what is missing")
    con.execute("UPDATE tasks SET stage='in_progress', submitted_at=NULL, done_at=NULL, ai_confirmed=0, "
                "auto_confirmed=0, sendback_comment=? WHERE id=?", (comment[:300], tid))
    log(con, pid, uid, "task_sent_back", tid, {"stage": t["stage"]}, {"stage": "in_progress", "comment": comment})
    notify(con, t["owner_id"], pid, f"“{t['title']}” was sent back: {comment[:80]}", f"/p/{pid}/tasks")
    con.commit()


# ---------------------------------------------------------------- trades (BR-9)
def _pending_trade_with(con, tid):
    return con.execute("SELECT 1 FROM trades WHERE status='pending' AND (offered_task=? OR requested_task=?)",
                       (tid, tid)).fetchone()


def _cancel_trades_for(con, pid, tid):
    con.execute("UPDATE trades SET status='declined', resolved_at=? WHERE status='pending' "
                "AND (offered_task=? OR requested_task=?)", (iso(now(con)), tid, tid))


def propose_trade(con, pid, uid, offered, to_user, requested=None):
    t_off = task(con, offered, pid)
    _require_agreed(t_off)
    _require_owner(t_off, uid)
    to_user = int(to_user)
    if to_user == uid:
        raise RuleError("Choose a teammate")
    if to_user not in [m["id"] for m in active_members(con, pid)]:
        raise RuleError("That teammate is not active in this project")
    if t_off["stage"] not in ("todo", "in_progress"):
        raise RuleError("Only open tasks can be traded")
    if _pending_trade_with(con, offered):
        raise RuleError("This task is already in a pending trade")
    if requested:
        t_req = task(con, requested, pid)
        _require_agreed(t_req)
        if t_req["owner_id"] != to_user:
            raise RuleError("The requested task does not belong to that teammate")
        if t_req["stage"] not in ("todo", "in_progress"):
            raise RuleError("Only open tasks can be traded")
        if _pending_trade_with(con, requested):
            raise RuleError("The requested task is already in a pending trade")
    cur = con.execute("INSERT INTO trades(project_id, from_user, to_user, offered_task, requested_task, created_at) "
                      "VALUES (?,?,?,?,?,?)", (pid, uid, to_user, offered, requested or None, iso(now(con))))
    log(con, pid, uid, "trade_proposed", offered, after={"trade": cur.lastrowid, "to": to_user,
                                                         "requested_task": requested or None})
    notify(con, to_user, pid, "You have a new trade request (expires in 24 h).", f"/p/{pid}/tasks")
    con.commit()
    return cur.lastrowid


def answer_trade(con, pid, uid, trade_id, accept):
    process_timers(con, pid)
    tr = con.execute("SELECT * FROM trades WHERE id=? AND project_id=?", (trade_id, pid)).fetchone()
    if not tr:
        raise RuleError("Trade not found")
    if tr["to_user"] != uid:
        raise RuleError("Only the receiving teammate can answer this trade")
    if tr["status"] != "pending":
        raise RuleError(f"This trade is already {tr['status']}")
    ts = iso(now(con))
    if not accept:
        con.execute("UPDATE trades SET status='declined', resolved_at=? WHERE id=?", (ts, trade_id))
        log(con, pid, uid, "trade_declined", tr["offered_task"], after={"trade": trade_id})
        notify(con, tr["from_user"], pid, "Your trade request was declined.", f"/p/{pid}/tasks")
        con.commit()
        return
    off = task(con, tr["offered_task"])
    if off["owner_id"] != tr["from_user"]:
        raise RuleError("The offered task changed owner; the trade is no longer valid")
    con.execute("UPDATE tasks SET owner_id=? WHERE id=?", (tr["to_user"], tr["offered_task"]))
    if tr["requested_task"]:
        req = task(con, tr["requested_task"])
        if req["owner_id"] != tr["to_user"]:
            raise RuleError("The requested task changed owner; the trade is no longer valid")
        con.execute("UPDATE tasks SET owner_id=? WHERE id=?", (tr["from_user"], tr["requested_task"]))
    con.execute("UPDATE trades SET status='accepted', resolved_at=? WHERE id=?", (ts, trade_id))
    log(con, pid, uid, "trade_accepted", tr["offered_task"],
        {"offered_task_owner": tr["from_user"], "requested_task_owner": tr["to_user"] if tr["requested_task"] else None},
        {"offered_task_owner": tr["to_user"], "requested_task_owner": tr["from_user"] if tr["requested_task"] else None})
    notify(con, tr["from_user"], pid, "Your trade was accepted.", f"/p/{pid}/tasks")
    con.commit()


# ---------------------------------------------------------------- weight change after lock (BR-6)
def request_weight_change(con, pid, uid, tid, new_weight):
    require_member(con, pid, uid)
    t = task(con, tid, pid)
    _require_agreed(t)
    try:
        w = int(new_weight)
    except (TypeError, ValueError):
        raise RuleError("Weight must be a number from 1 to 10")
    if not 1 <= w <= 10 or w == t["weight"]:
        raise RuleError("Pick a different weight from 1 to 10")
    if con.execute("SELECT 1 FROM weight_requests WHERE task_id=? AND status='pending'", (tid,)).fetchone():
        raise RuleError("This task already has a pending weight change")
    cur = con.execute("INSERT INTO weight_requests(project_id, task_id, new_weight, requester_id, approvals, "
                      "created_at) VALUES (?,?,?,?,?,?)", (pid, tid, w, uid, json.dumps([uid]), iso(now(con))))
    req_id = cur.lastrowid
    log(con, pid, uid, "weight_change_requested", tid, {"weight": t["weight"]}, {"weight": w})
    for m in active_members(con, pid):
        if m["id"] != uid:
            notify(con, m["id"], pid, f"Weight change requested for “{t['title']}”. Your approval is needed.",
                   f"/p/{pid}/tasks")
    _maybe_apply_weight(con, pid, req_id)
    con.commit()


def approve_weight_change(con, pid, uid, req_id):
    require_member(con, pid, uid)
    r = con.execute("SELECT * FROM weight_requests WHERE id=? AND project_id=?", (req_id, pid)).fetchone()
    if not r or r["status"] != "pending":
        raise RuleError("This request is no longer open")
    approvals = json.loads(r["approvals"])
    if uid in approvals:
        raise RuleError("You already approved this change")
    approvals.append(uid)
    con.execute("UPDATE weight_requests SET approvals=? WHERE id=?", (json.dumps(approvals), req_id))
    log(con, pid, uid, "weight_change_approved", r["task_id"], after={"request": req_id})
    _maybe_apply_weight(con, pid, req_id)
    con.commit()


def _maybe_apply_weight(con, pid, req_id):
    r = con.execute("SELECT * FROM weight_requests WHERE id=?", (req_id,)).fetchone()
    approvals = set(json.loads(r["approvals"]))
    if {m["id"] for m in active_members(con, pid)} <= approvals:
        t = task(con, r["task_id"])
        con.execute("UPDATE tasks SET weight=? WHERE id=?", (r["new_weight"], r["task_id"]))
        con.execute("UPDATE weight_requests SET status='applied' WHERE id=?", (req_id,))
        log(con, pid, "system", "weight_changed", r["task_id"], {"weight": t["weight"]},
            {"weight": r["new_weight"], "note": "all members approved"})


# ---------------------------------------------------------------- report (J5)
def contribution_report(con, pid):
    act = active_members(con, pid)
    all_tasks = tasks(con, pid)
    total = sum(t["weight"] for t in all_tasks) or 1
    rows = []
    for m in act:
        mine = [t for t in all_tasks if t["owner_id"] == m["id"]]
        share = sum(t["weight"] for t in mine)
        done = [t for t in mine if t["stage"] == "done"]
        delivered = [t for t in mine if t["stage"] in ("submitted", "done") and t["submitted_at"]]
        on_time = [t for t in delivered if parse(t["submitted_at"]) <= due_end(t["due"])]
        rows.append({
            "member": m, "tasks": mine, "share": share, "share_pct": share / total,
            "done_weight": sum(t["weight"] for t in done),
            "on_time": (len(on_time) / len(delivered)) if delivered else None,
            "delivered": len(delivered),
        })
    ai = [t for t in all_tasks if t["ai_suggested"]]
    removed = con.execute("SELECT before FROM audit WHERE project_id=? AND action='draft_task_removed'",
                          (pid,)).fetchall()
    ai_removed = sum(1 for r in removed if r["before"] and json.loads(r["before"]).get("ai_suggested"))
    ai_kept = sum(1 for t in ai if t["title"] == t["ai_title"] and t["weight"] == t["ai_weight"])
    return {
        "rows": rows,
        "total": total,
        "unassigned": [t for t in all_tasks if t["owner_id"] is None],
        "ai": {"kept": ai_kept, "edited": len(ai) - ai_kept, "removed": ai_removed},
        "audit": con.execute("SELECT * FROM audit WHERE project_id=? ORDER BY ts DESC, id DESC", (pid,)).fetchall(),
    }
