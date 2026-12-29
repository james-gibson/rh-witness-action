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
import os
import pathlib
import re
import shutil
import signal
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
LAKE_EXTS = (
    ".olean", ".olean.hash",
    ".olean.server", ".olean.server.hash",
    ".olean.private", ".olean.private.hash",
    ".ilean", ".ilean.hash", ".trace",
)


def is_lake_artifact(path):
    return path.name.endswith(LAKE_EXTS)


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


def chunk_order(path):
    """Sort restored chunk tarballs by their run number, not lexically.

    Without this, `rh-chunk-base-9` sorts after `rh-chunk-base-47`, and an older
    x-lean ledger can overwrite the newest one during replay.
    """
    name = path.name if path.is_dir() else path.parent.name
    m = re.search(r"(\d+)$", name)
    return (int(m.group(1)) if m else -1, str(path))


def replay(args):
    state = load_state(args.state)
    root = pathlib.Path(args.chunks)
    built_dir = pathlib.Path(args.upstream) / ".lake/build/lib/lean"
    cas_root = pathlib.Path(args.xlean_artifacts)
    ledger_src = None
    if root.is_dir():
        for base in sorted((p for p in root.iterdir() if p.is_dir()), key=chunk_order):
            state_file = base / "state.json"
            added = {}
            if state_file.is_file():
                d = json.loads(state_file.read_text())
                added = d.get("added", {}) or {}
                state["witnessed"].update(added)
                if "seconds_per_module" in d:
                    state["seconds_per_module"] = d["seconds_per_module"]
                state["last_step"] = max(state["last_step"], d.get("step", 0))
            olean_dir = base / "olean"
            if olean_dir.is_dir():
                # New deltas preserve the full module-relative path under olean/.
                # Older deltas flattened every artifact to olean/<basename>; map
                # those back using this delta's `added` module list so historical
                # checkpoints restore into the paths Lake actually looks for.
                recovered = set()
                for module in added:
                    stem = pathlib.Path(*module.split("."))
                    leaf = stem.name
                    nested_any = any(
                        (olean_dir / stem.parent / (leaf + ext)).is_file()
                        for ext in LAKE_EXTS
                    )
                    flat_ok = True
                    if not nested_any:
                        flat_olean = olean_dir / (leaf + ".olean")
                        witness = added.get(module) or {}
                        want = witness.get("olean_sha256")
                        if flat_olean.is_file() and want and sha256_file(flat_olean) != want:
                            # Basename collision from the old flattened deltas: the
                            # file belongs to another module, so do not misplace it.
                            flat_ok = False
                    for ext in LAKE_EXTS:
                        expected = built_dir / stem.parent / (leaf + ext)
                        nested = olean_dir / stem.parent / (leaf + ext)
                        flat = olean_dir / (leaf + ext)
                        if nested.is_file():
                            src = nested
                        elif flat_ok and flat.is_file():
                            src = flat
                        else:
                            continue
                        expected.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, expected)
                        recovered.add(src)
                for artifact in olean_dir.rglob("*"):
                    if not artifact.is_file():
                        continue
                    rel = artifact.relative_to(olean_dir)
                    if artifact in recovered:
                        continue
                    if len(rel.parts) == 1 or not is_lake_artifact(artifact):
                        continue
                    dest = built_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(artifact, dest)
            xdir = base / "xlean"
            if xdir.is_dir():
                for f in xdir.rglob("*"):
                    if not f.is_file():
                        continue
                    if f.name == "ledger.db":
                        ledger_src = f
                    elif "artifacts" in f.parts:
                        rel = f.relative_to(xdir / "artifacts")
                        dest = cas_root / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(f, dest)
    if ledger_src and args.xlean_ledger:
        pathlib.Path(args.xlean_ledger).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ledger_src, args.xlean_ledger)
    pathlib.Path(args.state).write_text(json.dumps(state, indent=2) + "\n")
    print(json.dumps({"witnessed": len(state["witnessed"]), "last_step": state["last_step"]}))


def artifact_files(root, filter_lake=False):
    root = pathlib.Path(root)
    if not root.is_dir():
        return set()
    return {
        f.relative_to(root)
        for f in root.rglob("*")
        if f.is_file()
        and not f.name.endswith(".tmp")
        and (not filter_lake or is_lake_artifact(f))
    }


def module_complete(olean):
    stem = str(olean)[: -len(".olean")]
    return all(pathlib.Path(stem + ext).is_file() for ext in (
        ".olean", ".olean.server", ".olean.private"
    ))


