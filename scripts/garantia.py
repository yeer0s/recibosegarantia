#!/usr/bin/env python3
"""Consumer-guarantee periods under DL 84/2021, and calendar export.

WHY THIS MODULE ASKS INSTEAD OF GUESSING

The invoice QR code carries who, when, how much, and the tax split. It does
NOT carry what was bought. There is no field for it - not in Portaria
195/2020, not anywhere. So nothing here can tell a laptop from a haircut, and
every available proxy fails:

  * IVA rate      - 23% covers most goods AND most services; a book is 6%,
                    a restaurant meal 13%. Not decisive in either direction.
  * Document type - FT/FS/FR are billing formats, not content.
  * Merchant NIF  - a garage sells parts and labour on the same invoice.
  * Line items    - only on the printed face; needs OCR, and "reparacao de
                    maquina" versus "maquina" is still ambiguous after it.

That matters because the periods differ by kind, and inventing one is worse
than offering none. An unconditional three years would tell somebody their
haircut is guaranteed until 2029 - a legal deadline that does not exist.

So `kind` defaults to POR_CLASSIFICAR and NO dates are produced until a human
says what was bought. That is the whole design.

Legal basis, read from the Diario da Republica text of DL 84/2021 - the original
act, which is also the text in force: no amendment was recorded when it was
captured (assets/law/dl-84-2021.md states the date and the method):
  art. 12.o n.o 1  - bens moveis: 3 years from DELIVERY
  art. 12.o n.o 2  - goods WITH DIGITAL ELEMENTS have their own rule. NOT modelled:
                     no kind, no dates - only a warning on every movable good
  art. 12.o n.o 3  - bens moveis USADOS: reducible to 18 months by agreement
  art. 12.o n.o 4  - the 3 years are SUSPENDED from the report of the defect until
                     the seller restores conformity
  art. 13.o n.o 1  - defect presumed pre-existing for 2 years (burden on seller)
  art. 13.o n.o 3  - ONE year when a used good's period was cut to 18 months
  art. 23.o n.o 3  - immovables: suspended from the report, while the consumer is
                     deprived of the use of the property
  art. 23.o n.o 4  - immovables: the presumption covers the WHOLE 10/5-year period
  art. 17.o n.o 1  - movable goods: rights lapse 2 years after the defect is communicated
  art. 25.o        - immovables: 3 years (n.o 1), with its own suspensions (n.o 2)
  art. 17.o n.o 2  - that lapse is SUSPENDED while the good is with the seller for
                     repair or replacement, and during out-of-court resolution
  art. 12.o n.o 5  - the defect must be reported by a provable means
  preambulo        - NO deadline to report a defect; the DL removed it
  art. 1.o         - scope is goods, immovables, and digital content/services.
                     Ordinary services (repairs, haircuts, consultancy) are OUTSIDE.

Usage:
    python garantia.py --selftest
"""

import argparse
import sys
from datetime import date, timedelta

# Every entry states its own legal basis, and NONE is inferred from the QR.
KINDS = {
    "bem_movel_novo": {
        "label": "Bem movel novo",
        "liability_months": 36,
        "presumption_months": 24,
        "basis": "DL 84/2021 art. 12.o n.o 1 e art. 13.o n.o 1",
    },
    "bem_movel_usado": {
        "label": "Bem movel usado",
        "liability_months": 36,
        "liability_months_if_agreed": 18,
        "presumption_months": 24,
        "presumption_months_if_agreed": 12,
        "basis": "DL 84/2021 art. 12.o n.o 3 - 3 anos, reduzivel a 18 meses "
                 "POR ACORDO entre as partes. Sem acordo, valem os 3 anos. "
                 "Com acordo, a presuncao passa a 1 ano (art. 13.o n.o 3).",
        "requires_confirmation": "Houve acordo a reduzir o prazo para 18 meses?",
    },
    "bem_movel_recondicionado": {
        "label": "Bem movel recondicionado",
        "liability_months": 36,
        "presumption_months": 24,
        "basis": "DL 84/2021 art. 12.o - bens recondicionados mantem os 3 anos, "
                 "com mencao obrigatoria na fatura.",
    },
    "bem_imovel": {
        "label": "Bem imovel",
        "liability_months": 120,
        "liability_months_non_structural": 60,
        # Art. 23.o n.o 4: the presumption runs for the WHOLE period of n.o 1, not
        # the 2 years of art. 13.o, which governs movable goods. Until v1.0.2 this
        # said 24 and told a home buyer the burden of proof moved to them 8 years
        # early for a structural defect.
        "presumption_months": None,
        "presumption_whole_period": True,
        "basis": "DL 84/2021 art. 23.o n.o 1 - 10 anos elementos estruturais, "
                 "5 anos restantes defeitos; presuncao durante todo o prazo "
                 "(art. 23.o n.o 4).",
    },
    "conteudo_digital": {
        "label": "Conteudo ou servico digital",
        "liability_months": None,
        "presumption_months": 12,
        "basis": "DL 84/2021 - regime proprio para conteudos e servicos digitais. "
                 "O prazo depende de o fornecimento ser pontual ou continuado.",
        "unsupported": "O regime digital distingue fornecimento pontual de continuado "
                       "e esta skill nao modela essa distincao. Consulte a DECO ou um jurista.",
    },
    "servico": {
        "label": "Prestacao de servicos (reparacao, cabeleireiro, consultoria)",
        "liability_months": None,
        "presumption_months": None,
        "basis": "FORA do ambito do DL 84/2021 (art. 1.o). Servicos comuns nao "
                 "tem garantia legal de conformidade nos termos deste diploma.",
        "unsupported": "Servicos comuns nao estao abrangidos. Pode existir "
                       "responsabilidade contratual ou civil, que esta skill nao avalia.",
    },
    "por_classificar": {
        "label": "Por classificar",
        "liability_months": None,
        "presumption_months": None,
        "basis": "O codigo QR nao diz o que foi comprado.",
        "unsupported": "Classifique a compra para obter prazos. Nada e assumido.",
    },
}

