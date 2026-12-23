"""Count occurrences of the current local secret values (never print them).

Scans every blob reachable in Git history and every file in the working tree
outside the secret files themselves, the database cluster and the virtualenv.
Output: key names, secret lengths and hit counts only.

    .venv/bin/python scripts/secret_scan.py
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET_KEYS = ("DJANGO_SECRET_KEY", "DB_PASSWORD", "DB_OWNER_PASSWORD", "SIMULATOR_FUNCTION_SECRET",
               "DEMO_STAFF_PASSWORD", "KIPPS_FUNCTION_SECRET", "KIPPS_API_KEY")
SKIP_DIRS = {".git", ".pgdata", ".venv", "__pycache__", "node_modules"}


def secrets():
    out = {}
    for path in sorted(ROOT.glob(".env.*")):
        if path.name == ".env.example":  # committed template with placeholder values
            continue
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in SECRET_KEYS and value.strip():
                out["%s:%s" % (path.name, key.strip())] = value.strip().encode()
    return out


def history_blobs():
    objs = subprocess.run(["git", "rev-list", "--all", "--objects"], cwd=ROOT, capture_output=True, check=True,
                          text=True).stdout.split("\n")
    shas = [line.split(" ", 1)[0] for line in objs if line]
    batch = subprocess.run(["git", "cat-file", "--batch"], cwd=ROOT, input="\n".join(shas).encode() + b"\n",
                           capture_output=True, check=True).stdout
    return batch, len(shas)


def tree_files():
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts) or not path.is_file():
            continue
        if rel.name.startswith(".env.") or rel.parts[:2] == (".local", "backups"):
            continue
        yield rel, path.read_bytes()


def main():
    values = secrets()
    batch, objects = history_blobs()
    tree = list(tree_files())
    print("git objects scanned: %d (%d bytes); working-tree files scanned: %d" % (objects, len(batch), len(tree)))
    total = 0
    for name, value in values.items():
        in_history = batch.count(value)
        in_tree = [str(rel) for rel, data in tree if value in data]
        total += in_history + len(in_tree)
        print("%-40s len=%-3d git_history_hits=%d working_tree_hits=%d%s" % (
            name, len(value), in_history, len(in_tree), (" files=%s" % in_tree) if in_tree else ""))
    print("TOTAL_HITS=%d" % total)
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
