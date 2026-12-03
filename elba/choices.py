"""Single-select questions rendered by the current messaging gateway."""


def short(value, limit):
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def party_options(rows):
    options = []
    for row in rows:
        name = short(row.get("name") or row.get("shortName") or "Организация", 72)
        tax = [label + " " + short(row[key], 16) for key, label in (("inn", "ИНН"), ("kpp", "КПП")) if row.get(key)]
        description = " · ".join([name, *tax, *([short(row["address"], 80)] if row.get("address") else [])])
        suffix = row.get("kpp") or row.get("inn")
        title = short(name, 21) + " · " + short(suffix, 12) if suffix else name
        options.append((row["id"], title, description))
    counts = {}
    for _, _, detail in options:
        counts[detail] = counts.get(detail, 0) + 1
    return [(value, title, detail if counts[detail] == 1 else detail + " · ID " + value)
            for value, title, detail in options]


def menu(field, question, options):
    # Both gateways support at most four single-select buttons per question.
    size = 2 if len(options) > 4 else 4
    pages = []
    for offset in range(0, len(options), size):
        lines = [question]
        answers = {}
        for index, (value, title, detail) in enumerate(options[offset:offset + size], offset + 1):
            label = f"{index}. {short(title, 36)}"
            lines.append(f"{index}. {detail}")
            answers[label] = {"value": value}
        page_number = len(pages) + 1
        if offset:
            answers["Назад"] = {"page": page_number - 1}
        if offset + size < len(options):
            answers["Дальше"] = {"page": page_number + 1}
        if len(answers) == 1:
            answers["Отмена"] = {"cancel": True}
        prompt = "\n".join(lines)
        labels = list(answers)
        pages.append({"answers": answers,
                      "reply_markup": {"keyboard": [[{"text": label}] for label in labels],
                                       "one_time_keyboard": True, "resize_keyboard": True, "selective": True},
                      "ask_user": {"questions": [{"id": field, "header": "Выбор", "question": prompt,
                                                  "options": [{"label": label} for label in labels]}]},
                      "clarify": {"questions": [{"question": prompt, "choices": labels}]}})
    return {"status": "choice_required", "field": field, "question": question, "pages": pages}
