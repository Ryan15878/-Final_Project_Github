import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from quiz import create_app
from quiz.sheets import GoogleSheets, Grid, SheetsError, parse_notes
from quiz.db import SCHEMA, database
import csv
import io
import sqlite3
import secrets
from contextlib import closing


class FakeSheets:
    def __init__(self):
        self.tables = {
            "one": [["標題", "{{Q1}}"], ["{{Q2}}", "保留"]],
            "two": [[], ["內容", "", "{{Q3}}"]],
            "none": [["空白"]],
            "duplicate": [["{{Q1}}", "{{Q1}}"]],
        }
        self.writes = 0
        self.read_only = False

    def worksheets(self, spreadsheet):
        self.read(spreadsheet, 0)
        return [{"sheetId": 0, "title": spreadsheet}, {"sheetId": 5, "title": spreadsheet + " 第二張"}]

    def read(self, spreadsheet, worksheet):
        if worksheet != 0 or spreadsheet not in self.tables:
            raise SheetsError("無法存取試算表。")
        return spreadsheet, self.tables[spreadsheet]

    def write(self, spreadsheet, worksheet, changes):
        if self.read_only:
            raise SheetsError("服務帳戶沒有編輯權限。")
        _, rows = self.read(spreadsheet, worksheet)
        for row, column, answer in changes:
            rows[row].extend([None] * max(0, column + 1 - len(rows[row])))
            rows[row][column] = answer
        self.writes += 1


class QuizTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sheets = FakeSheets()
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-session-key",
            "TEACHER_PASSWORD": "test-password",
            "DATABASE": Path(directory.name) / "test.sqlite",
        }, self.sheets)
        self.teacher, self.a, self.b = [self.app.test_client() for _ in range(3)]
        self.tab_ids = {}
        self.assertEqual(self.post(self.teacher, "login", role="teacher", password="test-password").status_code, 200)
        self.post(self.teacher, "activities", activity=None)
        for name in ("甲組", "乙組"):
            self.assertEqual(self.post(self.teacher, "teams", name=name, activity=self.activity()).status_code, 200)
        for client, team in zip((self.a, self.b), self.state(self.teacher)["teams"]):
            self.assertEqual(self.post(client, "join", code=self.state(self.teacher)["activity"]["code"], team=team["id"], nickname=team["name"]).status_code, 200)

    def post(self, client, path, **data):
        return client.post("/api/" + path, json=data,
                           headers={"X-Tab-Id": self.tab_id(client)})

    def tab_id(self, client):
        key = id(client)
        if key not in self.tab_ids:
            self.tab_ids[key] = secrets.token_urlsafe(24)
        return self.tab_ids[key]

    def get(self, client, path):
        if path.startswith("/api/results.csv"):
            separator = "&" if "?" in path else "?"
            path += separator + "tab=" + self.tab_id(client)
        return client.get(path, headers={"X-Tab-Id": self.tab_id(client)})

    def state(self, client):
        return self.get(client, "/api/state").get_json()

    def import_notes(self, source="one"):
        return self.post(self.teacher, "import", source=source, worksheet=0, activity=self.activity())

    def activity(self):
        return self.state(self.teacher)["activity"]["id"]

    def phase(self, phase):
        return self.post(self.teacher, "phase", activity=self.activity(), phase=phase, confirmed=True)

    def test_roles_and_template(self):
        page = self.teacher.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("匯入學習單", page.get_data(as_text=True))
        self.assertEqual(self.state(self.a)["name"], "甲組")
        self.assertEqual(self.state(self.b)["name"], "乙組")
        another_tab = self.app.test_client()
        self.assertIsNone(self.state(another_tab)["role"])
        for action in ("worksheets", "import", "teams", "phase", "export"):
            self.assertEqual(self.post(self.a, action).status_code, 403)

    def test_import_layouts_and_validation(self):
        listed = self.post(self.teacher, "worksheets", source="https://docs.google.com/spreadsheets/d/one/edit")
        self.assertEqual(listed.get_json()["worksheets"][0]["sheetId"], 0)
        selected = self.post(self.teacher, "worksheets",
                             source="https://docs.google.com/spreadsheets/d/one/edit?gid=5")
        self.assertEqual([sheet["sheetId"] for sheet in selected.get_json()["worksheets"]], [5])
        missing_gid = self.post(self.teacher, "worksheets",
                                source="https://docs.google.com/spreadsheets/d/one/edit?gid=9")
        self.assertEqual(missing_gid.status_code, 404)
        self.assertEqual(self.import_notes().get_json()["count"], 2)
        first = self.state(self.teacher)
        for source in ("missing", "duplicate", "none"):
            bad = self.import_notes(source)
            self.assertEqual(bad.status_code, 422)
            self.assertTrue(bad.get_json()["error"])
            self.assertEqual(self.state(self.teacher), first)
        self.assertEqual(self.import_notes("two").get_json()["count"], 1)
        self.assertEqual([q["number"] for q in self.state(self.teacher)["questions"]], [3])
        self.phase("live")
        self.post(self.a, "submit", activity=self.activity(), number=3, answers=["另表答案"])
        self.phase("ended")
        self.post(self.teacher, "export", activity=self.activity(), confirmed=True)
        self.assertEqual(self.sheets.tables["two"][1], ["內容", "", "另表答案"])

    def test_concurrent_submissions_and_visibility(self):
        self.import_notes()
        activity = self.activity()
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=1, answers=["太早"]).status_code, 409)
        self.assertEqual(self.phase("live").status_code, 200)
        self.assertEqual(self.state(self.a)["activity"]["phase"], "live")
        barrier = Barrier(2)

        def submit(client, answer):
            barrier.wait(timeout=5)
            return self.post(client, "submit", activity=activity, number=1, answers=[answer]).get_json()["submitted"]

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(submit, self.a, "第一組答案")
            second = workers.submit(submit, self.b, "第二組答案")
            self.assertEqual((first.result(), second.result()), (True, True))
        for client in (self.a, self.b):
            state = self.state(client)
            self.assertNotIn("results", state)
            self.assertNotIn("submissions", state)
            self.assertNotIn("claims", state)
            self.assertEqual(state["submitted"], [1])
            self.assertNotIn("第一組答案", str(state))
            self.assertNotIn("第二組答案", str(state))
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=1, answers=["重送"]).get_json(), {"submitted": True})
        monitor = self.state(self.teacher)["submissions"]
        self.assertEqual(len(monitor), 1)
        self.assertIn(monitor[0]["nickname"], ("甲組", "乙組"))
        self.assertIn(monitor[0]["answer"], ("第一組答案", "第二組答案"))
        self.assertEqual(self.phase("ended").status_code, 200)
        for client in (self.teacher, self.a, self.b):
            state = self.state(client)
            self.assertEqual(state["activity"]["phase"], "ended")
            self.assertEqual({key: state["results"][0][key] for key in ("number", "team", "answer")},
                             {key: monitor[0][key] for key in ("number", "team", "answer")})
            self.assertIsNone(state["results"][1]["team"])
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=2, answers=["太晚"]).status_code, 409)

    def test_export_overwrites_original_cells_on_retry(self):
        self.import_notes()
        activity = self.activity()
        self.phase("live")
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 409)
        self.post(self.a, "submit", activity=activity, number=1, answers=["=1+1"])
        self.post(self.b, "submit", activity=activity, number=1, answers=["另一答案"])
        self.phase("ended")
        self.sheets.tables["one"][0][1] = "已修改"
        overwritten = self.post(self.teacher, "export", activity=activity, confirmed=True)
        self.assertEqual(overwritten.get_json(), {"total": 1, "written": 1})
        self.assertEqual(self.sheets.tables["one"][0][1], "=1+1")
        self.assertEqual(self.sheets.writes, 1)
        self.assertEqual(self.state(self.teacher)["results"][0]["answer"], "=1+1")
        self.assertEqual(self.sheets.tables["one"], [["標題", "=1+1"], ["{{Q2}}", "保留"]])
        repeated = self.post(self.teacher, "export", activity=activity, confirmed=True)
        self.assertEqual(repeated.get_json(), {"total": 1, "written": 1})
        self.assertEqual(self.sheets.writes, 2)

    def test_export_and_csv_require_started_latest_ended_activity(self):
        self.import_notes()
        activity = self.activity()
        with database(self.app.config["DATABASE"], write=True) as connection:
            connection.execute("UPDATE activity SET phase='ended', started=0 WHERE id=?", (activity,))
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 409)
        self.assertEqual(self.get(self.teacher, f"/api/results.csv?activity={activity}").status_code, 409)

        self.assertEqual(self.post(self.teacher, "activities", activity=activity, confirmed=True).status_code, 200)
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 409)

    def test_read_only_sheet_can_import_and_retry_write_after_permission_change(self):
        self.sheets.read_only = True
        self.assertEqual(self.import_notes().status_code, 200)
        activity = self.activity()
        self.phase("live")
        self.post(self.a, "submit", activity=activity, number=1, answers=["答案"])
        self.phase("ended")
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 422)
        self.assertEqual(self.state(self.teacher)["results"][0]["answer"], "答案")

        self.sheets.read_only = False
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 200)
        self.assertEqual(self.sheets.tables["one"][0][1], "答案")


    def test_join_ignores_characters_in_activity_code(self):
        activity = self.activity()
        with database(self.app.config["DATABASE"], write=True) as connection:
            connection.execute("UPDATE activity SET code='012345' WHERE id=?", (activity,))
        code = self.state(self.teacher)["activity"]["code"]
        fullwidth = code.translate(str.maketrans("0123456789", "０１２３４５６７８９"))
        decorated = "活動 " + fullwidth[:3] + "-" + fullwidth[3:] + "!"
        client = self.app.test_client()
        options = self.post(client, "join-options", code=decorated)
        self.assertEqual(options.status_code, 200)
        team = options.get_json()["teams"][0]["id"]
        self.assertEqual(self.post(client, "join", code=decorated, team=team, nickname="學生").status_code, 200)
        self.assertEqual(self.post(client, "join-options", code=code + "0").status_code, 400)
        self.assertEqual(self.post(client, "join-options", code=code[:5]).status_code, 400)

    def test_default_memory_database_clears_after_app_restart(self):
        config = {"TESTING": True, "SECRET_KEY": "memory-test-key", "TEACHER_PASSWORD": "test-password"}
        first_app = create_app(config, self.sheets)
        first_teacher = first_app.test_client()
        self.assertEqual(self.post(first_teacher, "login", role="teacher", password="test-password").status_code, 200)
        self.assertEqual(self.post(first_teacher, "activities", activity=None).status_code, 200)
        self.assertIsNotNone(self.state(first_teacher)["activity"])

        restarted_app = create_app(config, self.sheets)
        restarted_teacher = restarted_app.test_client()
        self.assertEqual(self.post(restarted_teacher, "login", role="teacher", password="test-password").status_code, 200)
        self.assertIsNone(self.state(restarted_teacher).get("activity"))

    def test_team_count_is_limited_to_two_through_twenty(self):
        old_activity = self.activity()
        self.assertEqual(self.post(self.teacher, "activities", activity=old_activity, confirmed=True).status_code, 200)
        activity = self.activity()
        self.assertEqual(self.post(self.teacher, "teams", name="新第一組", activity=activity).status_code, 200)
        self.assertEqual(self.import_notes().status_code, 200)
        self.assertEqual(self.phase("live").status_code, 409)

        for index in range(2, 21):
            result = self.post(self.teacher, "teams", name=f"第{index}組", activity=activity)
            self.assertEqual(result.status_code, 200)
        self.assertEqual(self.post(self.teacher, "teams", name="第21組", activity=activity).status_code, 409)
        self.assertEqual(self.phase("live").status_code, 200)

    def test_replacing_unstarted_activity_returns_students_to_join_screen(self):
        old_activity = self.activity()
        self.assertEqual(self.post(self.teacher, "activities", activity=old_activity, confirmed=True).status_code, 200)
        old_state = self.state(self.a)
        self.assertIsNone(old_state["role"])
        self.assertNotIn("activity", old_state)

    def test_event_stream_notifies_connected_clients(self):
        tab_id = self.tab_id(self.a)
        response = self.a.get(f"/api/events?tab={tab_id}", headers={"X-Tab-Id": tab_id}, buffered=False)
        self.addCleanup(response.close)
        stream = iter(response.response)
        self.assertIn(b"event: update", next(stream))
        activity = self.activity()
        self.assertEqual(self.post(self.teacher, "teams", name="即時更新組", activity=activity).status_code, 200)
        self.assertIn(b"event: update", next(stream))

    def test_activity_membership_and_replacement(self):
        current = self.state(self.teacher)["activity"]
        code = current["code"]
        self.assertRegex(code, r"^[0-9]{6}$")
        team = self.state(self.teacher)["teams"][1]["id"]
        self.assertNotIn("questions", self.state(self.a))
        self.assertEqual(self.post(self.a, "join", code=code, team=team, nickname="甲組").status_code, 200)
        self.assertEqual(self.state(self.a)["team"], team)
        self.assertEqual(len(self.state(self.teacher)["teams"][1]["members"]), 2)
        with database(self.app.config["DATABASE"], write=True) as connection:
            connection.execute("UPDATE member SET seen = 1 WHERE nickname = ?", ("乙組",))
        self.assertEqual(self.state(self.teacher)["teams"][1]["members"], ["甲組"])
        self.post(self.b, "logout")
        self.assertIsNone(self.state(self.b)["role"])
        self.import_notes()
        self.phase("live")
        other = self.state(self.teacher)["teams"][0]["id"]
        self.assertEqual(self.post(self.a, "join", code=code, team=other, nickname="甲組").status_code, 409)
        self.assertEqual(self.post(self.teacher, "phase", activity=current["id"], phase="ended").status_code, 409)
        self.assertEqual(self.state(self.a)["activity"]["phase"], "live")
        self.assertEqual(self.post(self.teacher, "activities", activity=current["id"]).status_code, 409)
        response = self.post(self.teacher, "activities", activity=current["id"], confirmed=True)
        self.assertNotEqual(response.get_json()["code"], code)
        self.assertEqual(self.post(self.teacher, "export", activity=current["id"], confirmed=True).status_code, 409)
        self.assertEqual(self.post(self.app.test_client(), "join-options", code=code).status_code, 404)
        self.assertEqual(self.state(self.a)["activity"]["phase"], "ended")

    def test_legacy_database_migration_is_repeatable(self):
        path = self.app.config["DATABASE"].with_name("old.sqlite")
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO activity VALUES (1, 'one', 0, 'old sheet', 'ended')")
            connection.execute("INSERT INTO question VALUES (1, 1, 0, 1, '{{Q1}}')")
            connection.execute("INSERT INTO team VALUES (1, 'old team', 'old code')")
            connection.execute("INSERT INTO submission VALUES (1, 1, 1, 1, 'old answer')")
        for _ in range(2):
            app = create_app({**self.app.config, "DATABASE": path}, self.sheets)
            client = app.test_client()
            self.post(client, "login", role="teacher", password="test-password")
            state = self.state(client)
            self.assertRegex(state["activity"]["code"], r"^[0-9]{6}$")
            self.assertEqual(state["results"][0]["answer"], "old answer")

    def test_teacher_question_summary_distinguishes_single_label_group(self):
        self.sheets.tables["question-types"] = Grid([
            ["題號", "題目", "作答"],
            [1, "一般", ""],
            [3, "一個標籤", "（1）"],
            [4, "三個標籤", "（1）", "", "（2）", "", "（3）"],
        ], columns=8)
        self.assertEqual(self.import_notes("question-types").get_json(), {"count": 3, "gaps": ["2"]})
        expected = [
            (1, "單題", 1), (3, "題組", 1), (4, "題組", 3),
        ]
        for _ in range(2):
            questions = self.state(self.teacher)["questions"]
            self.assertEqual([(q["number"], q["type"], q["fillCount"]) for q in questions], expected)
        self.assertNotIn("questions", self.state(self.b))

    def test_template_group_writeback_and_csv(self):
        grid = Grid([
            ["題號", "題目", "作答"],
            ["１.０", "", "（1）"],
            ["", "", "（2）"],
            ["３", "", "", "保留"],
            ["４", "", None],
        ], [{"startRowIndex": 2, "endRowIndex": 3, "startColumnIndex": 2, "endColumnIndex": 4},
            {"startRowIndex": 3, "endRowIndex": 4, "startColumnIndex": 2, "endColumnIndex": 4}], columns=4)
        group, gaps = parse_notes(grid)
        self.assertEqual(gaps, ["2"])
        self.assertEqual([(f.row, f.column, f.append) for f in group[1]], [(1, 3, False), (2, 2, True)])
        self.assertEqual(group[3][0].column, 2)
        self.assertTrue(parse_notes(Grid([["題號", "題目", "作答"], [1, "", "(1)"]], columns=3))[0][1][0].append)
        self.sheets.tables["native"] = grid
        self.assertEqual(self.import_notes("native").get_json(), {"count": 3, "gaps": ["2"]})
        self.sheets.tables["invalid"] = [["題號", "題目", "作答"], ["１", "", ""], ["1.0", "", ""]]
        self.assertIn("重複", self.import_notes("invalid").get_json()["error"])
        duplicate = [["題號", "題目", "作答"], [1, "", "(1)", "(1)"]]
        self.sheets.tables["bad-group"] = duplicate
        self.assertEqual(self.import_notes("bad-group").status_code, 422)
        self.assertEqual(self.state(self.teacher)["activity"]["title"], "native")
        activity = self.activity()
        url = f"/api/results.csv?activity={activity}"
        self.assertEqual(self.get(self.teacher, url).status_code, 409)
        self.phase("live")
        before = self.state(self.b)
        self.assertEqual(before["submitted"], [])
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=1, answers=["缺一個"]).status_code, 400)
        self.assertEqual(self.state(self.a)["submitted"], [])
        self.assertTrue(self.post(self.a, "submit", activity=activity, number=1, answers=['中文,"引號"\n第二行', "末"]).get_json()["submitted"])
        after_first_submit = self.state(self.b)
        self.assertEqual(after_first_submit["activity"], before["activity"])
        self.assertEqual(after_first_submit, before)
        self.assertNotIn('中文,"引號"', str(after_first_submit))
        self.assertEqual(self.post(self.b, "submit", activity=activity, number=1, answers=["乙", "組"]).get_json(), {"submitted": True})
        self.assertTrue(self.post(self.b, "submit", activity=activity, number=3, answers=["=1+1"]).get_json()["submitted"])
        self.assertEqual(self.state(self.a)["submitted"], [1])
        self.assertEqual(self.state(self.b)["submitted"], [1, 3])
        self.assertNotIn("submitted", self.state(self.teacher))
        self.phase("ended")
        self.assertEqual(self.get(self.a, url).status_code, 403)
        response = self.get(self.teacher, url)
        self.assertIn(self.state(self.teacher)["activity"]["code"], response.headers["Content-Disposition"])
        self.assertTrue(response.data.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(list(csv.reader(io.StringIO(response.data.decode("utf-8-sig")))), [
            ["題號", "搶答成功組別", "答案"], ["1", "甲組", '（1）中文,"引號"\n第二行；（2）末'],
            ["3", "乙組", "'=1+1"], ["4", "", ""],
        ])
        self.assertEqual(self.post(self.teacher, "export", activity=activity).status_code, 409)
        self.assertEqual(self.sheets.writes, 0)
        grid[2][2] = "變更"
        first_write = self.post(self.teacher, "export", activity=activity, confirmed=True)
        self.assertEqual(first_write.get_json(), {"total": 2, "written": 3})
        self.assertEqual(grid[2][2], "（2）末")
        second_write = self.post(self.teacher, "export", activity=activity, confirmed=True)
        self.assertEqual(second_write.get_json(), {"total": 2, "written": 3})
        self.assertEqual(grid[2][2], "（2）末")
        self.assertEqual(grid[3][3], "保留")
        self.assertIsNone(grid[4][2])
        self.assertEqual(self.sheets.writes, 2)

    def test_google_adapter_preserves_cell_types_and_uses_plain_text(self):
        class SheetsSpy(GoogleSheets):
            calls = []

            def request(self, method, spreadsheet, suffix="", **kwargs):
                self.calls.append((method, spreadsheet, suffix, kwargs))
                return {"sheets": [{
                    "properties": {"sheetId": 17, "title": "題組", "gridProperties": {"columnCount": 10}},
                    "data": [{"startRow": 2, "startColumn": 1, "rowData": [{"values": [
                        {"userEnteredValue": {"formulaValue": "=1+1"}},
                        {"userEnteredValue": {"stringValue": "=1+1"}},
                    ]}]}],
                }]}

        sheets = SheetsSpy()
        title, grid = sheets.read("sheet", 17)
        self.assertEqual(title, "題組")
        self.assertEqual(grid[2], [None, {"formula": "=1+1"}, "=1+1"])
        self.assertEqual(sheets.calls[0][3]["json"]["dataFilters"], [{"gridRange": {"sheetId": 17}}])
        sheets.write("sheet", 17, [(2, 2, "=1+1")])
        cell = sheets.calls[1][3]["json"]["requests"][0]["updateCells"]
        self.assertEqual(cell["start"], {"sheetId": 17, "rowIndex": 2, "columnIndex": 2})
        self.assertEqual(cell["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "=1+1"})
