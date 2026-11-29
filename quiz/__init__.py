import csv
import hmac
import io
import json
from dataclasses import asdict
import os
import re
import secrets
import sqlite3
import time
import threading
from contextlib import closing
from functools import wraps
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, stream_with_context

from .db import SCHEMA, activity_code, database, migrate
from .sheets import GoogleSheets, SheetsError, parse_notes, spreadsheet_id


def create_app(config=None, sheets=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("QUIZ_SECRET_KEY"),
        TEACHER_PASSWORD=os.environ.get("QUIZ_TEACHER_PASSWORD"),
        DATABASE=":memory:",
        SESSION_COOKIE_SAMESITE="Strict",
        MAX_CONTENT_LENGTH=65536,
    )
    app.config.update(config or {})
    if not app.secret_key or not app.config["TEACHER_PASSWORD"]:
        raise RuntimeError("請設定 QUIZ_SECRET_KEY 與 QUIZ_TEACHER_PASSWORD。")
    path = app.config["DATABASE"]
    memory_uri = path == ":memory:"
    if memory_uri:
        path = f"file:quiz-{secrets.token_hex(12)}?mode=memory&cache=shared"
        keeper = sqlite3.connect(path, uri=True)
    else:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        keeper = None
    with closing(sqlite3.connect(path, uri=memory_uri)) as connection:
        connection.executescript(SCHEMA)
    migrate(path, uri=memory_uri)
    app.extensions["quiz_db_keeper"] = keeper
    sheets = sheets if sheets is not None else GoogleSheets()
    tab_sessions = {}
    event_condition = threading.Condition()
    public_revision = 0
    teacher_revision = 0

    def publish_update(*, teacher_only=False):
        nonlocal public_revision, teacher_revision
        with event_condition:
            if teacher_only:
                teacher_revision += 1
            else:
                public_revision += 1
            event_condition.notify_all()

    def tab_identity():
        tab_id = request.headers.get("X-Tab-Id", "") or request.args.get("tab", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", tab_id):
            abort(400, "瀏覽器分頁識別無效，請重新整理頁面。")
        return tab_sessions.setdefault(tab_id, {})

    def payload():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400, "請提供有效的表單資料。")
        return data

    def field(data, key):
        value = data.get(key)
        return value.strip() if isinstance(value, str) else ""

    def teacher_only(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if tab_identity().get("role") != "teacher":
                abort(403, "此操作僅限老師。")
            payload()
            return view(*args, **kwargs)
        return wrapped

    def latest(connection):
        return connection.execute("SELECT * FROM activity ORDER BY id DESC LIMIT 1").fetchone()

    def require_activity(connection, data, phase):
        activity = latest(connection)
        if not activity or activity["id"] != data.get("activity") or activity["phase"] != phase:
            abort(409, "活動階段已變更，請確認畫面後重試。")
        return activity

    def results(connection, activity):
        return [dict(row) for row in connection.execute("""
            SELECT q.number, q.row_index, q.column_index, q.marker, q.fills, t.name AS team, s.answer, s.answers, s.nickname
            FROM question AS q
            LEFT JOIN submission AS s ON s.id = (
                SELECT min(id) FROM submission WHERE activity = q.activity AND number = q.number
            )
            LEFT JOIN team AS t ON t.id = s.team
            WHERE q.activity = ? ORDER BY q.number
        """, (activity,))]

    def fill_list(row):
        if row["fills"]:
            return json.loads(row["fills"])
        return [{"row": row["row_index"], "column": row["column_index"],
                 "original": row["marker"], "label": "", "append": False}]

    def question_summary(row):
        labels = [fill["label"] for fill in fill_list(row)]
        return {"number": row["number"], "labels": labels,
                "type": "題組" if any(labels) else "單題", "fillCount": len(labels)}

    def display_result(row):
        return {key: row[key] for key in ("number", "team", "answer")}

    from werkzeug.exceptions import HTTPException

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description), error.code

    @app.errorhandler(SheetsError)
    def sheet_error(error):
        return jsonify(error=str(error)), 422

    @app.after_request
    def prevent_caching(response):
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def home():
        return render_template("index.html")

    @app.get("/api/events")
    def events():
        identity = tab_identity()

        def visible_revision():
            return public_revision, teacher_revision if identity.get("role") == "teacher" else None

        @stream_with_context
        def stream():
            revision = None
            while True:
                with event_condition:
                    event_condition.wait_for(lambda: visible_revision() != revision, timeout=5)
                    revision = visible_revision()
                yield "event: update\ndata: changed\n\n"

        return Response(stream(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/login")
    def login():
        data = payload()
        if data.get("role") == "teacher":
            supplied = data.get("password")
            expected = app.config["TEACHER_PASSWORD"]
            if not isinstance(supplied, str) or not hmac.compare_digest(
                supplied.encode(), expected.encode()
            ):
                abort(403, "老師密碼錯誤。")
            identity = {"role": "teacher"}
        else:
            abort(400, "請使用活動代碼加入。")
        tab_identity().clear()
        tab_identity().update(identity)
        return jsonify(ok=True)

    @app.post("/api/activities")
    @teacher_only
    def create_activity():
        data = payload()
        with database(path, write=True, uri=memory_uri) as connection:
            current = latest(connection)
            if data.get("activity") != (current["id"] if current else None):
                abort(409, "目前活動已變更，請重新確認。")
            if current and current["phase"] != "ended":
                if data.get("confirmed") is not True:
                    abort(409, "請確認是否結束並取代目前活動。")
                connection.execute("UPDATE activity SET phase='ended' WHERE id=?", (current["id"],))
            code = activity_code(connection)
            connection.execute("""
                INSERT INTO activity(spreadsheet, worksheet, title, phase, code)
                VALUES ('', 0, '', 'waiting', ?)
            """, (code,))
        publish_update()
        return jsonify(code=code)

    def joinable(connection, data):
        code = field(data, "code").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        code = re.sub(r"[^0-9]", "", code)
        if len(code) != 6:
            abort(400, "請輸入六位數活動代碼。")
        current = latest(connection)
        if not current or current["code"] != code or current["phase"] == "ended":
            abort(404, "找不到可加入的活動，請確認代碼。")
        return current

    @app.post("/api/join-options")
    def join_options():
        with database(path, uri=memory_uri) as connection:
            current = joinable(connection, payload())
            teams = connection.execute("""
                SELECT t.id, t.name FROM activity_team AS a JOIN team AS t ON t.id=a.team
                WHERE a.activity=? ORDER BY t.id
            """, (current["id"],))
            return jsonify(teams=[dict(team) for team in teams])

    @app.post("/api/join")
    def join():
        data = payload()
        name = field(data, "nickname")
        if not 1 <= len(name) <= 20 or type(data.get("team")) is not int:
            abort(400, "請選擇組別並輸入 1 至 20 字的暱稱。")
        with database(path, write=True, uri=memory_uri) as connection:
            current = joinable(connection, data)
            team = data["team"]
            if not connection.execute("SELECT 1 FROM activity_team WHERE activity=? AND team=?",
                                      (current["id"], team)).fetchone():
                abort(400, "請選擇此活動的既有組別。")
            token = tab_identity().get("participant") or secrets.token_urlsafe(24)
            existing = connection.execute("SELECT * FROM member WHERE id=?", (token,)).fetchone()
            member = token if not existing or existing["activity"] == current["id"] else secrets.token_urlsafe(24)
            if existing and existing["activity"] == current["id"] and current["phase"] == "live":
                if existing["team"] != team:
                    abort(409, "搶答中無法換組。")
                name = existing["nickname"]
            connection.execute("""
                INSERT INTO member VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET team=excluded.team, nickname=excluded.nickname, seen=excluded.seen
            """, (member, current["id"], team, name, time.time()))
        publish_update()
        tab_identity().clear()
        tab_identity().update(role="student", participant=member, activity=current["id"])
        return jsonify(ok=True)

    @app.post("/api/logout")
    def logout():
        payload()
        token = tab_identity().get("participant")
        if token:
            with database(path, write=True, uri=memory_uri) as connection:
                connection.execute("UPDATE member SET seen=NULL WHERE id=?", (token,))
            publish_update()
        tab_identity().clear()
        if token:
            tab_identity()["participant"] = token
        return jsonify(ok=True)

    @app.post("/api/teams")
    @teacher_only
    def add_team():
        data = payload()
        name = field(data, "name")
        if not 1 <= len(name) <= 20:
            abort(400, "請輸入 1 至 20 字的組名。")
        with database(path, write=True, uri=memory_uri) as connection:
            current = require_activity(connection, data, "waiting")
            count = connection.execute("SELECT count(*) FROM activity_team WHERE activity=?",
                                       (current["id"],)).fetchone()[0]
            existing = connection.execute("""SELECT 1 FROM activity_team AS a JOIN team AS t ON t.id=a.team
                                             WHERE a.activity=? AND t.name=? COLLATE NOCASE""",
                                          (current["id"], name)).fetchone()
            if count >= 20 and not existing:
                abort(409, "每場活動最多設定 20 組。")
            team = connection.execute("SELECT id FROM team WHERE name=? COLLATE NOCASE", (name,)).fetchone()
            if team is None:
                team_id = connection.execute("INSERT INTO team(name, code) VALUES (?, ?)",
                                             (name, secrets.token_hex(10))).lastrowid
            else:
                team_id = team["id"]
            added = connection.execute("INSERT OR IGNORE INTO activity_team VALUES (?, ?)",
                                       (current["id"], team_id))
            if not added.rowcount:
                abort(409, "此活動已使用該組名。")
        publish_update()
        return jsonify(ok=True)

    @app.post("/api/worksheets")
    @teacher_only
    def worksheets():
        data = payload()
        source_text = field(data, "source")
        source = spreadsheet_id(source_text)
        worksheets = sheets.worksheets(source)
        gid_match = re.search(r"[?&#]gid=(\d+)", source_text)
        gid = field(data, "gid") or (gid_match.group(1) if gid_match else "")
        if gid:
            selected = next((sheet for sheet in worksheets if str(sheet["sheetId"]) == gid), None)
            if selected is None:
                abort(404, "網址指定的工作表不存在，請檢查 gid。")
            worksheets = [selected]
        else:
            worksheets = worksheets[:1]
        return jsonify(worksheets=worksheets)

    @app.post("/api/import")
    @teacher_only
    def import_notes():
        data = payload()
        source = spreadsheet_id(field(data, "source"))
        worksheet = data.get("worksheet")
        if type(worksheet) is not int or worksheet < 0:
            abort(400, "請選擇工作表。")
        title, rows = sheets.read(source, worksheet)
        questions, gaps = parse_notes(rows)
        with database(path, write=True, uri=memory_uri) as connection:
            current = require_activity(connection, data, "waiting")
            activity = current["id"]
            connection.execute("UPDATE activity SET spreadsheet=?, worksheet=?, title=? WHERE id=?",
                               (source, worksheet, title, activity))
            connection.execute("DELETE FROM question WHERE activity=?", (activity,))
            connection.executemany(
                "INSERT INTO question(activity, number, row_index, column_index, marker, fills) VALUES (?, ?, ?, ?, ?, ?)",
                [(activity, number, fills[0].row, fills[0].column, "",
                  json.dumps([asdict(fill) for fill in fills])) for number, fills in questions.items()],
            )
        publish_update()
        return jsonify(count=len(questions), gaps=gaps)

    @app.post("/api/phase")
    @teacher_only
    def change_phase():
        data = payload()
        target = data.get("phase")
        if target not in ("live", "ended"):
            abort(400, "無效的活動操作。")
        if target == "ended" and data.get("confirmed") is not True:
            abort(409, "請先確認結束活動。")
        with database(path, write=True, uri=memory_uri) as connection:
            activity = require_activity(connection, data, "waiting" if target == "live" else "live")
            if target == "live" and not activity["spreadsheet"]:
                abort(409, "請先匯入題目。")
            if target == "live":
                team_count = connection.execute("SELECT count(*) FROM activity_team WHERE activity=?",
                                                (activity["id"],)).fetchone()[0]
                if not 2 <= team_count <= 20:
                    abort(409, "開始前請設定 2 至 20 個組別。")
            connection.execute("UPDATE activity SET phase = ?, started = CASE WHEN ?='live' THEN 1 ELSE started END WHERE id = ?",
                               (target, target, activity["id"]))
        publish_update()
        return jsonify(ok=True)

    @app.post("/api/submit")
    def submit():
        if tab_identity().get("role") != "student":
            abort(403, "請先加入學生組別。")
        data = payload()
        number, answers = data.get("number"), data.get("answers")
        if type(number) is not int or not 1 <= number <= 999999999 or not isinstance(answers, list):
            abort(400, "請選擇題目並填寫答案。")
        if any(not isinstance(answer, str) or not 1 <= len(answer.strip()) <= 1000 for answer in answers):
            abort(400, "每個答案都必須填寫 1 至 1000 字。")
        with database(path, write=True, uri=memory_uri) as connection:
            activity = require_activity(connection, data, "live")
            member = connection.execute("SELECT * FROM member WHERE id=? AND activity=? AND seen IS NOT NULL",
                                        (tab_identity().get("participant"), activity["id"])).fetchone()
            if not member:
                abort(403, "請先加入這場活動。")
            question = connection.execute("SELECT * FROM question WHERE activity=? AND number=?",
                                          (activity["id"], number)).fetchone()
            if not question:
                abort(400, "找不到此題。")
            fills = fill_list(question)
            if len(answers) != len(fills):
                abort(400, "請填完所有子題。")
            connection.execute("""
                INSERT INTO submission_receipt(activity, team, number) VALUES (?, ?, ?)
                ON CONFLICT(activity, team, number) DO NOTHING
            """, (activity["id"], member["team"], number))
            has_winner = connection.execute("SELECT 1 FROM submission WHERE activity=? AND number=?",
                                            (activity["id"], number)).fetchone()
            if not has_winner:
                display = "；".join(fill["label"] + answer for fill, answer in zip(fills, answers))
                connection.execute("""
                    INSERT INTO submission(activity, number, team, answer, answers, nickname)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (activity["id"], number, member["team"], display, json.dumps(answers), member["nickname"]))
        if not has_winner:
            publish_update(teacher_only=True)
        return jsonify(submitted=True)

    @app.get("/api/state")
    def state():
        role = tab_identity().get("role")
        snapshot = {"role": role}
        if not role:
            return jsonify(snapshot)
        teacher = role == "teacher"
        with database(path, write=not teacher, uri=memory_uri) as connection:
            if teacher:
                activity = latest(connection)
            else:
                member = connection.execute("SELECT * FROM member WHERE id=?",
                                            (tab_identity().get("participant"),)).fetchone()
                if not member or member["seen"] is None:
                    return jsonify(role=None)
                activity = connection.execute("SELECT * FROM activity WHERE id=?", (member["activity"],)).fetchone()
                current_activity = latest(connection)
                if (activity and current_activity and activity["id"] != current_activity["id"]
                        and not activity["started"]):
                    connection.execute("UPDATE member SET seen=NULL WHERE id=?", (member["id"],))
                    return jsonify(role=None)
                connection.execute("UPDATE member SET seen=? WHERE id=?", (time.time(), member["id"]))
                snapshot["name"] = member["nickname"]
                snapshot["team"] = member["team"]
            if not activity:
                return jsonify(snapshot)
            snapshot["activity"] = {key: activity[key] for key in ("id", "title", "phase", "code")}
            teams = [dict(row) for row in connection.execute("""
                SELECT t.id, t.name FROM activity_team AS a JOIN team AS t ON t.id=a.team
                WHERE a.activity=? ORDER BY t.id
            """, (activity["id"],))]
            if teacher:
                for team in teams:
                    team["members"] = [row["nickname"] for row in connection.execute("""
                        SELECT nickname FROM member WHERE activity=? AND team=? AND seen>=? ORDER BY nickname
                    """, (activity["id"], team["id"], time.time() - 30))]
            snapshot["teams"] = teams
            if not teacher and activity["phase"] == "live":
                snapshot["submitted"] = [row["number"] for row in connection.execute("""
                    SELECT number FROM submission_receipt WHERE activity=? AND team=? ORDER BY number
                """, (activity["id"], member["team"]))]
            if teacher or activity["phase"] != "waiting":
                current_results = results(connection, activity["id"])
                snapshot["questions"] = [question_summary(row) for row in current_results]
                if teacher:
                    snapshot["submissions"] = [{**display_result(row), "nickname": row["nickname"]}
                                                for row in current_results if row["team"]]
                if activity["phase"] == "ended":
                    snapshot["results"] = [display_result(row) for row in current_results]
            else:
                snapshot["activity"].pop("title")
        return jsonify(snapshot)

    @app.post("/api/export")
    @teacher_only
    def export():
        if payload().get("confirmed") is not True:
            abort(409, "請先確認寫回。")
        with database(path, uri=memory_uri) as connection:
            activity = require_activity(connection, payload(), "ended")
            if not activity["started"]:
                abort(409, "未開始搶答的活動不能寫回。")
            winners = [row for row in results(connection, activity["id"]) if row["answer"] is not None]
        if not winners:
            return jsonify(written=0, total=0)
        changes = []
        for winner in winners:
            answers = json.loads(winner["answers"]) if winner["answers"] else [winner["answer"]]
            for fill, answer in zip(fill_list(winner), answers):
                row, column = fill["row"], fill["column"]
                expected = str(fill["original"]) + answer if fill["append"] else answer
                changes.append((row, column, expected))
        if changes:
            sheets.write(activity["spreadsheet"], activity["worksheet"], changes)
        return jsonify(written=len(changes), total=len(winners))

    @app.get("/api/results.csv")
    def download_csv():
        if tab_identity().get("role") != "teacher":
            abort(403, "此操作僅限老師。")
        with database(path, uri=memory_uri) as connection:
            activity = latest(connection)
            if (not activity or str(activity["id"]) != request.args.get("activity")
                    or activity["phase"] != "ended" or not activity["started"]
                    or not activity["spreadsheet"]):
                abort(409, "活動結束後才能下載結果。")
            rows = results(connection, activity["id"])
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["題號", "搶答成功組別", "答案"])
        for row in rows:
            writer.writerow([row["number"], csv_text(row["team"]), csv_text(row["answer"])])
        return Response(output.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="buzz-results-{activity["code"]}.csv"'})

    return app


def csv_text(value):
    if value and (value.startswith(("=", "+", "-", "@", "\t", "\r", "'"))
                  or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value or ""
