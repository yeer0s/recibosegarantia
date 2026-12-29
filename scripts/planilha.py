#!/usr/bin/env python3
"""Write validated invoices to a sortable spreadsheet. Three sheets.

  RECIBOS    one row per invoice, every field plus its flags
  GARANTIAS  only purchases classified as goods, with both milestone dates
  REVISAO    everything flagged, so nothing broken hides among the clean rows

Writes .xlsx when openpyxl is installed and .csv otherwise, with identical
columns either way - the CSV path exists so the skill has NO hard dependency
and still runs on a machine with nothing but Python.

The REVISAO sheet is the point of the whole file. A validator that produces a
tidy spreadsheet where the broken rows look like the good ones has produced a
more dangerous artifact than no spreadsheet at all.

Usage:
    python planilha.py --selftest
"""

import argparse
import csv
import fnmatch
import io
import os
import re
import sys
import zipfile

COLUMNS = [
    ("id", "N.o"),
    ("data", "Data"),
    ("nif_emitente", "NIF emitente"),
    ("nif_adquirente", "NIF adquirente"),
    ("tipo_documento", "Tipo"),
    ("numero_documento", "N.o documento"),
    ("atcud", "ATCUD"),
    ("base_total", "Base (EUR)"),
    ("imposto_total", "Impostos (EUR)"),
    ("total_com_impostos", "Total (EUR)"),
    ("categoria", "Categoria IRS"),
    ("deducao_possivel", "Dedutivel?"),
    ("reconcilia", "Reconcilia?"),
    ("source", "Origem"),
    ("sem_erros_detetados", "Sem erros detetados"),
    ("n_flags", "N.o avisos"),
    ("flags", "Avisos"),
]

GARANTIA_COLUMNS = [
    ("id", "N.o"),
    ("descricao", "Descricao"),
    ("data", "Data da compra"),
    ("tipo_label", "Tipo de bem"),
    ("presuncao_termina", "Fim da presuncao (prova passa a ser sua)"),
    ("garantia_termina", "Fim da garantia legal"),
    # Imoveis: the column above is the 10-year STRUCTURAL end; other defects end
    # here, after 5 years (DL 84/2021 art. 23.o n.o 1 b)).
    ("garantia_termina_outros", "Imovel: fim da garantia para defeitos nao estruturais"),
    ("data_e_estimada", "Data estimada da fatura?"),
    ("numero_documento", "N.o documento"),
    ("atcud", "ATCUD"),
    ("base_legal", "Base legal"),
    ("avisos", "Avisos"),
]


# Guarantee dates a human has to look at: counted from the invoice date instead
# of delivery, or resting on the unanswered 18-month question of a used good.
ESTIMATED_DATE_FLAG = "GARANTIA_DATA_ESTIMADA_CONFIRMAR_ENTREGA"
AGREEMENT_FLAG = "GARANTIA_ACORDO_18_MESES_POR_CONFIRMAR"

_PLAIN_NUMBER = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?\Z")
_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")
# Not allowed in XLSX: openpyxl raises on them, losing the whole workbook.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def row_flags(rec):
    """The record's own flags plus those its guarantee dates raise."""
    flags = list(rec.get("flags") or [])
    g = rec.get("garantia") or {}
    if g.get("garantia_termina"):
        if g.get("data_e_estimada"):
            flags.append(ESTIMATED_DATE_FLAG)
        if g.get("requer_confirmacao"):
            flags.append(AGREEMENT_FLAG)
    return flags


def _csv_safe(v):
    """CSV has no cell type: text a spreadsheet could read as a formula gets a
    leading apostrophe. Plain numbers such as -12.50 are left as they are."""
    if isinstance(v, str) and v.startswith(_FORMULA_LEAD) \
            and not _PLAIN_NUMBER.match(v):
        return "'" + v
    return v


