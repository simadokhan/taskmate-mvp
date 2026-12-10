"""End-to-end checks of the acceptance criteria (AC-1 .. AC-8) through the real
web routes and API, using a fresh temporary database with the demo data.

Run:  python -m unittest discover tests -v
"""
import io
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_tmp = tempfile.mkdtemp()
os.environ["TASKMATE_DB"] = os.path.join(_tmp, "test.db")
os.environ["TASKMATE_TESTING"] = "1"
os.environ.pop("GEMINI_API_KEY", None)

import db  # noqa: E402
import services as S  # noqa: E402

S.UPLOAD_DIR = os.path.join(_tmp, "uploads")
import app as webapp  # noqa: E402  (auto-seeds the demo data into the temp DB)

NOA, OMAR, LIOR, YAEL = 1, 2, 3, 4
GLOW, DS = 1, 2


class Flow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import seed
        seed.main()  # fresh demo data for this test class
        cls.c = webapp.app.test_client()

    def as_user(self, uid):
        with self.c.session_transaction() as s:
            s.clear()
            s["uid"] = uid

    def act(self, pid, action, **data):
        r = self.c.post(f"/api/p/{pid}/act", data={"action": action, **data},
                        content_type="multipart/form-data")
        return r.status_code, r.get_json()

    def con(self):
        return db.connect()

    def task(self, tid):
        con = self.con()
        t = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        con.close()
        return t

    def clock(self, step):
        self.c.post("/demo/clock", data={"step": step, "next": "/"})


class T1_Setup(Flow):
    def test_signup_project_invite_join(self):  # AC-1 a, b
        self.c.get("/logout")
        r = self.c.post("/signup", data={"name": "Test Student", "email": "t@example.com", "password": "secret1"})
        self.assertEqual(r.status_code, 302)
        r = self.c.post("/projects/new", data={"title": "Test project", "brief": "b", "deliverables": "Report\nDemo",
                                               "deadline": "2099-01-01"})
        self.assertEqual(r.status_code, 302)
        con = self.con()
        pid, token = con.execute("SELECT id, join_token FROM projects WHERE title='Test project'").fetchone()
        con.close()
        self.assertIn(f"/join/{token}".encode(), self.c.get(f"/p/{pid}/plan").data, "share card shows the team link")
        self.c.get("/logout")
        r = self.c.get(f"/join/{token}")
        self.assertIn("/signup", r.headers["Location"])
        self.c.post("/signup", data={"name": "Friend", "email": "friend@example.com", "password": "secret1",
                                     "invite": token})
        r = self.c.get(f"/join/{token}")
        con = self.con()
        self.assertEqual(con.execute("SELECT COUNT(*) FROM members WHERE project_id=?", (pid,)).fetchone()[0], 2)
        con.close()

    def test_cv_upload_is_the_profile(self):  # AC-1 c (team change: CV instead of form)
        self.as_user(YAEL)
        cv_text = b"Nursing student. Patient education workshop, public speaking. Excel and statistics. Literature review."
        r = self.c.post(f"/p/{DS}/skills/cv", data={"cv": (io.BytesIO(cv_text), "yael-nursing.txt")},
                        content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"What TaskMate found", r.data)
        con = self.con()
        m = con.execute("SELECT skills FROM members WHERE project_id=? AND user_id=?", (DS, YAEL)).fetchone()
        prof = __import__("json").loads(m["skills"])
        self.assertGreater(prof["Presentation"], 1)
        self.assertGreater(prof["Data & Analysis"], 1)
        f = con.execute("SELECT * FROM files WHERE project_id=? AND owner_id=? AND kind='cv'", (DS, YAEL)).fetchone()
        con.close()
        self.assertEqual(self.c.get(f"/files/{f['id']}").status_code, 200, "owner can open own CV")
        self.as_user(NOA)
        self.assertEqual(self.c.get(f"/files/{f['id']}").status_code, 403, "teammates cannot open a CV")
        # empty or unsupported CVs are refused
        self.as_user(YAEL)
        r = self.c.post(f"/p/{DS}/skills/cv", data={"cv": (io.BytesIO(b""), "cv.pdf")},
                        content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"empty", r.data)
        r = self.c.post(f"/p/{DS}/skills/cv", data={"cv": (io.BytesIO(b"x"), "cv.exe")},
                        content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"PDF, DOCX or TXT", r.data)

    def test_cv_pdf_and_docx(self):
        import cv
        from reportlab.pdfgen import canvas
        buf = io.BytesIO()
        c = canvas.Canvas(buf)
        c.drawString(72, 720, "Law student. Legal research, writing briefs, debate and public speaking, editor.")
        c.save()

        class F:
            def __init__(self, name, data):
                self.filename, self._d = name, data

            def read(self):
                return self._d
        text = cv.extract_text(F("cv.pdf", buf.getvalue()))
        self.assertIn("Law student", text)
        import docx
        d = docx.Document()
        d.add_paragraph("Marketing student. Canva, graphic design, event planning, project management.")
        b2 = io.BytesIO()
        d.save(b2)
        ratings, _ = cv.suggest(cv.extract_text(F("cv.docx", b2.getvalue())))
        self.assertGreater(ratings["Design & Visuals"], 1)
        self.assertGreater(ratings["Organization & Planning"], 1)


