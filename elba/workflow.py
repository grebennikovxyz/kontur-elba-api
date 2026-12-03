import re
import json
from contextlib import closing
from decimal import Decimal

from api import ElbaError, HttpError, MODELS, expand, validate
from invoice import amounts, attachment, font, money, render
from ledger import connect, digest, local_owner, once, request_seller, seller_policy, track, tracked
from payment import bank_fields, payment_text
from choices import menu, party_options, short
from bank_accounts import active_accounts, select_account

KINDS = {"bill": ("create_bills", "CreateBillRequest"), "act": ("create_acts", "CreateActRequest"),
         "delivery_note": ("create_delivery_notes", "CreateDeliveryNoteRequest"),
         "upd": ("create_universal_transfer_documents", "CreateUniversalTransferDocumentRequest")}


class ChooseSeller(ElbaError):
    pass


class ChooseContractor(ElbaError):
    def __init__(self, org, card, rows):
        super().__init__("Уточните, какую карточку контрагента использовать.")
        supplied = " · ".join(short(card[k], 80) for k in ("name", "inn", "kpp") if card.get(k))
        question = f"В поручении указано «{supplied}». Какую карточку использовать?"
        self.choice = dict(menu("contractor", question, party_options(rows)), organizationId=org)


def normal(value):
    return " ".join((value or "").casefold().replace("«", '"').replace("»", '"').split())


def contractor(client, org, card, selected=None):
    validate(expand(MODELS["CreateContractorRequest"]), card)
    if not card["name"].strip():
        raise ElbaError("Нужно название контрагента.")
    inn, kpp = card.get("inn"), card.get("kpp")
    if inn and not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
        raise ElbaError("В ИНН должно быть 10 или 12 цифр.")
    if kpp and not re.fullmatch(r"[0-9]{4}[0-9A-Z]{2}[0-9]{3}", kpp):
        raise ElbaError("Проверьте КПП.")
    name = normal(card["name"])
    identity = {"inn": inn} if inn else {"name": card["name"]}
    def matches():
        found = {}
        incomplete = {}
        for row in client.search(org, identity):
            if inn:
                if row.get("inn") != inn:
                    continue
                if kpp and not row.get("kpp"):
                    incomplete[row["id"]] = row
                    continue
                if kpp and kpp != row["kpp"]:
                    continue
            elif name not in (normal(row["name"]), normal(row.get("shortName"))):
                continue
            found[row["id"]] = row
        candidates = found or incomplete
        if selected and selected in candidates:
            return selected
        if candidates:
            row = next(iter(candidates.values()))
            names = {normal(row.get(key)) for key in ("name", "shortName")}
            if selected or len(candidates) > 1 or not found or name not in names:
                raise ChooseContractor(org, card, candidates.values())
            return row["id"]
        if selected:
            raise ElbaError("Выбранная карточка больше не соответствует реквизитам. Обновите поиск.")
        return None
    existing = matches()
    if existing:
        return {"id": existing, "source": "found"}
    key = digest([inn or name, kpp if inn else None])
    try:
        result = once(org, "contractor", key, card, lambda: client.call("create_contractors", organizationId=org, body=card))
    except HttpError as error:
        if error.status != 409:
            raise
        existing = matches()
        if not existing:
            raise
        return {"id": existing, "source": "found"}
    return {"id": result["id"], "source": "creation_receipt"}


def org_info(client, org=None):
    if org is None:
        rows = client.call("list_organizations", limit=2)["organizations"]
        if len(rows) == 1:
            return rows[0]
        if not rows:
            raise ElbaError("Этому ключу не доступна ни одна организация.")
        raise ChooseSeller("Уточните у пользователя, от какой организации оформить документ. Варианты доступны через list_sellers.")
    for row in client.pages("list_organizations", "organizations"):
        if row["id"] == org:
            return row
    raise ElbaError("Организация недоступна для этого ключа.")


def issuing_org(client, explicit, operation, request_id):
    bound = request_seller(operation, request_id)
    if explicit or bound:
        if explicit and bound and explicit != bound:
            raise ElbaError("Поручение уже связано с другим поставщиком.")
        return org_info(client, explicit or bound)
    rule = seller_policy(client)
    if rule["mode"] == "unconfigured":
        return org_info(client)
    rows = list(client.pages("list_organizations", "organizations"))
    if not rows:
        raise ElbaError("Этому ключу не доступна ни одна организация.")
    for row in rows:
        if row["id"] == rule.get("organizationId"):
            return row
    raise ChooseSeller("Уточните у пользователя, от какой организации оформить документ.")


def bank_info(client, org, bank_id=None, historical=False, reference=None):
    if not historical:
        return select_account(org, active_accounts(client, org), bank_id, reference)
    rows = client.pages("list_bank_accounts", "bankAccounts", organizationId=org)
    eligible = [b for b in rows if b["id"] == bank_id]
    if len(eligible) != 1:
        raise ElbaError("Выберите доступный банковский счёт через list_bank_accounts.")
    return eligible[0]