def _flat(rec, i):
    """One record -> one flat row dict."""
    flags = row_flags(rec)
    return {
        "id": i,
        "data": rec.get("data", ""),
        "nif_emitente": rec.get("nif_emitente", ""),
        "nif_adquirente": rec.get("nif_adquirente") or "(nao fornecido)",
        "tipo_documento": rec.get("tipo_documento", ""),
        "numero_documento": rec.get("numero_documento", ""),
        "atcud": rec.get("atcud", ""),
        "base_total": rec.get("base_total", ""),
        "imposto_total": rec.get("imposto_total", ""),
        "total_com_impostos": rec.get("total_com_impostos", ""),
        "categoria": rec.get("categoria", "(por classificar)"),
        "deducao_possivel": _yn(rec.get("deducao_possivel")),
        "reconcilia": _yn(rec.get("reconcilia")),
        "source": rec.get("source", ""),
        "sem_erros_detetados": "NAO" if flags else _yn(rec.get("sem_erros_detetados")),
        "n_flags": len(flags),
        "flags": " | ".join(flags),
    }


def _yn(v):
    return "" if v is None else ("SIM" if v else "NAO")


def _garantia_row(rec, i):
    g = rec.get("garantia") or {}
    return {
        "id": i,
        "descricao": rec.get("descricao", ""),
        "data": rec.get("data", ""),
        "tipo_label": g.get("tipo_label", ""),
        "presuncao_termina": g.get("presuncao_termina") or "",
        "garantia_termina": g.get("garantia_termina") or "",
        "garantia_termina_outros": g.get("garantia_termina_outros") or "",
        "data_e_estimada": "SIM" if g.get("data_e_estimada") else "NAO",
        "numero_documento": rec.get("numero_documento", ""),
        "atcud": rec.get("atcud", ""),
        "base_legal": g.get("base_legal", ""),
        "avisos": " | ".join(g.get("avisos", [])),
    }


def build(records):
    """records -> {sheet_name: (headers, rows)}. Pure; no I/O."""
    recibos = [_flat(r, i) for i, r in enumerate(records, 1)]
    garantias = [_garantia_row(r, i) for i, r in enumerate(records, 1)
                 if (r.get("garantia") or {}).get("garantia_termina")]
    revisao = [row for row in recibos if row["n_flags"]]
    return {
        "RECIBOS": ([h for _, h in COLUMNS],
                    [[row[k] for k, _ in COLUMNS] for row in recibos]),
        "GARANTIAS": ([h for _, h in GARANTIA_COLUMNS],
                      [[row[k] for k, _ in GARANTIA_COLUMNS] for row in garantias]),
        "REVISAO": ([h for _, h in COLUMNS],
                    [[row[k] for k, _ in COLUMNS] for row in revisao]),
    }


def write(records, path_base):
    """Write .xlsx if openpyxl is available, else .csv. Returns paths written.

    Anyone can print a QR code, so no text from one may become a formula: XLSX
    cells are forced to the string type, CSV cells go through _csv_safe().
    Control characters are replaced by a visible U+FFFD.
    """
    sheets = {name: (headers, [[_CONTROL.sub(chr(0xFFFD), c) if isinstance(c, str) else c
                                for c in r] for r in rows])
              for name, (headers, rows) in build(records).items()}
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        out = []
        for name, (headers, rows) in sheets.items():
            p = "%s.%s.csv" % (path_base, name.lower())
            with open(p, "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.writer(fh, delimiter=";")
                w.writerow(headers)
                w.writerows([[_csv_safe(c) for c in r] for r in rows])
            out.append(p)
        return out

    wb = Workbook()
    wb.remove(wb.active)
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="0F9B7A")
    warn_fill = PatternFill("solid", fgColor="FFF4D6")
    for name, (headers, rows) in sheets.items():
        ws = wb.create_sheet(name)
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = head_font, head_fill
        for r in rows:
            ws.append(r)
        # openpyxl types a str starting with "=" as a formula ("f") and one
        # that looks like "#N/A" as an error ("e"). Every string here is data.
        for row in ws.iter_rows():
            for c in row:
                if isinstance(c.value, str):
                    c.data_type = "s"
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(headers)),
                                          max(1, len(rows) + 1))
        for i, h in enumerate(headers, 1):
            width = max(len(str(h)), *(len(str(r[i - 1])) for r in rows)) if rows else len(h)
            ws.column_dimensions[get_column_letter(i)].width = min(46, width + 2)
        if name == "REVISAO":
            for row in ws.iter_rows(min_row=2):
                for c in row:
                    c.fill = warn_fill
    p = path_base + ".xlsx"
    # Through memory: a failed wb.save(p) can leave the file open, and Windows then
    # refuses to delete it.
    buf = io.BytesIO()
    wb.save(buf)
    with open(p, "wb") as fh:
        fh.write(buf.getvalue())
    return [p]


