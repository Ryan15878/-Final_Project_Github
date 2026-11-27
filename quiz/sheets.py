import re
import unicodedata
from decimal import Decimal
from dataclasses import dataclass

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

MARKER = re.compile(r"\{\{Q([1-9][0-9]{0,8})\}\}")
SCOPE = "https://www.googleapis.com/auth/spreadsheets"


class SheetsError(Exception):
    pass


@dataclass(frozen=True)
class Cell:
    number: int
    row: int
    column: int
    marker: str


def spreadsheet_id(source):
    match = re.fullmatch(
        r"(?:https://docs\.google\.com/spreadsheets/d/)?([A-Za-z0-9_-]+)(?:/[^\s]*)?",
        source.strip(),
    )
    if not match:
        raise SheetsError("請輸入 Google Sheets 網址或試算表 ID。")
    return match[1]


@dataclass(frozen=True)
class Fill:
    row: int
    column: int
    original: object
    label: str = ""
    append: bool = False


class Grid(list):
    def __init__(self, rows, merges=(), columns=None):
        super().__init__(rows)
        self.merges = merges
        self.columns = columns if columns is not None else max(map(len, rows), default=0)


def value_at(grid, row, column):
    return grid[row][column] if row < len(grid) and column < len(grid[row]) else None


def anchor(grid, row, column):
    for merge in grid.merges:
        if (merge.get("startRowIndex", 0) <= row < merge["endRowIndex"]
                and merge.get("startColumnIndex", 0) <= column < merge["endColumnIndex"]):
            return merge.get("startRowIndex", 0), merge.get("startColumnIndex", 0)
    return row, column


def parse_notes(rows):
    grid = rows if isinstance(rows, Grid) else Grid(rows)
    for index, row in enumerate(grid):
        headers = [str(value).strip() for value in row]
        if all(title in headers for title in ("題號", "題目", "作答")):
            return parse_template(grid, index, headers.index("題號"), headers.index("作答"))
    return {cell.number: [Fill(cell.row, cell.column, cell.marker)] for cell in questions(rows)}, []


def parse_template(grid, header, number_column, answer_column):
    starts = {}
    for row in range(header + 1, len(grid)):
        text = unicodedata.normalize("NFKC", str(value_at(grid, row, number_column))).strip()
        match = re.fullmatch(r"[+]?(?:\d{1,9})(?:\.0+)?|\(\d{1,9}\)", text)
        if not match:
            continue
        number = int(Decimal(text.strip("()")))
        if number < 1:
            continue
        if number in starts:
            raise SheetsError(f"題號 {number} 重複（第 {starts[number] + 1}、{row + 1} 列）。")
        starts[number] = row
    if not starts:
        raise SheetsError("找不到有效題號，請檢查題號欄。")
    questions_by_number = {}
    locations = set()
    ordered = list(starts.items())
    for index, (number, row) in enumerate(ordered):
        end = ordered[index + 1][1] if index + 1 < len(ordered) else len(grid)
        labels = {}
        for subrow in range(row, end):
            for column in range(answer_column, len(grid[subrow])):
                label = value_at(grid, subrow, column)
                match = re.fullmatch(r"\(([1-9][0-9]*)\)", unicodedata.normalize("NFKC", str(label)).strip())
                if not match:
                    continue
                sub = int(match[1])
                if sub in labels:
                    raise SheetsError(f"第 {number} 題的子題標籤重複。")
                right = anchor(grid, subrow, column + 1)
                same_cell = right == (subrow, column) or column + 1 >= grid.columns
                target = (subrow, column) if same_cell else right
                labels[sub] = Fill(*target, value_at(grid, *target), f"（{sub}）", same_cell)
        target = anchor(grid, row, answer_column)
        fills = [labels[sub] for sub in sorted(labels)] if labels else [Fill(*target, value_at(grid, *target))]
        for fill in fills:
            location = (fill.row, fill.column)
            if location in locations:
                raise SheetsError(f"第 {number} 題的填空位置與其他子題重疊。")
            locations.add(location)
        questions_by_number[number] = fills
    sorted_numbers = sorted(starts)
    gaps = []
    previous = 0
    for number in sorted_numbers:
        if number > previous + 1:
            gaps.append(str(previous + 1) if number == previous + 2 else f"{previous + 1}–{number - 1}")
        previous = number
    return questions_by_number, gaps


def questions(rows):
    found = {}
    for row, values in enumerate(rows):
        for column, value in enumerate(values):
            match = MARKER.fullmatch(value) if isinstance(value, str) else None
            if match:
                number = int(match[1])
                if number in found:
                    raise SheetsError(f"題號 {number} 重複。")
                found[number] = Cell(number, row, column, value)
    if not found:
        raise SheetsError("找不到填空標記。請在答案格填入 {{Q1}} 等標記。")
    return [found[number] for number in sorted(found)]


def grid_value(cell):
    value = cell.get("userEnteredValue", {})
    if "formulaValue" in value:
        return {"formula": value["formulaValue"]}
    return next(iter(value.values()), None)


class GoogleSheets:
    def request(self, method, spreadsheet, suffix="", **kwargs):
        try:
            credentials, _ = google.auth.default(scopes=[SCOPE])
            with AuthorizedSession(credentials) as client:
                response = client.request(
                    method,
                    f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet}{suffix}",
                    timeout=15,
                    **kwargs,
                )
                if response.status_code in (403, 404):
                    raise SheetsError("無法存取試算表。請確認網址與共用權限。")
                response.raise_for_status()
                return response.json()
        except GoogleAuthError as exc:
            raise SheetsError("Google Sheets 授權失敗，請檢查本機憑證。") from exc
        except RequestException as exc:
            raise SheetsError("Google Sheets 連線或操作失敗，請稍後重試。") from exc

    def worksheets(self, spreadsheet):
        payload = self.request(
            "GET", spreadsheet, params={"fields": "sheets.properties(sheetId,title)"}
        )
        return [sheet["properties"] for sheet in payload["sheets"]]

    def read(self, spreadsheet, worksheet):
        payload = self.request("POST", spreadsheet, ":getByDataFilter", json={
            "dataFilters": [{"gridRange": {"sheetId": worksheet}}],
            "includeGridData": True,
        }, params={"fields": (
            "sheets(properties(sheetId,title,gridProperties(columnCount)),"
            "merges,data(startRow,startColumn,rowData(values(userEnteredValue))))"
        )})
        sheet = next((item for item in payload.get("sheets", [])
                      if item["properties"]["sheetId"] == worksheet), None)
        if sheet is None:
            raise SheetsError("找不到指定的工作表。")
        rows = []
        for block in sheet.get("data", []):
            for index, row in enumerate(block.get("rowData", []), block.get("startRow", 0)):
                while len(rows) <= index:
                    rows.append([])
                column = block.get("startColumn", 0)
                values = [grid_value(cell) for cell in row.get("values", [])]
                rows[index].extend([None] * max(0, column + len(values) - len(rows[index])))
                rows[index][column:column + len(values)] = values
        props = sheet["properties"]
        return props["title"], Grid(rows, sheet.get("merges", []), props["gridProperties"]["columnCount"])

    def write(self, spreadsheet, worksheet, changes):
        requests = [
            {"updateCells": {
                "start": {"sheetId": worksheet, "rowIndex": row, "columnIndex": column},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": answer}}]}],
                "fields": "userEnteredValue",
            }}
            for row, column, answer in changes
        ]
        self.request("POST", spreadsheet, ":batchUpdate", json={"requests": requests})
