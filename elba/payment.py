"""Платёжный QR, ГОСТ Р 56042-2014, раздел 5.2 и приложение В."""
import re
from datetime import date
from decimal import Decimal
from uuid import UUID

from reportlab.graphics.barcode.qr import QrCode
from reportlab.graphics.barcode.qrencoder import QR8bitByte
from reportlab.lib.units import mm

from api import ElbaError

NUMBER_SIGN = "№"

def field(name, value, maximum):
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or not value.isprintable() or "|" in value):
        raise ElbaError(f"Проверьте поле {name} для платёжного QR (до {maximum} знаков, без вертикальной черты).")
    return value


def digits(name, value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ElbaError(f"Неверный формат поля {name} для платёжного QR.")
    return value


def bank_fields(seller, bank):
    details = bank["bank"]
    return {"Name": field("Name", seller, 160),
            "PersonalAcc": digits("PersonalAcc", bank.get("accountNumber"), r"[0-9]{20}"),
            "BankName": field("BankName", details.get("name"), 45),
            "BIC": digits("BIC", details.get("bik"), r"[0-9]{9}"),
            "CorrespAcc": digits("CorrespAcc", details.get("corrAccount"), r"[0-9]{1,20}")}


def payment_text(bill, seller, org, bank, total):
    fields = bank_fields(seller, bank)
    if org.get("inn"):
        fields["PayeeINN"] = digits("PayeeINN", org["inn"], r"[0-9]{10}|[0-9]{12}")
    if org.get("kpp"):
        fields["KPP"] = digits("KPP", org["kpp"], r"[0-9]{4}[0-9A-Z]{2}[0-9]{3}")
    kopecks = total * Decimal(100)
    if kopecks != kopecks.to_integral_value() or not 0 <= kopecks < 10**18:
        raise ElbaError("Сумма платёжного QR должна выражаться целым числом копеек до 18 цифр.")
    fields["Sum"] = str(int(kopecks))
    day = date.fromisoformat(bill["date"]).strftime("%d.%m.%Y")
    fields["Purpose"] = field("Purpose", f"Оплата по счёту {NUMBER_SIGN} {bill['number']} от {day}", 210)
    if bill.get("id"):
        fields["ElbaBillId"] = str(UUID(bill["id"]))
    return "ST00012|" + "|".join(f"{key}={value}" for key, value in fields.items())


def payment_qr(text):
    qr = QrCode([QR8bitByte(text.encode("utf-8"))], qrLevel="M", qrBorder=4)
    qr.qr.make()
    qr.width = qr.height = max(112, (qr.qr.getModuleCount() + 8) * .55 * mm)
    return qr
