"""Check your submission and pack it into the zip we accept.

    python pack.py --name "Your Name"            # check, then write submission_<your-name>.zip
    python pack.py --name "Your Name" --smoke    # also run your solution on dev first

Run it from the kit folder. It reads decisions.md, transcripts/ and your code from here and
never changes them; keys found in transcripts are redacted in the zip only.
"""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))

# Kit files and folders that are not part of a solution.
KIT_FILES = {"run.py", "llm.py", "pack.py", "README.md", "answers_dev.json", "decisions.md",
             "decisions_template.md", ".llm_cache.jsonl"}
KIT_DIRS = {"data", "transcripts"}
JUNK_DIRS = {".git", ".venv", "venv", "env", "node_modules", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".idea", ".vscode", ".claude", ".codex", ".cursor"}
TRANSCRIPT_EXTS = {".jsonl", ".json", ".md", ".txt"}
MAX_DECISION_WORDS = 600
MAX_SOLUTION_FILE_MB = 2
MAX_ZIP_MB = 250

SECRET = re.compile(
    r"sk-or-v1-[0-9a-f]{20,}"
    r"|sk-ant-[A-Za-z0-9_\-]{20,}"
    r"|sk-(?:proj-)?[A-Za-z0-9_\-]{32,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|AIza[0-9A-Za-z_\-]{35}"
    r"|xox[abprs]-[A-Za-z0-9\-]{10,}"
)
SECRET_NAME = re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[=:]\s*['\"]?([^\s'\"]{16,})")

errors, warnings = [], []


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or None


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def find_secrets(text):
    """Spans of anything that looks like a credential."""
    spans = [m.span() for m in SECRET.finditer(text)]
    spans += [m.span(2) for m in SECRET_NAME.finditer(text)]
    return sorted(set(spans))


def redact(text):
    spans = find_secrets(text)
    for a, b in reversed(spans):
        text = text[:a] + "[REDACTED]" + text[b:]
    return text, len(spans)


def line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def check_decisions():
    path = os.path.join(HERE, "decisions.md")
    if not os.path.isfile(path):
        errors.append("decisions.md is missing (start from decisions_template.md)")
        return None
    text = read_text(path)
    template = os.path.join(HERE, "decisions_template.md")
    if os.path.isfile(template) and text.strip() == read_text(template).strip():
        errors.append("decisions.md is still the unedited template")
        return None
    if "<the decision" in text:
        errors.append("decisions.md still has template placeholders ('<the decision, in one line>')")
    n = len(re.findall(r"^##\s+\S", text, re.M))
    if n != 5:
        errors.append(f"decisions.md must have exactly 5 decisions as '## ' headings; found {n}")
    words = len(re.findall(r"\S+", text))
    if words > MAX_DECISION_WORDS:
        errors.append(f"decisions.md has {words} words; keep it under {MAX_DECISION_WORDS}")
    for a, _ in find_secrets(text):
        errors.append(f"decisions.md:{line_of(text, a)} looks like it contains a key; remove it")
    return path


def jsonl_format(path):
    """Return 'claude-code', 'codex' or 'standard', or raise ValueError with the reason."""
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"line {n} is not valid JSON ({e.msg})")
            if not isinstance(obj, dict):
                raise ValueError(f"line {n} is not a JSON object")
            rows.append(obj)
    if not rows:
        raise ValueError("file is empty")
    if any("sessionId" in r for r in rows):
        return "claude-code"
    if rows[0].get("type") == "session_meta" or all("payload" in r and "type" in r for r in rows):
        return "codex"
    for n, r in enumerate(rows, 1):
        if r.get("role") not in ("user", "assistant", "tool") or not isinstance(r.get("content"), str):
            raise ValueError(f"message {n} is not in the standard format "
                             "(needs 'role' user/assistant/tool and a string 'content'; see README)")
    return "standard"


def check_transcripts():
    root = os.path.join(HERE, "transcripts")
    if not os.path.isdir(root):
        errors.append("transcripts/ is missing (see 'What to submit' in README.md)")
        return []
    files, kinds = [], {}
    for dirpath, _, names in os.walk(root):
        for name in sorted(names):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, HERE)
            ext = os.path.splitext(name)[1].lower()
            if ext not in TRANSCRIPT_EXTS:
                warnings.append(f"{rel}: skipped (not a transcript file type)")
                continue
            if os.path.getsize(path) == 0:
                errors.append(f"{rel} is empty")
                continue
            if ext == ".jsonl":
                try:
                    kind = jsonl_format(path)
                except ValueError as e:
                    errors.append(f"{rel}: {e}")
                    continue
                kinds[kind] = kinds.get(kind, 0) + 1
            files.append(path)
    if not any(p.endswith((".jsonl", ".md")) for p in files):
        errors.append("transcripts/ has no session files (.jsonl or exported .md)")
    if kinds:
        print("  transcripts: " + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())))
    return files


