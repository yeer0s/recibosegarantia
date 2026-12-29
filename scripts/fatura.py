#!/usr/bin/env python3
"""Decode and validate a Portuguese invoice QR code. Offline, stdlib only.

Reads the payload mandated by Portaria n.o 195/2020 against the field spec in
assets/qr-spec.json, reconciles the arithmetic, classifies the buyer, and
refuses anything outside its competence.

THREE RULES, each written because breaking it cost something.

1. A CHECK THAT CANNOT RUN MUST FLAG, NEVER SKIP.
   An earlier version computed the reconciliation only when every amount
   parsed. One unparseable field therefore disabled the whole arithmetic check
   silently, and a payload declaring 9 999 999.99 came back with zero flags.
   Every "cannot evaluate" branch below raises a flag instead.

2. A VALIDATOR MAY REJECT. IT MAY NEVER CONFIRM.
   The NIF check digit passes 1.53% of single-digit corruptions, because
   residues 0 and 1 both map to check digit 0 (100000010 and 600000010 differ
   by one digit and are both valid). A clean result means "no error detected",
   which is not the same as "correct", and the record says so.

3. NEVER GUESS WHAT THE PAYLOAD DOES NOT CONTAIN.
   The QR carries who, when, how much and the tax split. It does NOT say what
   was bought. Goods vs services, new vs used - none of it is in there, so
   this module never infers it. See garantia.py.

Usage:
    python fatura.py --selftest
    python fatura.py --payload "A:...*B:...*..." --year 2026
"""

import argparse
import json
import os
import re
import sys
from datetime import date
from decimal import Decimal, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(os.path.dirname(HERE), "assets")

with open(os.path.join(ASSETS, "qr-spec.json"), encoding="utf-8") as fh:
    SPEC = json.load(fh)

FIELDS = SPEC["fields"]
CONSUMIDOR_FINAL = SPEC["consumidor_final"]
BASE_KEYS = [k for k, v in FIELDS.items() if v.get("role") == "base"]
IVA_KEYS = [k for k, v in FIELDS.items() if v.get("role") == "iva"]
TAX_KEYS = IVA_KEYS + [k for k, v in FIELDS.items() if v.get("role") == "tax"]
REQUIRED = [k for k, v in FIELDS.items() if v.get("required")]
DOC = SPEC["tipo_documento"]
ESTADO = SPEC["estado_documento"]

# First digit of a Portuguese NIF. Deliberately conservative: this establishes
# the REGISTRATION class, not the purpose of the purchase. A sole trader buying
# a toaster uses a personal NIF; prefix 8 was phased out around 2001 and is not
# dispositive of business use. So prefix drives a FLAG, and only an unambiguous
# collective prefix drives a refusal.
NIF_PREFIX = {
    "1": ("singular", "pessoa singular"),
    "2": ("singular", "pessoa singular"),
    "3": ("singular", "pessoa singular"),
    "45": ("singular", "pessoa singular nao residente"),
    "5": ("coletiva", "pessoa coletiva"),
    "6": ("coletiva", "organismo da Administracao Publica"),
    "70": ("coletiva", "heranca indivisa / entidade equiparada"),
    "71": ("coletiva", "pessoa coletiva nao residente"),
    "72": ("coletiva", "fundo de investimento"),
    "74": ("coletiva", "entidade equiparada"),
    "75": ("coletiva", "entidade equiparada"),
    "77": ("coletiva", "atribuicao oficiosa"),
    "78": ("coletiva", "nao residente"),
    "79": ("coletiva", "regime excecional"),
    "8": ("ambiguo", "prefixo 8 (empresario em nome individual, descontinuado)"),
    "90": ("coletiva", "condominio / sociedade irregular"),
    "91": ("coletiva", "condominio / sociedade irregular"),
    "98": ("coletiva", "nao residente sem estabelecimento estavel"),
    "99": ("coletiva", "sociedade civil sem personalidade juridica"),
}
INVALID_LEAD = ("0", "4")   # 4 only valid as part of "45"

# Statutory IVA rates, continente and regions. Used only for a PLAUSIBILITY
# ratio check: the QR does not say which rate applies to what, so a
# wrong-but-consistent rate cannot be caught here (declared in qr-spec.json).
IVA_RATES = {
    "PT":    {"reduzida": "0.06", "intermedia": "0.13", "normal": "0.23"},
    "PT-AC": {"reduzida": "0.04", "intermedia": "0.09", "normal": "0.16"},
    "PT-MA": {"reduzida": "0.04", "intermedia": "0.12", "normal": "0.22"},
}
# Madeira, reduced rate: 4% since 2024-10-01, 5% on documents dated before that.
# Decreto Legislativo Regional n.o 6/2024/M, de 29 de julho, art. 21.o (rate) and
# art. 121.o n.o 2 (in force 1 October 2024), accessed 2026-12-29:
# https://diariodarepublica.pt/dr/legislacao-consolidada/decreto-legislativo-regional/2024-873785819
MADEIRA_REDUZIDA_DESDE = date(2024, 10, 1)
MADEIRA_REDUZIDA_ANTES = "0.05"
# Region assumed for a block whose I1 / J1 / K1 is missing or empty.
DEFAULT_REGION = {"I": "PT", "J": "PT-AC", "K": "PT-MA"}


class F:
    """Flag vocabulary. A flagged row goes to a human; a clean one does not."""
    NO_NIF = "SEM_NIF_DEDUCAO_PERDIDA"
    NIF_INVALID = "NIF_FALHA_CHECKSUM"
    NIF_LEAD_INVALID = "NIF_PRIMEIRO_DIGITO_IMPOSSIVEL"
    NIF_NOT_PT = "NIF_NAO_PORTUGUES"
    NIF_AMBIGUOUS = "NIF_CLASSE_AMBIGUA_CONFIRMAR"
    BUSINESS = "FATURA_EMPRESARIAL_FORA_DE_AMBITO"
    LOW_CONF_NIF = "NIF_LIDO_POR_OCR_CONFIRMAR"
    MISSING = "CAMPO_OBRIGATORIO_EM_FALTA"
    EMPTY = "CAMPO_OBRIGATORIO_VAZIO"
    OPTIONAL_EMPTY = "CAMPO_OPCIONAL_VAZIO"
    REGION_MISSING = "ESPACO_FISCAL_EM_FALTA"
    OUT_OF_ORDER = "CAMPOS_FORA_DE_ORDEM"
    TOO_LONG = "CAMPO_EXCEDE_TAMANHO_MAXIMO"
    DUPLICATE = "CAMPO_DUPLICADO_NO_QR"
    UNKNOWN_FIELD = "CAMPO_DESCONHECIDO_NO_QR"
    AMOUNT_BAD = "VALOR_ILEGIVEL_VERIFICACAO_IMPOSSIVEL"
    AMOUNT_NONFINITE = "VALOR_NAO_FINITO"
    AMOUNT_NEGATIVE = "VALOR_NEGATIVO_EM_DOCUMENTO_NAO_NC"
    TOTAL_MISMATCH = "TOTAL_NAO_RECONCILIA"
    TAX_MISMATCH = "IMPOSTOS_NAO_RECONCILIAM"
    NO_BREAKDOWN = "SEM_DECOMPOSICAO_VALOR_NAO_VERIFICAVEL"
    IVA_RATE_ODD = "TAXA_IVA_IMPLAUSIVEL"
    IVA_RATE_REVIEW = "TAXA_IVA_A_REVER"
    BAD_DATE = "DATA_INVALIDA"
    DATE_LENGTH = "DATA_COMPRIMENTO_INVALIDO"
    FUTURE = "DATA_NO_FUTURO"
    OUTSIDE_YEAR = "FORA_DO_ANO_FISCAL"
    BAD_ATCUD = "ATCUD_FORMATO_INVALIDO"
    CREDIT_NOTE = "NOTA_DE_CREDITO"
    NOT_A_PURCHASE = "TIPO_NAO_E_COMPRA"
    UNKNOWN_TYPE = "TIPO_DOCUMENTO_DESCONHECIDO"
    VOID = "DOCUMENTO_ANULADO"
    STATE_UNKNOWN = "ESTADO_DOCUMENTO_SEM_CONSEQUENCIA_ESTABELECIDA"
    NON_ASCII = "CARACTERES_NAO_ASCII"
    JUNK = "SEGMENTO_ILEGIVEL_NO_QR"
    REPEATED = "DOCUMENTO_REPETIDO_NO_LOTE"      # raised by recibos.py, per run


