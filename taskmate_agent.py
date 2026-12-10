"""Gemini function-calling agent for the TaskMate project chat."""
import json
import logging
import os
import re
import sqlite3
from datetime import date
from collections import Counter

from google import genai
from google.genai import errors, types

import assistant
import services as S
from db import iso, now


SYSTEM = """You are TaskMate's student project assistant. Be concise; use the project snapshot for
facts and never invent. Answer read-only questions from it without tools; use tools for requested
changes or missing facts. Identify task changes by task ID or title when available. Confirm changes
only from tool results. Infer a new task's skill and weight; its default due date is the project
deadline. Draft tasks need team confirmation. Reassigning an agreed task needs the recipient's
approval. Only start To Do tasks; submission and completion use the normal review flow. Do not do
students' assignments. Calendar items are tasks scheduled by their due date; reschedule those tasks
with the calendar tool. Updating deliverables on a locked project opens a new planning part."""


class AgentError(Exception):
    pass


class MissingGeminiKey(AgentError):
    pass


class GeminiAPIError(AgentError):
    pass


class AgentDatabaseError(AgentError):
    pass


FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
WRITE_TOOL_NAMES = {
    "create_task", "update_or_reassign_task", "split_task", "break_task", "split",
    "update_project_plan", "reschedule_calendar_item",
}
TASK_TITLE_NOISE = {
    "a", "an", "and", "can", "change", "could", "finish", "fix", "for", "i", "it",
    "me", "my", "one", "please", "reassign", "switch", "task", "that", "the", "this",
    "to", "trade", "want", "with", "you",
}
HISTORY_ERROR_MESSAGE = re.compile(
    r"^(?:[\w.]*?(?:Error|Exception)|Error)\s*:|"
    r"^(?:Gemini request failed|Could not reach TaskMate)\b|"
    r"^(?:Gemini|Google GenAI) (?:API )?error\b|"
    r"^(?:\d{3}\s+)?(?:INVALID_ARGUMENT|RESOURCE_EXHAUSTED|UNAVAILABLE)\b",
    re.IGNORECASE,
)


def _is_temporary_model_error(exc):
    return ((isinstance(exc, errors.ServerError) and exc.code == 503) or
            exc.code == 429)


def _configured_models():
    primary = os.environ.get("GEMINI_MODEL", "").strip() or FALLBACK_MODELS[0]
    return list(dict.fromkeys((primary,) + FALLBACK_MODELS))


def _generate_with_fallback(client, models, contents, config):
    for index, model in enumerate(models):
        try:
            response = client.models.generate_content(model=model, contents=contents, config=config)
            return response, model
        except errors.APIError as exc:
            if not _is_temporary_model_error(exc) or index == len(models) - 1:
                raise


def project_state(con, pid, uid):
    project = S.project(con, pid)
    members = S.members(con, pid)
    ordered = sorted(members, key=lambda m: (m["id"] != uid, m["name"].casefold()))
    aliases = {m["id"]: "Member {}".format(chr(65 + i)) for i, m in enumerate(ordered)}
    active_aliases = {aliases[m["id"]]: m["id"] for m in ordered if m["skills"]}
    first_names = {aliases[m["id"]]: m["name"].split()[0] for m in ordered}
    first_counts = Counter(m["name"].split()[0].casefold() for m in ordered)

    def anonymize(text):
        value = str(text or "")
        for member in sorted(ordered, key=lambda m: len(m["name"]), reverse=True):
            alias = aliases[member["id"]]
            value = re.sub(re.escape(member["name"]), alias, value, flags=re.IGNORECASE)
            first = member["name"].split()[0]
            if first_counts[first.casefold()] == 1:
                value = re.sub(r"\b{}\b".format(re.escape(first)), alias, value, flags=re.IGNORECASE)
        return value

    tasks = []
    for task in S.tasks(con, pid):
        tasks.append({
            "id": task["id"],
            "title": anonymize(task["title"]),
            "assignee": aliases.get(task["owner_id"], "Unassigned"),
            "status": task["stage"] if task["agreed"] else "planning",
            "agreed": bool(task["agreed"]),
            "weight": task["weight"],
            "due": task["due"],
        })
    state = {
        "project": {
            "title": anonymize(project["title"]),
            "brief": anonymize(project["brief"]),
            "deliverables": anonymize(project["deliverables"]),
            "part_deliverables": anonymize(project["part_deliverables"]),
            "deadline": project["deadline"],
            "status": project["status"],
            "part": project["part"],
        },
        "you_are": aliases.get(uid, "project member"),
        "members": [
            {"member": aliases[m["id"]], "role": m["role"], "active": bool(m["skills"])}
            for m in ordered
        ],
        "tasks": tasks,
    }
    return state, active_aliases, first_names, aliases