# Presented before any guarantee row is written, and recorded as acknowledged.
PREREQUISITOS = [
    "Guardar a fatura ou talao. E a prova de compra e da data - sem ela o prazo "
    "nao se demonstra.",
    "O comprador tem de ser CONSUMIDOR (pessoa singular, fora da atividade "
    "profissional). Compras empresariais seguem o regime comercial, nao este.",
    "O defeito nao pode resultar de mau uso, desgaste normal, acidente ou "
    "reparacao por terceiros nao autorizados. (Esta condicao nao consta dos artigos "
    "do DL 84/2021 capturados neste projeto: confirme-a com o vendedor ou a DECO.)",
    "A comunicacao do defeito ao vendedor deve ser feita por meio suscetivel de "
    "prova - carta, email, formulario com comprovativo (art. 12.o n.o 5). Dentro "
    "do prazo de garantia nao existe prazo para denunciar - o DL 84/2021 "
    "eliminou-o (preambulo) -, mas a prova de o ter feito e essencial.",
    "Feita a comunicacao, os direitos caducam. BEM MOVEL: 2 anos depois "
    "(art. 17.o n.o 1); o prazo suspende-se enquanto o bem estiver a disposicao do "
    "profissional para reparacao ou substituicao, ate a conformidade ser reposta e o "
    "bem lhe ser disponibilizado, e enquanto durar a tentativa de resolucao "
    "extrajudicial do conflito (art. 17.o n.o 2). IMOVEL: 3 anos depois (art. 25.o "
    "n.o 1); o prazo suspende-se desde a comunicacao ate a conclusao das operacoes de "
    "reparacao ou substituicao, e enquanto durar a tentativa de resolucao "
    "extrajudicial (art. 25.o n.o 2). Comunicar cedo nao basta: e preciso agir dentro "
    "desse prazo.",
    "Nos primeiros 2 anos presume-se que o defeito ja existia na entrega e cabe "
    "ao VENDEDOR provar o contrario (art. 13.o n.o 1). Depois disso, a prova passa "
    "a ser sua. Excecoes: 1 ano num bem usado cujo prazo foi reduzido por acordo "
    "(art. 13.o n.o 3); todo o prazo de garantia num imovel (art. 23.o n.o 4).",
    "O prazo conta da ENTREGA do bem, nao da data da fatura. Se comprou online "
    "ou por encomenda, use a data de entrega efetiva.",
]


# The statute stops the clock in the cases below, and nothing here can know
# whether that happened: a guarantee may end LATER than the date printed.
SUSPENSAO_MOVEL = (
    "A data de fim da garantia NAO conta com suspensoes. O prazo suspende-se desde "
    "a comunicacao da falta de conformidade ate a reposicao da conformidade pelo "
    "profissional, devendo o consumidor por o bem a disposicao do profissional sem "
    "demora injustificada (art. 12.o n.o 4). Se o prazo esteve suspenso, termina "
    "mais tarde do que a data indicada.")
SUSPENSAO_IMOVEL = (
    "As datas de fim NAO contam com suspensoes. O prazo suspende-se a partir da "
    "data da comunicacao da falta de conformidade ao profissional e durante o "
    "periodo em que o consumidor estiver privado do uso do bem (art. 23.o n.o 3).")
