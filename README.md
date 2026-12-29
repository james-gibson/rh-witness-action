# Resumable upstream RH witness (draft)

A GitHub Actions design that verifies upstream's `riemannZeta_eq_zero_re` in bounded,
resumable invocations, pausing, caching its own progress, and yielding between chunks. No
local disk cost on the macOS node; no changes to `42i` or `lean-42i`.

## The trust rule

| Bytes | Cached? | Why |
| --- | --- | --- |
| Mathlib, Tau Ceti, Cli, Lean toolchain | yes (`lake exe mathlib/cache get`, Tau Ceti public cache, Actions cache) | ordinary third-party dependencies; caching them is standard |
| Upstream `src/` project oleans (`Lib`, `New`, `Main`) | **compiled from source on the runner**, only in chunks | upstream's `CACHE.md`: *"The cached files were built from an unverified third-party proof, and the cache does not verify anything."* |
| Our own chunk outputs | yes (delta artifacts + x-lean CAS) | each `.olean` was produced by Lean's kernel on an earlier runner invocation, hash-gated at adopt |

`lake exe cache get` is deliberately **never** called — that restores upstream's unverified
project cache. Only `lake exe mathlib/cache get` and `scripts/tauceti-cache-get.py` run.

`lean.adopt` is used only on `.olean`s that `lake build` just compiled from source on that
runner — x-lean's documented bridge from a known build tree to a witness. It is not used to
adopt restored upstream project oleans.

## The loop

Each run has `timeout-minutes: 350` and a `budget_minutes` input (default 330) for compilation,
leaving ~25 minutes for container startup, checkpoint replay, adoption and upload. Large
modules are allowed to finish in one invocation; if a batch hits the compile deadline, the
`lake build` process group is stopped cleanly, already-built modules are adopted and uploaded,
and the next run resumes the remainder. A `schedule` trigger fires every 35 minutes
(`*/35 * * * *`); the concurrency group serialises runs, so a long run simply delays the next.
`workflow_dispatch` allows a manual run with a different budget. Once `Main` is witnessed,
later runs no-op on the ready frontier.

The `Dockerfile` prebuilds the environment into `ghcr.io/james-gibson/rh-witness-action:base`
via `.github/workflows/build-base-image.yml`: elan + Lean `v4.38.0-rc2`, Mathlib and Tau Ceti
library caches, upstream source at a pinned SHA, and `packages/x-lean`. Every chunk run starts
from that image, so no per-run toolchain install or library cache download is needed.

1. Start from the prebuilt base image (toolchain, library caches, pinned source, x-lean).
2. Download all `rh-chunk-base-*.tar.gz` assets from the `rh-chunks` GitHub Release (via
   `scripts/release_chunks.py restore`, not the Docker image or Actions artifacts) and replay
   their delta manifests in run-number order to reconstruct the witnessed module set, the full
   Lake module outputs (`.olean`, `.olean.hash`, `.olean.server`, `.olean.server.hash`,
   `.olean.private`, `.olean.private.hash`, `.ilean`, `.ilean.hash`, `.trace`) at their
   module-relative paths, and the x-lean ledger/CAS. Legacy flattened deltas are mapped back to
   their module paths using each delta's `added` manifest.
4. `scripts/chunk.py` parses the `import` graph of upstream `src/`, selects up to 64
   **ready frontier** modules (all upstream imports already witnessed), smallest source first,
   and runs `lake build <selected...>` from source with a hard deadline.
5. For each newly built `.olean`, call x-lean `lean.adopt` (hash + toolchain + declared
   imports) and `lean.cache put` (spill into `--artifacts` CAS) on loopback `127.0.0.1:9092`.
6. Publish a **delta tarball** `rh-chunk-base-<n>.tar.gz` as a `rh-chunks` GitHub Release
   asset (via `scripts/release_chunks.py upload`) containing the new Lake module outputs, the
   x-lean `ledger.db` and only the newly added CAS objects, and the updated manifest. Missing
   module-system artifacts rebuilt for already-witnessed modules are included too. Release
   assets persist beyond Actions' 90-day artifact retention; no-op runs upload nothing.
7. Yield. Dispatch again until `Main` is witnessed; the final run runs
   `#print axioms riemannZeta_eq_zero_re`, emits an x-lean `lean.claim` address and uploads
   the claim manifest with the Actions run URL.

Because `src/Lib` (498 files) imports nothing from `src/New` (307 files), the graph has a
clean topological frontier throughout; `lake build` on ready-only modules compiles exactly
that slice and never silently pulls in unseen dependencies.

## Cost and limits

- Upstream's own `build.yml` allows 360 minutes on `rh-big`; a fresh chunk can use up to
  330 minutes, though most stop as soon as the ready batch finishes. Large single modules
  need the headroom to finish in one invocation because Lean cannot checkpoint mid-module.
- The base image is several GB (Mathlib + Tau Ceti oleans baked in); container startup and
  checkpoint restore/upload are the ~25 minutes reserved outside the compile budget. If the
  image build exceeds its 40-minute job cap, build and push it locally (`docker build` /
  `docker push`) instead.
- x-lean produces **content-addressed claims**, not cryptographic signatures. The claim's
  trust boundary is the Actions run URL, the pinned upstream SHA, the toolchain pin, the
  `#print axioms` output and upstream's comparator (`comparator.json`: `propext`,
  `Quot.sound`, `Classical.choice`, `enable_nanoda: true`).
- `riemann-invariance-42i` stays unproved in `ledger.json` unless a separate external-witness
  receipt/status class is added to `scripts/ledger.mjs` and `scripts/verify.mjs`.

Status: **live schedule (every 35 min), base image pending first build.** No receipts or
ledger statuses have been changed.
