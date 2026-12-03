"""Public EGRUL/EGRIP search by tax ID, independent of Elba authentication."""
import http.client
import json
import re
import time
from urllib.parse import urlencode

from api import ElbaError


def lookup(inn):
    if not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
        raise ElbaError("Для поиска в ФНС нужен ИНН из 10 или 12 цифр.")
    def request(method, path, data=None):
        conn = http.client.HTTPSConnection("egrul.nalog.ru", timeout=10)
        try:
            conn.request(method, path, data, {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ElbaError(f"ФНС вернула HTTP {response.status}.")
            raw = response.read(262145)
            if len(raw) > 262144:
                raise ElbaError("Слишком большой ответ реестра.")
            return json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError):
            raise ElbaError("Реестр ФНС временно недоступен.") from None
        finally:
            conn.close()
    pending = request("POST", "/", urlencode({"query": inn}))
    ticket = pending.get("t") or ""
    if pending.get("captchaRequired") or not re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", ticket):
        raise ElbaError("ФНС не приняла поиск или требует проверку. Используйте карточку покупателя.")
    for _ in range(6):
        result = request("GET", "/search-result/" + ticket)
        if "rows" in result:
            keys = {"n":"name", "c":"shortName", "i":"inn", "p":"kpp", "o":"ogrn", "k":"entityType",
                    "r":"registered", "e":"terminated", "g":"head", "rn":"region"}
            return {"entries": [{label: row[field] for field, label in keys.items() if row.get(field)}
                                for row in result["rows"] if row.get("i") == inn]}
        time.sleep(.5)
    raise ElbaError("ФНС не успела вернуть результат.")
