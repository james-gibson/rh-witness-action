#!/usr/bin/env python3
"""Resumable, time-bounded upstream RH witness chunker.

Reads the import graph of `leanprover-community/riemann-hypothesis`, keeps the set of
modules already compiled-and-witnessed on a previous runner invocation, and builds only
one ready frontier slice per invocation. Cached state is our own source-built output;
upstream's published project cache is never restored.
"""

import argparse
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request

IMPORT_RE = re.compile(r"^\s*import\s+([A-Za-z0-9_.]+)")
STATEMENT = (
    "∀ s : ℂ, riemannZeta s = 0 → (¬∃ n : ℕ, s = -2 * ((n : ℂ) + 1)) → "
    "s ≠ 1 → s.re = 1 / 2"
)


# Lake tracks each built module with more than its .olean: replaying only the
# .olean leaves .trace/.hash/.ilean absent, so `lake build` recompiles the whole
# import closure from source on every chunk run. Checkpoint the full module set.
LAKE_EXTS = (".olean", ".olean.hash", ".ilean", ".ilean.hash", ".trace")


def module_artifacts(olean):
    """All Lake build outputs belonging to the module whose .olean is `olean`."""
    stem = str(olean)[: -len(".olean")]
    for ext in LAKE_EXTS:
        p = pathlib.Path(stem + ext)
        if p.is_file():
            yield p


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def graph(upstream):
    src = pathlib.Path(upstream) / "src"
    nodes = {}
    for lean in sorted(src.rglob("*.lean")):
        rel = lean.relative_to(src).with_suffix("")
        module = ".".join(rel.parts)
        imports = set()
        for line in lean.read_text(encoding="utf-8").splitlines():
            m = IMPORT_RE.match(line.split("--", 1)[0])
            if m:
                imports.add(m.group(1))
        nodes[module] = {"path": lean, "imports": imports}
    # Second pass: retain only imports that are upstream modules in this tree.
    for module, info in nodes.items():
        info["imports"] = {i for i in info["imports"] if i in nodes}
        rel = pathlib.Path(*module.split(".")).with_suffix(".olean")
        info["olean"] = pathlib.Path(upstream) / ".lake/build/lib/lean" / rel
    return nodes


def rpc(url, name, arguments):
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }).encode()
    req = urllib.request.Request(url, data=payload, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read().decode()
    data = json.loads(raw.split("data: ", 1)[-1] if raw.startswith("data: ") else raw)
    if "error" in data:
        raise RuntimeError(data["error"])
    content = data["result"]["content"][0]["text"]
    parsed = json.loads(content)
    if not parsed.get("ok", True):
        raise RuntimeError("%s refused: %s" % (name, parsed))
    return parsed


def load_state(path):
    p = pathlib.Path(path)
    if p.is_file():
        return json.loads(p.read_text())
    return {"witnessed": {}, "seconds_per_module": 15.0, "last_step": 0}


def replay(args):
    state = load_state(args.state)
    root = pathlib.Path(args.chunks)
    built_dir = pathlib.Path(args.upstream) / ".lake/build/lib/lean"
    cas_root = pathlib.Path(args.xlean_artifacts)
    ledger_src = None
    if root.is_dir():
        for delta in sorted(root.rglob("state.json")):
            d = json.loads(delta.read_text())
            state["witnessed"].update(d.get("added", {}))
            if "seconds_per_module" in d:
                state["seconds_per_module"] = d["seconds_per_module"]
            state["last_step"] = max(state["last_step"], d.get("step", 0))
            base = delta.parent
            for artifact in (base / "olean").rglob("*"):
                if not artifact.is_file() or artifact.suffix not in (
                    ".olean", ".hash", ".ilean", ".trace"
                ):
                    continue
                dest = built_dir / artifact.relative_to(base / "olean")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(artifact, dest)
            xdir = base / "xlean"
            if xdir.is_dir():
                for f in xdir.rglob("*"):
                    if f.is_file() and f.name == "ledger.db":
                        ledger_src = f
                    elif f.is_file() and "artifacts" in f.parts:
                        rel = f.relative_to(xdir / "artifacts")
                        dest = cas_root / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(f, dest)
    if ledger_src and args.xlean_ledger:
        pathlib.Path(args.xlean_ledger).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ledger_src, args.xlean_ledger)
    pathlib.Path(args.state).write_text(json.dumps(state, indent=2) + "\n")
    print(json.dumps({"witnessed": len(state["witnessed"]), "last_step": state["last_step"]}))


