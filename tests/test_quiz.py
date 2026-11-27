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

    def worksheets(self, spreadsheet):
        self.read(spreadsheet, 0)
        return [{"sheetId": 0, "title": spreadsheet}]

    def read(self, spreadsheet, worksheet):
        if worksheet != 0 or spreadsheet not in self.tables:
            raise SheetsError("無法存取試算表。")
        return spreadsheet, self.tables[spreadsheet]

    def write(self, spreadsheet, worksheet, changes):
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
        self.assertEqual(self.post(self.teacher, "login", role="teacher", password="test-password").status_code, 200)
        self.post(self.teacher, "activities", activity=None)
        for name in ("甲組", "乙組"):
            self.assertEqual(self.post(self.teacher, "teams", name=name, activity=self.activity()).status_code, 200)
        for client, team in zip((self.a, self.b), self.state(self.teacher)["teams"]):
            self.assertEqual(self.post(client, "join", code=self.state(self.teacher)["activity"]["code"], team=team["id"], nickname=team["name"]).status_code, 200)

    def post(self, client, path, **data):
        return client.post("/api/" + path, json=data)

    def state(self, client):
        return client.get("/api/state").get_json()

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
        for action in ("worksheets", "import", "teams", "phase", "export"):
            self.assertEqual(self.post(self.a, action).status_code, 403)

    def test_import_layouts_and_validation(self):
        listed = self.post(self.teacher, "worksheets", source="https://docs.google.com/spreadsheets/d/one/edit")
        self.assertEqual(listed.get_json()["worksheets"][0]["sheetId"], 0)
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
            return self.post(client, "submit", activity=activity, number=1, answers=[answer]).get_json()["accepted"]

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(submit, self.a, "第一組答案")
            second = workers.submit(submit, self.b, "第二組答案")
            self.assertCountEqual((first.result(), second.result()), (True, False))
        for client, answer in ((self.a, "第一組答案"), (self.b, "第二組答案")):
            state = self.state(client)
            self.assertNotIn("results", state)
            self.assertNotIn("submissions", state)
            self.assertNotIn(answer, str(state))
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=1, answers=["重送"]).get_json(), {"accepted": False})
        monitor = self.state(self.teacher)["submissions"]
        self.assertEqual(len(monitor), 1)
        self.assertEqual(self.phase("ended").status_code, 200)
        for client in (self.teacher, self.a, self.b):
            state = self.state(client)
            self.assertEqual(state["activity"]["phase"], "ended")
            self.assertEqual(state["results"][0], monitor[0])
            self.assertIsNone(state["results"][1]["team"])
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=2, answers=["太晚"]).status_code, 409)

    def test_export_conflict_retry_and_preservation(self):
        self.import_notes()
        activity = self.activity()
        self.phase("live")
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 409)
        self.post(self.a, "submit", activity=activity, number=1, answers=["=1+1"])
        self.post(self.b, "submit", activity=activity, number=1, answers=["另一答案"])
        self.phase("ended")
        self.sheets.tables["one"][0][1] = "已修改"
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 422)
        self.assertEqual(self.sheets.writes, 0)
        self.assertEqual(self.state(self.teacher)["results"][0]["answer"], "=1+1")
        self.sheets.tables["one"][0][1] = "{{Q1}}"
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).get_json(), {"total": 1, "written": 1})
        self.assertEqual(self.sheets.tables["one"], [["標題", "=1+1"], ["{{Q2}}", "保留"]])
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).get_json(), {"total": 1, "written": 0})


    def test_join_ignores_characters_in_activity_code(self):
        code = self.state(self.teacher)["activity"]["code"]
        fullwidth = code.translate(str.maketrans("0123456789", "０１２３４５６７８９"))
        decorated = "活動 " + fullwidth[:3] + "-" + fullwidth[3:] + "!"
        client = self.app.test_client()
        options = self.post(client, "join-options", code=decorated)
        self.assertEqual(options.status_code, 200)
        team = options.get_json()["teams"][0]["id"]
        self.assertEqual(self.post(client, "join", code=decorated, team=team, nickname="學生").status_code, 200)
        self.assertEqual(self.post(client, "join-options", code=code + "0").status_code, 400)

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
        self.assertEqual(self.teacher.get(url).status_code, 409)
        self.phase("live")
        before = self.state(self.b)
        self.assertEqual(self.post(self.a, "submit", activity=activity, number=1, answers=["缺一個"]).status_code, 400)
        self.assertTrue(self.post(self.a, "submit", activity=activity, number=1, answers=['中文,"引號"\n第二行', "末"]).get_json()["accepted"])
        self.assertEqual(self.state(self.b), before)
        self.assertEqual(self.post(self.b, "submit", activity=activity, number=1, answers=["乙", "組"]).get_json(), {"accepted": False})
        self.assertTrue(self.post(self.b, "submit", activity=activity, number=3, answers=["=1+1"]).get_json()["accepted"])
        self.phase("ended")
        self.assertEqual(self.a.get(url).status_code, 403)
        response = self.teacher.get(url)
        self.assertIn(self.state(self.teacher)["activity"]["code"], response.headers["Content-Disposition"])
        self.assertTrue(response.data.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(list(csv.reader(io.StringIO(response.data.decode("utf-8-sig")))), [
            ["題號", "搶答成功組別", "答案"], ["1", "甲組", '（1）中文,"引號"\n第二行；（2）末'],
            ["3", "乙組", "'=1+1"], ["4", "", ""],
        ])
        self.assertEqual(self.post(self.teacher, "export", activity=activity).status_code, 409)
        self.assertEqual(self.sheets.writes, 0)
        grid[2][2] = "變更"
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).status_code, 422)
        self.assertEqual(self.sheets.writes, 0)
        grid[2][2] = "（2）"
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).get_json(), {"total": 2, "written": 3})
        self.assertEqual(grid[2][2], "（2）末")
        self.assertEqual(grid[3][3], "保留")
        self.assertIsNone(grid[4][2])
        self.assertEqual(self.post(self.teacher, "export", activity=activity, confirmed=True).get_json()["written"], 0)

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