def solution_files():
    out = []
    for dirpath, dirs, names in os.walk(HERE):
        rel_dir = os.path.relpath(dirpath, HERE)
        dirs[:] = [d for d in dirs if d not in JUNK_DIRS and not d.endswith(".egg-info")
                   and not (rel_dir == "." and d in KIT_DIRS)]
        for name in sorted(names):
            if rel_dir == "." and (name in KIT_FILES or name.startswith("submission_")):
                continue
            if name.startswith(".env") or name == ".DS_Store" or name.endswith((".pyc", ".zip")):
                continue
            out.append(os.path.join(dirpath, name))
    return out


def check_solution(files):
    solve = os.path.join(HERE, "solve.py")
    if not os.path.isfile(solve):
        errors.append("solve.py is missing from the kit folder")
    else:
        try:
            tree = ast.parse(read_text(solve))
        except SyntaxError as e:
            errors.append(f"solve.py does not parse: {e}")
        else:
            fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "solve"), None)
            if fn is None or len(fn.args.args) < 3:
                errors.append("solve.py must define solve(data_dir, prices, llm) at top level")
    for path in files:
        rel = os.path.relpath(path, HERE)
        if os.path.getsize(path) > MAX_SOLUTION_FILE_MB * 2**20:
            errors.append(f"{rel} is over {MAX_SOLUTION_FILE_MB} MB; data and model files do not belong in the solution")
            continue
        if rel.endswith((".csv", ".jpg", ".jpeg", ".png")):
            warnings.append(f"{rel}: data file in your solution; make sure it is not a copy of the dev data")
        text = read_text(path)
        for a, _ in find_secrets(text):
            errors.append(f"{rel}:{line_of(text, a)} looks like it contains a key; remove it (read it from the environment)")


def smoke():
    print("Running your solution on dev (python run.py)...")
    r = subprocess.run([sys.executable, os.path.join(HERE, "run.py")], cwd=HERE, capture_output=True, text=True)
    print("\n".join((r.stdout + r.stderr).strip().splitlines()[-15:]))
    if r.returncode != 0:
        errors.append("python run.py failed on dev; fix it before submitting")


def write_zip(out, decisions, transcripts, code):
    redacted = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(decisions, "decisions.md")
        for path in transcripts:
            text, n = redact(read_text(path))
            if n:
                redacted += n
                print(f"  redacted {n} key-like string(s) in {os.path.relpath(path, HERE)}")
            z.writestr(os.path.relpath(path, HERE), text)
        for path in code:
            z.write(path, os.path.join("solution", os.path.relpath(path, HERE)))
    return redacted


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", required=True, help="your full name, used in the zip's file name")
    ap.add_argument("--smoke", action="store_true", help="run python run.py on dev before packing")
    args = ap.parse_args()
    name = slug(args.name)
    if not name:
        sys.exit("--name must contain letters or digits")

    print("Checking submission...")
    decisions = check_decisions()
    transcripts = check_transcripts()
    code = solution_files()
    check_solution(code)
    print(f"  solution: {len(code)} file(s)")
    if args.smoke and not errors:
        smoke()

    for w in warnings:
        print("  warning:", w)
    if errors:
        print(f"\n{len(errors)} problem(s); nothing was packed:")
        for e in errors:
            print("  -", e)
        sys.exit(1)

    out = os.path.join(HERE, f"submission_{name}.zip")
    write_zip(out, decisions, transcripts, code)
    mb = os.path.getsize(out) / 2**20
    if mb > MAX_ZIP_MB:
        os.remove(out)
        sys.exit(f"The zip is {mb:.0f} MB, over the {MAX_ZIP_MB} MB limit; remove files that are not sessions from this assignment")
    print(f"\nWrote {os.path.relpath(out)} ({mb:.1f} MB): decisions.md, "
          f"{len(transcripts)} transcript file(s), {len(code)} solution file(s).")
    print("Check the zip once more for anything private before you send it.")


if __name__ == "__main__":
    main()