class T2_Plan(Flow):
    def setUp(self):
        self._demo_enabled = webapp.app.config["DEMO"]
        webapp.app.config["DEMO"] = False

    def tearDown(self):
        webapp.app.config["DEMO"] = self._demo_enabled

    def test_generate_confirm_lock(self):  # AC-2 a/d, AC-3 a/b/d
        self.as_user(OMAR)
        code, j = self.act(DS, "generate")
        self.assertTrue(j["ok"], "any member with a CV can generate (C4)")
        self.as_user(NOA)
        code, j = self.act(DS, "generate")
        self.assertTrue(j["ok"], "and regenerate")
        con = self.con()
        ts = con.execute("SELECT * FROM tasks WHERE project_id=?", (DS,)).fetchall()
        con.close()
        self.assertTrue(5 <= len(ts) <= 30)
        self.assertTrue(all(1 <= t["weight"] <= 10 and t["skill"] in S.SKILLS for t in ts))
        owners_1 = {t["id"]: t["owner_id"] for t in ts}
        self.act(DS, "assign")
        con = self.con()
        owners_2 = {t["id"]: t["owner_id"] for t in con.execute("SELECT * FROM tasks WHERE project_id=?", (DS,))}
        con.close()
        self.assertEqual(owners_1, owners_2, "same draft -> same assignment")
        # lock disabled until all confirm
        code, j = self.act(DS, "lock")
        self.assertEqual(code, 403)
        for uid in (NOA, OMAR, LIOR):
            self.as_user(uid)
            self.assertTrue(self.act(DS, "confirm_weights")[1]["ok"])
        # an edit resets confirmations (BR-5)
        self.as_user(YAEL)
        t0 = ts[0]
        self.act(DS, "edit_draft", task=t0["id"], title=t0["title"], skill=t0["skill"],
                 weight=str(t0["weight"] % 10 + 1), due=t0["due"])
        con = self.con()
        self.assertEqual(len(S.confirmed_ids(con, DS)), 0)
        con.close()
        self.act(DS, "assign")
        for uid in (NOA, OMAR, LIOR, YAEL):
            self.as_user(uid)
            self.act(DS, "confirm_weights")
        con = self.con()
        p = S.project(con, DS)
        self.assertEqual(p["status"], "locked", "the last confirmation agrees the part automatically (C6)")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM tasks WHERE project_id=? AND agreed=0", (DS,)).fetchone()[0], 0)
        con.close()
        # AC-3 e: after lock, weights change only with everyone
        code, j = self.act(DS, "edit_draft", task=t0["id"], title="x", skill=t0["skill"], weight="2", due=t0["due"])
        self.assertEqual(code, 403)

    def test_manual_mode_and_ai_privacy(self):  # AC-2 b/c
        import ai_planner
        payload = ai_planner.build_payload("brief", "Report", [{"Research": 3}])
        text = str(payload)
        for name in ("Noa", "noa@", "Omar", "Lior", "Yael"):
            self.assertNotIn(name, text)
        os.environ["GEMINI_API_KEY"] = "invalid-key-for-test"
        try:
            self.as_user(NOA)
            con = self.con()
            pid = S.create_project(con, NOA, "AI fail test", "b", "Report", "2099-01-01")
            S.save_skills(con, pid, NOA, {s: 3 for s in S.SKILLS})
            con.close()
            code, j = self.act(pid, "generate")
            self.assertFalse(j["ok"])
            self.assertTrue(j.get("ai_failed"))
            con = self.con()
            p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            con.close()
            self.assertEqual(p["deliverables"], "Report", "brief and deliverables kept")
            code, j = self.act(pid, "add_task", title="Manual task", skill="Writing", weight="4", due="2098-12-01")
            self.assertTrue(j["ok"], "manual mode works")
        finally:
            os.environ.pop("GEMINI_API_KEY", None)

    def test_schema_validation(self):
        import ai_planner
        with self.assertRaises(ai_planner.PlannerError):
            ai_planner.validate([{"title": "x", "weight": 11, "skill": "Writing"}] * 6)
        with self.assertRaises(ai_planner.PlannerError):
            ai_planner.validate([{"title": "x", "weight": 3, "skill": "Writing"}] * 3)