def _write_csv_only(records, path_base):
    """write() with the openpyxl import blocked, so the CSV path ALWAYS runs."""
    missing = object()
    saved = sys.modules.get("openpyxl", missing)
    sys.modules["openpyxl"] = None       # `from openpyxl import ...` -> ImportError
    try:
        return write(records, path_base)
    finally:
        if saved is missing:
            del sys.modules["openpyxl"]
        else:
            sys.modules["openpyxl"] = saved


def _read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.reader(fh, delimiter=";"))


def _gitignore_patterns():
    """Patterns of the repo's .gitignore, or None when the file is absent."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        ".gitignore")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return [ln.strip() for ln in fh
                if ln.strip() and not ln.strip().startswith("#")]


def _gitignored(name, patterns):
    """Would git ignore a file with this NAME, anywhere in the tree?

    File-name patterns only (no slash); the last match wins and `!` negates, as
    in git. The offline audit forbids a subprocess, so no `git check-ignore`.
    """
    ignored = False
    for pat in patterns:
        negated = pat.startswith("!")
        body = pat[1:] if negated else pat
        if "/" in body:
            continue
        if fnmatch.fnmatchcase(name, body):
            ignored = not negated
    return ignored


def _selftest():
    import shutil
    import tempfile
    from datetime import date
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import garantia

    good = {"data": "2026-02-14", "nif_emitente": "501442600",
            "nif_adquirente": "234567899", "tipo_documento": "FT",
            "numero_documento": "FT 2026/117", "atcud": "JFHF6T5J-117",
            "base_total": "100.00", "imposto_total": "23.00",
            "total_com_impostos": "123.00", "deducao_possivel": True,
            "reconcilia": True, "source": "qr", "sem_erros_detetados": True,
            "flags": [], "descricao": "Portatil",
            "garantia": garantia.compute(date(2026, 2, 14), "bem_movel_novo")}
    flagged = dict(good, numero_documento="FS 9", sem_erros_detetados=False,
                   deducao_possivel=False, descricao="Cafe", nif_adquirente=None,
                   flags=["SEM_NIF_DEDUCAO_PERDIDA"],
                   garantia=garantia.compute(date(2026, 2, 14), "servico"))
    estimated = dict(good, garantia=garantia.compute(
        date(2026, 2, 14), "bem_movel_novo", date_is_invoice_date=True))
    unanswered = dict(good, garantia=garantia.compute(date(2026, 2, 14), "bem_movel_usado"))
    sheets = build([good, flagged])
    nif_col = [k for k, _ in COLUMNS].index("nif_adquirente")
    ok_col = [k for k, _ in COLUMNS].index("sem_erros_detetados")

    failed = 0
    checks = [
        ("RECIBOS holds every record", len(sheets["RECIBOS"][1]) == 2),
        ("GARANTIAS excludes the service", len(sheets["GARANTIAS"][1]) == 1),
        ("REVISAO holds only flagged rows", len(sheets["REVISAO"][1]) == 1),
        ("flags are visible in a column", "SEM_NIF_DEDUCAO_PERDIDA" in
         str(sheets["REVISAO"][1][0])),
        ("column count is stable",
         all(len(r) == len(sheets["RECIBOS"][0]) for r in sheets["RECIBOS"][1])),
        ("a given NIF is shown, a missing NIF is not blank",
         sheets["RECIBOS"][1][0][nif_col] == "234567899" and
         sheets["RECIBOS"][1][1][nif_col] == "(nao fornecido)"),
        ("None never renders as 'None'",
         "None" not in str(sheets["RECIBOS"][1]) + str(sheets["GARANTIAS"][1])),
        ("estimated guarantee date is routed to REVISAO",
         len(build([estimated])["REVISAO"][1]) == 1 and
         ESTIMATED_DATE_FLAG in str(build([estimated])["REVISAO"][1][0]) and
         build([good])["REVISAO"][1] == []),
        # INTENT: code writes "Sem erros detetados: SIM" beside a warning; the check
        # expects NAO; fatura.validate() defines the field as `not flags`; intended
        # behaviour is that a flagged row never says SIM, per that definition.
        ("a row in REVISAO never says 'Sem erros detetados: SIM'",
         build([estimated])["REVISAO"][1][0][ok_col] == "NAO" and
         sheets["RECIBOS"][1][0][ok_col] == "SIM"),
        # INTENT: code leaves a used good with the 18-month question open out of
        # REVISAO; the check expects it there; capture art. 12.o n.o 3 makes the
        # date depend on the answer; intended behaviour is a review row, per the
        # REVISAO rule in this module's docstring.
        ("unanswered 18-month question is routed to REVISAO",
         AGREEMENT_FLAG in str(build([unanswered])["REVISAO"][1])),
    ]
    print("spreadsheet build")
    print("-" * 60)
    for n, ok in checks:
        failed += 0 if ok else 1
        print("%-4s %s" % ("PASS" if ok else "FAIL", n))

    # ---- hostile text: nothing read from a receipt may become a formula
    evil = dict(good, numero_documento="=1+1", atcud="=1+1",
                sem_erros_detetados=False, flags=["ATCUD_FORMATO_INVALIDO"])
    credit = dict(flagged, tipo_documento="NC", numero_documento="NC 3",
                  base_total="-10.16", imposto_total="-2.34",
                  total_com_impostos="-12.50", flags=["NOTA_DE_CREDITO"])
    odd = dict(flagged, numero_documento="+1+1", atcud="-1+1",
               tipo_documento="@SUM(1)")
    # INTENT: code passes a control character to openpyxl, which raises and loses
    # the workbook; the check expects U+FFFD in its place; no spec text covers it;
    # intended behaviour is that one bad receipt cannot stop the others.
    bell = dict(flagged, numero_documento="FS\x079")
    lead = dict(flagged, numero_documento="\t=2+2", atcud="\r=3+3")
    hostile = [good, evil, credit, odd, bell, lead]
    negatives = ("-10.16", "-2.34", "-12.50")

    print("\nformula injection (CSV path, openpyxl import blocked)")
    print("-" * 60)
    tmp = tempfile.mkdtemp()
    csv_paths = _write_csv_only(hostile, os.path.join(tmp, "recibos"))
    by_name = dict((os.path.basename(p), _read_csv(p)) for p in csv_paths)
    cells = dict((n, [c for row in rows[1:] for c in row])
                 for n, rows in by_name.items())
    every = [c for cs in cells.values() for c in cs]
    rec_rows = by_name.get("recibos.recibos.csv", [])
    csv_checks = [
        ("three CSV files, named after their sheets",
         sorted(by_name) == ["recibos.garantias.csv", "recibos.recibos.csv",
                             "recibos.revisao.csv"]),
        ("RECIBOS csv: header + one row per record, columns intact",
         len(rec_rows) == 1 + len(hostile) and
         rec_rows[:1] == [[h for _, h in COLUMNS]] and
         all(len(r) == len(COLUMNS) for r in rec_rows)),
        ("'=1+1' is text in RECIBOS, GARANTIAS and REVISAO",
         len(cells) == 3 and all(cs.count("'=1+1") == 2 for cs in cells.values())),
        ("'+', '-' and '@' prefixes are text too",
         "'+1+1" in every and "'-1+1" in every and "'@SUM(1)" in every),
        ("a leading tab or CR is text too",
         "'\t=2+2" in every and "'\r=3+3" in every),
        ("no cell starts with = + @ tab or CR",
         not [c for c in every if c[:1] and c[:1] in "=+@\t\r"]),
        ("a leading '-' survives only on a plain number",
         sorted(set(c for c in every if c[:1] == "-")) == sorted(negatives)),
        ("a control character is replaced, visibly",
         "FS" + chr(0xFFFD) + "9" in every and not [c for c in every if "\x07" in c]),
        ("-12.50 is exported unchanged",
         "-12.50" in cells.get("recibos.recibos.csv", []) and "'-12.50" not in every),
    ]
    for n, ok in csv_checks:
        failed += 0 if ok else 1
        print("%-4s %s" % ("PASS" if ok else "FAIL", n))

    print("\nformula injection (XLSX path)")
    print("-" * 60)
    try:
        import openpyxl  # noqa: F401 - only to learn whether the path can run
        have_xlsx = True
    except ImportError:
        have_xlsx = False
    xlsx_names = []
    if not have_xlsx:
        # Not a pass: the XLSX writer was not exercised on this interpreter.
        print("NOT RUN  XLSX checks - openpyxl is not installed here")
    else:
        xlsx_paths = write(hostile, os.path.join(tmp, "recibos"))
        xlsx_names = [os.path.basename(p) for p in xlsx_paths]
        sheet_xml, all_xml = "", ""
        with zipfile.ZipFile(xlsx_paths[0]) as z:
            for name in z.namelist():
                if not name.endswith(".xml"):
                    continue
                text = z.read(name).decode("utf-8")
                all_xml += text
                if name.startswith("xl/worksheets/"):
                    sheet_xml += text
        xlsx_checks = [
            ("one .xlsx with three worksheets",
             xlsx_names == ["recibos.xlsx"] and sheet_xml.count("<sheetData") == 3),
            ("no worksheet holds a formula element",
             "<f>" not in sheet_xml and "<f " not in sheet_xml and "<f/>" not in sheet_xml),
            ("'=1+1' and '-12.50' are stored as text",
             "=1+1" in all_xml and "-12.50" in all_xml),
        ]
        for n, ok in xlsx_checks:
            failed += 0 if ok else 1
            print("%-4s %s" % ("PASS" if ok else "FAIL", n))

    shutil.rmtree(tmp, ignore_errors=True)

    print("\ngenerated files are git-ignored (SECURITY.md)")
    print("-" * 60)
    patterns = _gitignore_patterns()
    produced = sorted(set(list(by_name) + xlsx_names + [
        "recibos.xlsx", "garantias.ics", "recibos.local.json",
        "talao.jpg", "talao.jpeg", "talao.png", "talao.heic",
        "IMG_0001.JPG", "IMG_0001.HEIC"]))
    tracked = ("at-examples.json", "qr-spec.json", "dl-84-2021.md",
               "planilha.py", "garantia.svg", "README.md")
    exposed = [n for n in produced if not _gitignored(n, patterns or [])]
    hidden = [n for n in tracked if _gitignored(n, patterns or [])]
    git_checks = [
        (".gitignore is present", patterns is not None, ""),
        ("every generated file name is git-ignored", not exposed,
         "NOT ignored: " + ", ".join(exposed) if exposed else
         "%d names" % len(produced)),
        ("no shipped file is caught by those patterns", not hidden,
         "WRONGLY ignored: " + ", ".join(hidden) if hidden else ""),
    ]
    for n, ok, detail in git_checks:
        failed += 0 if ok else 1
        print("%-4s %s%s" % ("PASS" if ok else "FAIL", n,
                             "  - " + detail if detail else ""))
    print("-" * 60)
    print("SELFTEST: %s" % ("PASS" if not failed else "FAIL (%d)" % failed))
    return 1 if failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Write validated invoices to a sheet.")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(_selftest())
    ap.print_help()
    sys.exit(2)
