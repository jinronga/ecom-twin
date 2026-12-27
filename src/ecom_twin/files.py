"""任务里的文件：负责人发来的图片和表格，分身交出去的表格和文件。

- 收：图片、PDF、表格、文本，放在任务工作目录的 attachments/ 下。Agent 没有命令行，读不了 xlsx，
  所以表格另存一份 CSV 给它读
- 交：放在 deliver/ 下并登记，随汇报发到飞书，控制台和小人里也能打开
- 表格用标准库直接写 xlsx：长单号、商品 ID 存成文字，Excel 打开不会变成 1.2E+18；内容不会被当成公式执行
"""
from __future__ import annotations

import csv
import io
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree
from xml.sax.saxutils import escape

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 6
MAX_UNZIPPED = 200 * 1024 * 1024      # 防止小文件解出几个 G
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXTS = {".csv", ".tsv", ".txt", ".md", ".json"}
ACCEPTED = IMAGES | TEXTS | {".pdf", ".xlsx"}
ACCEPT_HINT = "只支持图片、PDF、Excel（xlsx）、CSV 和文本文件"


def safe_name(name: str) -> str:
    base = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", "_", Path(str(name)).name).strip(" .")
    if not base:
        raise ValueError("文件名无效")
    stem, suffix = Path(base).stem[:80], Path(base).suffix.lower()
    return stem + suffix


def _unique(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path, n = directory / name, 2
    while path.exists():
        path, n = directory / f"{Path(name).stem}-{n}{Path(name).suffix}", n + 1
    return path


def _looks_right(suffix: str, data: bytes) -> bool:
    """看文件头和后缀对不对得上，不收改了后缀的程序。"""
    heads = {".png": (b"\x89PNG",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",), ".gif": (b"GIF8",),
             ".webp": (b"RIFF",), ".pdf": (b"%PDF",), ".xlsx": (b"PK\x03\x04",)}
    return data.startswith(heads[suffix]) if suffix in heads else b"\x00" not in data[:4096]


def receive(workdir: Path, name: str, data: bytes) -> list[Path]:
    """存下一个收到的文件，返回给 Agent 看的路径（表格会多出每个工作表的 CSV）。"""
    name = safe_name(name)
    suffix = Path(name).suffix
    if suffix not in ACCEPTED:
        raise ValueError(f"「{name}」收不了：{ACCEPT_HINT}")
    if not data or len(data) > MAX_BYTES:
        raise ValueError(f"「{name}」是空的或超过 20 MB")
    if not _looks_right(suffix, data):
        raise ValueError(f"「{name}」的内容和后缀对不上，没有收")
    path = _unique(workdir / "attachments", name)
    path.write_bytes(data)
    path.chmod(0o600)
    paths = [path]
    if suffix == ".xlsx":
        try:
            sheets = read_xlsx(data)
        except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, ValueError) as e:
            raise ValueError(f"「{name}」打不开，确认是没加密的 xlsx") from e
        for title, rows in sheets:
            out = _unique(path.parent, safe_name(f"{path.stem}.{title}.csv"))
            with out.open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream).writerows(rows)
            paths.append(out)
    return paths


def prompt_note(paths: list[Path], who: str = "负责人") -> str:
    return (f"（{who}发来了文件，已经放在任务工作目录，用读文件的工具直接看；Excel 看同名的 CSV。"
            "CSV 里的日期可能是 Excel 序列号（46000 左右的数，45658 是 2025-01-01）。"
            "图片里的账号、电话、地址不要写进汇报。\n" + "\n".join(f"- {p}" for p in paths) + "\n）")


