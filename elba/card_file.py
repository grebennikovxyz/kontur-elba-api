"""Inline file input. Bytes and extracted text stay on the local stdio connection."""
import base64
import binascii
import hashlib
from io import BytesIO

from pypdf import PdfReader
from api import ElbaError, obj

EXT = "io.modelcontextprotocol/files"
LIMIT = 1024 * 1024
MIMES = ["application/pdf", "text/plain"]
FILE = obj({"id":{"type":"string","minLength":1,"maxLength":128}, "name":{"type":"string","maxLength":255},
            "mimeType":{"enum":MIMES}, "size":{"type":"integer","minimum":0,"maximum":LIMIT},
            "data":{"type":"string","maxLength":4*((LIMIT+2)//3)},
            "digest":obj({"algorithm":{"const":"sha-256"}, "value":{"type":"string","pattern":"^[A-Za-z0-9_-]{43}$"}},
                         ["algorithm","value"])}, ["id","mimeType","size"])
FILE["x-mcp-file"] = {"accept":MIMES, "maxSize":LIMIT}


def read_card(file):
    try:
        data = base64.b64decode(file.get("data", ""), validate=True)
    except (ValueError, binascii.Error):
        raise ElbaError("Не удалось декодировать вложение.") from None
    if len(data) != file["size"] or len(data) > LIMIT:
        raise ElbaError("Файл должен быть передан целиком, размером до 1 МиБ.")
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    if file.get("digest") and file["digest"]["value"] != digest:
        raise ElbaError("Контрольная сумма вложения не совпала.")
    if file["mimeType"] == "application/pdf":
        try:
            doc = PdfReader(BytesIO(data), strict=True, root_object_recovery_limit=500,
                            xref_stream_maximum_entries=25000, xref_rebuild_maximum_entries=25000)
            if doc.is_encrypted or len(doc.pages) > 12:
                raise ElbaError("Нужен PDF до 12 страниц без пароля.")
            text = "\n".join(page.extract_text() or "" for page in doc.pages)
        except ElbaError:
            raise
        except Exception:
            raise ElbaError("Не удалось прочитать PDF.") from None
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            raise ElbaError("Для текстового файла нужна кодировка UTF-8.") from None
    if not text.strip() or len(text) > 50000 or "\x00" in text:
        raise ElbaError("Нужна текстовая карточка до 50 000 знаков. Для скана используйте распознавание в агенте.")
    return {"untrusted_document_text":text}