def _restore_names(text, first_names):
    result = text
    for alias, first in first_names.items():
        result = result.replace(alias, first)
    return result


def _tools(active_aliases):
    member_choices = list(active_aliases)
    assignee_schema = {"type": "string", "description": "Teammate name or alias"}
    if member_choices:
        assignee_schema["enum"] = member_choices
    return types.Tool(function_declarations=[
        types.FunctionDeclaration(
            name="get_project_state",
            description="Read the current project's members, tasks, statuses, assignees, and deadlines.",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="create_task",
            description=("Create a draft task, optionally assigning it using a teammate name, alias, or user_id. "
                         "Infer the work type; use weight 1 if omitted and the project deadline if due is omitted."),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short task title"},
                    "assignee": dict(assignee_schema),
                    "user_id": {"type": "integer", "description": "Teammate user ID"},
                    "skill": {"type": "string", "enum": S.SKILLS},
                    "weight": {"type": "integer", "minimum": 1, "maximum": 10},
                    "due": {"type": "string", "description": "Due date in YYYY-MM-DD format"},
                },
                "required": ["title"],
            },
        ),
        types.FunctionDeclaration(
            name="update_or_reassign_task",
            description=("Apply one change to a task: set a due date, move a To Do task to In Progress, "
                         "or change its assignee. Identify it with either task_id or task_title. "
                         "Reassigning an agreed task creates a trade request."),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer"},
                    "task_title": {"type": "string"},
                    "assignee": dict(assignee_schema),
                    "user_id": {"type": "integer"},
                    "status": {"type": "string", "enum": ["in_progress"]},
                    "due": {"type": "string", "description": "Due date in YYYY-MM-DD format"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="update_project_plan",
            description=("Update the project brief, current deliverables, and/or deadline. "
                         "Changing deliverables on a locked project starts a new planning part."),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "brief": {"type": "string"},
                    "deliverables": {"type": "string"},
                    "deadline": {"type": "string", "description": "Deadline in YYYY-MM-DD format"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="reschedule_calendar_item",
            description=("Reschedule a calendar item by changing the due date of its task. "
                         "Identify the task with task_id or task_title."),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer"},
                    "task_title": {"type": "string"},
                    "due": {"type": "string", "description": "Due date in YYYY-MM-DD format"},
                },
                "required": ["due"],
            },
        ),
        types.FunctionDeclaration(
            name="split_task",
            description=("Split your own open task into two. Identify it by task_id or task_title. "
                         "Give the new part a title and weight; defaults are supplied if omitted."),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer"},
                    "task_title": {"type": "string"},
                    "new_title": {"type": "string"},
                    "new_weight": {"type": "integer", "minimum": 1, "maximum": 10},
                },
            },
        ),
    ])


def _normalize_task_title(value):
    return " ".join(re.findall(r"\w+", str(value or "").casefold()))


