"""Fail if the working tree contains secrets, personal paths, real-looking academic identifiers or data files.

Standard library only. Reports file, line and rule name; never prints the matched text.
Usage: python scripts/check_repo_hygiene.py [ROOT]
"""
from pathlib import Path
import re
import sys

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "data", "logs", "node_modules"}
SKIP_FILES = {"check_repo_hygiene.py"}
FORBIDDEN_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".dpapi", ".bundle", ".har", ".pem", ".key", ".pfx", ".p12", ".log", ".bak"}
FORBIDDEN_NAMES = re.compile(r"^(\.env(\..*)?|client_secret.*\.json|google-oauth.*\.json|token.*\.json|credentials.*\.json|local\.toml)$")
ALLOWED_NAMES = {".env.example"}
RULES = {
    "telegram bot token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "google client secret": re.compile(r"GOCSPX-[A-Za-z0-9_-]{10,}"),
    "google oauth client id": re.compile(r"\b\d{6,}-[a-z0-9]{20,}\.apps\.googleusercontent\.com"),
    "google/oauth token": re.compile(r"\b(ya29\.[A-Za-z0-9_-]{20,}|1//0[A-Za-z0-9_-]{20,})"),
    "private key block": re.compile(r"BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY"),
    "api key": re.compile(r"\b(AIza[0-9A-Za-z_-]{30,}|sk-[A-Za-z0-9]{30,}|gh[pousr]_[A-Za-z0-9]{30,})"),
    "email address": re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.)[A-Za-z0-9-]+\.[A-Za-z]{2,}\b"),
    "personal windows path": re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!<|Public\b|Default\b|%|\{|example\b|you\b|user\b|name\b)[^\\/\s`'\"<>]+", re.I),
    "real-looking course code": re.compile(r"\b(?!TEST|CODE)[A-Z]{4}\d{7}\b"),
    "student number": re.compile(r"\b(?:NIM|nim)\s*[:=]?\s*\d{10}\b"),
}
ALLOWED_EMAILS = {"noreply@github.com"}


def scan(root):
    problems = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not path.is_file() or SKIP_DIRS & set(rel.parts) or path.name in SKIP_FILES:
            continue
        if path.name not in ALLOWED_NAMES and (path.suffix.lower() in FORBIDDEN_SUFFIXES or FORBIDDEN_NAMES.match(path.name)):
            problems.append((rel.as_posix(), 0, "forbidden file type"))
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for name, pattern in RULES.items():
                for match in pattern.finditer(line):
                    if name == "email address" and (match.group(0).lower() in ALLOWED_EMAILS or line[:match.start()].endswith("://")):
                        continue
                    problems.append((rel.as_posix(), number, name))
    return problems


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()
    problems = scan(root)
    for rel, number, name in problems:
        print(f"{rel}:{number}: {name}")
    print(f"{len(problems)} problem(s) in {root.name}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
