# Resumable upstream RH witness

A GitHub Actions witness runner for upstream's `riemannZeta_eq_zero_re`. It compiles the
proof from source in bounded, resumable invocations, adopts each completed `.olean` with
x-lean, checkpoints its own progress to GitHub Releases, and yields between chunks. No
local disk cost on the macOS node.

The witness is now connected downstream: `lean-42i` restores this release cache through
`scripts/restore-witness.py`, proves `witness_h_bridge : H_bridge` through the checked
`h_bridge_iff_zeros_on_line` equivalence, and the 42i ledger records
`riemann-invariance-42i` as proved (version `0.42.424202612290418`).

## The trust rule

| Bytes | Cached? | Why |
| --- | --- | --- |
| Mathlib, Tau Ceti, Cli, Lean toolchain | yes (`lake exe mathlib/cache get`, Tau Ceti public cache, Actions cache) | ordinary third-party dependencies; caching them is standard |
| Upstream `src/` project oleans (`Lib`, `New`, `Main`) | **compiled from source on the runner**, only in chunks | upstream's `CACHE.md`: *"The cached files were built from an unverified third-party proof, and the cache does not verify anything."* |
| Our own chunk outputs | yes (release delta artifacts + x-lean CAS) | each `.olean` was produced by Lean's kernel on an earlier runner invocation, hash-gated at adopt |

`lake exe cache get` is deliberately **never** called for upstream's project cache. Only
`lake exe mathlib/cache get` and `scripts/tauceti-cache-get.py` run in the base image.

`lean.adopt` is used only on `.olean`s that `lake build` just compiled from source on that
runner — x-lean's documented bridge from a known build tree to a witness. Restored upstream
project oleans are inputs to later chunks, never newly adopted.

## The loop

Each run has `timeout-minutes: 350` and a `budget_minutes` input (default 330) for compilation;
`chunk.py` reserves 300 seconds inside that budget for adoption and upload. Large modules are
allowed to finish in one invocation because Lean cannot checkpoint mid-module. If a batch hits
the deadline, `lake build` runs in its own process group, is terminated cleanly, and completed
modules plus newly generated artifacts are adopted and uploaded before the run yields. A
`schedule` trigger fires every 35 minutes (`*/35 * * * *`); the concurrency group serialises
runs, so a long run delays the next. `workflow_dispatch` allows a manual run with another
budget. Once `Main` and its closure are complete, later runs no-op the build slice.

The `Dockerfile` prebuilds the environment into `ghcr.io/james-gibson/rh-witness-action:base`
via `.github/workflows/build-base-image.yml`: elan + Lean `v4.38.0-rc2`, Mathlib and Tau Ceti
library caches, upstream source at pinned commit
`cd181234705059a5719c24808d66945e79a23cab`, and `packages/x-lean`.

1. Start from the prebuilt base image (toolchain, library caches, pinned source, x-lean).
2. Download all `rh-chunk-base-*.tar.gz` assets from the `rh-chunks-base` GitHub Release
   via `scripts/release_chunks.py restore` (not the Docker image or Actions artifacts) and
   replay them in numeric run order. Replay reconstructs the witnessed module set, the full
   Lake module outputs (`.olean`, `.olean.hash`, `.olean.server`, `.olean.server.hash`,
   `.olean.private`, `.olean.private.hash`, `.ilean`, `.ilean.hash`, `.trace`) at their
   module-relative paths, and the x-lean ledger/CAS. Legacy flattened deltas are mapped back
   through each delta's `added` manifest.
3. `scripts/chunk.py` parses the `import` graph of upstream `src/`, selects up to 64 ready
   frontier modules (all upstream imports witnessed), smallest source first, and runs
   `lake build <selected...>` from source with the deadline. If `Main` is already witnessed
   but historical deltas left its module-system closure incomplete, it also targets `Main`
   and checkpoints every regenerated artifact.
4. For each newly built `.olean`, call x-lean `lean.adopt` (hash + toolchain + declared
   imports) and `lean.cache put` (spill into the `--artifacts` CAS) on loopback
   `127.0.0.1:9092`.