# Art. 12.o n.o 2. Warned about, never computed.
ELEMENTOS_DIGITAIS = (
    "Bens com ELEMENTOS DIGITAIS tem regra propria (art. 12.o n.o 2): 3 anos a "
    "contar da entrega quando o conteudo ou servico digital e fornecido num unico "
    "ato ou de forma continua durante um periodo ate 3 anos; todo o periodo do "
    "contrato quando o fornecimento continuo dura mais de 3 anos. Esta skill NAO "
    "modela essa regra nem calcula essas datas - se for o caso, confirme o prazo "
    "com o vendedor ou a DECO.")


def _plus_months(d, months):
    """Add whole months, clamping to the last valid day.

    Codigo Civil art. 279.o al. c) via art. 296.o: a term ending on a day the
    final month does not have ends on that month's last day. So 29 Feb + 3
    years is 28 Feb, NOT 1 March.
    """
    y, m = d.year + (d.month - 1 + months) // 12, (d.month - 1 + months) % 12 + 1
    day = d.day
    while day > 0:
        try:
            return date(y, m, day)
        except ValueError:
            day -= 1
    raise ValueError("unreachable")


def compute(delivery, kind="por_classificar", reduced_agreed=None,
            date_is_invoice_date=False):
    """Guarantee milestones. Returns a dict that is honest about what it lacks.

    `delivery` should be the DELIVERY date. If only the invoice date is known,
    pass it with date_is_invoice_date=True and the result says so - for an
    online order those differ and the difference is the consumer's, not ours,
    to absorb silently.

    `reduced_agreed` matters only for a used good: True = the parties agreed to
    cut the period to 18 months, False = they did not, None = NOBODY ANSWERED.
    None computes the 3 years (the rule without an agreement) and returns the
    question in `requer_confirmacao` instead of pretending it was answered.
    """
    spec = KINDS.get(kind)
    if spec is None:
        raise ValueError("unknown kind %r; expected one of %s" % (kind, sorted(KINDS)))

    out = {
        "tipo": kind,
        "tipo_label": spec["label"],
        "base_legal": spec["basis"],
        "data_referencia": delivery.isoformat(),
        "data_e_estimada": bool(date_is_invoice_date),
        "avisos": [],
        "presuncao_termina": None,
        "garantia_termina": None,
    }
    if spec.get("unsupported"):
        out["avisos"].append(spec["unsupported"])
        return out

    if date_is_invoice_date:
        out["avisos"].append(
            "Prazos calculados a partir da DATA DA FATURA porque a data de "
            "entrega nao foi indicada. O DL 84/2021 conta da entrega; se o bem "
            "chegou mais tarde, os prazos reais terminam mais tarde.")

    months = spec["liability_months"]
    presumption, presumption_basis = spec["presumption_months"], "art. 13.o n.o 1"
    if kind == "bem_movel_usado" and reduced_agreed:
        months = spec["liability_months_if_agreed"]
        # Art. 13.o n.o 3. Until v1.0.2 the 24 months of n.o 1 applied here too,
        # so the "burden of proof moves" date fell AFTER the guarantee itself
        # had ended (2028-02-14 vs 2027-08-14 for a 2026-02-14 delivery).
        presumption, presumption_basis = (spec["presumption_months_if_agreed"],
                                          "art. 13.o n.o 3")
        out["avisos"].append(
            "Prazo reduzido a 18 meses por acordo (art. 12.o n.o 3). "
            "Sem esse acordo seriam 3 anos. Com o acordo, a presuncao de que o "
            "defeito ja existia dura 1 ano, nao 2 (art. 13.o n.o 3). Se o bem foi "
            "anunciado como RECONDICIONADO, a reducao nao vale e mantem-se 3 anos "
            "e 2 anos - classifique-o como recondicionado.")
    elif kind == "bem_movel_usado" and reduced_agreed is None:
        out["requer_confirmacao"] = spec["requires_confirmation"]
        out["avisos"].append(
            "POR CONFIRMAR: %s Estas datas assumem que NAO houve acordo (3 anos; "
            "presuncao de 2 anos). Se houve, a garantia termina aos 18 meses "
            "(art. 12.o n.o 3) e a presuncao ao fim de 1 ano (art. 13.o n.o 3)."
            % spec["requires_confirmation"])
    if kind == "bem_imovel":
        out["garantia_termina_estrutural"] = _plus_months(delivery, 120).isoformat()
        out["garantia_termina_outros"] = _plus_months(delivery, 60).isoformat()
        out["presuncao_termina_estrutural"] = out["garantia_termina_estrutural"]
        out["presuncao_termina_outros"] = out["garantia_termina_outros"]
        out["avisos"].append(
            "Imoveis tem dois prazos: 10 anos para elementos estruturais, "
            "5 anos para os restantes defeitos (art. 23.o n.o 1). Durante TODO "
            "esse prazo presume-se que o defeito ja existia na entrega - a prova "
            "nao passa para si ao fim de 2 anos (art. 23.o n.o 4).")
        out["avisos"].append(SUSPENSAO_IMOVEL)

    if months:
        out["garantia_termina"] = _plus_months(delivery, months).isoformat()
    if kind.startswith("bem_movel"):
        out["avisos"].append(SUSPENSAO_MOVEL)
        out["avisos"].append(ELEMENTOS_DIGITAIS)
    if presumption:
        out["presuncao_termina"] = _plus_months(delivery, presumption).isoformat()
        out["avisos"].append(
            "Ate %s o VENDEDOR tem de provar que o defeito nao existia na entrega, "
            "salvo se isso for incompativel com a natureza do bem ou do defeito. "
            "Depois dessa data continua a ter direitos, mas a prova passa a ser sua "
            "(%s)." % (out["presuncao_termina"], presumption_basis))
    return out