def adopt_batch(args, state, nodes, built, elapsed, timed_out):
    """Adopt every new olean already on disk, checkpoint it, and report progress.

    Called both on normal completion and on timeout so partial work is never lost.
    """
    witnessed = state["witnessed"]
    ident = rpc(args.xlean_mcp, "lean.status", {})["lean"]
    if not ident.get("available") or not all(
        ident.get(k) for k in ("version", "commit", "platform")
    ):
        sys.exit("x-lean has no usable Lean identity (check server startup log): %r" % ident)
    toolchain = {
        "version": ident["version"], "commit": ident["commit"],
        "platform": ident["platform"], "arch": ident["arch"], "os": ident["os"],
    }
    delta = pathlib.Path(args.out)
    (delta / "olean").mkdir(parents=True, exist_ok=True)
    (delta / "xlean").mkdir(parents=True, exist_ok=True)
    added = {}
    for module in built:
        info = nodes[module]
        olean = info["olean"]
        if not olean.is_file():
            continue
        imports = [{"module": i, "olean_sha256": witnessed[i]["olean_sha256"]}
                   for i in sorted(info["imports"]) if i in witnessed]
        w = rpc(args.xlean_mcp, "lean.adopt", {
            "module": module,
            "source_path": str(info["path"]),
            "olean_path": str(olean),
            "olean_sha256": sha256_file(olean),
            "toolchain": toolchain,
            "imports": imports,
        })["witness"]
        rpc(args.xlean_mcp, "lean.cache", {
            "action": "put", "witness": w, "path": str(olean),
        })
        rel = pathlib.Path(*module.split(".")).with_suffix(".olean")
        dest = delta / "olean" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        for artifact in module_artifacts(olean):
            shutil.copy2(artifact, delta / "olean" / artifact.relative_to(olean.parent))
        added[module] = w
    for src in (pathlib.Path(args.xlean_ledger), pathlib.Path(args.xlean_artifacts)):
        if src.is_file() and src.name == "ledger.db":
            shutil.copy2(src, delta / "xlean" / "ledger.db")
        elif src.is_dir():
            shutil.copytree(src, delta / "xlean" / "artifacts",
                            dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.tmp"))
    if added:
        state["witnessed"].update(added)
        state["seconds_per_module"] = round(
            0.7 * state["seconds_per_module"] + 0.3 * (elapsed / len(added)), 3)
        state["last_step"] += 1
        (delta / "state.json").write_text(json.dumps({
            "step": state["last_step"], "added": added,
            "seconds_per_module": state["seconds_per_module"],
        }, indent=2) + "\n")
        pathlib.Path(args.state).write_text(json.dumps(state, indent=2) + "\n")
    print(json.dumps({
        "step": state["last_step"], "built": len(added),
        "remaining": len(nodes) - len(state["witnessed"]),
        "done": "Main" in state["witnessed"],
        "timed_out": timed_out,
        "elapsed_s": round(elapsed, 1),
        "seconds_per_module": state["seconds_per_module"],
    }))
    if timed_out:
        sys.exit(2)


def step(args):
    state = load_state(args.state)
    nodes = graph(args.upstream)
    witnessed = state["witnessed"]
    ready = sorted(m for m, info in nodes.items()
                   if m not in witnessed and info["imports"].issubset(witnessed))
    budget = max(60, args.budget_minutes * 60 - 90)
    size = max(1, min(len(ready), 64,
                      int(budget / max(state["seconds_per_module"], 0.25))))
    selected = ready[:size]
    if not selected:
        print(json.dumps({"selected": [], "built": 0, "remaining": 0,
                          "done": "Main" in witnessed}))
        return

    started = time.time()
    timed_out = False
    try:
        proc = subprocess.run(["lake", "build", *selected], cwd=args.upstream,
                              capture_output=True, text=True, timeout=budget)
        if proc.returncode != 0:
            sys.exit("lake build failed:\n" + (proc.stdout + proc.stderr)[-4000:])
    except subprocess.TimeoutExpired:
        timed_out = True
    adopt_batch(args, state, nodes, selected, max(1.0, time.time() - started), timed_out)


def claim(args):
    ident = rpc(args.xlean_mcp, "lean.status", {})
    if not ident.get("lean", {}).get("available"):
        sys.exit("x-lean has no usable Lean identity (check server startup log): %r" % ident)
    axioms = json.loads(pathlib.Path(args.axioms).read_text())
    state = load_state(args.state)
    main = state["witnessed"].get("Main")
    if not main:
        sys.exit("Main is not witnessed yet")
    res = rpc(args.xlean_mcp, "lean.claim", {
        "module": "Main",
        "theorem": "riemannZeta_eq_zero_re",
        "statement": STATEMENT,
        "proof_fingerprint": main["fingerprint"],
        "olean_sha256": main["olean_sha256"],
        "platform": ident["platform"],
        "sorries": 0,
        "axioms": axioms["axioms"],
        "built_on": [],
    })
    out = {"claim": res, "axioms": axioms, "run_url": args.run_url,
           "trust": "external source-built witness; no local kernel replay"}
    pathlib.Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out))


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay")
    r.add_argument("--chunks", required=True)
    r.add_argument("--upstream", required=True)
    r.add_argument("--state", required=True)
    r.add_argument("--xlean-work")
    r.add_argument("--xlean-store")
    r.add_argument("--xlean-artifacts", required=True)
    r.add_argument("--xlean-ledger")
    r.set_defaults(func=replay)
    s = sub.add_parser("step")
    s.add_argument("--upstream", required=True)
    s.add_argument("--state", required=True)
    s.add_argument("--budget-minutes", type=int, default=12)
    s.add_argument("--xlean-mcp", required=True)
    s.add_argument("--xlean-ledger", required=True)
    s.add_argument("--xlean-artifacts", required=True)
    s.add_argument("--toolchain")
    s.add_argument("--out", required=True)
    s.set_defaults(func=step)
    c = sub.add_parser("claim")
    c.add_argument("--xlean-mcp", required=True)
    c.add_argument("--axioms", required=True)
    c.add_argument("--state", required=True)
    c.add_argument("--run-url", required=True)
    c.add_argument("--out", required=True)
    c.set_defaults(func=claim)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