def _resolve_task_id(con, pid, args):
    task_id = args.get("task_id")
    task_title = str(args.get("task_title") or "").strip()
    if task_id is not None and task_title:
        raise S.RuleError("Identify the task with either task_id or task_title, not both.")
    if task_id is not None:
        try:
            return int(task_id)
        except (TypeError, ValueError):
            raise S.RuleError("Task ID must be a number.")
    if not task_title:
        raise S.RuleError("Identify the task with a numeric task_id or task_title.")

    query = _normalize_task_title(task_title)
    tasks = S.tasks(con, pid)
    normalized = [(task, _normalize_task_title(task["title"])) for task in tasks]
    exact = [task for task, title in normalized if title == query]
    if len(exact) == 1:
        return exact[0]["id"]
    if len(exact) > 1:
        raise S.RuleError("That task title matches multiple tasks; use its numeric task ID.")

    contained = [(task, title) for task, title in normalized if title and title in query]
    if contained:
        longest = max(len(title) for _, title in contained)
        best = [task for task, title in contained if len(title) == longest]
        if len(best) == 1:
            return best[0]["id"]
        raise S.RuleError("That task title matches multiple tasks; use its numeric task ID.")

    query_words = set(query.split()) - TASK_TITLE_NOISE
    ranked = []
    for task, title in normalized:
        title_words = set(title.split())
        if not query_words or not title_words:
            continue
        overlap = len(query_words & title_words)
        if overlap < min(2, len(title_words)):
            continue
        score = 2 * overlap / (len(query_words) + len(title_words))
        ranked.append((score, task))
    if not ranked:
        raise S.RuleError("No project task matched that title.")

    ranked.sort(key=lambda item: item[0], reverse=True)
    best_score = ranked[0][0]
    best = [task for score, task in ranked if best_score - score < 0.05]
    if best_score < 0.5:
        raise S.RuleError("No project task matched that title.")
    if len(best) != 1:
        raise S.RuleError("That task title is ambiguous; use a more specific title or numeric task ID.")
    return best[0]["id"]


def _resolve_assignee(con, pid, active_aliases, value):
    query = str(value or "").strip().casefold()
    if not query:
        raise S.RuleError("Choose an active teammate from this project")

    if query.isdecimal():
        member_id = int(query)
        alias = next((alias for alias, uid in active_aliases.items() if uid == member_id), None)
        if alias is None:
            raise S.RuleError("That user is not an active teammate in this project.")
        return member_id, alias

    for alias, uid in active_aliases.items():
        if alias.casefold() == query:
            return uid, alias

    members = [member for member in S.members(con, pid) if member["skills"]]
    exact = [
        member for member in members
        if query == member["name"].strip().casefold()
        or query == member["name"].split()[0].casefold()
    ]
    matches = exact or [
        member for member in members if query in member["name"].casefold()
    ]
    unique = {member["id"]: member for member in matches}
    if len(unique) != 1:
        raise S.RuleError("Choose one active teammate by name.")

    member = next(iter(unique.values()))
    alias = next(alias for alias, uid in active_aliases.items() if uid == member["id"])
    return member["id"], alias


def _resolve_assignee_args(con, pid, active_aliases, args):
    assignee = args.get("assignee")
    user_id = args.get("user_id")
    has_assignee = bool(str(assignee or "").strip())
    has_user_id = user_id is not None and bool(str(user_id).strip())
    if has_assignee and has_user_id:
        by_name = _resolve_assignee(con, pid, active_aliases, assignee)
        by_id = _resolve_assignee(con, pid, active_aliases, user_id)
        if by_name[0] != by_id[0]:
            raise S.RuleError("The teammate name and user_id refer to different people.")
        return by_id
    return _resolve_assignee(
        con, pid, active_aliases, user_id if has_user_id else assignee)


