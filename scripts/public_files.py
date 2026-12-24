"""Check staged files via pre-commit, without printing their contents."""

import json
import re
import sys
from pathlib import Path

import yaml

PRIVATE = re.compile(
    r"(?:^|/)(?:\.refs|\.venv|\.git|data|node_modules|reports|\.local)/"
    r"|^evals/.*\.json$|(?:^|/)\.env(?!\.example$)(?:\.|$)"
    r"|\.(?:log|pem|key|p12|sqlite\w*|db|zip)$",
    re.IGNORECASE,
)
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    rb"|(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|tvly-)[A-Za-z0-9_-]{24,}"
    rb"|AKIA[A-Z0-9]{16}|https?://[^\s/@:]+:[^\s/@]+@"
    rb"|(?im:^[ \t]*(?:OPENAI_API_KEY|GATEWAY_KEY|GH_TOKEN|TAVILY_API_KEY)[ \t]*=[ \t]*['\"]?(?!sk-local-gateway['\"])[a-z0-9_-]{12,})"
)


def problem(path):
    if PRIVATE.search(path.as_posix()) or path.is_symlink():
        return "private path or symbolic link"
    if path.stat().st_size > 2_000_000:
        return "file exceeds 2 MB"
    data = path.read_bytes()
    if SECRET.search(data):
        return "possible credential"
    if re.search(rb"(?m)^(<{7} |>{7} )", data):
        return "conflict marker"
    try:
        if path.suffix == ".json":
            json.loads(data)
        elif path.suffix in {".yml", ".yaml"}:
            yaml.safe_load(data)
    except (ValueError, yaml.YAMLError):
        return "invalid configuration"
    return None


if __name__ == "__main__":
    failed = False
    for name in sys.argv[1:]:
        if reason := problem(Path(name)):
            print(f"{name}: {reason}")
            failed = True
    sys.exit(int(failed))
