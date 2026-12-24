# Resumable upstream RH witness (draft)

A GitHub Actions design that verifies upstream's `riemannZeta_eq_zero_re` **in ≤20-minute
invocations**, pausing, caching its own progress, and yielding between chunks. No local disk
cost on the macOS node; no changes to `42i` or `lean-42i`.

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

Each run has `timeout-minutes: 20` and a `budget_minutes` input (default 12) for compilation,
leaving ~8 minutes for checkout, cache restore, adoption and upload. A `schedule` trigger fires
every 25 minutes (`*/25 * * * *`), so each bounded attempt gets a 5-minute gap before the next;
`workflow_dispatch` allows a manual run with a different pinned SHA or budget. Once `Main` is
witnessed, later runs no-op on the ready frontier.

1. Checkout `leanprover-community/riemann-hypothesis` at a pinned SHA and
   `gibsunas/lemon-x-files` (for `packages/x-lean`).
2. Install `v4.38.0-rc2`; restore Mathlib + Tau Ceti library caches.
3. Download all `rh-chunk-<ref>-*` artifacts and replay their delta manifests to reconstruct
   the witnessed module set and the `.lake/build/lib/lean` tree.
4. `scripts/chunk.py` parses the `import` graph of upstream `src/`, selects the largest
   **ready frontier** (all upstream imports already witnessed) that fits the measured time
   budget, and runs `lake build <selected...>` from source with a hard deadline.
5. For each newly built `.olean`, call x-lean `lean.adopt` (hash + toolchain + declared
   imports) and `lean.cache put` (spill into `--artifacts` CAS) on loopback `127.0.0.1:9092`.
6. Upload a **delta artifact** `rh-chunk-<ref>-<n>` containing only the new oleans, the
   x-lean `ledger.db` / CAS delta, and the updated manifest. Versioned keys avoid immutable
   Actions-cache overwrites; delta uploads avoid re-uploading the whole tree every run.
7. Yield. Dispatch again until `Main` is witnessed; the final run runs
   `#print axioms riemannZeta_eq_zero_re`, emits an x-lean `lean.claim` address and uploads
   the claim manifest with the Actions run URL.

Because `src/Lib` (498 files) imports nothing from `src/New` (307 files), the graph has a
clean topological frontier throughout; `lake build` on ready-only modules compiles exactly
that slice and never silently pulls in unseen dependencies.

## Cost and limits

- Upstream's own `build.yml` allows 360 minutes on `rh-big`; a ≤12-minute slice per run
  therefore implies roughly 5–30 dispatches on a large runner, more on a small one. Measure
  one chunk before committing to a count.
- x-lean produces **content-addressed claims**, not cryptographic signatures. The claim's
  trust boundary is the Actions run URL, the pinned upstream SHA, the toolchain pin, the
  `#print axioms` output and upstream's comparator (`comparator.json`: `propext`,
  `Quot.sound`, `Classical.choice`, `enable_nanoda: true`).
- `riemann-invariance-42i` stays unproved in `ledger.json` unless a separate external-witness
  receipt/status class is added to `scripts/ledger.mjs` and `scripts/verify.mjs`.

Status: **draft, not run.** No receipts or ledger statuses have been changed.