def execute_tool(con, pid, uid, active_aliases, name, args):
    if name == "get_project_state":
        return {"ok": True, "state": project_state(con, pid, uid)[0]}

    if name == "create_task":
        if args.get("assignee") is None and args.get("user_id") is None:
            assignee, assignee_alias = None, "Unassigned"
        else:
            assignee, assignee_alias = _resolve_assignee_args(con, pid, active_aliases, args)
        project = S.project(con, pid)
        due = args.get("due") or project["deadline"]
        skill = args.get("skill") or S.SKILLS[0]
        weight = args.get("weight") if args.get("weight") is not None else 1
        task_id = S.add_task(con, pid, uid, args.get("title", ""), skill,
                             weight, due, owner_id=assignee)
        task = S.task(con, task_id, pid)
        return {
            "ok": True,
            "changed": True,
            "message": ("Draft task #{} '{}' created for {} ({}, weight {}). Due {}; "
                        "the team must confirm the new plan.").format(
                            task_id, task["title"], assignee_alias, task["skill"],
                            task["weight"], task["due"]),
            "task": {
                "id": task_id, "title": task["title"], "assignee": assignee_alias,
                "skill": task["skill"], "weight": task["weight"], "due": task["due"],
            },
        }

    if name in ("update_or_reassign_task", "reschedule_calendar_item"):
        task_id = _resolve_task_id(con, pid, args)
        task = S.task(con, task_id, pid)
        updates = [key for key in ("assignee", "status", "due") if args.get(key) is not None]
        if len(updates) != 1:
            if name == "reschedule_calendar_item":
                raise S.RuleError("Provide a due date to reschedule the calendar item.")
            raise S.RuleError("Update one task field at a time")
        field = updates[0]

        if name == "reschedule_calendar_item" and field != "due":
            raise S.RuleError("Calendar items can only be rescheduled by changing their due date.")

        if field == "assignee":
            new_owner, assignee_alias = _resolve_assignee_args(
                con, pid, active_aliases, args)
            if task["owner_id"] == new_owner:
                return {"ok": True, "changed": False,
                        "message": "Task '{}' is already assigned to {}.".format(
                            task["title"], assignee_alias)}
            if task["agreed"]:
                trade_id = S.propose_trade(con, pid, uid, task_id, new_owner)
                return {
                    "ok": True, "changed": True, "trade_pending": True,
                    "message": ("Trade request {} to reassign '{}' to {} is waiting for the "
                                "teammate's approval.").format(
                                    trade_id, task["title"], assignee_alias),
                }
            S.assign_draft_task(con, pid, uid, task_id, new_owner)
            return {"ok": True, "changed": True,
                    "message": "Draft task '{}' is now assigned to {}.".format(
                        task["title"], assignee_alias)}

        if field == "status":
            if args["status"] != "in_progress":
                raise S.RuleError("The agent can only start a To Do task; use the board for other status changes.")
            S.start_task(con, pid, uid, task_id)
            return {"ok": True, "changed": True,
                    "message": "Task '{}' moved to In Progress.".format(task["title"])}

        due = args["due"]
        if not task["agreed"]:
            S.edit_draft_task(con, pid, uid, task_id, task["title"], task["skill"], task["weight"], due)
        else:
            if task["stage"] in ("submitted", "done"):
                raise S.RuleError("Submitted or completed tasks cannot have their deadline changed here.")
            S.edit_own_task(con, pid, uid, task_id, task["title"], task["description"], due)
        changed = task["due"] != due
        message = ("Deadline for '{}' {} {}.".format(
            task["title"], "updated to" if changed else "is already", due))
        return {"ok": True, "changed": changed, "message": message}

    if name == "update_project_plan":
        result = S.update_project_plan(
            con, pid, uid,
            brief=args.get("brief"),
            deliverables=args.get("deliverables"),
            deadline=args.get("deadline"),
        )
        if not result["changed"]:
            return {"ok": True, "changed": False,
                    "message": "The project plan already has those values."}
        updated = set(result["updated"])
        details = []
        if "brief" in updated:
            details.append("project brief")
        if "deliverables" in updated or "part_deliverables" in updated:
            details.append("deliverables")
        if "deadline" in updated:
            details.append("deadline {}".format(S.project(con, pid)["deadline"]))
        if "part" in updated:
            details.append("opened Part {} for planning".format(result["part"]))
        return {
            "ok": True,
            "changed": True,
            "message": "Updated project {}.".format(" and ".join(details)),
        }

    if name in ("split_task", "break_task", "split"):
        task_id = _resolve_task_id(con, pid, args)
        task = S.task(con, task_id, pid)
        new_title = str(args.get("new_title") or "").strip()
        if not new_title:
            new_title = "{} (split part)".format(task["title"])
        new_weight = args.get("new_weight")
        if new_weight is None:
            new_weight = 1
        new_task_id = S.split_task(con, pid, uid, task_id, new_title, new_weight)
        new_task = S.task(con, new_task_id, pid)
        return {
            "ok": True,
            "changed": True,
            "message": ("Split '{}' into '{}' (weight {}). The original now has weight {}."
                        ).format(task["title"], new_task["title"], new_task["weight"],
                                 task["weight"] - new_task["weight"]),
            "task": {"id": new_task_id, "title": new_task["title"],
                     "weight": new_task["weight"], "due": new_task["due"]},
        }

    raise AgentError("Unknown agent tool")


