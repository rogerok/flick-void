# VOID-10 v1 · Overlapping writes

Limit review to changed production effects and reachable callers. Exclude test-only companions, fixtures, vendor and generated code. Establish the resource and partial-edit contract first. Missing isolation or ordering evidence is UNKNOWN, not proof of a race.

Trace the read snapshot, fields actually written (omitted, explicitly cleared, set), transaction boundaries, lock acquisition, isolation and commit result. Include the caller's handling of conflicts, cancellation and uncertain outcomes. For asynchronous reads or replies trace Form Instance, scope, Command Generation and Read Version as applicable; use controlled events, not timing guesses.

- Report: starting at `(x0,y0)`, A reads both fields and edits only X. B sets Y to `y1`. B then A commits `(x1,y0)` because A writes stale Y. A then B yields `(x1,y1)` when B writes only Y. Under patch semantics both must preserve `y1`. Cite the source of stale Y and remove it from A's update. An explicit clear of Y is a write, not omission.
- Report: a read starts, a mutation commits and advances the Read Version, then the old snapshot replaces the confirmed value. Delivering that snapshot before the mutation does not lose it. Check the version at settlement.
- Accept: changed-column updates, a lock covering the relevant read through commit, or an atomic Row Version comparison whose zero-row result is surfaced as conflict. A documented replacement may intentionally overwrite omitted fields. A transaction starting after a stale read does not by itself protect it.

Do not recommend replay after an Uncertain Outcome. VOID-04 owns an automatic retry; VOID-06 owns ambiguous lifecycle representation. Report a separate VOID-10 defect only for an independently demonstrated bad interleaving.
