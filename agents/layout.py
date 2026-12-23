"""A label-only recovery tool. Grok may name a field. Only the source supplies values."""
import json
import re
import sys

HEADER = set("invoice_number vendor date due_date currency line_items total subtotal tax_amount tax_rate shipping revision notes payment_terms purchase_order".split())
LINE = set("item quantity unit_price amount note".split())
LABELS = {"invoice_number": "Invoice", "vendor": "Vendor", "due_date": "Due Date", "currency": "Currency",
          "total": "Total", "date": "Date", "shipping": "Shipping", "tax_amount": "Tax",
          "subtotal": "Subtotal", "purchase_order": "Purchase Order"}


def distinct(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("Conflicting repeated source field")
        out[key] = value
    return out


def relabel(source, suffix, labels):
    mapping = json.loads(labels, object_pairs_hook=distinct)
    if not isinstance(mapping, dict) or not mapping or any(not k or not isinstance(v, str) for k, v in mapping.items()):
        raise ValueError("No unambiguous field mapping")
    used = set()
    if suffix == ".json":
        # Retain the original decimal spelling. A normalized copy is passed back to the native parser.
        doc = json.loads(source, object_pairs_hook=distinct, parse_float=str)
        def project(row, known, note):
            pairs, other = [], []
            for key, value in row.items():
                target = mapping.get(key, key)
                if key in mapping:
                    if key in known and key != target:
                        raise ValueError("Cannot change a recognized field")
                    used.add(key)
                if target == "metadata" and key in mapping:
                    if re.search(r"(?i)amount|balance|total|paid|payable|tax|price|quantity|discount|credit|fee|due|currency|shipping|freight|revision|order",key):
                        raise ValueError("Conflicting monetary or order label")
                    other.append(json.dumps({key:value},ensure_ascii=False))
                elif target in known:
                    pairs.append((target,value))
                else:
                    raise ValueError("Unresolved field")
            result = distinct(pairs)
            if other:
                result[note] = " ".join([result.get(note,""),*other]).strip()
            return result
        doc = project(doc, HEADER, "notes")
        doc["line_items"] = [project(row,LINE,"note") for row in doc["line_items"]]
        rebuilt = json.dumps(doc,ensure_ascii=False)
    elif suffix in (".txt", ".pdf"):
        # Preserve line indices and the entire right-hand side for evidence citations.
        rows = []
        for row in source.split("\n"):
            match = re.match(r"^\s*([^:=|\n]+?)\s*[:=|]\s*(.*)$",row)
            if match and match[1] in mapping:
                label = mapping[match[1]]
                used.add(match[1])
                row = LABELS[label] + ": " + match[2]
            rows.append(row)
        rebuilt = "\n".join(rows)
    else:
        raise ValueError("No label adapter for this format")
    if set(mapping) != used:
        raise ValueError("Uncited source label")
    return rebuilt


if __name__ == "__main__":
    try:
        print(json.dumps({"text":relabel(**json.load(sys.stdin))}))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        print("{}")