class BusinessInvoiceRefused(Exception):
    """A bill issued to a company. Out of scope, by design.

    Business invoices engage IVA dedutivel and the commercial guarantee regime
    rather than the consumer one. Handling them here would put confidently
    wrong numbers into somebody's accounts.
    """


def _ascii_digits(s):
    """True only for ASCII 0-9. str.isdigit() accepts Arabic-Indic and
    fullwidth digits, which int() then happily parses - a silent mismatch
    between validation and the ASCII lookup tables below."""
    return bool(s) and all("0" <= c <= "9" for c in s)


def nif_checksum_ok(nif):
    """Portuguese NIF check digit, mod 11. Rejects; never confirms."""
    if not isinstance(nif, str) or len(nif) != 9 or not _ascii_digits(nif):
        return False
    r = sum(int(d) * (9 - i) for i, d in enumerate(nif[:8])) % 11
    return (0 if r in (0, 1) else 11 - r) == int(nif[8])


def nif_class(nif):
    """(class, label) from the leading digits. Longest prefix wins."""
    if not nif or not _ascii_digits(nif):
        return ("desconhecido", "nao numerico")
    for n in (2, 1):
        if nif[:n] in NIF_PREFIX:
            return NIF_PREFIX[nif[:n]]
    if nif[0] in INVALID_LEAD:
        return ("impossivel", "primeiro digito %s nunca inicia um NIF valido" % nif[0])
    return ("desconhecido", "prefixo %s nao reconhecido" % nif[:2])


def parse_qr(payload):
    """payload -> (fields, duplicates, unknown_keys).

    Duplicates are reported, not resolved: a repeated field means the string
    was concatenated or repaired somewhere, and whichever value you would
    otherwise keep is arbitrary.
    """
    fields, dupes, unknown = {}, [], []
    for chunk in (payload or "").split("*"):
        if ":" not in chunk:
            continue
        k, v = chunk.split(":", 1)
        k, v = k.strip(), v.strip()
        if k in fields:
            dupes.append(k)
        if k not in FIELDS:
            unknown.append(k)
        fields[k] = v
    return fields, dupes, unknown


def junk_segments(payload):
    """Non-empty segments with no ':', which parse_qr() cannot read (rule 1)."""
    return [c.strip() for c in (payload or "").split("*")
            if c.strip() and ":" not in c]


def _money(raw, key, flags):
    """Parse a monetary field.

    Returns Decimal, None (absent), or the sentinel "BAD" (present but not
    usable). "BAD" is never treated as zero - that is the whole point.
    """
    if key not in raw:
        return None
    v = raw[key]
    if not v:
        flags.append("%s:%s" % (F.EMPTY, key))
        return "BAD"
    if not all(c in "0123456789.-" for c in v):
        flags.append("%s:%s=%r" % (F.AMOUNT_BAD, key, v[:16]))
        return "BAD"
    try:
        d = Decimal(v)
    except InvalidOperation:
        flags.append("%s:%s=%r" % (F.AMOUNT_BAD, key, v[:16]))
        return "BAD"
    if not d.is_finite():
        flags.append("%s:%s" % (F.AMOUNT_NONFINITE, key))
        return "BAD"
    try:
        cents = d.quantize(Decimal("0.01"))
    except InvalidOperation:
        # 27+ digits: more than the Decimal context holds, so quantize() raises.
        flags.append("%s:%s=%r" % (F.AMOUNT_BAD, key, v[:16]))
        return "BAD"
    if d != cents:
        flags.append("%s:%s tem mais de 2 casas decimais" % (F.AMOUNT_BAD, key))
        return "BAD"
    return d


