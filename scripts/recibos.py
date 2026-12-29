#!/usr/bin/env python3
"""End to end: QR payload text -> validated record -> sheets, calendar, JSON.

The one command that runs the whole pipeline. Offline, stdlib only.

    fatura.process()    decode + validate each payload
    garantia.compute()  guarantee dates, ONLY for the kind a human named
    planilha.write()    RECIBOS / GARANTIAS / REVISAO (.xlsx, or .csv without openpyxl)
    garantia.to_ical()  garantias.ics, when at least one guarantee date exists
    recibos.local.json  every validated record, flags included (JSON sidecar)

It takes the QR TEXT (any QR reader gives it), never a photo; it does not guess
what was bought (see garantia.py); and it writes no guarantee row before the
prerequisites are acknowledged. Input is UTF-8, one payload per line; blank
lines and lines starting with # are skipped.

Exit codes: 0 written; 1 at least one payload was refused (the others are still
written); 2 usage or file error, no new result (with --overwrite the earlier files
are put back; if that fails too, the message says which file is which); 3
prerequisites not acknowledged, nothing written.

A folder or a link that has the name of an output is refused (exit 2), never moved or
deleted, with or without --overwrite. If an interrupted run left the earlier files in
<out>/.recibos-tmp-*/antigos, the next run says where they are and leaves them there.

Usage (all options: --help, or "Running it" in SKILL.md):
    python recibos.py --year 2026 --payload-file talao.txt --out saida
    python recibos.py --prerequisites
    python recibos.py --selftest
"""

import argparse
import io
import json
import os
import shutil
import stat
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fatura      # noqa: E402 - siblings, importable only after the line above
import garantia    # noqa: E402
import planilha    # noqa: E402

BASE = "recibos"                    # recibos.xlsx / recibos.<sheet>.csv
ICS_NAME = "garantias.ics"
JSON_NAME = "recibos.local.json"    # *.local.json is git-ignored
GENERATED = (BASE + ".xlsx", BASE + ".recibos.csv", BASE + ".garantias.csv",
             BASE + ".revisao.csv", ICS_NAME, JSON_NAME)
STAGE_PREFIX = ".recibos-tmp-"      # <out>/.recibos-tmp-xxxxxxxx/{novos,antigos}

EXIT_OK, EXIT_REFUSED, EXIT_USAGE, EXIT_NOT_ACKNOWLEDGED = 0, 1, 2, 3

AVISO = ("Nao e aconselhamento fiscal nem juridico. Isto e uma leitura automatica "
         "de um documento, nao um parecer. Confirme os valores com um contabilista "
         "certificado (OCC) antes de entregar seja o que for, e confirme os prazos "
         "de garantia com o vendedor ou a DECO antes de reclamar. Apenas a "
         "Autoridade Tributaria (portaldasfinancas.gov.pt) e o Diario da Republica "
         "sao autoritativos. Ferramentas gratuitas: https://mowei.pt")


def _say(stream, text=""):
    """print(), but a console that cannot encode a character (cp1252 and a
    payload with stray Unicode) gets an escaped line instead of a traceback."""
    try:
        stream.write(text + "\n")
    except UnicodeEncodeError:
        stream.write(text.encode("ascii", "backslashreplace").decode("ascii") + "\n")


def _parser():
    ap = argparse.ArgumentParser(
        description="QR payload text -> validated sheets, guarantee calendar and "
                    "JSON. Offline. Does NOT decode a photo: give it the QR TEXT.")
    ap.add_argument("--selftest", action="store_true",
                    help="run the end-to-end self-test in a temporary folder")
    ap.add_argument("--prerequisites", action="store_true",
                    help="print the seven prerequisites of a guarantee claim and exit")
    ap.add_argument("--payload",
                    help="one QR payload as text (it lands in the shell history: "
                         "prefer --payload-file)")
    ap.add_argument("--payload-file", metavar="PATH",
                    help="text file with one payload per line; - reads standard input")
    ap.add_argument("--year", type=int, help="tax year the receipts belong to")
    ap.add_argument("--kind", default="por_classificar", choices=list(garantia.KINDS),
                    help="what was bought - a human says, the QR does not "
                         "(default: por_classificar, which gives no guarantee date)")
    ap.add_argument("--delivery", metavar="YYYY-MM-DD",
                    help="delivery date; without it the invoice date is used and "
                         "every date is marked as ESTIMATED")
    ap.add_argument("--description", help="what the purchase was, for the sheet "
                                          "and the calendar")
    ap.add_argument("--used-agreement", choices=("yes", "no"),
                    help="bem_movel_usado only: was there an agreement cutting the "
                         "guarantee to 18 months? Unanswered = the question is shown")
    ap.add_argument("--ack-prerequisites", action="store_true",
                    help="the user has read and accepts the seven prerequisites; "
                         "required before any guarantee row is written")
    ap.add_argument("--out", metavar="DIR", help="folder the files are written to")
    ap.add_argument("--overwrite", action="store_true",
                    help="replace the files of an earlier run in --out. An existing "
                         "garantias.ics there is replaced, or removed when the run "
                         "has no calendar to write, even if you made it yourself")
    return ap


def _print_prerequisites(stream):
    _say(stream, "Pre-requisitos de uma reclamacao de garantia (DL 84/2021):")
    for i, p in enumerate(garantia.PREREQUISITOS, 1):
        _say(stream, "%d. %s" % (i, p))


