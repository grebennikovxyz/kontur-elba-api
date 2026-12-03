"""A private printable copy of a saved Elba bill, with no publication step."""
import base64
import os
import tempfile
from decimal import Decimal, ROUND_HALF_UP
from datetime import date
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

from num2words import num2words
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from api import ElbaError
from ledger import state_dir
from payment import NUMBER_SIGN, payment_qr, payment_text

FONT_LOCK = Lock()


def font():
    with FONT_LOCK:
        if "ElbaSans" not in pdfmetrics.getRegisteredFontNames():
            candidates = [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf",
                          Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
                          Path("/System/Library/Fonts/Supplemental/Arial.ttf")]
            face = next((p for p in candidates if p.is_file()), None)
            if not face:
                raise ElbaError("Для кириллического PDF установите Arial или DejaVu Sans.")
            bold = {"arial.ttf":"arialbd.ttf", "Arial.ttf":"Arial Bold.ttf", "DejaVuSans.ttf":"DejaVuSans-Bold.ttf"}[face.name]
            bold_face = face.with_name(bold)
            pdfmetrics.registerFont(TTFont("ElbaBold", str(bold_face if bold_face.is_file() else face)))
            pdfmetrics.registerFont(TTFont("ElbaSans", str(face)))
    return "ElbaSans"


def money(amount):
    return format(amount.quantize(Decimal(".01"), rounding=ROUND_HALF_UP), ",.2f").replace(",", " ").replace(".", ",")


def amounts(bill, item):
    def cents(val):
        return val.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    price, quantity = (Decimal(str(item[k])) for k in ("price", "quantity"))
    discount = Decimal(str(item.get("discount") or 0)) if bill.get("withDiscount") else Decimal(0)
    rate = item.get("ndsRate", "withoutNds") if bill.get("withNDS") else "withoutNds"
    pct = Decimal(rate.removeprefix("nds")) if rate != "withoutNds" else Decimal(0)
    base = cents(price * quantity * (1 - discount / 100))
    included = bool(bill.get("sumsWithNds"))
    tax = cents(base * pct / (100 + pct if included else 100))
    total = base if included else base + tax
    if item.get("sum") is not None and cents(Decimal(str(item["sum"]))) not in (base, total):
        raise ElbaError("Сумма позиции расходится с данными Эльбы. Проверьте скидку и НДС в счёте.")
    return total, tax, ("без НДС" if rate == "withoutNds" else f"{pct}%"), discount


