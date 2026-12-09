# Change Contract

The loop judges every plan, review, fix and verification against this contract before anything else: it outranks
passing tests, clean types and lint. Adapt it to your project, and keep every rule short enough to check.

## 1. State the invariant

Each change states the **invariant it establishes** and the **layer responsible for keeping it**, and it edits that
layer. A change that edits somewhere else is rejected. When no layer is responsible yet, adding one is the change.
When no invariant can be stated, the change is not ready.

Write the invariant so that **breaking it reproduces the problem**. A sentence about responsibility is not an
invariant.

- Invariant: "A retry is never scheduled after the request's deadline has passed."
- Not an invariant: "The retry module handles timeouts." Any edit inside the retry module satisfies it, so it does
  nothing to stop a fix from being bolted onto a caller instead.

## 2. Edit the responsible layer, and only as much as needed

- Fix the layer that keeps the invariant. Adding a guard in a caller further downstream hides the defect.
- Prefer the smallest diff that restores the invariant. Extra paths, optimisations, refactors and opportunistic
  clean-ups go into separate work items.
- Build on existing modules, helpers, tests and scripts. Anything new needs a reason the existing ones fall short.

## 3. Connect requirements to evidence

- Each acceptance criterion maps to a plan step and to the check that demonstrates it.
- Verification means something was run: the reproducer, or tests that exercise the change, passing. When the loop's
  environment cannot run it, the verifier names the suite, job or check that will. Reading code is never
  verification by itself.

## 4. Causes, behaviour, candour

- Look for the cause, not the first symptom, and judge what users experience as well as what tests report.
- Answer a mistaken finding with evidence; fix a correct one rather than arguing.
- Never put secret values in any loop output.
