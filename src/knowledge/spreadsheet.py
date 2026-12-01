"""
Chunking de planilhas (.xlsx, .xls, .csv) para o RAG.

O chunking de texto genérico corta tabelas no meio da linha e perde o cabeçalho e a
seção a que cada linha pertence (ex.: o fabricante de uma lente, ou se um valor é
"taxa de sala" ou "honorário do anestesista"). Aqui cada linha vira uma linha de texto
autocontida e cada trecho nunca quebra uma linha e começa com planilha, aba e título.
"""
import csv
import io
import re
from datetime import date, datetime
from typing import List, Optional

SPREADSHEET_EXTENSIONS = {"xlsx", "xls", "csv"}

_NUMERIC = re.compile(r"^[R$\s\d.,%+-]+$")
_PAGE_NOISE = re.compile(r"^(pag|pág|página|pagina)\.?\s*\d+$", re.I)


def _brl(v: float) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt(value, number_format: str = "") -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "sim" if value else "não"
    if isinstance(value, (datetime, date)):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, (int, float)):
        if "%" in number_format:
            return f"{value * 100:g}%"
        if "R$" in number_format:
            return f"R$ {_brl(float(value))}"
        if float(value).is_integer():
            return str(int(value))
        return f"{value:.2f}".replace(".", ",")
    s = re.sub(r"\s*\n\s*", "; ", str(value)).strip()
    s = re.sub(r"[ \t]{2,}", " ", s)
    if s.lower() in ("nan", "none") or _PAGE_NOISE.match(s):
        return ""
    return s


def _trim(row: List[str]) -> List[str]:
    while row and not row[-1]:
        row.pop()
    return row


def _load(file_bytes: bytes, ext: str) -> List[tuple]:
    """Retorna [(nome_da_aba, linhas)] com todas as células já formatadas como texto."""
    sheets = []
    if ext == "xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                continue
            rows = [_trim([_fmt(c.value, c.number_format) for c in r]) for r in ws.iter_rows()]
            sheets.append((ws.title, rows))
    elif ext == "xls":
        import xlrd

        wb = xlrd.open_workbook(file_contents=file_bytes)
        for ws in wb.sheets():
            if ws.visibility != 0:
                continue
            rows = []
            for r in range(ws.nrows):
                cells = []
                for c in range(ws.ncols):
                    v = ws.cell_value(r, c)
                    if ws.cell_type(r, c) == xlrd.XL_CELL_DATE:
                        v = xlrd.xldate.xldate_as_datetime(v, wb.datemode)
                    elif v == "":
                        v = None
                    cells.append(_fmt(v))
                rows.append(_trim(cells))
            sheets.append((ws.name, rows))
    else:  # csv
        try:
            text = file_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = file_bytes.decode("latin-1")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        rows = [_trim([_fmt(c) for c in r]) for r in csv.reader(io.StringIO(text), dialect)]
        sheets.append(("", rows))
    return sheets


def _cells(row: List[str]) -> List[str]:
    return [c for c in row if c]


def _is_text(cell: str) -> bool:
    return not _NUMERIC.match(cell)


def _sheet_lines(rows: List[List[str]]) -> tuple:
    """Devolve (titulo, linhas_de_dados, notas_finais); cada linha é um texto autocontido."""
    rows = [r for r in rows if _cells(r)]
    i, title = 0, []
    while i < len(rows) and len(_cells(rows[i])) == 1:
        title.append(_cells(rows[i])[0])
        i += 1

    header: Optional[List[str]] = None
    if i < len(rows):
        cs = _cells(rows[i])
        if len(cs) >= 2 and all(_is_text(c) for c in cs):
            header = rows[i]
            i += 1

    # sem cabeçalho, o que veio antes dos dados é o título da 1ª seção, não da aba inteira
    section, last_was_section = "", False
    if header is None and title:
        section, last_was_section, title = " — ".join(title), True, []

    # classifica: linha de seção (só a 1ª coluna preenchida) ou linha de dados
    items = []
    for r in rows[i:]:
        cs = _cells(r)
        if len(cs) == 1 and r[0]:
            section = f"{section} — {r[0]}" if last_was_section and section else r[0]
            last_was_section = True
            continue
        # linha só de texto logo após uma seção = novo cabeçalho no meio da aba (layout livre,
        # ex.: fluxograma/mapa de riscos); o mapeamento coluna→cabeçalho ficaria errado
        if header and last_was_section and len(cs) >= 3 and all(_is_text(c) for c in cs):
            raise ValueError("layout misto: aba com vários blocos de cabeçalho")
        last_was_section = False
        items.append((section, list(r)))

    # coluna 1 preenchida só na 1ª linha de cada grupo (ex.: categoria): repete para baixo
    if header and len(header) >= 2 and items:
        n = len(items)
        fill0 = sum(1 for _, r in items if r and r[0])
        fill1 = sum(1 for _, r in items if len(r) > 1 and r[1])
        if fill0 / n < 0.6 and fill1 / n >= 0.9:
            last = ""
            for _, r in items:
                if r and r[0]:
                    last = r[0]
                elif r:
                    r[0] = last
                else:
                    r.append(last)

    lines = []
    for sec, r in items:
        if header:
            parts = []
            for idx, v in enumerate(r):
                if not v:
                    continue
                name = header[idx].strip() if idx < len(header) else ""
                parts.append(f"{name}: {v}" if name else v)
            body = " | ".join(parts)
        else:
            body = " | ".join(_cells(r))
        lines.append(f"• [{sec}] {body}" if sec else f"• {body}")
    # seção sem nenhuma linha de dados depois dela = nota/regra no fim da aba (não pode se perder)
    notes = [section] if last_was_section and section else []
    return title, lines, notes


def spreadsheet_chunks(file_bytes: bytes, filename: str, max_chars: int = 1400) -> List[str]:
    ext = filename.rsplit(".", 1)[-1].lower()
    chunks = []
    for sheet_name, rows in _load(file_bytes, ext):
        title, lines, notes = _sheet_lines(rows)
        if not lines:
            continue
        head = f"Planilha: {filename}" + (f" | Aba: {sheet_name}" if sheet_name else "")
        # notas curtas (ex.: data de atualização) valem para a aba inteira: vão em todo trecho
        title = title + [n for n in notes if len(n) <= 60]
        if title:
            head += "\n" + "\n".join(title)
        lines = lines + [f"• NOTA DA ABA: {n}" for n in notes]
        current, size = [], len(head)
        for ln in lines:
            if current and size + len(ln) + 1 > max_chars:
                chunks.append(head + "\n" + "\n".join(current))
                current, size = [], len(head)
            current.append(ln)
            size += len(ln) + 1
        if current:
            chunks.append(head + "\n" + "\n".join(current))
    return chunks
