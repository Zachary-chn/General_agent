"""Compare or summarize explicit local tables. No install, glob, SQL input or cache."""

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter
from decimal import Decimal, localcontext
from pathlib import Path


def filename(name, suffixes):
    if not re.fullmatch(r"[\w-][\w. -]{0,119}", name):
        raise ValueError("expected a single filename")
    path = Path(name)
    if path.is_symlink() or path.suffix.lower() not in suffixes:
        raise ValueError("invalid file type or link")
    return path


def rows(path, sheet):
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as source:
            yield from csv.reader(source, strict=True)
        return
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if sheet is None and len(book.sheetnames) != 1:
            raise ValueError(
                "specify --sheet from "
                + json.dumps(book.sheetnames, ensure_ascii=False)
            )
        tab = book[sheet] if sheet else book.active
        for row in tab:
            if any(c.data_type in {"f", "e"} for c in row):
                raise ValueError("export calculated cells as values before analysis")
            yield ["" if c.value is None else str(c.value) for c in row]
    finally:
        book.close()


def amount(cell):
    if cell == "":
        return None
    if not re.fullmatch(r"[+-]?[0-9]{1,24}(?:\.[0-9]{1,12})?", cell):
        raise ValueError("expected plain decimal values or empty cells")
    return Decimal(cell)


def load(path, sheet, key, value, engine):
    source = rows(path, sheet)
    try:
        columns = next(source, [])
        if not columns or not all(columns) or len(set(columns)) != len(columns):
            raise ValueError("expected a unique nonempty header row")
        if key and key not in columns or value and value not in columns:
            raise ValueError("requested column not found")
        if value and not key:
            raise ValueError("--value requires --key")
        samples = []
        missing = Counter()
        groups = {}
        total = Decimal(0)
        count = 0
        numeric = 0
        for count, row in enumerate(source, 1):
            if len(row) != len(columns):
                raise ValueError(f"record {count} does not match header width")
            fields = dict(zip(columns, row))
            missing.update(k for k, cell in fields.items() if cell == "")
            if len(samples) < 2:
                samples.append([cell[:80] for cell in row])
            if not key:
                continue
            name = fields[key]
            group = groups.setdefault(name, {"rows": 0, "missing": 0, "sum": None})
            group["rows"] += 1
            if value:
                number = amount(fields[value])
                if number is None:
                    group["missing"] += 1
                else:
                    numeric += 1
                    total += number
                    group["sum"] = (group["sum"] or Decimal(0)) + number
    finally:
        source.close()

    info = {
        "file": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "columns": columns,
        "rows": count,
        "missing": dict(missing),
        "sample": samples,
    }
    if path.suffix.lower() == ".xlsx":
        info["sheet"] = sheet or "(only sheet)"
    if key:
        row_check = sum(g["rows"] for g in groups.values())
        info.update(
            key=key,
            grouped_rows=row_check,
            distinct_keys=len(groups),
            duplicate_keys=sum(g["rows"] > 1 for g in groups.values()),
        )
        if row_check != count:
            raise ValueError("group row counts do not balance")
    if value:
        subtotal = sum(g["sum"] for g in groups.values() if g["sum"] is not None)
        if engine == "duckdb":
            subtotal = duckdb_check(groups)
        if subtotal != total:
            raise ValueError("group totals do not balance")
        info.update(
            value=value,
            total=total if numeric else None,
            grouped_total=subtotal if numeric else None,
            engine=engine,
        )
    return info, groups


def duckdb_check(groups):
    """Independently verify group sums using only preinstalled in-memory DuckDB."""
    import duckdb

    with duckdb.connect(":memory:", config={"enable_external_access": False}) as db:
        db.execute("CREATE TABLE groups_to_check (subtotal DECIMAL(38,12))")
        values = [(g["sum"],) for g in groups.values() if g["sum"] is not None]
        if values:
            db.executemany("INSERT INTO groups_to_check VALUES (?)", values)
        return db.execute("SELECT sum(subtotal) FROM groups_to_check").fetchone()[
            0
        ] or Decimal(0)


def compare(left, right):
    for name in sorted(left.keys() | right.keys()):
        a, b = left.get(name), right.get(name)
        flags = []
        if not name:
            flags.append("missing_key")
        if a is None or b is None:
            flags.append("right_only" if a is None else "left_only")
        if any(group and group["rows"] > 1 for group in (a, b)):
            flags.append("duplicate")
        if any(group and group["missing"] for group in (a, b)):
            flags.append("missing_value")
        if a and b and a["sum"] != b["sum"]:
            flags.append("different")
        if flags:
            yield {
                "key": name,
                "status": "|".join(flags),
                "left_rows": (a or {}).get("rows"),
                "right_rows": (b or {}).get("rows"),
                "left_sum": (a or {}).get("sum"),
                "right_sum": (b or {}).get("sum"),
            }


def export(path, results, columns):
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in results:
            key = row["key"]
            if key.lstrip().startswith(("=", "+", "-", "@")) or key.startswith(
                ("\t", "\r", "\n")
            ):
                row = {**row, "key": "'" + key}
            writer.writerow(row)


def run(args):
    files = [filename(name, {".csv", ".xlsx"}) for name in args.files]
    if len(set(files)) != len(files):
        raise ValueError("duplicate input")
    target = filename(args.output, {".csv"}) if args.output else None
    if target in files:
        raise ValueError("output must differ from inputs")
    if args.action == "inspect":
        if target:
            raise ValueError("inspect only returns stdout")
    elif not args.key or not args.value:
        raise ValueError("set --key and --value")
    elif len(files) != (2 if args.action == "compare" else 1):
        raise ValueError("compare requires two tables, group requires one")
    tables, groups = {}, []
    for i, path in enumerate(files):
        key = args.right_key if i == 1 and args.right_key else args.key
        value = args.right_value if i == 1 and args.right_value else args.value
        info, data = load(path, args.sheet, key, value, args.engine)
        if args.action != "inspect":
            info.pop("sample")
        tables[f"t{i + 1}"] = info
        groups.append(data)
    result = {"tables": tables}
    if args.action == "inspect":
        return result
    if args.action == "compare":
        if any(d.get("", {}).get("rows") for d in groups):
            raise ValueError("resolve empty join keys before comparison")
        items = list(compare(*groups))
        columns = ["key", "status", "left_rows", "right_rows", "left_sum", "right_sum"]
        result["matched_keys"] = len(groups[0].keys() & groups[1].keys())
        result["anomalies"] = len(items)
    else:
        items = [{"key": name, **values} for name, values in sorted(groups[0].items())]
        columns = ["key", "rows", "missing", "sum"]
    result["preview"] = items[:10]
    result["result_rows"] = len(items)
    if target:
        export(target, items, columns)
        result["output"] = target.name
    return result


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=["inspect", "compare", "group"])
    parser.add_argument("files", nargs="+")
    parser.add_argument("--key")
    parser.add_argument("--value")
    parser.add_argument("--right-key")
    parser.add_argument("--right-value")
    parser.add_argument("--sheet")
    parser.add_argument("--engine", choices=["python", "duckdb"], default="python")
    parser.add_argument("--output")
    args = parser.parse_args()
    with localcontext() as context:
        context.prec = 60
        result = run(args)
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, csv.Error, ImportError, KeyError) as exc:
        sys.exit(f"analysis failed: {exc}")