def render(bill, seller, organization, bank, buyer, details=None):
    face = font()
    details = details or {}
    def p(text, size=9, align=0, bold=False):
        style = ParagraphStyle("invoice", fontName="ElbaBold" if bold else face, fontSize=size,
                               leading=size*1.2, alignment=align, splitLongWords=True)
        return Paragraph(escape(str(text)).replace("\n", "<br/>"), style)

    width = 537
    def grid(data, widths, commands=(), **kw):
        table = Table(data, colWidths=widths, hAlign="LEFT", **kw)
        table.setStyle(TableStyle([
            ("VALIGN", (0,0), (-1,-1), "TOP"), ("LEFTPADDING", (0,0), (-1,-1), 4),
            ("RIGHTPADDING", (0,0), (-1,-1), 4), ("TOPPADDING", (0,0), (-1,-1), 2),
            ("BOTTOMPADDING", (0,0), (-1,-1), 2), *commands]))
        return table

    day = date.fromisoformat(bill["date"])
    months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    title = f"Счёт на оплату {NUMBER_SIGN} {bill['number']} от {day.day} {months[day.month-1]} {day.year}"
    stream = BytesIO()
    doc = SimpleDocTemplate(stream, pagesize=A4, leftMargin=23, rightMargin=23, topMargin=30,
                            bottomMargin=30, title=title, author=seller)
    header = [p(seller), Spacer(1, 8)]
    if details.get("address"):
        header.extend([p(details["address"]), Spacer(1, 8)])
    for key, label in [("phone","Телефон"), ("email","Эл. почта"), ("website","Сайт")]:
        if details.get(key):
            header.append(p(f"{label}: {details[key]}"))
    content = [grid([[header]], [width], minRowHeights=[116])]
    b = bank["bank"]
    account_label = f"Сч. {NUMBER_SIGN}"
    content.append(grid([
        [p(b["name"]), "", p("БИК"), p(b["bik"])],
        ["", "", p(account_label), p(b["corrAccount"])],
        [p("Банк получателя",8), "", "", ""],
        [p(f"ИНН   {organization.get('inn') or ''}"), p(f"КПП   {organization.get('kpp') or ''}"),
         p(account_label), p(bank["accountNumber"])],
        [p(seller), "", "", ""],
        [p("Получатель",8), "", "", ""]],
        [157,162,44,174], [
            ("BOX",(0,0),(-1,-1),.6,colors.black),
            ("SPAN",(0,0),(1,1)), ("SPAN",(0,2),(1,2)), ("SPAN",(0,4),(1,4)),
            ("SPAN",(3,1),(3,2)), ("SPAN",(3,3),(3,5)),
            ("LINEBEFORE",(2,0),(2,5),.5,colors.black), ("LINEBEFORE",(3,0),(3,5),.5,colors.black),
            ("LINEBEFORE",(1,3),(1,3),.5,colors.black),
            ("LINEABOVE",(2,1),(3,1),.5,colors.black), ("LINEABOVE",(0,3),(3,3),.6,colors.black)],
        minRowHeights=[17,16,16,17,16,16]))
    price_label = "Цена без НДС" if bill.get("withNDS") and not bill.get("sumsWithNds") else "Цена"
    rows = [[p(v, align=1) for v in (NUMBER_SIGN, "Товары (работы, услуги)", "Кол-во", "Ед.", price_label, "Сумма")]]
    total = Decimal(0)
    taxes = {}
    for index, item in enumerate(bill["warehouseItems"], 1):
        line, tax, rate, discount = amounts(bill, item)
        total += line
        taxes[rate] = taxes.get(rate, Decimal(0)) + tax
        description = [item["productName"]]
        if discount:
            description.append(f"Скидка {discount}%")
        if bill.get("withNDS"):
            description.append("Без НДС" if rate == "без НДС" else f"НДС {rate}")
        price = Decimal(str(item["price"]))
        unit_price = format(price, "f").replace(".", ",") if price != price.quantize(Decimal(".01")) else money(price)
        values = (index, "\n".join(description), str(item["quantity"]).replace(".", ","), item["unitName"], unit_price, money(line))
        rows.append([p(v, align=(1,0,2,1,2,2)[i]) for i,v in enumerate(values)])
    qr = payment_qr(payment_text(bill, seller, organization, bank, total))
    customer = ", ".join([buyer["name"], *[f"{label} {buyer[k]}" for k,label in
                         (("inn","ИНН"),("kpp","КПП")) if buyer.get(k)], *([buyer["address"]] if buyer.get("address") else [])])
    parties = grid([[p("Поставщик:"), p(seller)], [p("Покупатель:"),p(customer)]],
                   [64, width-64-qr.width-91])
    block = grid([[parties, qr, [p("Оплата по QR",9,bold=True), Spacer(1,5),
                               p("Отсканируйте код с помощью банковского приложения",8)]]],
                 [width-qr.width-91, qr.width, 91], [
                     ("LEFTPADDING",(0,0),(1,0),0), ("RIGHTPADDING",(0,0),(1,0),0),
                     ("VALIGN",(2,0),(2,0),"MIDDLE")])
    content.extend([Spacer(1,18), p(title,14.5,1,True), Spacer(1,12), block, Spacer(1,18)])
    items = LongTable(rows, colWidths=[25,278,53,46,64,71], repeatRows=1, splitInRow=1, hAlign="LEFT")
    items.setStyle(TableStyle([("GRID",(0,0),(-1,-1),.55,colors.black),("VALIGN",(0,0),(-1,-1),"TOP"),
                               ("TOPPADDING",(0,0),(-1,-1),2),("BOTTOMPADDING",(0,0),(-1,-1),2),
                               ("LEFTPADDING",(0,0),(-1,-1),4),("RIGHTPADDING",(0,0),(-1,-1),4)]))
    content.extend([items, Spacer(1,10)])
    summary = [[p("Итого к оплате:",align=2,bold=True),p(money(total),align=2,bold=True)]]
    for rate, value in taxes.items():
        summary.append([p("В том числе НДС:" if rate=="без НДС" else f"В том числе НДС {rate}:",align=2),
                        p("Без НДС" if rate=="без НДС" else money(value),align=2)])
    words = num2words(total, lang="ru", to="currency", currency="RUB", cents=False, separator=" ").capitalize()
    closing = [grid(summary,[width-86,86]),Spacer(1,16),p("Всего к оплате: "+words+".",10),
               Spacer(1,6),HRFlowable(width="100%", thickness=1.2, color=colors.black)]
    content.append(KeepTogether(closing))
    if bill.get("comment"):
        content.extend([Spacer(1,8),p(bill["comment"])])
    for tag in bill.get("placeholderItems") or []:
        content.append(p(f"{tag['name']} — {tag['value']}"))
    content.append(KeepTogether([Spacer(1,48),grid([
        [p("Поставщик"),p(details.get("signer_role",""),align=1),"",p(details.get("signer_name",""),align=1)],
        ["",p("должность",8,1),p("подпись",8,1),p("расшифровка подписи",8,1)]],
        [74,193,121,149], [("LINEBELOW",(1,0),(-1,0),.45,colors.black)])]))
    doc.build(content)
    return stream.getvalue()


def attachment(data, bill_id):
    folder = state_dir() / "pdf"
    folder.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, prefix="invoice-", suffix=".pdf", delete=False) as out:
        out.write(data)
        path = Path(out.name)
    return {"bill_id": bill_id, "file": str(path), "mimeType": "application/pdf",
            "uri": path.as_uri(), "blob": base64.b64encode(data).decode("ascii")}
