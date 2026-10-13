"""Bounded, explicit table conversion; no type guessing or formula evaluation."""

from __future__ import annotations

import csv
import json
import math
import re
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell

from .config import MIB
from .converters import MAX_EXPANDED, ConversionError, FileInfo

FORMATS = ("csv", "tsv", "json", "xlsx")
MAX_ROWS = 100_000
MAX_COLUMNS = 256
MAX_CELLS = 1_000_000
MAX_SHEETS = 50
NOTES = (
    "表格转换保留单元格数据，不保留样式、图表或合并关系；CSV/TSV 仅支持 UTF-8，导入按文本保留前导零。"
    "多工作表默认分别导出为 ZIP，可选择单张工作表。公式默认导出缓存值；无缓存时请选择公式文本模式。"
)


@dataclass
class Table:
    name: str
    rows: list[list]


def cell_value(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if value is not None and type(value) not in {str, int, float, bool}:
        raise ConversionError("JSON 单元格仅支持字符串、数字、布尔值和 null，不支持嵌套对象或数组")
    if isinstance(value, float) and not math.isfinite(value):
        raise ConversionError("单元格不支持 NaN 或 Infinity")
    if isinstance(value, str) and (len(value) > 32767 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value)):
        raise ConversionError("单元格文字超过 32767 字符或包含不支持的控制字符")
    return value


def validate(tables: list[Table]) -> list[Table]:
    if not tables or len(tables) > MAX_SHEETS:
        raise ConversionError("表格必须包含 1–50 张工作表")
    total = 0
    names = set()
    for table in tables:
        name = table.name
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > 31
            or re.search(r"[\\/*?:\[\]\x00-\x1f]", name)
        ):
            raise ConversionError("工作表名称须为 1–31 个字符，不能包含 Excel 禁用字符")
        if name.casefold() in names:
            raise ConversionError("工作表名称不能重复（不区分大小写）")
        names.add(name.casefold())
        width = len(table.rows[0]) if table.rows else 0
        if not 1 <= width <= MAX_COLUMNS or len(table.rows) > MAX_ROWS:
            raise ConversionError("每张表最多 100000 行、256 列，且至少包含一行")
        total += len(table.rows) * width
        if total > MAX_CELLS:
            raise ConversionError("全部工作表合计最多 100 万个单元格")
        for row in table.rows:
            if not isinstance(row, list) or len(row) != width:
                raise ConversionError("表格行长度不一致")
            for index, value in enumerate(row):
                row[index] = cell_value(value)
    return tables


def read_delimited(source: Path, fmt: str) -> list[Table]:
    rows = []
    try:
        with source.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, delimiter="\t" if fmt == "tsv" else ",", strict=True)
            for row in reader:
                if len(rows) >= MAX_ROWS or len(row) > MAX_COLUMNS:
                    raise ConversionError("表格超过 100000 行或 256 列限制")
                if not row and rows:
                    row = [""] * len(rows[0])
                if (len(rows) + 1) * len(row) > MAX_CELLS:
                    raise ConversionError("表格合计最多 100 万个单元格")
                rows.append(row)
    except (UnicodeError, csv.Error) as exc:
        raise ConversionError("CSV/TSV 必须使用 UTF-8 编码和合法的引号、分隔符") from exc
    return validate([Table("Sheet1", rows)])


def reject_constant(value):
    raise ConversionError("JSON 不支持 NaN 或 Infinity")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConversionError("JSON 对象不能包含重复字段")
        result[key] = value
    return result


def json_table(value, name: str = "Sheet1") -> Table:
    if isinstance(value, list):
        if not value or not all(isinstance(row, dict) for row in value):
            raise ConversionError("JSON 对象数组不能为空且每项必须为对象；空表请使用 columns/rows")
        if len(value) >= MAX_ROWS:
            raise ConversionError("每张表最多 100000 行（含列名）")
        columns = []
        seen = set()
        for row in value:
            for key in row:
                if key not in seen:
                    seen.add(key)
                    columns.append(key)
                    if len(columns) > MAX_COLUMNS:
                        raise ConversionError("每张表最多 256 列")
        if (len(value) + 1) * len(columns) > MAX_CELLS:
            raise ConversionError("表格合计最多 100 万个单元格")
        rows = [[row.get(key) for key in columns] for row in value]
    elif isinstance(value, dict) and set(value) == {"columns", "rows"}:
        columns, rows = value["columns"], value["rows"]
        if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
            raise ConversionError("JSON rows 必须为二维数组")
    else:
        raise ConversionError("JSON 表格须为对象数组，或仅包含 columns 和 rows 的对象")
    if (
        not isinstance(columns, list)
        or not columns
        or not all(isinstance(c, str) and c.strip() for c in columns)
        or len(set(columns)) != len(columns)
    ):
        raise ConversionError("JSON columns 必须为非空且不重复的字符串列名")
    return Table(name, [columns] + rows)


