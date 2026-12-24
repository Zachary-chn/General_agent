import csv
import json
import re
import sys
from pathlib import Path

if (
    len(sys.argv) != 2
    or not re.fullmatch(r"[\w-][\w. -]*\.csv", sys.argv[1], re.IGNORECASE)
    or Path(sys.argv[1]).is_symlink()
):
    sys.exit("Expected a single local CSV filename")

with open(sys.argv[1], encoding="utf-8-sig", newline="") as source:
    rows = csv.reader(source, strict=True)
    columns = next(rows, None)
    if not columns:
        sys.exit("CSV header missing")
    print(
        json.dumps(
            {"columns": columns, "rows": sum(1 for _ in rows)}, ensure_ascii=False
        )
    )
