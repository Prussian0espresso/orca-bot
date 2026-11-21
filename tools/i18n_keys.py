#!/usr/bin/env python3
"""List translatable strings in orca_bot.py and check the locale files.

    python3 tools/i18n_keys.py            report missing and unused keys
    python3 tools/i18n_keys.py --update   add missing keys (value "") and drop unused ones

Translatable strings are string literals passed to tr() or N_().
"""
import ast
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def source_keys(path=os.path.join(ROOT, "orca_bot.py")):
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    keys = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "N_")
                and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            keys.append(node.args[0].value)
    return list(dict.fromkeys(keys))


def main():
    keys = source_keys()
    update = "--update" in sys.argv
    ok = True
    for name in sorted(os.listdir(os.path.join(ROOT, "locales"))):
        if not name.endswith(".json"):
            continue
        path = os.path.join(ROOT, "locales", name)
        with open(path, encoding="utf-8") as f:
            cat = json.load(f)
        missing = [k for k in keys if not cat.get(k)]
        unused = [k for k in cat if k not in keys]
        print(f"{name}: {len(keys)} keys, {len(missing)} missing, {len(unused)} unused")
        for k in missing[:20]:
            print("  missing:", repr(k)[:100])
        ok = ok and not missing and not unused
        if update:
            new = {k: cat.get(k, "") for k in keys}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(new, f, ensure_ascii=False, indent=2)
                f.write("\n")
    return 0 if ok or update else 1


if __name__ == "__main__":
    sys.exit(main())