class T3_Work(Flow):
    def test_board_rules(self):  # AC-4, AC-6
        con = self.con()
        todo = con.execute("SELECT * FROM tasks WHERE project_id=? AND stage='todo' AND owner_id=?",
                           (GLOW, OMAR)).fetchone()
        con.close()
        # AC-4 b: nobody changes a teammate's task, even through the API
        self.as_user(NOA)
        for action in ("start", "reject", "edit_own"):
            code, j = self.act(GLOW, action, task=todo["id"], title="hack", description="", due=todo["due"])
            self.assertEqual(code, 403, action)
        # owner starts
        self.as_user(OMAR)
        self.assertTrue(self.act(GLOW, "start", task=todo["id"])[1]["ok"])
        # AC-6 b: empty, wrong type and oversized files refused
        for name, data, msg in [("a.pdf", b"", "empty"), ("a.exe", b"x", "Unsupported"),
                                ("big.pdf", b"x" * (10 * 1024 * 1024 + 1), "10 MB")]:
            r = self.c.post(f"/api/p/{GLOW}/act", data={"action": "upload", "task": str(todo["id"]),
                                                        "file": (io.BytesIO(data), name)},
                            content_type="multipart/form-data")
            self.assertFalse(r.get_json()["ok"])
            self.assertIn(msg, r.get_json()["error"])
        # C7: a thin file -> the AI has not enough information -> confirmed because not empty
        r = self.c.post(f"/api/p/{GLOW}/act", data={"action": "upload", "task": str(todo["id"]),
                                                    "file": (io.BytesIO(b"real work"), "screen.txt")},
                        content_type="multipart/form-data")
        j = r.get_json()
        self.assertTrue(j["ok"])
        self.assertFalse(j["review"]["enough_info"])
        self.assertEqual(self.task(todo["id"])["stage"], "done")
        self.assertEqual(self.task(todo["id"])["ai_confirmed"], 1)
        # owner cannot overrule their own task; a teammate can, with a comment
        self.assertEqual(self.act(GLOW, "send_back", task=todo["id"], comment="no")[0], 403)
        self.as_user(LIOR)
        self.assertEqual(self.act(GLOW, "send_back", task=todo["id"], comment="")[0], 403)
        self.assertTrue(self.act(GLOW, "send_back", task=todo["id"], comment="Add the error states")[1]["ok"])
        self.assertEqual(self.task(todo["id"])["stage"], "in_progress")
        # a long file that is not about the task -> the AI flags it, stays Submitted
        self.as_user(OMAR)
        off_topic = ("Meeting notes about the colour of the slides and who brings the laptop. " * 12).encode()
        r = self.c.post(f"/api/p/{GLOW}/act", data={"action": "upload", "task": str(todo["id"]),
                                                    "file": (io.BytesIO(off_topic), "notes.txt")},
                        content_type="multipart/form-data")
        self.assertEqual(r.get_json()["review"]["decision"], "needs_work")
        self.assertEqual(self.task(todo["id"])["stage"], "submitted")
        # AC-6 c: owner cannot confirm own task; a teammate can overrule the AI and confirm
        self.assertEqual(self.act(GLOW, "confirm_task", task=todo["id"])[0], 403)
        self.as_user(YAEL)
        self.assertTrue(self.act(GLOW, "confirm_task", task=todo["id"])[1]["ok"])
        self.assertEqual(self.task(todo["id"])["stage"], "done")

    def test_file_permissions(self):  # AC-6 f
        self.as_user(NOA)
        con = self.con()
        f = con.execute("SELECT * FROM files WHERE owner_id=? AND kind='work'", (OMAR,)).fetchone()
        con.close()
        self.assertEqual(self.c.get(f"/files/{f['id']}").status_code, 200, "teammate can view")
        self.c.get("/logout")
        r = self.c.post("/signup", data={"name": "Outsider", "email": "out@example.com", "password": "secret1"})
        self.assertEqual(self.c.get(f"/files/{f['id']}").status_code, 403, "non-member cannot")

    def test_reject_and_claim(self):  # AC-4 a
        con = self.con()
        t = con.execute("SELECT * FROM tasks WHERE project_id=? AND stage='todo' AND owner_id=?",
                        (GLOW, YAEL)).fetchone()
        con.close()
        self.as_user(YAEL)
        self.assertTrue(self.act(GLOW, "reject", task=t["id"])[1]["ok"])
        self.assertIsNone(self.task(t["id"])["owner_id"])
        self.as_user(LIOR)
        self.assertTrue(self.act(GLOW, "claim", task=t["id"])[1]["ok"])
        self.assertEqual(self.task(t["id"])["owner_id"], LIOR)