def validate(raw, dupes, unknown, tax_year, source="qr", today=None,
             refuse_business=True, junk=()):
    """Validate a parsed payload. `tax_year` is required, not defaulted."""
    flags, rec = [], {"source": source, "tax_year": tax_year}
    today = today or date.today()
    # True once the record breaks one of the repo's OWN rules (qr-spec.json
    # `required`, field F, formula_N / formula_O, INVALID_LEAD). The engine does
    # not vouch for such a record; that is not a statement about tax law.
    defeito = False

    for d in sorted(set(dupes)):
        flags.append("%s:%s" % (F.DUPLICATE, d))
    for u in sorted(set(unknown)):
        flags.append("%s:%s" % (F.UNKNOWN_FIELD, u))
    for j in junk:
        flags.append("%s:%r" % (F.JUNK, j[:16]))

    for k, v in raw.items():
        if k in FIELDS:
            rec[FIELDS[k]["name"]] = v
            if len(v) > FIELDS[k]["max"]:
                flags.append("%s:%s" % (F.TOO_LONG, k))
        if any(ord(c) > 127 for c in v):
            flags.append("%s:%s" % (F.NON_ASCII, k))
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            flags.append("%s:%s" % (F.JUNK, k))         # control characters

    # INTENT: code did accept fields in any order without a word; the check expects one flag; spec p4 says "sempre pela ordem indicada na tabela do ponto 4"; intended flag only, still parsed, per AT spec
    if source == "qr":
        # Unknown and duplicated keys have their own flags and are left out here.
        got = [k for k in raw if k in FIELDS and k not in dupes]
        if got != [k for k in FIELDS if k in got]:
            flags.append(F.OUT_OF_ORDER)

    # INTENT: code did treat I1 as optional; the check expects a missing I1 to be flagged; spec p7 says I1 is "+" (mandatory); intended `required` true in qr-spec.json, per AT spec
    # INTENT: code did deny the deduction whenever I1 is missing or empty; the check expects flag only when J1 or K1 is filled; spec p5 rule 3 g) asks for "pelo menos, um espaco fiscal"; intended same flag, no `defeito` in that case, per AT spec
    outro_espaco = any(raw.get(k, "").strip() for k in ("J1", "K1"))
    for k in REQUIRED:
        so_flag = k == "I1" and outro_espaco
        if k not in raw:
            flags.append("%s:%s" % (F.MISSING, FIELDS[k]["name"]))
            defeito = defeito or not so_flag
        elif not raw[k].strip():
            flags.append("%s:%s" % (F.EMPTY, FIELDS[k]["name"]))
            defeito = defeito or not so_flag

    # ---- document type decides whether anything else even matters
    d_type = raw.get("D", "").strip().upper()
    rec["e_compra"] = False
    if d_type in DOC["credit_note"]:
        flags.append(F.CREDIT_NOTE)
        rec["sinal"] = -1
        rec["e_compra"] = True
    elif d_type in DOC["deductible_candidates"]:
        rec["sinal"] = 1
        rec["e_compra"] = True
    elif d_type in DOC["not_a_purchase"]:
        flags.append("%s:%s" % (F.NOT_A_PURCHASE, d_type))
        rec["sinal"] = 0
    elif d_type:
        flags.append("%s:%s" % (F.UNKNOWN_TYPE, d_type))
        rec["sinal"] = 0

    # ---- buyer
    b = raw.get("B", "").strip()
    cls, label = ("", "")
    if b and b != CONSUMIDOR_FINAL:
        cls, label = nif_class(b)
        rec["classe_adquirente"], rec["classe_label"] = cls, label
        if cls == "coletiva":
            flags.append("%s:%s" % (F.BUSINESS, label))
            if refuse_business:
                raise BusinessInvoiceRefused(
                    "NIF %s -> %s. Faturas empresariais estao fora de ambito: "
                    "envolvem IVA dedutivel e o regime de garantia comercial, "
                    "nao o do consumidor." % (b, label))
        elif cls == "impossivel":
            flags.append("%s:%s" % (F.NIF_LEAD_INVALID, label))
            defeito = True
        elif cls in ("desconhecido", "ambiguo"):
            flags.append("%s:%s" % (F.NIF_AMBIGUOUS, label))

    pais = raw.get("C", "").strip().upper()
    if b == CONSUMIDOR_FINAL:
        flags.append(F.NO_NIF)
        rec["nif_adquirente"] = None
        rec["deducao_possivel"] = False
    elif b:
        if pais and pais != "PT":
            flags.append("%s:%s" % (F.NIF_NOT_PT, pais))
            rec["deducao_possivel"] = False
        elif not nif_checksum_ok(b):
            flags.append(F.NIF_INVALID)
            rec["deducao_possivel"] = False
        else:
            rec["deducao_possivel"] = rec["e_compra"] and rec["sinal"] > 0
            if source != "qr":
                flags.append(F.LOW_CONF_NIF)
    else:
        rec["deducao_possivel"] = False

    if raw.get("A") and not nif_checksum_ok(raw["A"]):
        flags.append("%s:emitente" % F.NIF_INVALID)
    # 000000000 passes the check digit (residue 0). Flag only.
    if _ascii_digits(raw.get("A", "")) and nif_class(raw["A"])[0] == "impossivel":
        flags.append("%s:emitente" % F.NIF_LEAD_INVALID)

    # ---- estado
    e = raw.get("E", "").strip().upper()
    if e:
        meta = ESTADO.get(e)
        if meta is None:
            flags.append("%s:%s" % (F.STATE_UNKNOWN, e))
            rec["deducao_possivel"] = False
        elif meta["deductible"] is False:
            flags.append(F.VOID)
            rec["deducao_possivel"] = False
        elif meta["deductible"] == "UNKNOWN":
            flags.append("%s:%s" % (F.STATE_UNKNOWN, e))
            rec["deducao_possivel"] = False

    # ---- arithmetic, against the spec's own formula
    bases = {k: _money(raw, k, flags) for k in BASE_KEYS if k in raw}
    taxes = {k: _money(raw, k, flags) for k in TAX_KEYS if k in raw}
    n_decl = _money(raw, "N", flags)
    o_decl = _money(raw, "O", flags)
    vals = list(bases.values()) + list(taxes.values()) + [n_decl, o_decl]
    unreadable = any(v == "BAD" for v in vals)
    nums = lambda d: [v for v in d.values() if isinstance(v, Decimal)]
    _money(raw, "P", flags)     # NOT part of O: parsed only to flag an unreadable P

    # INTENT: code did accept a present but empty optional field; the check expects a flag; spec p5 says "na ausencia de informacao nao devera ser criado o respetivo campo"; intended flag only, per AT spec
    for k, v in raw.items():
        if k in FIELDS and k not in REQUIRED and not v.strip() \
                and "%s:%s" % (F.EMPTY, k) not in flags:    # _money() flagged it
            flags.append("%s:%s" % (F.OPTIONAL_EMPTY, k))

    # INTENT: code does accept J or K amounts without J1 / K1; the check expects a flag naming the missing field; AT QR spec v1.1 p5 says (rule 3 e) optional fields must be created when the information exists; intended behaviour is a review flag only, the default region still drives the ratio check.
    for letter in ("J", "K"):
        if letter + "1" not in raw and any(
                isinstance(v, Decimal) and v != 0
                for k, v in list(bases.items()) + list(taxes.items()) if k[0] == letter):
            flags.append("%s:%s1" % (F.REGION_MISSING, letter))

    if unreadable:
        rec["reconcilia"] = None            # already flagged; no conclusion
        defeito = True
    elif not bases and not taxes:
        # No breakdown. Legitimate for a non-valued document (AT example 4),
        # unverifiable for anything claiming a total. The zero case is stated
        # by the document itself (N:0.00 O:0.00) rather than assumed.
        if isinstance(o_decl, Decimal) and o_decl == 0 and \
                isinstance(n_decl, Decimal) and n_decl == 0:
            rec["base_total"], rec["imposto_total"] = "0.00", "0.00"
            rec["reconcilia"] = True
        else:
            # Neither a declared tax nor a declared total can be checked. FLAG
            # ONLY: qr-spec.json field I1 allows '0' for a document that shows
            # no IVA rate, so this is not by itself a defective document.
            if (isinstance(o_decl, Decimal) and o_decl != 0) or \
                    (isinstance(n_decl, Decimal) and n_decl != 0):
                flags.append(F.NO_BREAKDOWN)
            rec["reconcilia"] = None
    else:
        sb = sum(nums(bases), Decimal("0"))
        st = sum(nums(taxes), Decimal("0"))
        rec["base_total"], rec["imposto_total"] = str(sb), str(st)
        ok = True
        if isinstance(n_decl, Decimal) and st != n_decl:
            flags.append("%s:%s!=%s" % (F.TAX_MISMATCH, st, n_decl))
            ok = False
        if isinstance(o_decl, Decimal):
            expect = sb + (n_decl if isinstance(n_decl, Decimal) else st)
            if expect != o_decl:
                flags.append("%s:%s!=%s" % (F.TOTAL_MISMATCH, expect, o_decl))
                ok = False
        elif ok:
            ok = None       # O is absent (already flagged): nothing was compared
        rec["reconcilia"] = ok
        if ok is False:
            defeito = True
        if [v for v in nums(bases) + nums(taxes) + [o_decl]
                if isinstance(v, Decimal) and v < 0] and d_type not in DOC["credit_note"]:
            flags.append("%s:%s" % (F.AMOUNT_NEGATIVE, d_type or "?"))
        _check_rates(raw, bases, taxes, flags)

    # ---- date
    f = raw.get("F", "").strip()
    if f:
        if len(f) != 8 or not _ascii_digits(f):
            flags.append("%s:%r" % (F.DATE_LENGTH, f[:12]))
            defeito = True
        else:
            try:
                d = date(int(f[0:4]), int(f[4:6]), int(f[6:8]))
                rec["data"] = d.isoformat()
                if d > today:
                    flags.append("%s:%s" % (F.FUTURE, d.isoformat()))
                if d.year != tax_year:
                    flags.append("%s:%d" % (F.OUTSIDE_YEAR, d.year))
            except ValueError:
                flags.append(F.BAD_DATE)
                defeito = True

    # ---- ATCUD
    h = raw.get("H", "").strip()
    if h and h != "0":
        code, sep, seq = h.partition("-")
        if not sep or len(code) < 8 or not code.isalnum() or not _ascii_digits(seq):
            flags.append(F.BAD_ATCUD)

    if defeito:
        rec["deducao_possivel"] = False

    rec["flags"] = flags
    rec["sem_erros_detetados"] = not flags and source == "qr"
    return rec