def _ical_escape(t):
    # A bare CR ends a line for many readers, so what follows it could pose as a
    # calendar property. Other control characters are not allowed in TEXT.
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = "".join(c for c in t if c in "\n\t" or (ord(c) >= 32 and ord(c) != 127))
    return (t.replace("\\", "\\\\").replace(";", r"\;")
             .replace(",", r"\,").replace("\n", r"\n"))


def to_ical(rows, reminder_days=30, prodid="-//recibosegarantia//PT//EN"):
    """RFC 5545 VCALENDAR. Two events per purchase, because there are two dates.

    The presumption expiry is the one nobody knows about and the one worth a
    reminder: rights do not end there, but the burden of proof moves.

    Each event sits `reminder_days` BEFORE its deadline, so the text refers to
    "a data limite", never to the day the event is shown.
    """
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:" + prodid,
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH"]
    n = 0
    seen_uids = {}
    for r in rows:
        g, desc = r.get("garantia") or {}, r.get("descricao") or "compra"
        if g.get("tipo") == "bem_imovel":
            # Two guarantee ends, and the 10-year one covers ONLY structural
            # elements (art. 23.o n.o 1). Until v1.0.2 only the 10-year date was
            # exported, labelled "no guarantee after this date" - which told a
            # buyer a non-structural defect in years 5-10 was still covered.
            events = (
                ("garantia_termina_outros",
                 "Fim da garantia legal - defeitos NAO estruturais",
                 "Termina a responsabilidade do vendedor pelas faltas de "
                 "conformidade que nao sejam de elementos construtivos "
                 "estruturais (DL 84/2021 art. 23.o n.o 1 b)). Ate a data limite "
                 "presume-se que o defeito ja existia na entrega (art. 23.o n.o 4). "
                 "A data nao conta com suspensoes: o prazo suspende-se a partir "
                 "da comunicacao da falta de conformidade e enquanto estiver "
                 "privado do uso do bem (art. 23.o n.o 3)."),
                ("garantia_termina_estrutural",
                 "Fim da garantia legal - elementos estruturais",
                 "Termina a responsabilidade do vendedor por faltas de conformidade "
                 "de elementos construtivos estruturais (DL 84/2021 art. 23.o "
                 "n.o 1 a)). Depois da data limite nao ha garantia legal, salvo se o "
                 "prazo esteve suspenso ou o imovel foi substituido. O prazo "
                 "suspende-se a partir da comunicacao da falta de conformidade e "
                 "enquanto estiver privado do uso do bem (art. 23.o n.o 3). Havendo "
                 "substituicao do imovel, o profissional e responsavel por qualquer "
                 "falta de conformidade que ocorra no bem sucedaneo, nos termos do "
                 "n.o 1 (art. 23.o n.o 2)."),
            )
        else:
            events = (
                ("presuncao_termina", "Fim da presuncao (prova passa a ser sua)",
                 "Ate a data limite o vendedor tem de provar que o defeito nao existia "
                 "na entrega, salvo se isso for incompativel com a natureza do bem ou "
                 "do defeito. Depois da data limite a prova e sua (DL 84/2021 art. "
                 "13.o). Se o bem tem defeito, comunique JA, por escrito e com "
                 "comprovativo."),
                ("garantia_termina", "Fim da garantia legal",
                 "Termina a responsabilidade do vendedor por falta de conformidade "
                 "(DL 84/2021 art. 12.o). Depois da data limite nao ha garantia legal, "
                 "salvo se o prazo esteve suspenso ou o bem foi reparado ou "
                 "substituido. O prazo suspende-se desde a comunicacao da falta de "
                 "conformidade ate a reposicao da conformidade pelo profissional "
                 "(art. 12.o n.o 4). Em caso de reparacao, o bem reparado beneficia "
                 "de um prazo de garantia adicional de seis meses por cada "
                 "reparacao, ate ao limite de quatro reparacoes (art. 18.o n.o 4). "
                 "Havendo substituicao do bem, o profissional e responsavel por "
                 "qualquer falta de conformidade que ocorra no bem sucedaneo, nos "
                 "termos do art. 12.o (art. 18.o n.o 6)."),
            )
        for key, title, body in events:
            when = g.get(key)
            if not when:
                continue
            n += 1
            due = date.fromisoformat(when)
            start = due - timedelta(days=reminder_days)
            title += " em " + when
            if g.get("requer_confirmacao"):
                title += " (POR CONFIRMAR)"
                body = ("POR CONFIRMAR: %s Se sim, a garantia termina aos 18 meses "
                        "(art. 12.o n.o 3) e a presuncao ao fim de 1 ano (art. 13.o "
                        "n.o 3), antes das datas deste calendario.\n%s"
                        % (g["requer_confirmacao"], body))
            if g.get("data_e_estimada"):
                title += " (DATA ESTIMADA)"
                body = ("ATENCAO - DATA ESTIMADA: contada da data da fatura, porque "
                        "a data de entrega nao foi indicada. O prazo conta da "
                        "ENTREGA; se o bem chegou depois, termina mais tarde.\n"
                        + body)
            # `atcud` may be None, and two purchases on one invoice share it: with
            # duplicate UIDs a calendar keeps only one of the events.
            uid = "%s-%s-%s" % (
                str(r.get("atcud") or "sem-atcud").replace(" ", ""), key, when)
            seen_uids[uid] = seen_uids.get(uid, 0) + 1
            if seen_uids[uid] > 1:
                uid += "-%d" % seen_uids[uid]
            uid += "@recibosegarantia"
            lines += [
                "BEGIN:VEVENT",
                "UID:" + _ical_escape(uid),
                "DTSTAMP:%sT090000Z" % date.today().strftime("%Y%m%d"),
                "DTSTART;VALUE=DATE:" + start.strftime("%Y%m%d"),
                "DTEND;VALUE=DATE:" + (start + timedelta(days=1)).strftime("%Y%m%d"),
                "SUMMARY:" + _ical_escape("%s - %s" % (title, desc)),
                "DESCRIPTION:" + _ical_escape(
                    "%s\nData limite: %s\nCompra: %s\nFatura: %s\n\n%s"
                    % (body, when, r.get("data", "?"), r.get("numero_documento", "?"),
                       "Prova de compra necessaria. Guarde a fatura.")),
                "CATEGORIES:GARANTIA",
                "BEGIN:VALARM", "TRIGGER:-P1D", "ACTION:DISPLAY",
                "DESCRIPTION:" + _ical_escape(title), "END:VALARM",
                "END:VEVENT",
            ]
    lines.append("END:VCALENDAR")
    # RFC 5545 line folding at 75 octets.
    folded = []
    for ln in lines:
        b = ln.encode("utf-8")
        while len(b) > 75:
            cut = 75
            while cut > 1 and (b[cut] & 0xC0) == 0x80:
                cut -= 1
            folded.append(b[:cut].decode("utf-8"))
            b = b" " + b[cut:]
        folded.append(b.decode("utf-8"))
    return "\r\n".join(folded) + "\r\n", n