def read_json(source: Path) -> list[Table]:
    try:
        with source.open(encoding="utf-8-sig") as stream:
            data = json.load(stream, parse_constant=reject_constant, object_pairs_hook=unique_object)
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ConversionError):
            raise
        raise ConversionError("JSON 内容或编码无效") from exc
    if isinstance(data, dict) and set(data) == {"sheets"}:
        sheets = data["sheets"]
        if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
            raise ConversionError("JSON sheets 必须包含 1–50 张工作表")
        tables = []
        for sheet in sheets:
            if not isinstance(sheet, dict) or set(sheet) != {"name", "columns", "rows"}:
                raise ConversionError("每张工作表须包含 name、columns、rows")
            tables.append(json_table({"columns": sheet["columns"], "rows": sheet["rows"]}, sheet["name"]))
    else:
        tables = [json_table(data)]
    return validate(tables)


def xlsx_names(source: Path) -> list[str]:
    try:
        with source.open("rb") as stream:
            return _xlsx_names(stream)
    except ConversionError:
        raise
    except Exception as exc:
        raise ConversionError("无法读取 XLSX 工作簿") from exc


def _xlsx_names(stream) -> list[str]:
    try:
        book = load_workbook(stream, read_only=True, keep_links=False)
        try:
            names = book.sheetnames
            total = 0
            if not 1 <= len(names) <= MAX_SHEETS:
                raise ConversionError("最多支持 50 张工作表")
            for sheet in book:
                height, width = sheet.max_row or 1, sheet.max_column or 1
                total += height * width
                if height > MAX_ROWS or width > MAX_COLUMNS or total > MAX_CELLS:
                    raise ConversionError("工作簿超过 100000 行、256 列或合计 100 万单元格限制")
            return names
        finally:
            book.close()
    except ConversionError:
        raise
    except Exception as exc:
        raise ConversionError("无法读取 XLSX 工作簿") from exc


def read_xlsx(source: Path, names: list[str] | None, formula_mode: str) -> list[Table]:
    available = xlsx_names(source)
    chosen = choose_sheets(available, names)
    with ExitStack() as stack:
        stream = stack.enter_context(source.open("rb"))
        book = load_workbook(stream, read_only=True, keep_links=False, data_only=False)
        stack.callback(book.close)
        cached = None
        if formula_mode == "values":
            cache_stream = stack.enter_context(source.open("rb"))
            cached = load_workbook(cache_stream, read_only=True, keep_links=False, data_only=True)
            stack.callback(cached.close)
        tables = []
        total = 0
        for name in chosen:
            sheet = book[name]
            rows = []
            width = 0
            cached_rows = iter(cached[name].iter_rows()) if cached else None
            for cells in sheet.iter_rows():
                cache_cells = next(cached_rows, ()) if cached_rows is not None else ()
                row = []
                for index, cell in enumerate(cells):
                    value = cell.value
                    if cell.data_type == "f" and formula_mode == "values":
                        value = cache_cells[index].value if index < len(cache_cells) else None
                        if value is None:
                            raise ConversionError(
                                f"工作表 {name} 存在无缓存结果的公式，请用 Excel 重算并保存，或选择公式文本模式"
                            )
                    row.append(cell_value(value))
                width = max(width, len(row))
                if (
                    width > MAX_COLUMNS
                    or len(rows) >= MAX_ROWS
                    or total + (len(rows) + 1) * width > MAX_CELLS
                ):
                    raise ConversionError("工作表数据超过限制")
                rows.append(row)
            # Write-only XLSX files omit dimensions; pad sparse trailing cells.
            for row in rows:
                row.extend([None] * (width - len(row)))
            total += len(rows) * width
            tables.append(Table(name, rows or [[None]]))
        return validate(tables)


def choose_sheets(available: list[str], chosen: list[str] | None) -> list[str]:
    if chosen is None:
        return available
    if not chosen or len(set(chosen)) != len(chosen) or any(name not in available for name in chosen):
        raise ConversionError("请选择有效且不重复的工作表名称")
    return chosen


