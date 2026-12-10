# TaskMate MVP

Fair group projects for any major, with proof of who did what.
Each student uploads a CV, the AI suggests tasks and weights, the team agrees on the weights, a deterministic
algorithm assigns owners so every member is within ±10% of the team average, and an
audit log that nobody can edit records every change.

Built from the approved **TaskMate v1 Consolidated MVP Plan** (decisions D1–D12).

## Run it (Windows)

1. Install Python 3.10 or newer from https://www.python.org/downloads/
   (tick **"Add python.exe to PATH"** during setup).
2. Open this folder in File Explorer, click the address bar, type `cmd`, press Enter.
3. Run once:
   ```
   pip install -r requirements.txt
   ```
   (Run this again after updating TaskMate: it now also installs `pypdf` for reading PDF CVs.)
4. Start the app:
   ```
   python app.py
   ```
5. Open **http://127.0.0.1:5000** in your browser. Stop the app with `Ctrl+C`.

On macOS/Linux use `python3` and `pip3`.

The first start creates `taskmate.db` with **synthetic demo data** (fictional people and projects).
To reset the demo at any time: `python seed.py`.

### Demo accounts (password `demo1234`)

| Name | Email | Role |
| --- | --- | --- |
| Noa Ben-David | noa@taskmate.demo | Team Creator |
| Omar Haddad | omar@taskmate.demo | Member |
| Lior Katz | lior@taskmate.demo | Member |
| Yael Mizrahi | yael@taskmate.demo | Member |

In demo mode you can switch user from the avatar menu (top right) and move the
**demo clock** forward (+12h / +24h / +48h) to show the time rules live.

## Invite your team (no emails)

1. Create a project, then upload your CV on the **My CV** page.
2. On **Plan** (or **Team & Report**) you see **Invite your team**: one link for the whole team.
   Click **Copy message** or **Share on WhatsApp** and send it to your group chat.
3. Teammates open the link → sign up → upload their CV → done. They join *your* project; they never create one.

**Important:** `python app.py` only works on your own computer (127.0.0.1). For teammates to open the link:

* **Same Wi-Fi (e.g. in class):** start with `python app.py --share`. The window shows an address like
  `http://192.168.1.23:5000`; the invite link uses it automatically. If Windows asks about the firewall, click **Allow**.
  Campus Wi-Fi sometimes blocks devices from reaching each other; a phone hotspot always works.
* **Different places:** the app must be put online (e.g. Render or PythonAnywhere). Not set up in this MVP.

## The plan grows with the project

Professors often give the project in parts. On **Plan**, when a part is agreed, use **Got the next part?**:
paste the new deliverables (and move the deadline if it changed). Anyone with a CV can **Generate** or
**Regenerate** the tasks, edit them, and when **everyone confirms** they join the board automatically.
Agreed work is never thrown away, and the ±10% balance counts each student's total across all parts.
Adding a single task by hand also opens a new part. On the board, a task that is too big can be **Split**
in two (same total weight) and one half handed to a teammate with **Trade**.

## AI review of submissions

When a student submits a file for a task, the AI reviews it right away and shows a pop-up:

* **Not enough information** (images, ZIP, very little text): "I'm confirming because the file is not empty" → Done.
* **Enough information**: feedback. Complete → Done (AI-confirmed). Gaps → stays Submitted with what is missing.
* Teammates can always overrule: confirm a flagged task, or **Send back** an AI-confirmed one with a comment.