class T4_TradesAndTime(Flow):
    def test_trade_accept_and_expiry(self):  # AC-4 c/d, AC-6 e, AC-8 a
        con = self.con()
        tr = con.execute("SELECT * FROM trades WHERE status='pending'").fetchone()
        con.close()
        off_owner = self.task(tr["offered_task"])["owner_id"]
        self.as_user(tr["from_user"])
        self.assertEqual(self.act(GLOW, "accept_trade", trade=tr["id"])[0], 403, "only the receiver answers")
        self.assertEqual(self.task(tr["offered_task"])["owner_id"], off_owner, "nothing changes before accept")
        self.as_user(tr["to_user"])
        self.assertTrue(self.act(GLOW, "accept_trade", trade=tr["id"])[1]["ok"])
        self.assertEqual(self.task(tr["offered_task"])["owner_id"], tr["to_user"])
        self.assertEqual(self.task(tr["requested_task"])["owner_id"], tr["from_user"])
        # new trade, then 24 h pass -> expired, owners unchanged
        con = self.con()
        mine = con.execute("SELECT * FROM tasks WHERE project_id=? AND owner_id=? AND stage IN ('todo','in_progress')",
                           (GLOW, YAEL)).fetchone()
        con.close()
        self.as_user(YAEL)
        self.assertTrue(self.act(GLOW, "propose_trade", task=mine["id"], to_user=str(NOA))[1]["ok"])
        self.clock("24")
        self.c.get(f"/p/{GLOW}/tasks")
        con = self.con()
        st = con.execute("SELECT status FROM trades ORDER BY id DESC").fetchone()["status"]
        con.close()
        self.assertEqual(st, "expired")
        self.assertEqual(self.task(mine["id"])["owner_id"], YAEL)
        # 48 h after submission -> auto-confirmed
        con = self.con()
        sub = con.execute("SELECT * FROM tasks WHERE stage='submitted' AND project_id=?", (GLOW,)).fetchone()
        con.close()
        self.clock("48")
        self.c.get(f"/p/{GLOW}/tasks")
        t = self.task(sub["id"])
        self.assertEqual((t["stage"], t["auto_confirmed"]), ("done", 1))
        self.clock("reset")

    def test_reminders(self):  # AC-8 a
        con = self.con()
        rem = S.reminders(con, GLOW, NOA)
        con.close()
        self.assertTrue(any(r["level"] == "12h" for r in rem))