def _read_payloads(a, stdin):
    """-> [(line number in the source, payload)], or None when unreadable."""
    try:
        if a.payload is not None:
            text = a.payload
        else:
            if a.payload_file == "-":
                # Bytes: the console encoding (cp1252 on Windows) is not UTF-8.
                raw = getattr(stdin, "buffer", stdin).read()
            else:
                with open(a.payload_file, "rb") as fh:
                    raw = fh.read()
            text = raw if isinstance(raw, str) else raw.decode(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    return [(n, ln.strip()) for n, ln in enumerate(text.splitlines(), 1)
            if ln.strip() and not ln.strip().startswith("#")]


def _guarantee(rec, a, delivery):
    """(guarantee dict or None, reason there is none)."""
    if not rec.get("e_compra") or rec.get("sinal", 0) <= 0:
        return None, "nao e uma compra (tipo %s)" % (rec.get("tipo_documento") or "?")
    if fatura.F.VOID in rec["flags"]:
        return None, "documento anulado"
    if delivery is not None:
        ref, estimated = delivery, False
    elif rec.get("data"):
        ref, estimated = date.fromisoformat(rec["data"]), True
    else:
        return None, "sem data legivel no QR e sem --delivery"
    agreed = {"yes": True, "no": False}.get(a.used_agreement)   # None = not answered
    try:
        g = garantia.compute(ref, a.kind, reduced_agreed=agreed,
                             date_is_invoice_date=estimated)
    except ValueError:              # the end would fall after the year 9999
        return None, "data fora do intervalo suportado (%s)" % ref.isoformat()
    if delivery is not None and rec.get("data") and delivery.isoformat() < rec["data"]:
        g["avisos"].append("A data de entrega indicada (%s) e ANTERIOR a data da "
                           "fatura (%s). Confirme-a." % (delivery.isoformat(), rec["data"]))
    return g, ""


def _summary(out, i, rec):
    yn = {True: "SIM", False: "NAO", None: "?"}
    _say(out, "[%d] %s %s  %s  total %s  dedutivel: %s  reconcilia: %s" % (
        i, rec.get("tipo_documento") or "?", rec.get("numero_documento") or "?",
        rec.get("data") or "(sem data)", rec.get("total_com_impostos") or "?",
        yn[bool(rec.get("deducao_possivel"))], yn[rec.get("reconcilia")]))
    _say(out, "    avisos: %s" % (" | ".join(planilha.row_flags(rec)) or "(nenhum detetado)"))
    g = rec.get("garantia")
    if not g:
        _say(out, "    garantia: nenhuma - %s" % rec.get("garantia_motivo", ""))
        return
    if not g.get("garantia_termina"):
        _say(out, "    garantia: sem datas (%s) - %s"
             % (g["tipo_label"], " ".join(g["avisos"])))
        return
    _say(out, "    garantia: %s  presuncao ate %s  fim %s%s" % (
        g["tipo_label"], g.get("presuncao_termina") or "todo o prazo",
        g["garantia_termina"],
        "  [DATA ESTIMADA: contada da data da fatura, nao da entrega]"
        if g.get("data_e_estimada") else ""))
    if g.get("garantia_termina_outros"):
        _say(out, "    imovel: defeitos nao estruturais ate %s; estruturais ate %s"
             % (g["garantia_termina_outros"], g["garantia_termina"]))
    for aviso in g["avisos"]:
        _say(out, "    - " + aviso)


def _outputs_in(out):
    """-> (output names that are files in `out`, output names that are not files).

    lstat, not stat: a link is refused whatever it points to.
    """
    regular, other = [], []
    for n in GENERATED:
        try:
            mode = os.lstat(os.path.join(out, n)).st_mode
        except (OSError, ValueError):           # not there
            continue
        (regular if stat.S_ISREG(mode) else other).append(n)
    return regular, other


def _leftovers(out):
    """-> [(full path of an `antigos` folder, file names)] of interrupted runs."""
    found = []
    try:
        stages = sorted(n for n in os.listdir(out) if n.startswith(STAGE_PREFIX))
    except (OSError, ValueError):               # no output folder yet
        return found
    for n in stages:
        old = os.path.abspath(os.path.join(out, n, "antigos"))
        try:
            names = sorted(os.listdir(old))
        except OSError:
            continue
        if names:
            found.append((old, names))
    return found


def _produce(folder, records, sidecar):
    """Write every output into `folder`. -> (file names, calendar events)."""
    names = [os.path.basename(p)
             for p in planilha.write(records, os.path.join(folder, BASE))]
    ics, events = garantia.to_ical(records)
    if events:
        # newline="" keeps the CRLF line ends RFC 5545 requires.
        with open(os.path.join(folder, ICS_NAME), "w", encoding="utf-8", newline="") as fh:
            fh.write(ics)
        names.append(ICS_NAME)
    names.append(JSON_NAME)
    sidecar["ficheiros"] = names
    with open(os.path.join(folder, JSON_NAME), "w", encoding="utf-8") as fh:
        json.dump(sidecar, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return names, events


def _restore(out, new, old, names, existing):
    """Undo a half-done move, judging by what is on disk. -> names not undone."""
    stuck = []
    for n in existing + [n for n in names if n not in existing]:
        try:
            if os.path.lexists(os.path.join(old, n)):
                os.replace(os.path.join(old, n), os.path.join(out, n))
            elif n not in existing and not os.path.lexists(os.path.join(new, n)):
                os.remove(os.path.join(out, n))
        except OSError:
            stuck.append(n)
    return stuck


def _save(out, existing, records, sidecar, err):
    """Write to a temporary folder inside `out`, then move into place.

    -> (names, events, message); names is None when it failed. The `existing`
    files are moved aside first, put back on any error, and deleted only once
    every new file is in place. The message never claims more than is true.
    `err` is used only for a Ctrl-C, which leaves here without a return value.
    """
    stage = problem = None
    names, events, stuck, kept, done = [], 0, [], [], False
    # Not tempfile.mkdtemp(): on Windows its owner-only access would stay on the files.
    path = os.path.join(out, STAGE_PREFIX + os.urandom(4).hex())
    new, old = os.path.join(path, "novos"), os.path.join(path, "antigos")
    try:
        os.makedirs(out, exist_ok=True)
        os.mkdir(path)
        stage = path
        os.mkdir(new)
        os.mkdir(old)
        names, events = _produce(new, records, sidecar)
        try:
            for n in existing:
                os.replace(os.path.join(out, n), os.path.join(old, n))
            for n in names:
                os.replace(os.path.join(new, n), os.path.join(out, n))
            done = True
        except BaseException:                   # Ctrl-C must not lose files either
            stuck = _restore(out, new, old, names, existing)
            raise
    except Exception as exc:                    # disk full, a sheet open in Excel...
        problem = str(exc) or type(exc).__name__
    finally:
        if stage:
            if not done:
                kept = [n for n in existing if os.path.lexists(os.path.join(old, n))]
            shutil.rmtree(new if kept else stage, ignore_errors=True)
            if problem is None and (kept or stuck):     # a Ctrl-C on its way out
                text = "INTERROMPIDO: a reposicao dos ficheiros anteriores falhou."
                if kept:
                    text += " Copias antigas de %s guardadas em %s." % (
                        ", ".join(kept), os.path.abspath(old))
                extra = [n for n in stuck if n not in kept]
                if extra:
                    text += " Ficheiros NOVOS que ficaram em %s: %s." % (
                        out, ", ".join(extra))
                _say(err, text)

    left = ""
    if stage and not kept and os.path.lexists(stage):
        left = (" AVISO: a pasta temporaria %s nao foi apagada e pode conter copias "
                "de recibos. Apague-a." % stage)
    if done:
        return names, events, left.strip()
    text = "ERRO: nao foi possivel escrever em %s: %s." % (out, problem)
    if stuck:
        def listed(group):
            return ", ".join(group) or "nenhum"
        there = [n for n in stuck if os.path.lexists(os.path.join(out, n))]
        text += (" A reposicao tambem falhou. Em %s: ficheiros NOVOS: %s; ficheiros "
                 "ANTIGOS: %s; em falta: %s." % (
                     out, listed(there), listed([n for n in existing if n not in stuck]),
                     listed([n for n in stuck if n not in there])))
        if kept:
            text += " Copias antigas de %s guardadas em %s." % (listed(kept), old)
    elif existing:
        text += " Os ficheiros anteriores ficaram como estavam e nenhum novo ficou la."
    else:
        text += " Nenhum resultado ficou la." if left else " Nada foi escrito."
    return None, 0, text + left


def main(argv=None, stdin=None, out=None, err=None):
    stdin = sys.stdin if stdin is None else stdin
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    ap = _parser()
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if a.prerequisites:
        _print_prerequisites(out)
        return EXIT_OK

    # ---- usage, before anything is read or written
    if (a.payload is None) == (a.payload_file is None):
        _say(err, "ERRO: indique --payload OU --payload-file (um, nao os dois).")
        return EXIT_USAGE
    if a.year is None or not a.out:
        _say(err, "ERRO: --year e --out sao obrigatorios.")
        return EXIT_USAGE
    delivery = None
    if a.delivery:
        try:
            delivery = date.fromisoformat(a.delivery)
        except ValueError:
            _say(err, "ERRO: --delivery tem de ser AAAA-MM-DD, recebido %r." % a.delivery)
            return EXIT_USAGE
    if a.used_agreement and a.kind != "bem_movel_usado":
        _say(err, "ERRO: --used-agreement so se aplica a --kind bem_movel_usado.")
        return EXIT_USAGE

    for old, names in _leftovers(a.out):
        _say(err, "AVISO: uma execucao anterior deixou ficheiros antigos "
                  "(%s) em %s. Essa pasta nao e apagada: copie-os de la se precisar deles."
             % (", ".join(names), old))

    # ---- no guarantee row before the prerequisites are acknowledged
    dated_kind = not garantia.KINDS[a.kind].get("unsupported")
    if dated_kind and not a.ack_prerequisites:
        _print_prerequisites(err)
        _say(err, "")
        _say(err, "NADA FOI ESCRITO. --kind %s produz datas de garantia, e nenhuma e "
                  "escrita sem os pre-requisitos acima terem sido lidos e aceites "
                  "pelo utilizador. Repita com --ack-prerequisites." % a.kind)
        return EXIT_NOT_ACKNOWLEDGED

    # Only a file may be moved aside: the temporary folder is deleted with its contents.
    existing, blocked = _outputs_in(a.out)
    if blocked:
        _say(err, "ERRO: em %s, %s: nao e um ficheiro normal (e uma pasta ou uma "
                  "ligacao) e tem o nome de um resultado. Nada foi escrito nem movido. "
                  "Mude-lhe o nome ou use outra pasta." % (a.out, ", ".join(blocked)))
        return EXIT_USAGE
    if existing and not a.overwrite:
        _say(err, "ERRO: %s ja contem %s. Nada foi escrito. Use outra pasta, ou "
                  "--overwrite para substituir." % (a.out, ", ".join(existing)))
        return EXIT_USAGE

    payloads = _read_payloads(a, stdin)
    if payloads is None:
        _say(err, "ERRO: nao foi possivel ler %s (tem de existir e ser texto UTF-8)."
             % ("a entrada padrao" if a.payload_file == "-" else a.payload_file))
        return EXIT_USAGE
    if not payloads:
        _say(err, "ERRO: nenhum payload recebido.")
        return EXIT_USAGE

    # ---- validate
    records, refused, seen = [], [], {}
    for line, payload in payloads:
        rec, reason = fatura.process(payload, a.year)
        if rec is None:
            refused.append({"linha": line, "motivo": reason})
            _say(err, "RECUSADO (linha %d): %s" % (line, reason))
            continue
        # The same document twice in one run would be counted twice. Flag only.
        doc = (rec.get("nif_emitente"), rec.get("numero_documento"))
        if all(doc) and seen.setdefault(doc, line) != line:
            rec["flags"].append("%s:linha %d" % (fatura.F.REPEATED, seen[doc]))
            rec["sem_erros_detetados"] = False
        if a.description:
            rec["descricao"] = a.description
        rec["garantia"], rec["garantia_motivo"] = _guarantee(rec, a, delivery)
        if planilha.row_flags(rec):             # the sheet says NAO: so does the JSON
            rec["sem_erros_detetados"] = False
        records.append(rec)

    if not records:
        _say(err, "Nenhum registo valido: nada foi escrito.")
        return EXIT_REFUSED

    # ---- write
    sidecar = {
        "schema": "recibosegarantia.sidecar/1",
        "gerado_em": date.today().isoformat(),
        "tax_year": a.year,
        "tipo": a.kind,
        "prerequisitos_reconhecidos": bool(a.ack_prerequisites) if dated_kind else None,
        "prerequisitos": list(garantia.PREREQUISITOS) if dated_kind else [],
        "registos": records,
        "recusados": refused,
        "ficheiros": [],                        # filled in by _produce()
        "aviso": AVISO,
    }
    names, events, message = _save(a.out, existing, records, sidecar, err)
    if message:
        _say(err, message)
    if names is None:
        return EXIT_USAGE

    # ---- report
    for i, rec in enumerate(records, 1):
        _summary(out, i, rec)
    _say(out, "")
    _say(out, "%d registo(s), %d recusado(s), %d com avisos, %d evento(s) de calendario."
         % (len(records), len(refused), sum(1 for r in records if planilha.row_flags(r)),
            events))
    if not events:
        _say(out, "Sem datas de garantia: %s nao foi escrito." % ICS_NAME)
    for name in names:
        _say(out, "escrito: %s" % os.path.join(a.out, name))
    _say(out, "")
    _say(out, AVISO)
    return EXIT_REFUSED if refused else EXIT_OK


def _selftest():
    import tempfile
    with open(os.path.join(fatura.ASSETS, "at-examples.json"), encoding="utf-8") as fh:
        cases = json.load(fh)["cases"]
    coffee = cases[1]["payload"]                    # AT example 2, no buyer NIF
    personal = coffee.replace("B:999999990", "B:234567899")
    business = coffee.replace("B:999999990", "B:501442600")
    proforma = cases[2]["payload"]                  # AT example 3, not a purchase
    tmp = tempfile.mkdtemp()

    class Interrupted(KeyboardInterrupt):
        """A Ctrl-C the test raises itself; a real one still stops the self-test."""

    def run(*argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        try:
            stdin = kw.get("stdin", "")
            # bytes = a Windows console: cp1252 text over the raw bytes
            stdin = (io.TextIOWrapper(io.BytesIO(stdin), encoding="cp1252")
                     if isinstance(stdin, bytes) else io.StringIO(stdin))
            rc = main(list(argv), stdin=stdin, out=out, err=err)
        except Interrupted:
            rc = "Ctrl-C"
        except Exception as exc:        # a crash is a FAIL line, not a traceback
            rc = repr(exc)
        return rc, out.getvalue(), err.getvalue()

    def folder(name):
        return os.path.join(tmp, name)

    def sidecar(name):
        with open(os.path.join(folder(name), JSON_NAME), encoding="utf-8") as fh:
            return json.load(fh)

    def ics(name):
        with open(os.path.join(folder(name), ICS_NAME), encoding="utf-8",
                  newline="") as fh:
            return fh.read().replace("\r\n ", "")

    def files(name):
        return sorted(os.listdir(folder(name))) if os.path.isdir(folder(name)) else []

    def has_sheets(name):
        got = files(name)
        return (BASE + ".xlsx" in got) != all(
            BASE + s in got for s in (".recibos.csv", ".garantias.csv", ".revisao.csv"))

    def tree(name):
        """Everything under a folder: relative path -> bytes, None for a folder."""
        got = {}
        for base, dirs, names in os.walk(folder(name)):
            for n in dirs:
                got[os.path.relpath(os.path.join(base, n), folder(name))] = None
            for n in names:
                with open(os.path.join(base, n), "rb") as fh:
                    got[os.path.relpath(os.path.join(base, n), folder(name))] = fh.read()
        return got

    checks, skipped = [], []
    try:
        # 1. default kind: sheets + JSON, and no guarantee anywhere
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("a"))
        a = sidecar("a") if rc == 0 else {}
        reg = (a.get("registos") or [{}])[0]
        checks.append(("payload -> sheets + JSON sidecar, exit 0",
                       rc == 0 and has_sheets("a") and JSON_NAME in files("a")
                       and reg.get("numero_documento") == "FS CDVF/12345"
                       and reg.get("total_com_impostos") == "0.80"
                       and reg.get("deducao_possivel") is True and reg.get("flags") == []))
        checks.append(("default kind is por_classificar: no date, no .ics",
                       rc == 0 and a.get("tipo") == "por_classificar"
                       and (reg.get("garantia") or {}).get("garantia_termina") is None
                       and ICS_NAME not in files("a")
                       and a.get("prerequisitos_reconhecidos") is None))
        checks.append(("the not-advice notice closes the output and the sidecar",
                       out.rstrip().endswith(AVISO) and "OCC" in AVISO
                       and "mowei.pt" in AVISO and a.get("aviso") == AVISO))

        # 2. a dated kind without the acknowledgement writes NOTHING
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("b"),
                           "--kind", "bem_movel_novo")
        checks.append(("guarantee kind without --ack-prerequisites: exit 3, nothing written",
                       rc == EXIT_NOT_ACKNOWLEDGED and files("b") == []
                       and all(p in err for p in garantia.PREREQUISITOS)))

        # 3. acknowledged, no delivery date: dates are ESTIMATED and say so
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("c"),
                           "--kind", "bem_movel_novo", "--ack-prerequisites",
                           "--description", "Portatil")
        c = sidecar("c") if rc == 0 else {}
        g = ((c.get("registos") or [{}])[0].get("garantia")) or {}
        cal = ics("c") if ICS_NAME in files("c") else ""
        checks.append(("acknowledged: guarantee row, both dates, acknowledgement recorded",
                       rc == 0 and g.get("presuncao_termina") == "2021-08-12"
                       and g.get("garantia_termina") == "2022-08-12"
                       and c.get("prerequisitos_reconhecidos") is True
                       and len(c.get("prerequisitos", [])) == 7))
        checks.append(("no --delivery: the date is marked estimated, everywhere",
                       g.get("data_e_estimada") is True and "DATA ESTIMADA" in out
                       and "avisos: " + planilha.ESTIMATED_DATE_FLAG in out
                       and " 1 com avisos" in out
                       and cal.count("BEGIN:VEVENT") == 2
                       and cal.count("(DATA ESTIMADA) - Portatil") >= 2))

        # 4. with the delivery date nothing is estimated
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("d"),
                           "--kind", "bem_movel_novo", "--ack-prerequisites",
                           "--delivery", "2019-09-01")
        d = sidecar("d") if rc == 0 else {}
        g = ((d.get("registos") or [{}])[0].get("garantia")) or {}
        cal = ics("d") if ICS_NAME in files("d") else "DATA ESTIMADA"
        checks.append(("--delivery: dates count from delivery, not estimated",
                       rc == 0 and g.get("garantia_termina") == "2022-09-01"
                       and g.get("data_e_estimada") is False
                       and "DATA ESTIMADA" not in cal and "DATA ESTIMADA" not in out))

        # 5. standard input, and a business invoice among the payloads
        # INTENT: code reports "linha 1" for the file's line 2 (comments were not
        # counted); the check expects 2; no spec covers it; intended behaviour is
        # the source line, per the field's own name (`linha`).
        rc, out, err = run("--year", "2019", "--payload-file", "-", "--out", folder("e"),
                           stdin="# comentario\n" + business + "\n\n" + personal + "\n")
        e = sidecar("e") if JSON_NAME in files("e") else {}
        checks.append(("stdin: business invoice refused (exit 1), the other one written",
                       rc == EXIT_REFUSED and len(e.get("registos", [])) == 1
                       and [r.get("linha") for r in e.get("recusados", [])] == [2]
                       and "RECUSADO (linha 2)" in err))

        # 6. a file with several payloads
        src = os.path.join(tmp, "payloads.txt")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(personal + "\n" + coffee + "\n")
        rc, out, err = run("--year", "2019", "--payload-file", src, "--out", folder("f"))
        f = sidecar("f") if rc == 0 else {}
        checks.append(("--payload-file: one record per line",
                       rc == 0 and len(f.get("registos", [])) == 2
                       and f["registos"][1].get("deducao_possivel") is False))

        # 7. an earlier run is never overwritten by accident
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("a"))
        rc2, out2, err2 = run("--year", "2019", "--payload", personal, "--out",
                              folder("a"), "--overwrite")
        checks.append(("existing output: exit 2 without --overwrite, replaced with it",
                       rc == EXIT_USAGE and "--overwrite" in err and rc2 == 0))

        # 8. a pro-forma is not a purchase: no guarantee whatever --kind says
        rc, out, err = run("--year", "2019", "--payload", proforma, "--out", folder("g"),
                           "--kind", "bem_movel_novo", "--ack-prerequisites")
        gg = sidecar("g") if rc == 0 else {}
        checks.append(("pro-forma gets no guarantee row and no .ics",
                       rc == 0 and len(gg.get("registos", [])) == 1
                       and gg["registos"][0].get("garantia") is None
                       and ICS_NAME not in files("g")))

        # 9. used good: the agreement question is asked, then honoured
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("h"),
                           "--kind", "bem_movel_usado", "--ack-prerequisites")
        rc2, out2, err2 = run("--year", "2019", "--payload", personal, "--out",
                              folder("i"), "--kind", "bem_movel_usado",
                              "--ack-prerequisites", "--used-agreement", "yes")
        i = sidecar("i") if rc2 == 0 else {}
        g = ((i.get("registos") or [{}])[0].get("garantia")) or {}
        checks.append(("used good: question shown when unanswered, 18 months when agreed",
                       rc == 0 and "POR CONFIRMAR" in out and rc2 == 0
                       and "POR CONFIRMAR" not in out2
                       and g.get("garantia_termina") == "2021-02-12"))

        # 10. usage errors write nothing
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("j"),
                           "--delivery", "12/08/2019")
        rc2, out2, err2 = run("--payload", personal, "--out", folder("j"))
        rc3, out3, err3 = run("--year", "2019", "--out", folder("j"))
        checks.append(("bad --delivery, missing --year, missing payload: exit 2, nothing written",
                       (rc, rc2, rc3) == (EXIT_USAGE,) * 3 and files("j") == []))

        # 11. unusable files. INTENT: code ends in a traceback on a UTF-16 file
        # (PowerShell 5.1 `>` writes one) and on an --out that is a file; the checks
        # expect exit 2 and nothing written; no spec covers it; intended behaviour
        # is that, per the exit codes in this module's docstring.
        utf16 = os.path.join(tmp, "utf16.txt")
        with open(utf16, "wb") as fh:
            fh.write(personal.encode("utf-16"))
        rc, out, err = run("--year", "2019", "--payload-file", utf16, "--out", folder("k"))
        checks.append(("payload file that is not UTF-8: exit 2, nothing written",
                       rc == EXIT_USAGE and "UTF-8" in err and files("k") == []))
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", src)
        checks.append(("--out is an existing file: exit 2, not a traceback",
                       rc == EXIT_USAGE and "Nada foi escrito" in err))

        # 12. INTENT: code crashes on a QR date of 9999-12-31 and loses the whole
        # run; the check expects that record without a guarantee and the other one
        # written; no spec covers it; intended behaviour is that one bad receipt
        # cannot stop the others, per exit code 1 in this module's docstring.
        rc, out, err = run("--year", "2019", "--payload-file", "-", "--out", folder("l"),
                           "--kind", "bem_movel_novo", "--ack-prerequisites",
                           stdin=personal.replace("F:20190812", "F:99991231") + "\n"
                                 + personal + "\n")
        regs = sidecar("l").get("registos", []) if rc == 0 else []
        checks.append(("a year-9999 receipt gets no guarantee and stops nothing",
                       len(regs) == 2 and regs[0].get("garantia") is None
                       and (regs[1].get("garantia") or {}).get("garantia_termina")
                       == "2022-08-12"))

        # 13. INTENT: code writes one document twice with no flag; the check expects
        # one on the second copy only; qr-spec.json field G says "Identificacao unica
        # do documento"; intended behaviour is to flag it, per that field.
        rc, out, err = run("--year", "2019", "--payload-file", "-", "--out", folder("m"),
                           stdin=personal + "\n" + personal + "\n")
        regs = sidecar("m").get("registos", []) if rc == 0 else []
        checks.append(("the same document twice in one run is flagged, second copy only",
                       [r.get("flags") for r in regs]
                       == [[], [fatura.F.REPEATED + ":linha 1"]]
                       and [r.get("deducao_possivel") for r in regs] == [True, True]))

        # 14. INTENT: code deletes the old files, then writes; the checks expect a
        # failed write to leave them byte-identical; no spec covers it; intended
        # behaviour is that the old set survives every failure: a failed write must
        # not destroy the user's earlier files.
        def snapshot(name):
            got = {}
            for n in files(name):
                p = os.path.join(folder(name), n)
                if os.path.isdir(p):
                    got[n] = "folder"
                else:
                    with open(p, "rb") as fh:
                        got[n] = fh.read()
            return got

        dated = ("--kind", "bem_movel_novo", "--ack-prerequisites")
        run("--year", "2019", "--payload", personal, "--out", folder("o"), *dated)
        before = snapshot("o")
        again = ("--year", "2019", "--payload", coffee, "--out", folder("o"),
                 "--overwrite", "--description", "Radio") + dated
        real_write, real_replace = planilha.write, os.replace

        def full_disk(records, path_base):
            real_write(records, path_base)
            raise OSError(28, "No space left on device")

        planilha.write = full_disk
        try:
            rc, out, err = run(*again)
            rc2, out2, err2 = run("--year", "2019", "--payload", personal,
                                  "--out", folder("p"))
        finally:
            planilha.write = real_write
        checks.append(("--overwrite, the save fails: old files byte-identical, no temporaries",
                       rc == EXIT_USAGE and ICS_NAME in before and JSON_NAME in before
                       and snapshot("o") == before
                       and "ficheiros anteriores ficaram como estavam" in err))
        checks.append(("first run, the save fails: exit 2, nothing written",
                       rc2 == EXIT_USAGE and files("p") == []
                       and "Nada foi escrito" in err2))

        def denied(locked, argv=again):
            """Run again with os.replace refusing the moves locked(src, dst) names."""
            def replace(src, dst):
                if locked(src, dst):
                    raise PermissionError(13, "file in use", src)
                return real_replace(src, dst)
            os.replace = replace
            try:
                return run(*argv)
            finally:
                os.replace = real_replace

        def side(path):
            return os.path.basename(os.path.dirname(path))

        ics_path = os.path.join(folder("o"), ICS_NAME)
        json_path = os.path.join(folder("o"), JSON_NAME)
        for label, locked in (
                ("cannot be moved aside", lambda src, dst: src == ics_path),
                ("cannot be replaced",
                 lambda src, dst: dst == ics_path and side(src) == "novos")):
            rc, out, err = denied(locked)
            checks.append(("--overwrite, one file %s: old files byte-identical, "
                           "no temporaries" % label,
                           rc == EXIT_USAGE and snapshot("o") == before
                           and "ficheiros anteriores ficaram como estavam" in err))

        def ctrl_c(src, dst):
            """The user presses Ctrl-C as the new JSON, the last file, goes in."""
            if dst == json_path and side(src) == "novos":
                raise Interrupted()
            return False

        rc, out, err = denied(ctrl_c)
        checks.append(("Ctrl-C during --overwrite: old files byte-identical, no "
                       "temporaries, the interrupt goes through",
                       rc == "Ctrl-C" and snapshot("o") == before and err == ""))

        # An earlier set without a calendar, a new one with it, and the JSON blocked.
        run("--year", "2019", "--payload", personal, "--out", folder("ab"))
        earlier = snapshot("ab")
        rc, out, err = denied(
            lambda src, dst: os.path.basename(dst) == JSON_NAME and side(src) == "novos",
            ("--year", "2019", "--payload", personal, "--out", folder("ab"),
             "--overwrite") + dated)
        checks.append(("--overwrite fails: a new file with no earlier version is removed",
                       rc == EXIT_USAGE and JSON_NAME in earlier
                       and ICS_NAME not in earlier and snapshot("ab") == earlier
                       and "nenhum novo ficou la" in err))

        # The new JSON cannot go in AND the old calendar cannot come back.
        rc, out, err = denied(lambda src, dst: (dst == json_path and side(src) == "novos")
                              or (dst == ics_path and side(src) == "antigos"))
        after = snapshot("o")
        stages = [n for n in after if n not in before]
        old = os.path.join(folder("o"), (stages or ["?"])[0], "antigos")
        kept = {}
        if os.path.isdir(old):
            for n in os.listdir(old):
                with open(os.path.join(old, n), "rb") as fh:
                    kept[n] = fh.read()
        checks.append(("the restore fails too: the message says what is new, old and where",
                       rc == EXIT_USAGE and len(stages) == 1
                       and kept == {ICS_NAME: before.get(ICS_NAME)}
                       and [n for n in before if after.get(n) != before[n]] == [ICS_NAME]
                       and "ficheiros NOVOS: %s;" % ICS_NAME in err and old in err
                       and "Nada foi escrito" not in err and "como estavam" not in err))

        def fresh():
            """Put a first, complete run back in folder o. -> its snapshot."""
            shutil.rmtree(folder("o"))
            run("--year", "2019", "--payload", personal, "--out", folder("o"), *dated)
            return snapshot("o")

        # As above, and the old JSON cannot come back either: one file is new, one is
        # missing, the sheets are the old ones. The message must sort them that way.
        before = fresh()
        rc, out, err = denied(lambda src, dst: (dst == json_path and side(src) == "novos")
                              or (dst in (ics_path, json_path) and side(src) == "antigos"))
        after = snapshot("o")
        sheets = [n for n in GENERATED if n in before and n not in (ICS_NAME, JSON_NAME)]
        checks.append(("the restore fails too: new, old and missing files listed correctly",
                       rc == EXIT_USAGE and sheets != [] and JSON_NAME not in after
                       and after.get(ICS_NAME) not in (None, before.get(ICS_NAME))
                       and all(after.get(n) == before[n] for n in sheets)
                       and "ficheiros NOVOS: %s; ficheiros ANTIGOS: %s; em falta: %s." % (
                           ICS_NAME, ", ".join(sheets), JSON_NAME) in err
                       and "Copias antigas de %s, %s guardadas em" % (
                           ICS_NAME, JSON_NAME) in err))

        # INTENT: code lets a Ctrl-C through in silence when the old calendar cannot
        # come back; the check expects the full path of the old copy first; no spec
        # covers it; intended behaviour is that no old file is left somewhere the user
        # was not told about.
        before = fresh()
        rc, out, err = denied(lambda src, dst: ctrl_c(src, dst)
                              or (dst == ics_path and side(src) == "antigos"))
        stages = [n for n in files("o") if n not in before]
        stage = (stages or ["?"])[0]
        checks.append(("Ctrl-C and the restore fails: the message says where the old file is",
                       rc == "Ctrl-C" and len(stages) == 1
                       and tree(os.path.join("o", stage)) == {
                           "antigos": None,
                           os.path.join("antigos", ICS_NAME): before.get(ICS_NAME)}
                       and "Copias antigas de %s guardadas em %s." % (
                           ICS_NAME, os.path.join(folder("o"), stage, "antigos")) in err))

        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("c"),
                           "--overwrite")
        checks.append(("--overwrite removes an old file the new run does not produce",
                       rc == 0 and has_sheets("c") and ICS_NAME not in files("c")
                       and set(files("c")) <= set(GENERATED)))

        # 15. INTENT: code decodes standard input with the console encoding; the
        # check expects the result of reading the same bytes by path; this module's
        # docstring says "Input is UTF-8"; intended behaviour is that, per it.
        data = b"\xef\xbb\xbf" + personal.replace(
            "G:FS CDVF/12345", "G:Café 1").encode("utf-8") + b"\r\n"
        bom = os.path.join(tmp, "bom.txt")
        with open(bom, "wb") as fh:
            fh.write(data)
        rc, out, err = run("--year", "2019", "--payload-file", bom, "--out", folder("q"))
        rc2, out2, err2 = run("--year", "2019", "--payload-file", "-", "--out",
                              folder("r"), stdin=data)
        q = sidecar("q") if rc == 0 else {}
        reg = (q.get("registos") or [{}])[0]
        checks.append(("payload file with a BOM keeps the issuer NIF",
                       reg.get("nif_emitente") == "123456789"
                       and reg.get("numero_documento") == "Café 1"))
        checks.append(("stdin gives the same result as the same bytes by path",
                       rc2 == 0 and q != {} and sidecar("r") == q))
        rc, out, err = run("--year", "2019", "--payload-file", "-", "--out", folder("s"),
                           stdin=personal.encode("utf-16"))
        checks.append(("stdin that is not UTF-8: exit 2, nothing written",
                       rc == EXIT_USAGE and "UTF-8" in err and files("s") == []))

        # 16. INTENT: code says sem_erros_detetados true in the JSON where the sheet
        # says NAO; the check expects them equal; planilha._flat() says NAO for any
        # row_flags(); intended behaviour is the sheet's cautious value, per it.
        used = ("--year", "2019", "--payload", personal, "--kind", "bem_movel_usado",
                "--ack-prerequisites", "--delivery", "2019-09-01")
        rc, out, err = run("--out", folder("t"), *used)
        t = sidecar("t") if rc == 0 else {}
        regs = [(x.get("registos") or [{}])[0] for x in (c, t, d)]  # c, d: see 3 and 4
        checks.append(("JSON sem_erros_detetados equals the sheet (estimated, open question)",
                       [r.get("sem_erros_detetados") for r in regs] == [False, False, True]
                       and [planilha.build([r])["RECIBOS"][1][0][
                           [k for k, _ in planilha.COLUMNS].index("sem_erros_detetados")]
                           for r in regs] == ["NAO", "NAO", "SIM"]))

        # 17. guards that mutation testing found without a test
        for label, was, now in (("credit note", "D:FS", "D:NC"),
                                ("annulled document", "E:N", "E:A")):
            name = "u-" + now[2:]
            rc, out, err = run("--year", "2019", "--payload", personal.replace(was, now),
                               "--out", folder(name), *dated)
            regs = sidecar(name).get("registos", []) if rc == 0 else []
            checks.append(("%s gets no guarantee row and no .ics" % label,
                           len(regs) == 1 and regs[0].get("garantia") is None
                           and ICS_NAME not in files(name)))
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("v"),
                           "--delivery", "2019-08-01", *dated)
        checks.append(("--delivery before the invoice date is warned about",
                       rc == 0 and "ANTERIOR a data da fatura" in out
                       and any("ANTERIOR a data da fatura" in x for x in
                               sidecar("v")["registos"][0]["garantia"]["avisos"])))
        rc, out, err = run("--year", "2019", "--payload", personal, "--out", folder("w"),
                           "--used-agreement", "yes", *dated)
        checks.append(("--used-agreement on another kind: exit 2, nothing written",
                       rc == EXIT_USAGE and "--used-agreement" in err and files("w") == []))
        rc, out, err = run("--out", folder("x"), "--used-agreement", "no", *used)
        x = sidecar("x") if rc == 0 else {}
        g = ((x.get("registos") or [{}])[0].get("garantia")) or {}
        checks.append(("--used-agreement no: 3 years, the question is not asked again",
                       g.get("garantia_termina") == "2022-09-01"
                       and "requer_confirmacao" not in g and "POR CONFIRMAR" not in out))

        # 18. INTENT: code moves a folder that has an output's name into the temporary
        # folder and deletes it; the checks expect exit 2 and the folder untouched; no
        # spec covers it; intended behaviour is that only the tool's own temporary
        # folder is ever deleted with its contents.
        plain = ("--year", "2019", "--payload", personal, "--overwrite", "--out")
        for name, taken in (("y1", BASE + ".xlsx"), ("y2", ICS_NAME)):
            os.makedirs(os.path.join(folder(name), taken, "fotos"))
            for path, data in ((os.path.join(taken, "fotos", "tese.txt"), b"tese\r\n\x00"),
                               (JSON_NAME, b"{}")):
                with open(os.path.join(folder(name), path), "wb") as fh:
                    fh.write(data)
            was = tree(name)
            rc, out, err = run(*plain, folder(name))
            checks.append(("a folder named %s: exit 2, named, nothing touched" % taken,
                           rc == EXIT_USAGE and len(was) == 4 and tree(name) == was
                           and taken in err and JSON_NAME not in err
                           and "Nada foi escrito" in err))

        label = "a symbolic link named %s: exit 2, link and target untouched" % JSON_NAME
        target, link = os.path.join(tmp, "alvo.txt"), os.path.join(folder("y3"), JSON_NAME)
        os.mkdir(folder("y3"))
        with open(target, "wb") as fh:
            fh.write(b"alvo")
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):  # Windows without the privilege
            skipped.append(label)
        else:
            rc, out, err = run(*plain, folder("y3"))
            checks.append((label,
                           rc == EXIT_USAGE and os.path.islink(link)
                           and tree("y3") == {JSON_NAME: b"alvo"} and JSON_NAME in err
                           and "Nada foi escrito" in err))

        # 19. INTENT: code says nothing about old files an interrupted run left behind;
        # the check expects their full path on stderr, the run done and the folder still
        # there; no spec covers it; intended behaviour is that the user can find them.
        left = STAGE_PREFIX + "0badcafe"
        os.makedirs(os.path.join(folder("y4"), left, "antigos"))
        os.makedirs(os.path.join(folder("y4"), STAGE_PREFIX + "empty", "antigos"))
        with open(os.path.join(folder("y4"), left, "antigos", ICS_NAME), "wb") as fh:
            fh.write(b"antigo")
        was = tree(os.path.join("y4", left))
        ran = [run(*plain, folder("y4")) for _ in range(2)]
        checks.append(("old files left by an interrupted run: path shown, folder kept, run done",
                       [r[0] for r in ran] == [EXIT_OK] * 2 and has_sheets("y4")
                       and len(was) == 2 and tree(os.path.join("y4", left)) == was
                       and all(os.path.join(folder("y4"), left, "antigos") in r[2]
                               and STAGE_PREFIX + "empty" not in r[2]
                               and "nao terminou" not in r[2] for r in ran)))

        # 20. the --overwrite warning is in --help (argparse wraps it: collapse spaces)
        usage = " ".join(_parser().format_help().split())
        checks.append(("--help warns that --overwrite replaces or removes any garantias.ics",
                       "An existing garantias.ics there is replaced, or removed when the "
                       "run has no calendar to write, even if you made it yourself" in usage))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failed = 0
    print("end to end: payload -> sheets, calendar, JSON")
    print("-" * 70)
    for name, ok in checks:
        failed += 0 if ok else 1
        print("%-4s %s" % ("PASS" if ok else "FAIL", name))
    for name in skipped:
        print("SKIP %s (this system cannot create the link)" % name)
    print("-" * 70)
    print("SELFTEST: %s" % ("PASS" if not failed else "FAIL (%d)" % failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