Without a Gemini key a basic offline check is used (length + whether the file is about the task's topic).

## The assistant (side chat)

Every project page has **Ask TaskMate** (bottom right). It answers from the team's real board:
"What did Omar do?", "Did I finish my tasks?", "How do I manage my next task?", "My task is too big",
"Is the workload fair?", "What is due this week?". With a Gemini key it can also create draft tasks,
split your open tasks, propose reassignment trades, start tasks, change due dates, and update the project
brief, deliverables, or deadline. Reassignment requires the teammate's approval, and draft changes still
need team confirmation. Names are pseudonymized before project context is sent to Gemini. Without a key,
the offline assistant answers questions and coaches, but cannot make changes. Each student's chat is private.

## The CV is the profile

The CV (PDF, DOCX or TXT, up to 10 MB) is read on the computer running TaskMate and turned into 8 work types
that fit any major: Research, Writing, Presentation, Design & Visuals, Data & Analysis, Technical & Building,
Organization & Planning, Review & Testing (1–5 each, with the CV words that led to each rating).
The file is stored privately: only its owner can open it. It is **never sent to the AI**.
Scanned (image-only) PDFs cannot be read; use a DOCX or a text-based PDF.

### Optional: real AI (Gemini)

Without a key the app uses the built-in **Sample planner** (rule-based, offline, free).
To use Gemini instead, get an API key at https://aistudio.google.com/. Set `GEMINI_API_KEY` in your
environment or in the root `.env` file (which is loaded automatically), then start the app with:

```
set GEMINI_API_KEY=your-key-here
python app.py
```

(macOS/Linux: `export GEMINI_API_KEY=your-key-here`). `GEMINI_MODEL` is optional and can also be set in
`.env`. The planner sends the brief, deliverables, and anonymous skill ratings; the agent sends
pseudonymized project details. No CV contents or emails are sent. Use synthetic data only on the free tier.

## 5-minute class demo

1. Sign in as **Noa** → project **Data Structures — Final Project** (Plan is a draft). Show **My CV**: Noa's profile came from her CV.
2. **Generate AI plan** → edit one weight → watch the balance meter update; notice confirmations reset.
3. In demo mode, click **Confirm weights** once: the demo teammates are auto-confirmed and the tasks go to the board.
4. Project **GlowSync** → as **Omar**: Start "Design the Schedule screen" → Submit an empty file (refused) → submit a real file and read the AI review pop-up. Try **Split** on a task.
5. Switch to **Lior**: accept Noa's trade (meter shows Lior now outside ±10% — the warning is the evidence) → Confirm Omar's task.
6. Click **+24h** / **+48h** on the demo clock: pending trades expire, unreviewed submissions auto-confirm.
7. **Ask TaskMate** (bottom right): "What did Lior do?", "Did I finish my tasks?", "My task is too big".
8. **Plan → Got the next part?**: paste new deliverables, generate, confirm: the plan grows, the balance counts everything.
9. **Team & Report → Print / save report as PDF**: shares, completed weight, on-time rate, full audit log.

## Project structure

| File | What it does |
| --- | --- |
| `app.py` | Web routes and the single action endpoint `/api/p/<id>/act` |
| `services.py` | All business rules BR-1 … BR-15 (server-side, so the API cannot bypass them) |
| `allocation.py` | Deterministic fair-assignment algorithm (±10% balance) |
| `ai_planner.py` | Gemini call (15 s timeout, 1 retry, schema check) + offline Sample planner |
| `cv.py` | Reads a CV locally (PDF/DOCX/TXT) and builds the 8 work-type profile |
| `reviewer.py` | AI review of a submitted file (Gemini or basic offline check) |
| `assistant.py` | Side-chat assistant: project facts, offline answers, pseudonymised Gemini answers |
| `db.py` | SQLite schema; triggers make the audit log append-only |
| `seed.py` | Synthetic demo data, created by running the real rules with a shifted clock |
| `templates/`, `static/` | 8 screens, styles, logo, small JavaScript for live updates |
| `tests/` | 28 automated tests covering AC-1 … AC-8 and changes C1–C8 |

Run the tests: `python -m unittest discover tests -v`

## Not in this MVP (by decision)

Professor dashboard and institutional plan (v2, D4) · real Google Drive / Google login (v2, D7–D8) ·
real email sending (v2, D9) · AI Drive Q&A, weekly AI summaries, AI rescheduling (D12) ·
mobile apps, LMS sync, chat, automatic grading (won't have).

This is a classroom MVP running on Flask's development server; it is not hardened for public hosting.