def _imovel_ical_ok(d):
    ics, n = to_ical([{"descricao": "Apartamento", "atcud": "BBBB2222-1",
                       "garantia": compute(d, "bem_imovel")}])
    # Reminders fire 30 days before each end: 2031-01-15 (5 years) and 2036-01-15.
    return (n == 2 and "20310115" in ics and "20360115" in ics
            and "NAO estruturais" in ics and "elementos estruturais" in ics)


def _selftest():
    failed = 0
    print("guarantee periods (DL 84/2021)")
    print("-" * 68)
    d = date(2026, 2, 14)
    cases = [
        ("bem_movel_novo", False, "2028-02-14", "2029-02-14"),
        ("bem_movel_usado", False, "2028-02-14", "2029-02-14"),
        ("bem_movel_usado", True, "2027-02-14", "2027-08-14"),
        ("bem_movel_recondicionado", False, "2028-02-14", "2029-02-14"),
        ("servico", False, None, None),
        ("por_classificar", False, None, None),
        ("conteudo_digital", False, None, None),
    ]
    for kind, red, exp_p, exp_g in cases:
        g = compute(d, kind, reduced_agreed=red)
        ok = g["presuncao_termina"] == exp_p and g["garantia_termina"] == exp_g
        failed += 0 if ok else 1
        print("%-4s %-28s%s presuncao=%s fim=%s" %
              ("PASS" if ok else "FAIL", kind, " (acordo)" if red else "",
               g["presuncao_termina"], g["garantia_termina"]))

    print("\nrefusals and honesty")
    print("-" * 68)
    checks = [
        ("service produces NO dates",
         compute(d, "servico")["garantia_termina"] is None),
        ("service says why",
         "FORA do ambito" in compute(d, "servico")["base_legal"]),
        ("unclassified produces NO dates",
         compute(d, "por_classificar")["garantia_termina"] is None),
        ("default kind is por_classificar", compute(d)["tipo"] == "por_classificar"),
        ("invoice-date substitution is disclosed",
         any("DATA DA FATURA" in a for a in
             compute(d, "bem_movel_novo", date_is_invoice_date=True)["avisos"])),
        # INTENT: code says "Prazos calculados a partir da DATA DA FATURA" for
        # kinds with no dates; the check expects silence; opened spec: the capture,
        # art. 1.o, does not cover ordinary services; intended behaviour is to
        # claim no calculation that was not made, per this module's docstring.
        ("no dates, so no claim that dates were calculated",
         not any("DATA DA FATURA" in a for k in KINDS if KINDS[k].get("unsupported")
                 for a in compute(d, k, date_is_invoice_date=True)["avisos"])),
        ("presumption warning names the shift",
         any("prova passa a ser sua" in a for a in
             compute(d, "bem_movel_novo")["avisos"])),
        ("imovel gives both periods",
         compute(d, "bem_imovel")["garantia_termina_estrutural"] == "2036-02-14"),
        ("imovel presumption covers the whole period (art. 23.o n.o 4)",
         compute(d, "bem_imovel")["presuncao_termina_estrutural"] == "2036-02-14"
         and compute(d, "bem_imovel")["presuncao_termina_outros"] == "2031-02-14"
         and compute(d, "bem_imovel")["presuncao_termina"] is None),
        ("presumption never outlives the guarantee",
         all(compute(d, k, reduced_agreed=r)["presuncao_termina"] is None
             or compute(d, k, reduced_agreed=r)["garantia_termina"] is None
             or compute(d, k, reduced_agreed=r)["presuncao_termina"]
             <= compute(d, k, reduced_agreed=r)["garantia_termina"]
             for k in KINDS for r in (False, True))),
        ("unknown kind raises", _raises(lambda: compute(d, "gelado"))),
        ("29 Feb -> 28 Feb, not 1 Mar (CC art. 279)",
         compute(date(2024, 2, 29), "bem_movel_novo")["garantia_termina"] == "2027-02-28"),
        ("31 Jan + 1 month clamps to 28/29 Feb",
         _plus_months(date(2026, 1, 31), 1) == date(2026, 2, 28)),
        ("7 prerequisites presented", len(PREREQUISITOS) == 7),
        # INTENT: code tells every buyer rights lapse 2 years after the report; the
        # check expects 3 for immovables. DL 84/2021 art. 17.o n.o 1: "Os direitos
        # atribuidos ao consumidor nos termos do artigo 15.o caducam decorridos dois
        # anos a contar da data da comunicacao da falta de conformidade." art. 25.o
        # n.o 1: "Os direitos atribuidos ao consumidor nos termos do artigo anterior
        # caducam decorridos tres anos a contar da data da comunicacao da falta de
        # conformidade." Intended behaviour is each period for its own goods, per
        # those articles.
        ("immovables lapse 3 years after the report, movable goods 2",
         any("BEM MOVEL: 2 anos depois (art. 17.o n.o 1)" in p
             and "IMOVEL: 3 anos depois (art. 25.o n.o 1)" in p
             and "(art. 25.o n.o 2)" in p for p in PREREQUISITOS)),
        ("the 2-year lapse names its suspension (art. 17.o n.o 2)",
         any("art. 17.o n.o 1" in p and "art. 17.o n.o 2" in p and "suspende-se" in p
             for p in PREREQUISITOS)),
        ("used good, nobody answered: the agreement question is returned",
         "18 meses" in compute(d, "bem_movel_usado").get("requer_confirmacao", "")
         and any(a.startswith("POR CONFIRMAR") for a in
                 compute(d, "bem_movel_usado")["avisos"])
         and compute(d, "bem_movel_usado")["garantia_termina"] == "2029-02-14"),
        ("used good, answered either way: the question is not repeated",
         "requer_confirmacao" not in compute(d, "bem_movel_usado", reduced_agreed=True)
         and "requer_confirmacao" not in compute(d, "bem_movel_usado",
                                                 reduced_agreed=False)),
        ("movable good: the end date warns about suspension (art. 12.o n.o 4)",
         all(any("art. 12.o n.o 4" in a and "suspende-se" in a
                 for a in compute(d, k)["avisos"])
             for k in ("bem_movel_novo", "bem_movel_usado", "bem_movel_recondicionado"))),
        ("imovel: the end dates warn about suspension (art. 23.o n.o 3)",
         any("art. 23.o n.o 3" in a and "suspende-se" in a
             for a in compute(d, "bem_imovel")["avisos"])),
        ("movable good: digital elements are warned about, never computed",
         all(any("art. 12.o n.o 2" in a and "NAO" in a for a in compute(d, k)["avisos"])
             for k in ("bem_movel_novo", "bem_movel_usado", "bem_movel_recondicionado"))
         and "bem_com_elementos_digitais" not in KINDS and len(KINDS) == 7),
    ]
    for name, ok in checks:
        failed += 0 if ok else 1
        print("%-4s %s" % ("PASS" if ok else "FAIL", name))

    print("\nical export")
    print("-" * 68)
    rows = [{"descricao": "Portatil", "atcud": "JFHF6T5J-117", "data": "2026-02-14",
             "numero_documento": "FT 2026/117",
             "garantia": compute(d, "bem_movel_novo")},
            {"descricao": "Corte de cabelo", "atcud": "AAAA1111-9",
             "garantia": compute(d, "servico")}]
    ics, n = to_ical(rows)
    # Folded lines (RFC 5545) split words anywhere; unfold before reading text.
    text = ics.replace("\r\n ", "")
    twin = dict(rows[0], descricao="Telemovel")          # same invoice, same ATCUD
    twin_ics, twin_n = to_ical([rows[0], twin])
    twin_uids = [l for l in twin_ics.replace("\r\n ", "").split("\r\n")
                 if l.startswith("UID:")]
    no_atcud = {"descricao": "Radio", "atcud": None,
                "garantia": compute(d, "bem_movel_novo")}
    est_text = to_ical([dict(rows[0], garantia=compute(
        d, "bem_movel_novo", date_is_invoice_date=True))])[0].replace("\r\n ", "")
    imovel_text = to_ical([{"descricao": "Apartamento", "atcud": "BBBB2222-1",
                            "garantia": compute(d, "bem_imovel")}])[0].replace("\r\n ", "")
    used_text = to_ical([dict(rows[0], garantia=compute(d, "bem_movel_usado"))]
                        )[0].replace("\r\n ", "")
    agreed_text = to_ical([dict(rows[0], garantia=compute(
        d, "bem_movel_usado", reduced_agreed=True))])[0].replace("\r\n ", "")
    hostile = to_ical([dict(rows[0], descricao="Radio\rATTACH:x\r\nX-A:1\x07")]
                      )[0].replace("\r\n ", "")
    hostile_lines = hostile.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ical_checks = [
        # INTENT: code lets a bare CR through, so text after it starts a line; the
        # check expects one escaped line; RFC 5545 was not opened, the rule is the
        # one _ical_escape already applies to LF; intended behaviour is that no
        # receipt or description text can start a calendar line.
        ("a CR in the description cannot start a calendar line",
         "\x07" not in hostile and hostile.count("\r") == hostile.count("\r\n")
         and not [l for l in hostile_lines if l.startswith(("ATTACH", "X-A", "\\nX-A"))]
         and "Radio\\nATTACH:x\\nX-A:1" in hostile),
        # INTENT: code says "a partir de agora a prova e sua" in an event shown 30
        # days early; the check expects the deadline to be named; capture art. 13.o
        # n.os 1 and 4 say the burden moves once the term has run; intended
        # behaviour is that wording, per that article.
        ("a reminder shown 30 days early does not say the burden has moved",
         "A partir de agora" not in text
         and "Depois da data limite a prova e sua" in text
         and "SUMMARY:Fim da presuncao (prova passa a ser sua) em 2028-02-14 - Portatil"
         in text),
        # INTENT: code exports 3-year events for a used good without the open
        # question; the check expects it in both events; capture art. 12.o n.o 3
        # and 13.o n.o 3 give shorter terms under an agreement; intended behaviour
        # is to show the question, per those articles.
        ("used good, nobody answered: both events carry the question",
         used_text.count("DESCRIPTION:POR CONFIRMAR: Houve acordo") == 2
         and "POR CONFIRMAR" not in agreed_text and "POR CONFIRMAR" not in text),
        ("two rows with one ATCUD still get four distinct UIDs",
         twin_n == 4 and len(twin_uids) == 4 and len(set(twin_uids)) == 4),
        ("atcud=None does not crash the export",
         not _raises(lambda: to_ical([no_atcud])) and to_ical([no_atcud])[1] == 2
         and "UID:sem-atcud-" in to_ical([no_atcud])[0]),
        ("an estimated date is announced inside the event",
         est_text.count("DATA ESTIMADA: contada da data da fatura") == 2
         and est_text.count("(DATA ESTIMADA) - Portatil") >= 2
         and "DATA ESTIMADA" not in text),
        ("'no guarantee after this date' names the suspension (art. 12.o n.o 4)",
         "nao ha garantia legal\\, salvo se o prazo esteve suspenso" in text
         and "(art. 12.o n.o 4)" in text),
        ("imovel: both ends name the suspension (art. 23.o n.o 3)",
         imovel_text.count("(art. 23.o n.o 3)") == 2),
        # INTENT: code says only a suspension moves the end; the check expects the
        # repair too; DL 84/2021 art. 18.o n.o 4 (Diario da Republica, opened
        # 2026-12-29) says "Em caso de reparação, o bem reparado beneficia de um
        # prazo de garantia adicional de seis meses por cada reparação até ao limite
        # de quatro reparações"; intended behaviour is to say so and compute
        # nothing, per that article.
        ("movable good: the end names the 6 months per repair (art. 18.o n.o 4)",
         "adicional de seis meses por cada reparacao\\, ate ao limite de quatro "
         "reparacoes (art. 18.o n.o 4)" in text),
        # INTENT: code says nothing about a replaced good; the check expects it
        # named; DL 84/2021 art. 18.o n.o 6 (Diario da Republica, opened
        # 2026-12-29) says "Havendo substituição do bem, o profissional é
        # responsável por qualquer falta de conformidade que ocorra no bem
        # sucedâneo, nos termos do disposto no artigo 12.º"; intended behaviour is
        # to say so and compute nothing, per that article.
        ("movable good: the end names the replacement (art. 18.o n.o 6)",
         "ou o bem foi reparado ou substituido" in text
         and "nos termos do art. 12.o (art. 18.o n.o 6)" in text),
        # INTENT: same defect for immovables, which art. 18.o does not reach; art.
        # 23.o n.o 2 says "Havendo substituição do bem imóvel, o profissional é
        # responsável por qualquer falta de conformidade que ocorra no bem sucedâneo,
        # nos termos do disposto no número anterior"; intended behaviour is to name
        # the replacement, per that article.
        ("imovel: the structural end names the replacement (art. 23.o n.o 2), not art. 18.o",
         "bem sucedaneo\\, nos termos do n.o 1 (art. 23.o n.o 2)" in imovel_text
         and "art. 18.o" not in imovel_text and "art. 23.o" not in text),
        ("two events for the good, none for the service", n == 2),
        ("valid envelope", ics.startswith("BEGIN:VCALENDAR") and
         ics.rstrip().endswith("END:VCALENDAR")),
        ("CRLF line endings", "\r\n" in ics and "\n\n" not in ics),
        ("no line exceeds 75 octets",
         all(len(l.encode("utf-8")) <= 75 for l in ics.split("\r\n"))),
        ("both milestone dates present",
         "20280115" in ics and "20290115" in ics),
        ("uid is unique per event",
         len({l for l in ics.split("\r\n") if l.startswith("UID:")}) == 2),
        ("alarm attached", ics.count("BEGIN:VALARM") == 2),
        ("imovel exports BOTH guarantee ends, the 10-year one labelled structural",
         _imovel_ical_ok(d)),
    ]
    for name, ok in ical_checks:
        failed += 0 if ok else 1
        print("%-4s %s" % ("PASS" if ok else "FAIL", name))

    print("-" * 68)
    print("SELFTEST: %s" % ("PASS" if not failed else "FAIL (%d)" % failed))
    return 1 if failed else 0


def _raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Consumer-guarantee periods + iCal.")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(_selftest())
    ap.print_help()
    sys.exit(2)