def profile(org, values=None, details=None):
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS seller (org TEXT PRIMARY KEY,name TEXT NOT NULL,bank TEXT)")
        if "details" not in {c[1] for c in conn.execute("PRAGMA table_info(seller)")}:
            conn.execute("ALTER TABLE seller ADD COLUMN details TEXT NOT NULL DEFAULT '{}'")
        old = conn.execute("SELECT name,bank,details FROM seller WHERE org=?", (org,)).fetchone() or (None,None,"{}")
        fields = json.loads(old[2])
        if values:
            fields.update(details or {})
            conn.execute("INSERT OR REPLACE INTO seller (org,name,bank,details) VALUES (?,?,?,?)",
                         (org, *values, json.dumps(fields, ensure_ascii=False)))
            return (*values,fields)
        return (old[0],old[1],fields)


def sellers(client):
    return {"policy":seller_policy(client), "organizations": [dict(row, name=profile(row["id"])[0]) for row in
                              client.pages("list_organizations", "organizations")]}


def pdf_inputs(client, org, seller_name, bank_id, *, historical=False, reference=None):
    saved_name, saved_bank, fields = profile(org["id"])
    seller = seller_name or saved_name
    if not seller or not seller.strip():
        raise ElbaError("Для PDF укажите название поставщика или сохраните его через set_seller_profile.")
    selected = bank_id if bank_id or reference is not None else saved_bank
    bank = bank_info(client, org["id"], selected, historical, reference)
    if not bank.get("accountNumber") or not all(bank["bank"].get(k) for k in ("name", "bik", "corrAccount")):
        raise ElbaError("У счёта поставщика неполные банковские реквизиты.")
    bank_fields(seller, bank)
    font()
    return seller, bank, fields


def bill_pdf(client, org, bill_id, seller_name=None):
    bill = client.call("get_bills", organizationId=org["id"], billId=bill_id)
    track(org["id"], bill_id, owner=local_owner(client), document=bill,
          seller=seller_name or profile(org["id"])[0] or org.get("inn"), verified=True)
    if not bill.get("bankAccountId"):
        raise ElbaError("В сохранённом счёте не указан банковский счёт поставщика.")
    seller, bank, fields = pdf_inputs(client, org, seller_name, bill["bankAccountId"], historical=True)
    if not bill.get("contractorId") or not bill.get("warehouseItems"):
        raise ElbaError("У сохранённого счёта отсутствует покупатель или позиции.")
    buyer = client.call("get_contractors", organizationId=org["id"], contractorId=bill["contractorId"])
    track(org["id"], bill_id, owner=local_owner(client), buyer=buyer.get("name"))
    file = attachment(render(bill, seller, org, bank, buyer, fields), bill_id)
    return dict(file, organizationId=org["id"], number=bill["number"], date=bill["date"])


def issue(client, *, kind, document, request_id, organizationId=None, contractor_card=None, seller_name=None, project=None,
          selected_contractor_id=None, work_context=None, bank_ref=None):
    op, model = KINDS[kind]
    org = issuing_org(client, organizationId, op, request_id)
    body = dict(document)
    validate(expand(MODELS[model]), body)
    rows = body.get("warehouseItems")
    if not rows or any(row.get("price") is None or row["quantity"] <= 0 or not row["productName"].strip() for row in rows):
        raise ElbaError("Для документа нужны позиции с наименованием, количеством и ценой.")
    if bool(contractor_card) == bool(body.get("contractorId")):
        raise ElbaError("Укажите карточку покупателя или contractorId.")
    if selected_contractor_id and not contractor_card:
        raise ElbaError("Для проверки выбора нужны исходные реквизиты покупателя.")
    taxable = body.get("status") == "status1" if kind == "upd" else bool(body.get("withNDS"))
    if any((taxable and not row.get("ndsRate")) or (not taxable and row.get("ndsRate") not in (None, "withoutNds")) for row in rows):
        raise ElbaError("Проверьте режим НДС и ставку каждой позиции.")
    if not taxable and body.get("sumsWithNDS"):
        raise ElbaError("Признак включённого НДС требует документа с НДС.")
    if not body.get("withDiscount") and any(row.get("discount") for row in rows):
        raise ElbaError("При скидке укажите withDiscount.")
    request_seller(op, request_id, org["id"])
    if kind == "bill":
        seller_name, bank, _ = pdf_inputs(client, org, seller_name, body.get("bankAccountId"), reference=bank_ref)
        draft = {**body, "number": body.get("number") or "1", "sumsWithNds": body.get("sumsWithNDS")}
        payment_text(draft, seller_name, org, bank, sum((amounts(draft, row)[0] for row in rows), Decimal(0)))
        body["bankAccountId"] = bank["id"]
    elif bank_ref is not None or body.get("bankAccountId"):
        body["bankAccountId"] = bank_info(client, org["id"], body.get("bankAccountId"), reference=bank_ref)["id"]
    if contractor_card:
        body["contractorId"] = contractor(client, org["id"], contractor_card, selected_contractor_id)["id"]
    result = once(org["id"], op, request_id, body, lambda: client.call(op, organizationId=org["id"], body=body))
    if kind != "bill":
        return {"document_id": result["id"], "kind": kind}
    bill_id = result["id"]
    try:
        track(org["id"], bill_id, project, owner=local_owner(client), document=body, seller=seller_name,
              work_context=work_context, initial=True)
        return bill_pdf(client, org, bill_id, seller_name)
    except Exception:
        return {"bill_id": bill_id, "organizationId":org["id"], "pdf_pending": True,
                "message": "Счёт создан. Для получения файла вызовите invoice_pdf с этим bill_id."}


