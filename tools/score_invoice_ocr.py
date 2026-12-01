"""Score saved OCR drafts against manually verified invoice transcriptions.

Both directories contain one JSON file per invoice with the same filename.
Transcribe the printed title including packaging, unit, quantity and amount
into each row (pos, unit, qty, gross). A blank deliveryAddress is allowed only
when the original has no delivery address. Rows are compared in printed order.
"""
import argparse
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import unicodedata

HEADER_FIELDS = ("supplier", "buyer", "deliveryAddress", "number", "date", "total")
ROW_FIELDS = ("pos", "unit", "qty", "gross")
MONEY_FIELDS = {"total", "gross"}


def normalize(value, field):
    if field in MONEY_FIELDS or field == "qty":
        try:
            number = Decimal("".join(str(value).split()).replace(",", "."))
            return number if number.is_finite() else None
        except InvalidOperation:
            return None
    text = unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е")
    return " ".join(re.sub(r'[«»“”„"]', "", text).split())


def compare(reference, draft):
    mismatches = []

    def compare_fields(fields, expected, actual, path=""):
        for field in fields:
            value = normalize(expected[field], field)
            if value is None or value == "" and field != "deliveryAddress":
                raise ValueError(f"В эталоне отсутствует {path}{field}")
            if field not in actual or normalize(actual[field], field) != value:
                mismatches.append(path + field)

    compare_fields(HEADER_FIELDS, reference, draft)
    rows = reference["rows"]
    if not rows:
        raise ValueError("В эталоне нет товарных строк")
    recognized = draft.get("rows", [])
    if len(rows) != len(recognized):
        mismatches.append("rows.length")
    for i, row in enumerate(rows):
        compare_fields(ROW_FIELDS, row, recognized[i] if i < len(recognized) else {}, f"rows[{i}].")
    return mismatches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path, help="Каталог проверенных вручную эталонов")
    parser.add_argument("drafts", type=Path, help="Каталог результатов распознавания")
    args = parser.parse_args()
    files = sorted(args.reference.glob("*.json"))
    if not files:
        parser.error("В каталоге эталонов нет JSON-файлов")
    results = {}
    for file in files:
        draft = args.drafts / file.name
        try:
            results[file.name] = compare(json.loads(file.read_text(encoding="utf-8")),
                                         json.loads(draft.read_text(encoding="utf-8")) if draft.is_file() else {})
        except (KeyError, ValueError, TypeError) as error:
            parser.error(f"{file.name}: {error}")
    passed = sum(not failures for failures in results.values())
    print(json.dumps({"documents": len(files), "fully_correct": passed,
                      "percent": round(100 * passed / len(files), 2), "mismatches": results},
                     ensure_ascii=False, indent=2))
    return int(10 * passed < 9 * len(files))


if __name__ == "__main__":
    raise SystemExit(main())