# ---- 表格 ----
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _column(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref or "A").group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data: bytes) -> list[tuple[str, list[list[str]]]]:
    """按工作表读出文字。日期读出来是 Excel 的序列号，公式读上次算好的值。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
            raise ValueError("表格解开后太大")
        names = set(z.namelist())

        def parse(name: str) -> ElementTree.Element:
            raw = z.read(name)
            if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw:
                raise ValueError("表格里有不该出现的内容")
            return ElementTree.fromstring(raw)
        shared = ["".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t"))
                  for si in parse("xl/sharedStrings.xml").findall("m:si", _NS)] if "xl/sharedStrings.xml" in names else []
        rels = {r.get("Id"): r.get("Target", "") for r in parse("xl/_rels/workbook.xml.rels")}
        out = []
        for sheet in parse("xl/workbook.xml").findall("m:sheets/m:sheet", _NS):
            target = rels.get(sheet.get(_REL), "").lstrip("/")
            target = target if target.startswith("xl/") else f"xl/{target}"
            if target not in names:
                continue
            rows: list[list[str]] = []
            for row in parse(target).findall("m:sheetData/m:row", _NS):
                cells: list[str] = []
                for c in row.findall("m:c", _NS):
                    at = _column(c.get("r", "")) if c.get("r") else len(cells)
                    if at > 16383:
                        raise ValueError("表格的列数不对")
                    value = c.findtext("m:v", "", _NS)
                    if c.get("t") == "s" and value:
                        value = shared[int(value)] if int(value) < len(shared) else ""
                    elif c.get("t") == "inlineStr":
                        value = "".join(t.text or "" for t in c.iter(f"{{{_NS['m']}}}t"))
                    cells += [""] * (at - len(cells) + 1)
                    cells[at] = value
                rows.append(cells)
            out.append((sheet.get("name") or f"表{len(out) + 1}", rows))
        return out


def _cell(value: Any) -> str:
    if isinstance(value, bool) or value is None or not isinstance(value, (int, float)) or len(str(value)) > 15:
        text = "" if value is None else str(value)
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        return f'<c t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'
    return f"<c><v>{value}</v></c>"


def write_xlsx(columns: list[str], rows: list[list[Any]]) -> bytes:
    body = "".join(f"<row>{''.join(_cell(v) for v in row)}</row>" for row in [columns, *rows])
    main, office = _NS["m"], "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package, types = "http://schemas.openxmlformats.org/package/2006", "application/vnd.openxmlformats-officedocument.spreadsheetml"
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{package}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               f'<Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="{types}.sheet.main+xml"/>'
                               f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{types}.worksheet+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{package}/relationships"><Relationship Id="rId1" Type="{office}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{main}" xmlns:r="{office}"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{package}/relationships"><Relationship Id="rId1" Type="{office}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{main}"><sheetData>{body}</sheetData></worksheet>',
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, xml in parts.items():
            z.writestr(name, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + xml)
    return out.getvalue()


# ---- 交出去 ----
def deliver_table(store: Any, workdir: Path, task_id: str, name: str, columns: list[str], rows: list[list[Any]]) -> Path:
    if not columns or not all(isinstance(r, list) for r in rows):
        raise ValueError("columns 是表头列表，rows 是一行一个列表")
    if len(rows) > 50000:
        raise ValueError("最多 5 万行，拆成几份")
    path = _unique(workdir / "deliver", safe_name(f"{Path(safe_name(name)).stem}.xlsx"))
    path.write_bytes(write_xlsx([str(c) for c in columns], rows))
    store.add_task_file(task_id, path.name, str(path))
    return path


def deliver_file(store: Any, workdir: Path, task_id: str, source: str) -> Path:
    """把任务工作目录里已有的文件（截图、下载的单据）交给负责人。目录外的一律不给。"""
    path = Path(source).expanduser()
    path = (path if path.is_absolute() else workdir / path).resolve()
    if workdir.resolve() not in path.parents or not path.is_file():
        raise ValueError("只能交任务工作目录里已有的文件")
    if path.suffix.lower() not in ACCEPTED:
        raise ValueError(ACCEPT_HINT)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("文件超过 20 MB")
    target = _unique(workdir / "deliver", safe_name(path.name))
    shutil.copyfile(path, target)
    store.add_task_file(task_id, target.name, str(target))
    return target