def adopt_batch(args, state, nodes, built, elapsed, timed_out, built_before=None):
    """Adopt every new olean already on disk and write a delta if there is progress.

    Called both on normal completion and on timeout so partial work is never lost.
    The delta carries only this run's new x-lean CAS objects rather than copying the
    entire CAS every time, and no delta is emitted when nothing new was built.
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
    cas_root = pathlib.Path(args.xlean_artifacts)
    built_dir = pathlib.Path(args.upstream) / ".lake/build/lib/lean"
    if built_before is None:
        built_before = artifact_files(built_dir, filter_lake=True)
    cas_before = artifact_files(cas_root)
    added = {}
    for module in built:
        info = nodes[module]
        olean = info["olean"]
        if not olean.is_file():
            continue
        olean_hash = sha256_file(olean)
        imports = [{"module": i, "olean_sha256": witnessed[i]["olean_sha256"]}
                   for i in sorted(info["imports"]) if i in witnessed]
        w = rpc(args.xlean_mcp, "lean.adopt", {
            "module": module,
            "source_path": str(info["path"]),
            "olean_path": str(olean),
            "olean_sha256": olean_hash,
            "toolchain": toolchain,
            "imports": imports,
        })["witness"]
        rpc(args.xlean_mcp, "lean.cache", {
            "action": "put", "witness": w, "path": str(olean),
        })
        added[module] = w

    built_after = artifact_files(built_dir, filter_lake=True)
    new_artifacts = built_after - built_before
    progress = bool(added or new_artifacts)
    if progress:
        if delta.exists():
            shutil.rmtree(delta)
        (delta / "olean").mkdir(parents=True, exist_ok=True)
        (delta / "xlean").mkdir(parents=True, exist_ok=True)
        copied = set()
        # Include every newly created build artifact, including .olean.server /
        # .olean.private files regenerated for already-witnessed modules.
        for rel in sorted(new_artifacts):
            dest = delta / "olean" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(built_dir / rel, dest)
            copied.add(rel)
        for module in added:
            olean = nodes[module]["olean"]
            for artifact in module_artifacts(olean):
                rel = artifact.relative_to(built_dir)
                if rel in copied:
                    continue
                dest = delta / "olean" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(artifact, dest)
                copied.add(rel)
        cas_after = artifact_files(cas_root)
        for rel in sorted(cas_after - cas_before):
            dest = delta / "xlean" / "artifacts" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cas_root / rel, dest)
        ledger = pathlib.Path(args.xlean_ledger)
        if ledger.is_file():
            shutil.copy2(ledger, delta / "xlean" / "ledger.db")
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
        "artifacts": len(new_artifacts),
        "remaining": len(nodes) - len(state["witnessed"]),
        "done": "Main" in state["witnessed"],
        "timed_out": timed_out,
        "elapsed_s": round(elapsed, 1),
        "seconds_per_module": state["seconds_per_module"],
    }))
    if timed_out and not progress:
        sys.exit(2)


def build(upstream, selected, timeout):
    """Run lake build in its own process group so a timeout kills Lean children too."""
    proc = subprocess.Popen(
        ["lake", "build", *selected], cwd=upstream,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = proc.communicate()
        return None, out or "", err or "", True


def main_closure_incomplete(nodes):
    """Whether any module needed to import Main lacks its module-system artifacts."""
    if "Main" not in nodes:
        return False
    seen = set()
    todo = ["Main"]
    while todo:
        module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        info = nodes[module]
        if not module_complete(info["olean"]):
            return True
        todo.extend(info["imports"])
    return False


def step(args):
    state = load_state(args.state)
    nodes = graph(args.upstream)
    witnessed = state["witnessed"]
    if "Main" in witnessed and not main_closure_incomplete(nodes):
        print(json.dumps({"selected": [], "built": 0,
                          "remaining": len(nodes) - len(witnessed),
                          "done": True}))
        return
    ready = [
        m for m, info in nodes.items()
        if m not in witnessed and info["imports"].issubset(witnessed)
    ]
    # Build the cheapest ready modules first. If one very large module exceeds the
    # budget, smaller peers still finish and get adopted before the timeout.
    ready.sort(key=lambda m: (nodes[m]["path"].stat().st_size, m))
    budget = max(60, args.budget_minutes * 60 - args.reserve_seconds)
    selected = ready[:args.max_modules]
    targets = list(selected)
    # Older checkpoints stored only .olean, not the Lean module-system
    # .olean.server/.olean.private pairs. If Main is already witnessed but its
    # closure is incomplete, ask Lake to regenerate Main (and missing deps) and
    # checkpoint the new files with this delta.
    if "Main" in witnessed and main_closure_incomplete(nodes) and "Main" not in targets:
        targets.append("Main")
    if not targets:
        print(json.dumps({"selected": [], "built": 0,
                          "remaining": len(nodes) - len(witnessed),
                          "done": "Main" in witnessed}))
        return

    built_dir = pathlib.Path(args.upstream) / ".lake/build/lib/lean"
    built_before = artifact_files(built_dir, filter_lake=True)
    started = time.time()
    returncode, out, err, timed_out = build(
        args.upstream, targets, budget)
    if not timed_out and returncode != 0:
        sys.exit("lake build failed:\n" + (out + err)[-4000:])
    adopt_batch(args, state, nodes, selected, max(1.0, time.time() - started),
                timed_out, built_before=built_before)


def claim(args):
    ident = rpc(args.xlean_mcp, "lean.status", {}).get("lean", {})
    if not ident.get("available"):
        sys.exit("x-lean has no usable Lean identity (check server startup log): %r" % ident)
    platform = ident.get("platform")
    if not platform:
        sys.exit("x-lean status returned no platform: %r" % ident)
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
        "platform": platform,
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
    s.add_argument("--reserve-seconds", type=int, default=300,
                   help="time reserved inside the job for adopt/upload before timeout")
    s.add_argument("--max-modules", type=int, default=64)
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