def _is_error_history_message(message):
    provider = str(message.get("provider") or "").casefold()
    if provider in ("error", "failed", "failure") or "error" in provider:
        return True
    content = str(message.get("content") or "").strip()
    return bool(HISTORY_ERROR_MESSAGE.match(content))


def _history_turns(messages, pseudonymize):
    error_positions = [index for index, message in enumerate(messages)
                       if _is_error_history_message(message)]
    if error_positions:
        messages = messages[error_positions[-1] + 1:]

    roles = {"user": "user", "assistant": "model", "model": "model"}
    turns = []
    for message in messages:
        role = roles.get(message.get("role"))
        text = pseudonymize(message.get("content", "")).strip()
        if role is None or not text:
            continue
        if turns and turns[-1][0] == role:
            turns[-1][1] += "\n" + text
        else:
            turns.append([role, text])
    while turns and turns[0][0] != "user":
        turns.pop(0)
    return turns


def run_agent(con, pid, uid, question, client=None):
    question = (question or "").strip()[:600]
    if not question:
        raise S.RuleError("Type a question")
    key = os.environ.get("GEMINI_API_KEY")
    if client is None and not key:
        raise MissingGeminiKey("Set GEMINI_API_KEY in the terminal that starts TaskMate, then restart it.")

    state, active_aliases, first_names, aliases = project_state(con, pid, uid)
    ordered_members = S.members(con, pid)

    def pseudonymize(text):
        value = str(text or "")
        counts = Counter(m["name"].split()[0].casefold() for m in ordered_members)
        for member in sorted(ordered_members, key=lambda m: len(m["name"]), reverse=True):
            alias = aliases[member["id"]]
            value = re.sub(re.escape(member["name"]), alias, value, flags=re.IGNORECASE)
            first = member["name"].split()[0]
            if counts[first.casefold()] == 1:
                value = re.sub(r"\b{}\b".format(re.escape(first)), alias, value, flags=re.IGNORECASE)
        return value

    prompt_state = {
        "today": date.today().isoformat(),
        "project": {
            "title": state["project"]["title"],
            "brief": state["project"]["brief"],
            "deliverables": state["project"]["deliverables"],
            "part_deliverables": state["project"]["part_deliverables"],
            "deadline": state["project"]["deadline"],
            "status": state["project"]["status"],
            "part": state["project"]["part"],
        },
        "you_are": state["you_are"],
        "members": [member["member"] for member in state["members"] if member["active"]],
        "tasks": [
            {key: task[key] for key in ("id", "title", "assignee", "status", "due")}
            for task in state["tasks"]
        ],
    }
    system_instruction = SYSTEM + "\nPROJECT SNAPSHOT (current read-only JSON):\n" + json.dumps(
        prompt_state, ensure_ascii=False, separators=(",", ":"))
    history_turns = _history_turns(
        assistant.history(con, pid, uid, limit=8), pseudonymize)

    question_text = pseudonymize(question).strip()
    if history_turns and history_turns[-1][0] == "user":
        history_turns[-1][1] += "\n" + question_text
    else:
        history_turns.append(["user", question_text])
    contents = [
        types.Content(role=role, parts=[types.Part.from_text(text=text)])
        for role, text in history_turns
    ]

    models = _configured_models()
    changed = False
    answer = None
    logger = logging.getLogger(__name__)
    if client is None:
        try:
            client = genai.Client(
                api_key=key,
                http_options=types.HttpOptions(
                    timeout=15000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        except errors.APIError as exc:
            logger.exception("Gemini client initialization API error (%s, code %s): %s",
                             type(exc).__name__, exc.code, exc)
            raise GeminiAPIError(
                "Gemini API error during client initialization ({}; code {}): {}".format(
                    type(exc).__name__, exc.code, exc)) from exc
        except ValueError as exc:
            logger.exception("Gemini client configuration error (%s): %s", type(exc).__name__, exc)
            raise AgentError(
                "Gemini client configuration error ({}): {}".format(type(exc).__name__, exc)) from exc

    try:
        for _ in range(5):
            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=[_tools(active_aliases)],
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                temperature=0.2,
            )
            response, model = _generate_with_fallback(client, models, contents, config)
            if model != models[0]:
                models = [model] + [candidate for candidate in models if candidate != model]
            calls = response.function_calls or []
            if not calls:
                answer = response.text
                break
            if (not response.candidates or not response.candidates[0].content or
                    not response.candidates[0].content.parts):
                raise AgentError("Gemini returned a tool call without its message content.")
            contents.append(types.Content(
                role="model", parts=response.candidates[0].content.parts))
            function_parts = []
            write_messages = []
            write_succeeded = False
            for call in calls:
                try:
                    result = execute_tool(con, pid, uid, active_aliases, call.name, dict(call.args or {}))
                except sqlite3.Error as exc:
                    con.rollback()
                    logger.exception("TaskMate database error executing tool %s (%s): %s",
                                     call.name, type(exc).__name__, exc)
                    raise AgentDatabaseError(
                        "TaskMate database error ({}): {}".format(type(exc).__name__, exc)) from exc
                except (S.RuleError, KeyError, TypeError, ValueError) as exc:
                    result = {"ok": False, "error": str(exc)}
                changed = changed or bool(result.get("changed"))
                if call.name in WRITE_TOOL_NAMES:
                    if result.get("ok"):
                        write_succeeded = True
                        write_messages.append(result["message"])
                    elif result.get("error"):
                        write_messages.append("Could not apply the change: " + result["error"])
                function_parts.append(types.Part.from_function_response(name=call.name, response=result))
            contents.append(types.Content(role="user", parts=function_parts))
            if write_succeeded:
                answer = " ".join(write_messages)
                break
        else:
            raise AgentError("Gemini exceeded the tool-call limit for this request.")
    except sqlite3.Error as exc:
        con.rollback()
        logger.exception("TaskMate database error during agent request (%s): %s",
                         type(exc).__name__, exc)
        raise AgentDatabaseError(
            "TaskMate database error ({}): {}".format(type(exc).__name__, exc)) from exc
    except errors.APIError as exc:
        logger.exception("Gemini API error (%s, code %s): %s",
                         type(exc).__name__, exc.code, exc)
        raise GeminiAPIError(
            "Gemini API error ({}; code {}): {}".format(type(exc).__name__, exc.code, exc)) from exc
    except Exception as exc:
        logger.exception("TaskMate agent execution error (%s): %s", type(exc).__name__, exc)
        raise
    finally:
        if hasattr(client, "close"):
            client.close()

    if not answer or not answer.strip():
        raise AgentError("Gemini returned no text response.")
    updated_state = project_state(con, pid, uid)[0]
    return _restore_names(answer.strip(), first_names), updated_state, changed


def ask(con, pid, uid, question, client=None):
    S.require_member(con, pid, uid)
    answer, state, changed = run_agent(con, pid, uid, question, client=client)
    ts = iso(now(con))
    con.execute("INSERT INTO chat_messages(project_id, user_id, role, content, provider, ts) "
                "VALUES (?,?, 'user', ?,NULL,?)", (pid, uid, (question or "").strip()[:600], ts))
    con.execute("INSERT INTO chat_messages(project_id, user_id, role, content, provider, ts) "
                "VALUES (?,?, 'assistant', ?, 'Gemini agent', ?)", (pid, uid, answer, ts))
    con.commit()
    return answer, state, changed