def from_bill(client, args):
    org = args["organizationId"]
    original = client.call("get_bills", organizationId=org, billId=args["bill_id"])
    if original["status"] == "rejected":
        raise ElbaError("Исходный счёт отменён.")
    kind = args["kind"]
    rows = [{k: v for k, v in row.items() if k in ("productName", "unitName", "quantity", "price", "ndsRate", "discount") and v is not None}
            for row in original.get("warehouseItems") or []]
    if kind == "upd":
        types = args.get("product_types") or []
        if len(types) != len(rows):
            raise ElbaError("Для УПД укажите product_types по одной записи на позицию.")
        for row, product_type in zip(rows, types):
            row["productType"] = product_type
    body = {k: original[k] for k in ("contractorId", "withDiscount", "bankAccountId") if original.get(k) is not None}
    if "bank_ref" in args or "bankAccountId" in args:
        body.pop("bankAccountId", None)
        if "bankAccountId" in args:
            body["bankAccountId"] = args["bankAccountId"]
    if original.get("sumsWithNds") is not None:
        body["sumsWithNDS"] = original["sumsWithNds"]
    if kind == "upd":
        body["status"] = "status1" if original.get("withNDS") else "status2"
    else:
        body["withNDS"] = bool(original.get("withNDS"))
    if kind != "bill":
        body.update(reasonName="Счёт", reasonDate=original["date"], reasonNumber=original["number"])
    else:
        for key in ("comment", "templateId"):
            if original.get(key):
                body[key] = original[key]
        if original.get("placeholderItems"):
            body["placeholderItems"] = [{k: tag[k] for k in ("name","value")} for tag in original["placeholderItems"]]
    body.update(date=args["date"], warehouseItems=rows)
    if "number" in args:
        body["number"] = args["number"]
    return issue(client, kind=kind, document=body, request_id=args["request_id"], organizationId=org,
                 seller_name=args.get("seller_name"), project=args.get("project"), work_context=args.get("work_context"),
                 bank_ref=args.get("bank_ref"))


def portfolio(client, org, project=None, date_from=None, date_to=None, status=None,
              number=None, contractor_id=None, with_balances=False):
    if date_from and date_to and date_to < date_from:
        raise ElbaError("Окончание периода раньше начала.")
    rows = []
    totals = {}
    paid = {}
    if with_balances:
        offset = 0
        while True:
            news = client.call("list_document_news", organizationId=org, offset=offset, limit=1000)["news"]
            for event in sorted(news, key=lambda event: event["id"]):
                if event["newsType"] == "billPaymentNews":
                    item = event["newsContent"]
                    paid[item["billId"]] = item
            if len(news) < 1000:
                break
            next_offset = max(event["id"] for event in news) + 1
            if next_offset <= offset:
                raise ElbaError("Лента оплат вернула повторную страницу.")
            offset = next_offset
    supplier_name = profile(org)[0]
    for bill_id, tag in tracked(org, project):
        bill = client.call("get_bills", organizationId=org, billId=bill_id)
        track(org, bill_id, owner=local_owner(client), document=bill, seller=supplier_name, verified=True)
        if ((date_from and bill["date"] < date_from) or (date_to and bill["date"] > date_to)
                or (status and bill["status"] != status) or (number and bill["number"] != number)
                or (contractor_id and bill.get("contractorId") != contractor_id)):
            continue
        total = sum((amounts(bill, row)[0] for row in bill.get("warehouseItems") or []), Decimal(0))
        state = bill["status"]
        totals[state] = totals.get(state, Decimal(0)) + total
        entry = {"bill_id": bill_id, "project": tag, "number": bill["number"], "date": bill["date"],
                 "status": state, "invoice_total": money(total)}
        if with_balances:
            event = paid.get(bill_id)
            balance = None
            if state in ("paid", "rejected"):
                balance = Decimal(0)
            elif event and event["billStatus"] == state and Decimal(str(event["billSum"])) == total:
                balance = max(Decimal(0), total - Decimal(str(event["relatedPaymentsSum"])))
            elif state == "notPaid":
                balance = total
            entry["outstanding"] = money(balance) if balance is not None else None
        rows.append(entry)
    return {"bills": rows, "invoice_totals_by_status": {s: money(v) for s,v in totals.items()}}