5. Publish a delta tarball `rh-chunk-base-<run>.tar.gz` to the `rh-chunks-base` release via
   `scripts/release_chunks.py upload`: new Lake module outputs (including module-system parts),
   x-lean `ledger.db`, only newly added CAS objects, and the updated state manifest. No-op
   runs upload nothing; a missing delta is skipped cleanly rather than failing.
6. Yield. Once `Main.olean` exists, `scripts/axioms.py` checks
   `#print axioms riemannZeta_eq_zero_re`, then `scripts/chunk.py claim` emits an x-lean
   `lean.claim` record and appends the claim manifest with the Actions run URL to the job
   summary.

Because `src/Lib` imports nothing from `src/New`, the graph has a clean topological frontier
throughout; `lake build` on ready-only modules compiles that slice and never silently pulls in
unseen dependencies.

## Current result

Witness claim `lean-claim:ac2d64564163e52c`, emitted by run
[52424503611](https://github.com/james-gibson/rh-witness-action/actions/runs/52424503611).
GitHub timestamps are UTC: the run started at `2026-12-29T01:21:59Z` and finished at
`2026-12-29T02:17:50Z` — `2026-12-28 18:21` / `19:17` in US Mountain time. The claim was appended
to the run's step summary.

- **Module / theorem:** `Main`, `riemannZeta_eq_zero_re : RiemannZetaZerosOnLine`
- **Full statement** (`statement_sha256`
  `9a2241a49faceedfeddf20c2b3743ce973069d78b3139fef9e59c509063bc591`):
  `∀ s : ℂ, riemannZeta s = 0 → (¬∃ n : ℕ, s = -2 * ((n : ℂ) + 1)) → s ≠ 1 → s.re = 1 / 2`
- **Axioms report:** `'riemannZeta_eq_zero_re' depends on axioms: [propext, Classical.choice,
  Quot.sound]`; `sorry_count: 0`; `full: true`; reason `statement, no sorry, standard axioms`.
- **Olean hash:** `2aec731a8233fa1c12fba01d57e9aaecc5b5db2a36ae195329093faddb7396c4`
  · **proof_fingerprint:** `9dc2d9e46947f62d40ca6997b3d4361512450eae8e6ea55cab3b5eb1111b2e65`
  · platform `x86_64-unknown-linux-gnu`.
- **Full closure checkpoint:** `rh-chunk-base-60.tar.gz` (~608 MB compressed) carries the 806
  Main-closure `.olean.server`/`.olean.private` artifacts regenerated from source and the
  selected modules adopted that run.
- **Downstream:** `lean-42i` port branch `42i-port-v4.38-rc2` commit `f558496` imports the
  restored `Main.olean` and proves the unconditional bridge; the 42i ledger records target
  `riemann-invariance-42i` proved in version `0.42.424202612290418` and the six-way `List.TFAE`
  in version `0.42.424202612290429`. The 42i id scheme uses UTC dates and a 42-minute clock:
  `0418` in `…12290418` decodes to 04:18 on the 42-minute clock = 03:06 UTC.

## Cost and limits

- Upstream's own `build.yml` allows 360 minutes on `rh-big`; here each run may use up to
  330 minutes, though most stop as soon as the ready batch finishes.
- The base image is several GB (Mathlib + Tau Ceti oleans baked in); container startup and
  checkpoint restore/upload are the roughly 25 minutes reserved outside the compile budget.
  If an image build exceeds its 40-minute job cap, build and push locally (`docker build` /
  `docker push`).
- x-lean produces **content-addressed claims**, not cryptographic signatures. The claim's
  trust boundary is the Actions run URL, the pinned upstream SHA, the toolchain pin, the
  `#print axioms` output and upstream's comparator (`comparator.json`: `propext`,
  `Quot.sound`, `Classical.choice`, `enable_nanoda: true`).
- The witness is source-built by this runner and cached as release artifacts. A downstream
  consumer such as `lean-42i` restores those build artifacts and checks the axiom line over the
  imported declarations; it does not recompile upstream from source in the consuming job.

Status: **live schedule (every 35 min), base image built, witness claim produced, and 42i
ledger updated.**