class T5_RecordsAndReport(Flow):
    def test_audit_log_cannot_change(self):  # AC-5 b
        con = self.con()
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("UPDATE audit SET action='x' WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("DELETE FROM audit")
        con.close()

    def test_every_action_logged(self):  # AC-5 a
        con = self.con()
        actions = {r["action"] for r in con.execute("SELECT action FROM audit")}
        con.close()
        for a in ("plan_locked", "weights_confirmed", "stage_changed", "ai_confirmed", "ai_needs_work", "task_sent_back",
                  "trade_proposed", "file_uploaded", "owners_assigned"):
            self.assertIn(a, actions)

    def test_weight_change_needs_everyone(self):  # AC-3 e
        con = self.con()
        t = con.execute("SELECT * FROM tasks WHERE project_id=? AND stage!='done'", (GLOW,)).fetchone()
        con.close()
        self.as_user(NOA)
        self.assertTrue(self.act(GLOW, "request_weight", task=t["id"], weight=str(t["weight"] + 1))[1]["ok"])
        con = self.con()
        req = con.execute("SELECT id FROM weight_requests ORDER BY id DESC").fetchone()["id"]
        con.close()
        for uid in (OMAR, LIOR):
            self.as_user(uid)
            self.act(GLOW, "approve_weight", request=req)
            self.assertEqual(self.task(t["id"])["weight"], t["weight"], "not yet applied")
        self.as_user(YAEL)
        self.act(GLOW, "approve_weight", request=req)
        self.assertEqual(self.task(t["id"])["weight"], t["weight"] + 1)

    def test_pages_render(self):  # AC-7, AC-8 b/c
        self.as_user(NOA)
        for url in ("/p/1/dashboard", "/p/1/plan", "/p/1/tasks", "/p/1/calendar", "/p/1/team", "/p/1/report",
                    "/p/2/plan", "/p/1/skills", "/projects/new"):
            r = self.c.get(url)
            self.assertEqual(r.status_code, 200, url)
        html = self.c.get("/p/1/report").data.decode()
        self.assertIn("Contribution Report", html)
        self.assertIn("On-time rate", html)
        self.assertIn("Audit log", html)
        self.assertIn("data-meter", self.c.get("/p/1/tasks").data.decode())
        con = self.con()
        deadline = con.execute("SELECT deadline FROM projects WHERE id=1").fetchone()["deadline"]
        con.close()
        self.assertIn("Project deadline", self.c.get(f"/p/1/calendar?m={deadline[:7]}").data.decode())

    def test_calendar_highlights_my_tasks_and_keeps_status(self):
        self.as_user(NOA)
        con = self.con()
        own_task = next(t for t in S.tasks(con, GLOW) if t["owner_id"] == NOA)
        con.close()

        html = self.c.get(f"/p/{GLOW}/calendar?m={own_task['due'][:7]}").get_data(as_text=True)
        self.assertIn(f'class="ev chip {own_task["stage"]} mine"', html)
        self.assertIn('<span class="mine-label">Mine</span>', html)

    def test_non_member_blocked(self):
        self.c.get("/logout")
        self.c.post("/signup", data={"name": "Stranger", "email": "s@example.com", "password": "secret1"})
        self.assertEqual(self.c.get("/p/1/tasks").status_code, 404)
        code, j = self.act(1, "start", task="4")
        self.assertEqual(code, 403)


class T6_LivingPlanAndAI(Flow):
    def _agree_all(self):
        con = self.con()
        draft = S.project(con, GLOW)["status"] == "draft"
        con.close()
        if draft:
            for uid in (NOA, OMAR, LIOR, YAEL):
                self.as_user(uid)
                self.act(GLOW, "confirm_weights")

    def test_next_part_keeps_agreed_work_and_balances_totals(self):  # C5, C6
        self._agree_all()
        con = self.con()
        before = {r["id"]: (r["owner_id"], r["weight"]) for r in
                  con.execute("SELECT * FROM tasks WHERE project_id=? AND agreed=1", (GLOW,))}
        con.close()
        self.as_user(OMAR)
        self.assertEqual(self.act(GLOW, "generate")[0], 403, "nothing to plan until a part is added")
        code, j = self.act(GLOW, "next_part", deliverables="Marketing poster\nUser manual", deadline="")
        self.assertTrue(j["ok"], j)
        code, j = self.act(GLOW, "generate")
        self.assertTrue(j["ok"], j)
        con = self.con()
        after = {r["id"]: (r["owner_id"], r["weight"]) for r in
                 con.execute("SELECT * FROM tasks WHERE project_id=? AND agreed=1", (GLOW,))}
        new = con.execute("SELECT * FROM tasks WHERE project_id=? AND agreed=0", (GLOW,)).fetchall()
        con.close()
        self.assertEqual(before, after, "agreed tasks are untouched")
        con = self.con()
        part = S.project(con, GLOW)["part"]
        con.close()
        self.assertTrue(new and all(t["part"] == part for t in new))
        # agreed tasks cannot be edited as draft rows
        aid = next(iter(after))
        t = self.task(aid)
        self.assertEqual(self.act(GLOW, "edit_draft", task=aid, title="x", skill=t["skill"], weight="1",
                                  due=t["due"])[0], 403)
        # board keeps working on agreed tasks while the new part is planned
        self.assertEqual(self.c.get("/p/1/tasks").status_code, 200)
        for uid in (NOA, OMAR, LIOR, YAEL):
            self.as_user(uid)
            self.act(GLOW, "confirm_weights")
        con = self.con()
        self.assertEqual(S.project(con, GLOW)["status"], "locked")
        con.close()

    def test_adding_a_task_after_agreement_opens_a_part(self):
        self._agree_all()
        self.as_user(YAEL)
        con = self.con()
        p = S.project(con, GLOW)
        con.close()
        code, j = self.act(GLOW, "add_task", title="Extra survey", skill="Research", weight="2", due=p["deadline"])
        self.assertTrue(j["ok"], j)
        con = self.con()
        self.assertEqual(S.project(con, GLOW)["status"], "draft")
        con.close()

    def test_split(self):
        con = self.con()
        t = con.execute("SELECT * FROM tasks WHERE project_id=? AND agreed=1 AND stage='todo' AND weight>=3 "
                        "AND owner_id IS NOT NULL", (GLOW,)).fetchone()
        total = con.execute("SELECT SUM(weight) FROM tasks WHERE owner_id=? AND project_id=?",
                            (t["owner_id"], GLOW)).fetchone()[0]
        con.close()
        self.as_user(t["owner_id"])
        self.assertEqual(self.act(GLOW, "split", task=t["id"], title="Part two", weight=str(t["weight"]))[0], 403)
        self.assertTrue(self.act(GLOW, "split", task=t["id"], title="Part two", weight="1")[1]["ok"])
        con = self.con()
        self.assertEqual(con.execute("SELECT SUM(weight) FROM tasks WHERE owner_id=? AND project_id=?",
                                     (t["owner_id"], GLOW)).fetchone()[0], total, "total weight unchanged")
        con.close()
        other = next(u for u in (NOA, OMAR, LIOR, YAEL) if u != t["owner_id"])
        self.as_user(other)
        self.assertEqual(self.act(GLOW, "split", task=t["id"], title="x", weight="1")[0], 403)

    def test_assistant_offline_answers(self):  # C8
        self.as_user(NOA)
        r = self.c.post(f"/api/p/{GLOW}/chat", data={"q": "What did Omar do?"}).get_json()
        self.assertTrue(r["ok"])
        self.assertIn("Omar", r["answer"])
        self.assertIn("task", r["answer"])
        r = self.c.post(f"/api/p/{GLOW}/chat", data={"q": "Did I finish all my tasks?"}).get_json()
        self.assertIn("You have", r["answer"])
        r = self.c.post(f"/api/p/{GLOW}/chat",
                        data={"q": "I don't know if I can do it all, maybe I need to separate it"}).get_json()
        self.assertIn("Split", r["answer"])
        r = self.c.post(f"/api/p/{GLOW}/chat", data={"q": "How do I manage the REST API task?"}).get_json()
        self.assertIn("REST API", r["answer"])
        hist = self.c.get(f"/api/p/{GLOW}/chat").get_json()["messages"]
        self.assertEqual(len(hist), 8)
        self.as_user(OMAR)
        self.assertEqual(len(self.c.get(f"/api/p/{GLOW}/chat").get_json()["messages"]), 0, "chats are private")

    def test_assistant_pseudonymises_names(self):
        import assistant
        con = self.con()
        f = assistant.facts(con, GLOW, NOA)
        con.close()
        alias = assistant._aliases(f)
        ctx = assistant.context_json(f, alias) + assistant._pseudonymise("What did Omar Haddad and lior do?", f, alias)
        for name in ("Noa", "Omar", "Lior", "Yael", "Haddad", "lior"):
            self.assertNotIn(name, ctx)
        self.assertEqual(assistant._restore(f"{alias[OMAR]} finished.", f, alias), "Omar finished.")

    def test_reviewer_reads_office_files(self):
        import reviewer
        import docx
        d = docx.Document()
        d.add_paragraph("Usability test with three users of the lighting scenes. " * 15)
        b = io.BytesIO()
        d.save(b)
        task = {"title": "Run usability test with 3 users", "description": "", "weight": 3}
        r = reviewer.review(task, "usability.docx", b.getvalue())
        self.assertEqual((r["decision"], r["enough_info"]), ("done", True))
        r = reviewer.review(task, "photo.png", b"\x89PNG....")
        self.assertEqual((r["decision"], r["enough_info"]), ("done", False))


class T7_GeminiAgent(Flow):
    def test_agent_endpoint_calls_tool_agent(self):
        from unittest.mock import patch

        self.as_user(NOA)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("taskmate_agent.ask", return_value=("Task updated", {}, True)) as agent:
                response = self.c.post(f"/api/p/{GLOW}/agent", data={"q": "Split my task"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["provider"], "Gemini agent")
        self.assertTrue(response.get_json()["changed"])
        agent.assert_called_once()

    def test_agent_tool_call_executes_database_write(self):
        from types import SimpleNamespace
        from google.genai import types
        import taskmate_agent

        con = self.con()
        try:
            call_part = types.Part.from_function_call(
                name="create_task", args={"title": "Agent tool-loop task", "user_id": OMAR},
            )
            response = SimpleNamespace(
                function_calls=[call_part.function_call],
                candidates=[SimpleNamespace(content=SimpleNamespace(parts=[call_part]))],
                text=None,
            )

            class FakeModels:
                def generate_content(self, **_kwargs):
                    return response

            class FakeClient:
                models = FakeModels()

            answer, _state, changed = taskmate_agent.run_agent(
                con, DS, NOA, "Create a task for Omar", client=FakeClient(),
            )
            self.assertTrue(changed)
            self.assertIn("Agent tool-loop task", answer)
            task = con.execute(
                "SELECT owner_id, agreed FROM tasks WHERE project_id=? AND title=?",
                (DS, "Agent tool-loop task"),
            ).fetchone()
            self.assertEqual((task["owner_id"], task["agreed"]), (OMAR, 0))
        finally:
            con.close()

    def test_agent_endpoint_keeps_offline_coach_without_key(self):
        from unittest.mock import patch

        self.as_user(NOA)
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            response = self.c.post(f"/api/p/{GLOW}/agent", data={"q": "Did I finish my tasks?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["provider"], "Offline assistant")
        self.assertFalse(response.get_json()["changed"])

    def test_agent_creates_draft_task_and_proposes_trade_after_split(self):
        import taskmate_agent

        con = self.con()
        try:
            _, active_aliases, _, _ = taskmate_agent.project_state(con, DS, NOA)
            created = taskmate_agent.execute_tool(
                con, DS, NOA, active_aliases, "create_task",
                {"title": "Agent-created interview", "user_id": OMAR},
            )
            task = con.execute("SELECT * FROM tasks WHERE id=?", (created["task"]["id"],)).fetchone()
            self.assertFalse(task["agreed"])
            self.assertEqual(task["owner_id"], OMAR)

            open_tasks = [t for t in S.tasks(con, GLOW)
                          if t["owner_id"] is not None and t["agreed"] and
                          t["stage"] in ("todo", "in_progress") and t["weight"] >= 2]
            self.assertTrue(open_tasks)
            source = open_tasks[0]
            owner_id = source["owner_id"]
            _, aliases, _, _ = taskmate_agent.project_state(con, GLOW, owner_id)
            teammate = next(alias for alias, member_id in aliases.items() if member_id != owner_id)
            split = taskmate_agent.execute_tool(
                con, GLOW, owner_id, aliases, "split_task",
                {"task_id": source["id"], "new_title": "Agent split part", "new_weight": 1},
            )
            new_task_id = split["task"]["id"]
            trade = taskmate_agent.execute_tool(
                con, GLOW, owner_id, aliases, "update_or_reassign_task",
                {"task_id": new_task_id, "assignee": teammate},
            )
            self.assertTrue(trade["trade_pending"])
            self.assertEqual(
                con.execute("SELECT status FROM trades WHERE offered_task=?",
                            (new_task_id,)).fetchone()["status"],
                "pending",
            )
        finally:
            con.close()

    def test_agent_updates_plan_and_calendar_task(self):
        from datetime import date, timedelta
        import taskmate_agent

        con = self.con()
        try:
            _, aliases, _, _ = taskmate_agent.project_state(con, DS, NOA)
            result = taskmate_agent.execute_tool(
                con, DS, NOA, aliases, "update_project_plan", {"brief": "Agent plan update"},
            )
            self.assertTrue(result["changed"])
            self.assertEqual(S.project(con, DS)["brief"], "Agent plan update")

            task = next(t for t in S.tasks(con, GLOW) if t["owner_id"] == NOA and t["agreed"]
                        and t["stage"] in ("todo", "in_progress"))
            deadline = date.fromisoformat(S.project(con, GLOW)["deadline"])
            due = (deadline - timedelta(days=1)).isoformat()
            if due == task["due"]:
                due = (deadline - timedelta(days=2)).isoformat()
            result = taskmate_agent.execute_tool(
                con, GLOW, NOA, aliases, "reschedule_calendar_item",
                {"task_id": task["id"], "due": due},
            )
            self.assertTrue(result["changed"])
            self.assertEqual(S.task(con, task["id"], GLOW)["due"], due)
        finally:
            con.close()


class T8_DemoPlanConfirmation(Flow):
    def test_one_confirmation_confirms_demo_teammates(self):
        self.assertTrue(webapp.app.config["DEMO"])
        con = self.con()
        project = S.project(con, DS)
        if project["status"] != "draft":
            S.next_part(con, DS, NOA, "Demo confirmation test")
            project = S.project(con, DS)
        S.add_task(con, DS, NOA, "Demo confirmation task", S.SKILLS[0], 1, project["deadline"])
        con.close()

        self.as_user(NOA)
        code, result = self.act(DS, "confirm_weights")
        self.assertEqual(code, 200, result)
        self.assertTrue(result["ok"])
        self.assertIn("Everyone confirmed", result["message"])

        con = self.con()
        try:
            active_ids = {member["id"] for member in S.active_members(con, DS)}
            self.assertTrue(active_ids <= S.confirmed_ids(con, DS))
            self.assertEqual(S.project(con, DS)["status"], "locked")
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM audit WHERE project_id=? AND action='demo_auto_confirmed'",
                            (DS,)).fetchone()[0],
                len(active_ids) - 1,
            )
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
