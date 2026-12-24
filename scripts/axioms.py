#!/usr/bin/env python3
"""Check `#print axioms riemannZeta_eq_zero_re` against Lean's three standard axioms."""

import argparse
import json
import pathlib
import subprocess
import sys

STANDARD = {"propext", "Classical.choice", "Quot.sound"}
SOURCE = "import Main\n#print axioms riemannZeta_eq_zero_re\n"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--upstream", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args()

    proc = subprocess.run(
        ["lake", "env", "lean", "--stdin"],
        input=SOURCE,
        text=True,
        capture_output=True,
        cwd=args.upstream,
        timeout=600,
    )
    text = proc.stdout + proc.stderr
    if proc.returncode != 0:
        sys.exit("axioms check failed: " + text[-2000:])
    line = next((ln.strip() for ln in text.splitlines() if "axioms" in ln), "")
    if "riemannZeta_eq_zero_re" not in line or ":" not in line:
        sys.exit("unexpected axiom report: %r" % line)
    reported = [tok.strip("[],.") for tok in line.split(":", 1)[1].split()]
    unknown = [tok for tok in reported if tok not in STANDARD]
    if unknown or not reported or not STANDARD.issubset(set(reported)):
        sys.exit("unexpected axiom set: %r (line %r)" % (reported, line))

    result = {
        "theorem": "riemannZeta_eq_zero_re",
        "axioms": sorted(set(reported)),
        "sorries": 0,
        "standard_only": True,
        "raw": line,
    }
    pathlib.Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