def _doc_date(raw):
    """Field F as a date, or None when it is missing or not a date."""
    f = raw.get("F", "").strip()
    if len(f) != 8 or not _ascii_digits(f):
        return None
    try:
        return date(int(f[0:4]), int(f[4:6]), int(f[6:8]))
    except ValueError:
        return None


def _iva_rate(region, name, when):
    """Statutory rate on the document date. No usable date: the current rate."""
    if (region, name) == ("PT-MA", "reduzida") and \
            when is not None and when < MADEIRA_REDUZIDA_DESDE:
        return Decimal(MADEIRA_REDUZIDA_ANTES)
    return Decimal(IVA_RATES[region][name])


def _rate_fits(base, tax, rate):
    """(expected tax, True when `tax` is within tolerance of it)."""
    # Bases may be negative (credit notes): the tolerance uses the magnitude.
    expect = (base * rate).quantize(Decimal("0.01"))
    return expect, abs(tax - expect) <= max(Decimal("0.02"), abs(expect) * Decimal("0.01"))


def _check_rates(raw, bases, taxes, flags):
    """Plausibility only. The QR never says which rate applies to what."""
    pairs = [("I", "I3", "I4", "reduzida"), ("I", "I5", "I6", "intermedia"),
             ("I", "I7", "I8", "normal"),
             ("J", "J3", "J4", "reduzida"), ("J", "J5", "J6", "intermedia"),
             ("J", "J7", "J8", "normal"),
             ("K", "K3", "K4", "reduzida"), ("K", "K5", "K6", "intermedia"),
             ("K", "K7", "K8", "normal")]
    # F missing or not a date: None, so the current rates (Madeira reduced: 4%).
    when = _doc_date(raw)
    d_type = raw.get("D", "").strip().upper()
    bad_region = set()              # blocks already flagged: one region flag per block
    for letter, bk, tk, name in pairs:
        b, t = bases.get(bk), taxes.get(tk)
        if not b and not t:
            continue                # absent or zero on both sides: nothing to check
        # INTENT: code did take the rate region from the letter I/J/K; the check expects the value of I1/J1/K1; spec p18 says "I1:FR*I7:100.00*I8:20.00" and p20 "I1:PT-AC*I7:50.00*I8:9.00"; intended the real region, no ratio outside PT/PT-AC/PT-MA, per AT spec
        region = raw.get(letter + "1", "").strip().upper()[:16] or DEFAULT_REGION[letter]
        # INTENT: code does skip the ratio check for every region it does not know; the check expects a flag for 0 or an unknown code beside IVA amounts; AT QR spec v1.1 p5 says (rule 3 h) 0 is for documents that show no IVA rate, and p18 shows two-letter countries such as FR; intended behaviour is that only two ASCII letters skip the check in silence, anything else is flagged for review.
        if region not in IVA_RATES and letter not in bad_region \
                and not re.fullmatch("[A-Z]{2}", region):
            bad_region.add(letter)
            flags.append("%s:%s em %s1 nao identifica um espaco fiscal e o bloco tem "
                         "valores de IVA: taxa nao verificada"
                         % (F.IVA_RATE_ODD, region, letter))
        if not b:
            # INTENT: code did flag every tax without a base; the check expects no such flag on D:ND; spec p19 says "D:ND ... I1:PT-MA*I6:26.50*N:26.50*O:26.50"; intended a tax-only debit note is accepted, per AT spec
            if d_type != "ND":
                # No ratio to compute, so flag (rule 1).
                flags.append("%s:%s %s imposto %s sem base tributavel (%s)"
                             % (F.IVA_RATE_ODD, region, name, t, bk))
            continue
        # INTENT: code did skip a base whose tax field is absent; the check expects a review flag; spec p5 says "devem constar, nos respetivos campos, os totais acumulados de base tributavel e IVA"; intended flag only, per AT spec
        if t is None:
            flags.append("%s:%s %s base %s sem campo de imposto (falta %s)"
                         % (F.IVA_RATE_ODD, region, name, b, tk))
            continue
        if region not in IVA_RATES:
            continue                # FR: no statutory rate held here; 0, XX9: flagged above
        expect, fits = _rate_fits(b, t, _iva_rate(region, name, when))
        if fits:
            continue
        # INTENT: code did flag a 5% Madeira credit note as an implausible rate; the check expects its own review code; the AT spec does not cover it; intended TAXA_IVA_A_REVER, because field F dates the note and not the invoice it corrects (DLR 6/2024/M)
        # INTENT: code does flag a 5% Madeira debit note as an implausible rate; the check expects the review code, worded for a debit note; AT QR spec v1.1 p19 says only that a D:ND may carry PT-MA amounts, nothing on its rate; intended behaviour is TAXA_IVA_A_REVER as for a credit note, because an ND too may refer to an earlier invoice.
        nota = ("a nota de credito pode corrigir" if d_type in DOC["credit_note"]
                else "a nota de debito pode acrescer a" if d_type == "ND" else None)
        # Dated before the change, 5% is already the expected rate and fitted above.
        if nota and (region, name) == ("PT-MA", "reduzida") and when is not None \
                and _rate_fits(b, t, Decimal(MADEIRA_REDUZIDA_ANTES))[1]:
            flags.append("%s:%s %s obtido %s; %s uma fatura "
                         "anterior a 1 de outubro de 2024, quando a taxa era de 5%%"
                         % (F.IVA_RATE_REVIEW, region, name, t, nota))
            continue
        flags.append("%s:%s %s esperado~%s obtido %s"
                     % (F.IVA_RATE_ODD, region, name, expect, t))


def process(payload, tax_year, source="qr", today=None, refuse_business=True):
    """(record, None) on success, (None, reason) when refused."""
    raw, dupes, unknown = parse_qr(payload)
    try:
        return validate(raw, dupes, unknown, tax_year, source, today,
                        refuse_business, junk_segments(payload)), None
    except BusinessInvoiceRefused as exc:
        return None, str(exc)