def read_tables(
    source: Path, fmt: str, names: list[str] | None = None, formula_mode: str = "values"
) -> list[Table]:
    if fmt == "xlsx":
        return read_xlsx(source, names, formula_mode)
    tables = read_json(source) if fmt == "json" else read_delimited(source, fmt)
    chosen = choose_sheets([table.name for table in tables], names)
    return [next(table for table in tables if table.name == name) for name in chosen]


def inspect_table(source: Path, fmt: str, caps: dict) -> FileInfo:
    if fmt != "xlsx" and source.stat().st_size > 10 * MIB:
        raise ConversionError("CSV/TSV/JSON 最多支持 10 MB")
    names = xlsx_names(source) if fmt == "xlsx" else [t.name for t in read_tables(source, fmt)]
    targets = [target for target in FORMATS if target != fmt]
    if fmt == "xlsx":
        targets += ["xlsx"]  # Extract a selected sheet or split the workbook into individual workbooks.
        if caps.get("libreoffice"):
            targets += ["ods", "pdf"]
    return FileInfo(
        "document",
        fmt,
        targets,
        [NOTES, "JSON 使用首行列名；列名须非空且唯一。大整数转 XLSX 时按文本保存，避免精度损失。"],
        sheets=names,
    )


def export_json(table: Table) -> dict:
    columns = [str(v) if v is not None else "" for v in table.rows[0]]
    if any(not value.strip() for value in columns) or len(set(columns)) != len(columns):
        raise ConversionError("JSON 导出要求首行为非空且不重复的列名")
    return {"columns": columns, "rows": table.rows[1:]}


def write_table(path: Path, table: Table, target: str) -> None:
    if target in {"csv", "tsv"}:
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t" if target == "tsv" else ",")
            writer.writerows(table.rows)
    elif target == "json":
        path.write_text(
            json.dumps(export_json(table), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
    else:
        write_xlsx(path, [table])


def write_xlsx(path: Path, tables: list[Table]) -> None:
    book = Workbook(write_only=True)
    for table in tables:
        sheet = book.create_sheet(table.name)
        for row in table.rows:
            cells = []
            for value in row:
                if type(value) is int and len(str(abs(value))) > 15:
                    value = str(value)  # Excel retains only 15 significant digits.
                cell = WriteOnlyCell(sheet, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"  # Never execute CSV or JSON content as a spreadsheet formula.
                cells.append(cell)
            sheet.append(cells)
    book.save(path)
    book.close()


def convert_table(
    source: Path,
    output: Path,
    fmt: str,
    target: str,
    names: list[str] | None = None,
    formula_mode: str = "values",
    bundle: str = "zip",
) -> dict:
    if fmt not in FORMATS or target not in FORMATS or formula_mode not in {"values", "formulas"}:
        raise ConversionError("不支持的表格格式或公式处理方式")
    if bundle not in {"zip", "workbook"} or (bundle == "workbook" and target != "json"):
        raise ConversionError("workbook 打包方式仅适用于 JSON 输出")
    tables = read_tables(source, fmt, names, formula_mode)
    if target == "xlsx" and fmt != "xlsx":
        # JSON multi-sheet input naturally becomes one workbook.
        write_xlsx(output, tables)
        count = 1
    elif target == "json" and bundle == "workbook":
        payload = {"sheets": [{"name": table.name, **export_json(table)} for table in tables]}
        output.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
        count = 1
    elif len(tables) == 1:
        write_table(output, tables[0], target)
        count = 1
    else:
        output = output.with_suffix(".zip")
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            total = 0
            for index, table in enumerate(tables, 1):
                # Numeric prefix prevents case collisions and Windows reserved filenames.
                safe_name = re.sub(r"[^\w .-]", "_", table.name).strip(" .") or "sheet"
                temporary = output.parent / f"sheet_{index}.{target}"
                try:
                    write_table(temporary, table, target)
                    total += temporary.stat().st_size
                    if total > MAX_EXPANDED:
                        raise ConversionError("转换结果超过 512 MB 限制")
                    archive.write(temporary, f"{index:02d}_{safe_name}.{target}")
                finally:
                    temporary.unlink(missing_ok=True)
        count = len(tables)
    if output.stat().st_size > MAX_EXPANDED:
        output.unlink()
        raise ConversionError("转换结果超过 512 MB 限制")
    return {"output": output.name, "result_count": count}