def _selftest():
    from datetime import date as _d
    today = _d(2026, 7, 24)
    with open(os.path.join(ASSETS, "at-examples.json"), encoding="utf-8") as fh:
        corpus = json.load(fh)

    print("A. AT official worked examples (independent oracle)")
    print("-" * 70)
    failed = 0
    for c in corpus["cases"]:
        year = int(c["payload"].split("F:")[1][:4])
        rec, refused = process(c["payload"], year, today=today)
        exp = c["expected"]
        if rec is None:
            print("FAIL %-38s REFUSED: %s" % (c["id"], refused[:30])); failed += 1; continue
        checks = []
        if "base_total" in exp:
            checks.append(("base", rec.get("base_total") == exp["base_total"]))
        if "tax_total" in exp:
            checks.append(("imposto", rec.get("imposto_total") == exp["tax_total"]))
        if exp.get("reconciles"):
            checks.append(("reconcilia", rec.get("reconcilia") is True))
        if "nif_adquirente_given" in exp:
            checks.append(("nif", (rec.get("nif_adquirente") is not None)
                           == exp["nif_adquirente_given"]))
        if "grand_total" in exp:
            checks.append(("total", rec.get("total_com_impostos") == exp["grand_total"]))
            checks.append(("soma", rec.get("base_total") is not None
                           and rec.get("imposto_total") is not None
                           and Decimal(rec["base_total"]) + Decimal(rec["imposto_total"])
                           == Decimal(exp["grand_total"])))
        if "tipo_documento" in exp:
            checks.append(("tipo", rec.get("tipo_documento") == exp["tipo_documento"]))
        for m in exp.get("must_flag", []):
            checks.append((m[:14], any(g.startswith(m) for g in rec["flags"])))
        if "deducao_possivel" in exp:
            checks.append(("ded", rec["deducao_possivel"] == exp["deducao_possivel"]))
        bad = [n for n, o in checks if not o]
        failed += 1 if bad else 0
        print("%-4s %-38s %s" % ("PASS" if not bad else "FAIL", c["id"],
                                 "ok" if not bad else "MISSED " + ",".join(bad)))

    print("\nB. Adversarial cases (each previously returned flags=[] trusted)")
    print("-" * 70)
    G = corpus["cases"][1]["payload"]        # the simple coffee receipt
    def sub(a, b): return G.replace(a, b)
    adv = [
        ("Infinity amount", sub("I7:0.65", "I7:Infinity"), F.AMOUNT_BAD),
        ("NaN amount", sub("I7:0.65", "I7:NaN"), F.AMOUNT_BAD),
        ("comma decimal", sub("I7:0.65", "I7:0,65"), F.AMOUNT_BAD),
        ("exponent notation", sub("I7:0.65", "I7:1e5"), F.AMOUNT_BAD),
        ("3 decimal places", sub("I7:0.65", "I7:0.655"), F.AMOUNT_BAD),
        ("hidden L field", G + "*L:999999.99", F.TOTAL_MISMATCH),
        ("stamp duty ignored", G + "*M:25.00", F.TAX_MISMATCH),
        ("E:A anulado", sub("E:N", "E:A"), F.VOID),
        ("E:F unestablished", sub("E:N", "E:F"), F.STATE_UNKNOWN),
        ("date 7 chars", sub("F:20190812", "F:2019081"), F.DATE_LENGTH),
        ("date trailing junk", sub("F:20190812", "F:20190812XYZ"), F.DATE_LENGTH),
        ("empty date", sub("F:20190812", "F:"), F.EMPTY),
        ("duplicate field", G + "*O:1.00", F.DUPLICATE),
        ("unknown field", G + "*Z:1.00", F.UNKNOWN_FIELD),
        ("negative on FS", sub("I7:0.65", "I7:-0.65"), F.AMOUNT_NEGATIVE),
        ("ATCUD garbage", sub("H:CDF7T5HD-12345", "H:!!!!!!!!-1"), F.BAD_ATCUD),
        ("future date", sub("F:20190812", "F:20301231"), F.FUTURE),
        ("IVA rate 1%", sub("I8:0.15", "I8:0.01").replace("N:0.15", "N:0.01")
                          .replace("O:0.80", "O:0.66"), F.IVA_RATE_ODD),
        ("NIF lead 0", sub("B:999999990", "B:000000000"), F.NIF_LEAD_INVALID),
        ("NIF lead 4", sub("B:999999990", "B:400000008"), F.NIF_LEAD_INVALID),
        ("arabic-indic digits", sub("B:999999990", "B:\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u0669"), F.NON_ASCII),
        ("field over max length", sub("Q:YhGV", "Q:YhGVTOOLONG"), F.TOO_LONG),
        ("27-digit amount (crashed)", sub("I7:0.65", "I7:" + "9" * 27), F.AMOUNT_BAD),
        ("tax declared, no breakdown",
         sub("I7:0.65*I8:0.15*N:0.15*O:0.80", "N:10.00*O:0.00"), F.NO_BREAKDOWN),
        ("tax without its base", sub("I7:0.65*", ""), F.IVA_RATE_ODD),
        ("issuer NIF 000000000", sub("A:123456789", "A:000000000"),
         F.NIF_LEAD_INVALID + ":emitente"),
        ("unreadable P (retencao)", G + "*P:abc", F.AMOUNT_BAD + ":P"),
        ("junk segment", G + "*lixo", F.JUNK),
    ]
    for name, payload, want in adv:
        rec, refused = process(payload, 2019, today=today)
        got = rec["flags"] if rec else ["REFUSED"]
        ok = any(g.startswith(want) for g in got)
        failed += 0 if ok else 1
        print("%-4s %-26s %s" % ("PASS" if ok else "FAIL", name,
                                 (",".join(got)[:44] or "(clean)")))

    print("\nC. Scope, provenance and known limits")
    print("-" * 70)
    checks = []
    rec, refused = process(sub("B:999999990", "B:501442600"), 2019, today=today)
    checks.append(("business bill refused", rec is None and "coletiva" in (refused or "")))
    rec, _ = process(sub("B:999999990", "B:800000005"), 2019, today=today)
    checks.append(("prefix 8 flagged, not refused",
                   rec is not None and any(g.startswith(F.NIF_AMBIGUOUS) for g in rec["flags"])))
    # A payload with a real personal NIF, so no flag fires and the only
    # difference between the two runs is where the data came from.
    CLEAN = sub("B:999999990", "B:234567899")
    a = process(CLEAN, 2019, "qr", today)[0]
    b = process(CLEAN, 2019, "ocr_local", today)[0]
    checks.append(("clean payload really is clean", not a["flags"]))
    checks.append(("provenance changes trust",
                   a["sem_erros_detetados"] and not b["sem_erros_detetados"]))
    checks.append(("NIF checksum incomplete",
                   nif_checksum_ok("100000010") and nif_checksum_ok("600000010")))
    try:
        validate({}, [], [])          # tax_year genuinely absent
        checks.append(("tax_year cannot be omitted", False))
    except TypeError:
        checks.append(("tax_year cannot be omitted", True))

    # A record this engine found defective by its OWN rules is never deductible.
    # INTENT (last two): code left deducao_possivel=True beside an unusable date;
    # the check expects False; qr-spec.json field F says "YYYYMMDD. Exactly 8
    # characters"; intended behaviour is False, per that spec.
    checks.append(("clean personal receipt stays deductible",
                   a["deducao_possivel"] is True))
    for name, payload, want in (
            ("impossible buyer NIF lead",
             CLEAN.replace("B:234567899", "B:000000000"), F.NIF_LEAD_INVALID),
            ("total does not reconcile", CLEAN.replace("O:0.80", "O:9.99"), F.TOTAL_MISMATCH),
            ("taxes do not reconcile", CLEAN.replace("N:0.15", "N:0.14"), F.TAX_MISMATCH),
            ("unreadable amount", CLEAN.replace("I7:0.65", "I7:0,65"), F.AMOUNT_BAD),
            ("missing required field", CLEAN.replace("*E:N", ""), F.MISSING),
            ("empty required field", CLEAN.replace("G:FS CDVF/12345", "G:"), F.EMPTY),
            ("malformed date", CLEAN.replace("F:20190812", "F:2019081X"), F.DATE_LENGTH),
            ("impossible date", CLEAN.replace("F:20190812", "F:20190230"), F.BAD_DATE)):
        r = process(payload, 2019, today=today)[0]
        checks.append(("not deductible: " + name,
                       r is not None and r["deducao_possivel"] is False
                       and any(g.startswith(want) for g in r["flags"])))

    def odd_rate(payload):
        return any(g.startswith(F.IVA_RATE_ODD)
                   for g in process(payload, 2019, today=today)[0]["flags"])
    # INTENT: code skips the IVA ratio when the base is negative or the tax field
    # is absent; the checks expect a flag; opened spec qr-spec.json
    # documented_gaps says "declared IVA is checked against the declared base";
    # intended behaviour is to check or flag, per rule 1 above (flag only).
    NC = CLEAN.replace("D:FS", "D:NC").replace(
        "I7:0.65*I8:0.15*N:0.15*O:0.80", "I7:-100.00*I8:%s*N:%s*O:%s")
    checks.append(("credit note, negative base: 1% IVA is flagged",
                   odd_rate(NC % ("-1.00", "-1.00", "-101.00"))))
    checks.append(("credit note, negative base: 23% IVA is not flagged",
                   not odd_rate(NC % ("-23.00", "-23.00", "-123.00"))))
    # INTENT: code takes abs() of the expected tax for the tolerance; without it
    # a negative base leaves only the 0.02 floor; opened spec qr-spec.json
    # documented_gaps says the check is a plausibility ratio; intended behaviour
    # is the same 1% tolerance on credit notes, per that entry.
    big = NC.replace("I7:-100.00", "I7:-1000.00")
    checks.append(("credit note: 1.00 off on 230.00 is within tolerance",
                   not odd_rate(big % ("-229.00", "-229.00", "-1229.00"))))
    # INTENT: code expects 5% on every Madeira reduced-rate document; the checks
    # expect 4% from 2024-10-01 and 5% before; opened spec (URL above
    # MADEIRA_REDUZIDA_DESDE) says "fixada em 4 %", in force 1 October 2024;
    # intended behaviour is a rate chosen by field F, per DLR n.o 6/2024/M,
    # arts. 21.o and 121.o n.o 2 (no usable F: the current 4%, a repo choice).
    MA = CLEAN.replace("F:20190812*", "%s").replace(
        "I1:PT*I7:0.65*I8:0.15*N:0.15*O:0.80",
        "I1:PT*K1:PT-MA*K3:100.00*K4:%s*N:%s*O:%s")
    for label, f, tax, total, flagged in (
            ("2024-10-01, 4.00", "F:20241001*", "4.00", "104.00", False),
            ("2024-10-01, 5.00", "F:20241001*", "5.00", "105.00", True),
            ("2024-09-30, 4.00", "F:20240930*", "4.00", "104.00", True),
            ("2024-09-30, 5.00", "F:20240930*", "5.00", "105.00", False),
            ("no F, 4.00", "", "4.00", "104.00", False),
            ("F not a date, 4.00", "F:20240230*", "4.00", "104.00", False)):
        checks.append(("Madeira reduced rate, %s on 100.00: %s"
                       % (label, "flagged" if flagged else "not flagged"),
                       odd_rate(MA % (f, tax, tax, total)) is flagged))
    # INTENT: code lets a control character through unflagged; the check expects
    # a flag; no spec text covers it; intended behaviour is to flag what cannot
    # be read, per rule 1 above.
    checks.append(("control character inside a field is flagged",
                   F.JUNK + ":G" in process(CLEAN.replace("G:FS CDVF", "G:FS C\x07VF"),
                                            2019, today=today)[0]["flags"]))

    NB = CLEAN.replace("I7:0.65*I8:0.15*N:0.15*O:0.80", "N:%s*O:%s")
    nb_n = process(NB % ("10.00", "0.00"), 2019, today=today)[0]
    nb_o = process(NB % ("0.00", "10.00"), 2019, today=today)[0]
    nb_0 = process(NB % ("0.00", "0.00"), 2019, today=today)[0]
    checks.append(("no breakdown, N:10.00 O:0.00 is flagged",
                   F.NO_BREAKDOWN in nb_n["flags"]))
    checks.append(("no breakdown, N:0.00 O:10.00 is flagged",
                   F.NO_BREAKDOWN in nb_o["flags"]))
    checks.append(("no breakdown is flag-only, deduction untouched",
                   nb_n["deducao_possivel"] is True and nb_o["deducao_possivel"] is True))
    checks.append(("no breakdown, N:0.00 O:0.00 stays clean",
                   not nb_0["flags"] and nb_0["reconcilia"] is True))
    no_o = process(CLEAN.replace("*O:0.80", ""), 2019, today=today)[0]
    checks.append(("missing O never says 'reconciles'", no_o["reconcilia"] is None))

    # ---- AT specification v1.1, rule by rule. The INTENT lines are above each rule.
    def tax(body, doc="FT", when="20200630"):
        p = CLEAN.replace("D:FS", "D:" + doc).replace("F:20190812", "F:" + when)
        return process(p.replace("I1:PT*I7:0.65*I8:0.15*N:0.15*O:0.80", body),
                       int(when[:4]), today=today)[0]

    def rates(rec):
        return [g for g in rec["flags"] if g.startswith(F.IVA_RATE_ODD)]

    # 1. the region is the value of I1 / J1 / K1
    checks.append(("AT 5.5: I1:FR, 20% is not checked against PT rates",
                   tax("I1:FR*I7:100.00*I8:20.00*N:20.00*O:120.00")["flags"] == []))
    for key, value, body in (
            ("I1", "0", "I1:0*I7:100.00*I8:90.00*N:90.00*O:190.00"),
            ("J1", "0", "I1:PT*J1:0*J7:100.00*J8:16.00*N:16.00*O:116.00"),
            ("K1", "0", "I1:PT*K1:0*K7:100.00*K8:22.00*N:22.00*O:122.00"),
            ("I1", "XX9", "I1:XX9*I7:100.00*I8:23.00*N:23.00*O:123.00"),
            ("I1", "PT-XX", "I1:PT-XX*I7:100.00*I8:23.00*N:23.00*O:123.00"),
            ("I1", "PORTUGAL", "I1:PORTUGAL*I7:100.00*I8:23.00*N:23.00*O:123.00"),
            ("J1", "PTMA", "I1:PT*J1:PTMA*J7:100.00*J8:22.00*N:22.00*O:122.00"),
            # two letters for isalpha(), but not ASCII ones
            ("I1", "ÇÇ", "I1:ÇÇ*I7:100.00*I8:23.00*N:23.00*O:123.00"),
            # two rates in one block: still one flag
            ("I1", "0", "I1:0*I3:100.00*I4:6.00*I7:100.00*I8:23.00*N:29.00*O:229.00")):
        r = tax(body)
        checks.append(("%s:%s with IVA amounts is flagged once, flag only"
                       % (key, ascii(value)[1:-1]),
                       len(rates(r)) == 1
                       and rates(r)[0].startswith("%s:%s em %s1 " % (F.IVA_RATE_ODD, value, key[0]))
                       and r["deducao_possivel"] is True))
    checks.append(("I1:0 on a tax-only ND is flagged too",
                   len(rates(tax("I1:0*I6:26.50*N:26.50*O:26.50", "ND"))) == 1))
    for label, body in (
            ("zero amounts", "I1:0*I7:0.00*I8:0.00*N:0.00*O:0.00"),
            ("an exempt base only", "I1:0*I2:100.00*N:0.00*O:100.00")):
        checks.append(("I1:0 with %s stays clean" % label, tax(body)["flags"] == []))
    ex4 = process(corpus["cases"][3]["payload"], 2019, today=today)[0]
    checks.append(("AT 5.4: I1:0 without amounts gets no rate flag",
                   ex4["flags"] == [F.NOT_A_PURCHASE + ":GT"]))
    fr_tax = rates(tax("I1:FR*I8:20.00*N:20.00*O:20.00"))
    fr_base = rates(tax("I1:FR*I7:100.00*N:0.00*O:100.00"))
    checks.append(("I1:FR: tax without base and base without tax still flagged, as FR",
                   len(fr_tax) == 1 and ":FR normal" in fr_tax[0]
                   and len(fr_base) == 1 and ":FR normal" in fr_base[0]))
    # The example's 18% is a historical Azores rate that IVA_RATES does not hold, so
    # it is still flagged. What 5.7 fixes here is the region it is flagged under.
    ac = tax("I1:PT-AC*I7:50.00*I8:9.00*L:1000.00*N:9.00*O:1059.00")
    checks.append(("AT 5.7: I1:PT-AC is read as the Azores, and reconciles",
                   ac["reconcilia"] is True and len(rates(ac)) == 1
                   and ":PT-AC normal esperado~8.00 " in rates(ac)[0]))
    for label, body in (
            ("I1:PT-AC at 16%", "I1:PT-AC*I7:50.00*I8:8.00*N:8.00*O:58.00"),
            ("J1:PT-MA at 22%", "I1:PT*J1:PT-MA*J7:100.00*J8:22.00*N:22.00*O:122.00"),
            ("K1:PT-AC at 16%", "I1:PT*K1:PT-AC*K7:100.00*K8:16.00*N:16.00*O:116.00")):
        checks.append(("region from the value, clean: " + label, tax(body)["flags"] == []))
    # J / K amounts without J1 / K1: one flag naming the field, rates of the default region
    for label, key, body in (
            ("no J1: Azores by default", "J1", "I1:PT*J7:100.00*J8:16.00*N:16.00*O:116.00"),
            ("no K1: Madeira by default", "K1", "I1:PT*K7:100.00*K8:22.00*N:22.00*O:122.00"),
            ("no J1, exempt base only", "J1", "I1:PT*J2:100.00*N:0.00*O:100.00"),
            ("no K1, exempt base only", "K1", "I1:PT*K2:100.00*N:0.00*O:100.00")):
        r = tax(body)
        checks.append(("%s: the missing field is flagged, flag only" % label,
                       r["flags"] == ["%s:%s" % (F.REGION_MISSING, key)]
                       and r["deducao_possivel"] is True))
    r = tax("I1:PT*J7:100.00*J8:22.00*N:22.00*O:122.00")
    checks.append(("no J1: the ratio check still uses the Azores rates",
                   len(r["flags"]) == 2 and F.REGION_MISSING + ":J1" in r["flags"]
                   and len(rates(r)) == 1 and ":PT-AC normal" in rates(r)[0]))
    checks.append(("no J1 or K1, zero amounts only: not flagged",
                   tax("I1:PT*I2:10.00*J7:0.00*J8:0.00*K2:0.00*N:0.00*O:10.00")["flags"] == []))
    checks.append(("an empty J1 with amounts keeps its one existing flag",
                   tax("I1:PT*J1:*J7:100.00*J8:16.00*N:16.00*O:116.00")["flags"]
                   == [F.OPTIONAL_EMPTY + ":J1"]))
    MA5 = "I1:PT-MA*I3:100.00*I4:5.00*N:5.00*O:105.00"
    after = rates(tax(MA5, when="20241001"))
    checks.append(("I1:PT-MA follows the Madeira date rule",
                   tax(MA5, when="20240930")["flags"] == []
                   and len(after) == 1 and ":PT-MA reduzida" in after[0]))

    # 2. I1 is mandatory: always flagged, not deductible unless J1 or K1 is filled
    for state, i1, code in (("missing", "", F.MISSING), ("empty", "I1:*", F.EMPTY)):
        want = code + ":espaco_fiscal_pt"
        for label, body in (
                ("J1", "J1:PT-AC*J7:100.00*J8:16.00*N:16.00*O:116.00"),
                ("K1", "K1:PT-MA*K7:100.00*K8:22.00*N:22.00*O:122.00")):
            r = tax(i1 + body)
            checks.append(("%s I1 with %s filled is flagged, flag only" % (state, label),
                           r["flags"] == [want] and r["deducao_possivel"] is True))
        for label, extra, more in (
                ("no J1 or K1", "", []),
                ("an empty J1", "*J1:", [F.OPTIONAL_EMPTY + ":J1"]),
                ("an empty K1", "*K1:", [F.OPTIONAL_EMPTY + ":K1"])):
            r = tax(i1 + "I7:0.65*I8:0.15%s*N:0.15*O:0.80" % extra)
            checks.append(("%s I1 with %s is flagged and not deductible" % (state, label),
                           r["flags"] == [want] + more and r["deducao_possivel"] is False))
    r = process(CLEAN.replace("*E:N", "").replace("*N:0.15", "*J1:PT-AC*N:0.15"),
                2019, today=today)[0]
    checks.append(("a filled J1 does not excuse another missing required field",
                   r["flags"] == [F.MISSING + ":" + FIELDS["E"]["name"]]
                   and r["deducao_possivel"] is False))

    # 3. a base without its tax field
    for region, bk, tk in (("PT", "I3", "I4"), ("PT", "I5", "I6"), ("PT", "I7", "I8"),
                           ("PT-AC", "J3", "J4"), ("PT-AC", "J5", "J6"),
                           ("PT-AC", "J7", "J8"), ("PT-MA", "K3", "K4"),
                           ("PT-MA", "K5", "K6"), ("PT-MA", "K7", "K8")):
        own = "" if bk[0] == "I" else "%s1:%s*" % (bk[0], region)
        r = tax("I1:PT*%s%s:100.00*N:0.00*O:100.00" % (own, bk))
        checks.append(("%s without %s is flagged, flag only" % (bk, tk),
                       len(r["flags"]) == 1 and len(rates(r)) == 1
                       and ":%s " % region in r["flags"][0]
                       and "falta %s" % tk in r["flags"][0]
                       and r["deducao_possivel"] is True))
    checks.append(("exempt bases, L and a zero base need no tax field",
                   tax("I1:PT*I2:100.00*I7:0.00*J1:PT-AC*J2:10.00*K1:PT-MA*K2:10.00"
                       "*L:5.00*N:0.00*O:125.00")["flags"] == []))

    # 4. a tax-only debit note
    ND = "I1:PT-MA*I6:26.50*N:26.50*O:26.50"
    nd, ft = tax(ND, "ND"), tax(ND)
    checks.append(("AT 5.6: a tax-only ND is not flagged for its missing base",
                   nd["flags"] == [F.NOT_A_PURCHASE + ":ND"] and nd["reconcilia"] is True))
    checks.append(("the same amounts on an FT are still flagged",
                   len(rates(ft)) == 1 and ":PT-MA intermedia" in rates(ft)[0]))
    nc = rates(tax("I1:PT*I8:-23.00*N:-23.00*O:-23.00", "NC"))
    checks.append(("a tax-only NC is still flagged: only an ND may lack the base",
                   len(nc) == 1 and "sem base tributavel (I7)" in nc[0]))

    # 5. present and empty optional fields
    for key, payload in (
            ("J1", CLEAN.replace("*N:0.15", "*J1:*N:0.15")),
            ("K1", CLEAN.replace("*N:0.15", "*K1:*N:0.15")),
            ("S", CLEAN.replace("S:NU;0.80", "S:"))):
        r = process(payload, 2019, today=today)[0]
        checks.append(("empty %s is flagged, flag only" % key,
                       r["flags"] == ["%s:%s" % (F.OPTIONAL_EMPTY, key)]
                       and r["deducao_possivel"] is True))
    for key, payload in (("I2", CLEAN.replace("I1:PT*", "I1:PT*I2:*")),
                         ("P", CLEAN.replace("*Q:", "*P:*Q:")),
                         ("I1", CLEAN.replace("I1:PT*", "I1:*"))):
        r = process(payload, 2019, today=today)[0]
        checks.append(("empty %s keeps its one existing flag" % key,
                       len(r["flags"]) == 1 and r["flags"][0].startswith(F.EMPTY)))

    # 6. table order
    swapped = CLEAN.replace("N:0.15*O:0.80", "O:0.80*N:0.15")
    r = process(swapped, 2019, today=today)[0]
    checks.append(("fields out of order: one flag, still parsed, flag only",
                   r["flags"] == [F.OUT_OF_ORDER] and r["reconcilia"] is True
                   and r["deducao_possivel"] is True))
    checks.append(("order is only checked on a QR",
                   F.OUT_OF_ORDER not in
                   process(swapped, 2019, "ocr_local", today)[0]["flags"]))
    for label, payload, own in (
            ("unknown", CLEAN.replace("*B:", "*Z:1*B:"), F.UNKNOWN_FIELD + ":Z"),
            ("duplicate", CLEAN.replace("*B:", "*S:NU;0.80*B:"), F.DUPLICATE + ":S")):
        checks.append(("%s key alone does not count as out of order" % label,
                       process(payload, 2019, today=today)[0]["flags"] == [own]))

    # 7. a Madeira credit or debit note at the rate in force before 2024-10-01
    NC5 = "I1:PT-MA*I3:-100.00*I4:%s*N:%s*O:%s"
    old_rate = NC5 % ("-5.00", "-5.00", "-105.00")
    r = tax(old_rate, "NC", "20241001")
    checks.append(("Madeira NC at 5% after the change: own review code, says why",
                   len(r["flags"]) == 2 and r["flags"][0] == F.CREDIT_NOTE
                   and r["flags"][1].startswith(F.IVA_RATE_REVIEW + ":PT-MA reduzida")
                   and "anterior a 1 de outubro de 2024" in r["flags"][1]
                   and "a nota de credito" in r["flags"][1]
                   and "5%" in r["flags"][1]))
    r = tax(MA5, "ND", "20241001")
    checks.append(("Madeira ND at 5% after the change: review code, worded for a debit note",
                   len(r["flags"]) == 2 and r["flags"][0] == F.NOT_A_PURCHASE + ":ND"
                   and r["flags"][1].startswith(F.IVA_RATE_REVIEW + ":PT-MA reduzida")
                   and "a nota de debito" in r["flags"][1]
                   and "nota de credito" not in r["flags"][1]
                   and "anterior a 1 de outubro de 2024" in r["flags"][1]
                   and "5%" in r["flags"][1]))
    no_date = CLEAN.replace("D:FS", "D:NC").replace("F:20190812*", "").replace(
        "I1:PT*I7:0.65*I8:0.15*N:0.15*O:0.80", old_rate)
    MA_NORMAL = "I1:PT-MA*I7:100.00*I8:5.00*N:5.00*O:105.00"
    for label, rec, odd in (
            ("5% NC without a date", process(no_date, 2024, today=today)[0], True),
            ("5% NC with an impossible date", tax(old_rate, "NC", "20240230"), True),
            ("5% on the normal rate, NC", tax(MA_NORMAL, "NC", "20241002"), True),
            ("5% on the normal rate, ND", tax(MA_NORMAL, "ND", "20241002"), True),
            ("5% ND before the change", tax(MA5, "ND", "20240930"), False),
            ("7% ND", tax("I1:PT-MA*I3:100.00*I4:7.00*N:7.00*O:107.00",
                          "ND", "20241001"), True),
            ("4% NC after the change", tax(NC5 % ("-4.00", "-4.00", "-104.00"),
                                           "NC", "20241001"), False),
            ("5% NC before the change", tax(old_rate, "NC", "20240930"), False),
            ("7% NC", tax(NC5 % ("-7.00", "-7.00", "-107.00"), "NC", "20241001"), True),
            ("5% FT", tax(MA5, when="20241001"), True),
            ("5% NC in the Azores", tax(old_rate.replace("PT-MA", "PT-AC"),
                                        "NC", "20241001"), True)):
        checks.append(("%s: no review code, %s" % (label, "odd rate" if odd else "clean rate"),
                       bool(rates(rec)) is odd
                       and not any(g.startswith(F.IVA_RATE_REVIEW) for g in rec["flags"])))
    for name, ok in checks:
        failed += 0 if ok else 1
        print("%-4s %s" % ("PASS" if ok else "FAIL", name))

    print("-" * 70)
    print("SELFTEST: %s" % ("PASS" if not failed else "FAIL (%d)" % failed))
    return 1 if failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Decode + validate a fatura QR code.")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--payload")
    ap.add_argument("--year", type=int)
    a = ap.parse_args()
    if a.selftest:
        sys.exit(_selftest())
    if a.payload and a.year:
        r, refused = process(a.payload, a.year)
        print(refused if refused else json.dumps(r, indent=2, ensure_ascii=False))
        sys.exit(1 if refused else 0)
    ap.print_help()
    sys.exit(2)
