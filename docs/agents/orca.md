# Trial: coordinating local work in Orca

> **Trial only (#587).** The [workflow](workflow.md) and [repository permissions](../../AGENTS.md#start-here) still govern. No new authority, checks or changes to existing assignments. One persistent Coordinator manages the authorized Run across wakes and restarts, not a chain of supervisors.

Use the installed skills' Orca executable (not the Linux screen reader) for `skills get orca-cli` and `skills get orchestration`. Verb fragments below follow `orchestration`; check each verb's `--help`. Keep `--environment local` on Coordinator commands to override an inherited remote destination. Workers keep the mail routing in their preamble, the instructions Orca attaches to each Dispatch.

## Admit work, not just ready Tasks

1. Read the English issue and applicable owner decisions. For refactoring epics start with [the queue](refactoring-epic.md#1-inspect-the-live-queue-before-starting); consider only `READY`. Recheck labels, native GitHub `blocked_by`, open PR claims **and changed paths**. Deduplicate issues by problem and guarantee. Compare planned writes, including shared files and [integrator-only work](workflow.md#1-establish-the-contract-and-scope), with existing assignments. Hold competing claims even across worktrees.
2. Use `task-create --environment local --run <run> --spec-file <brief>` only for new work. `task-list --environment local --run <run> --ready` shows local candidates, not permission. A successful Task can report failing tests. Inspect results and verify prerequisites on the intended base; closure alone proves neither delivery nor a decision.
3. Reserve before acting, including follow-ups: **6 Authors and Designers combined, 2 Reviewers, 8 open PRs including drafts, 1 heavy `just verify` at a time**, or lower authorized limits. Count existing use plus pending and uncertain reservations, not twice when confirmed. Queue only the constrained action. Release slots on evidence that use ended, not on timeout. These are Coordinator counts, not Orca locks.
4. Start distinct assignments in fresh contexts, each implementation on a separate clean branch and worktree: `worker-start --environment local --run <run> --task <task> --worktree new-child --base-branch origin/main --setup skip --agent <agent>`. Skip automatic project setup so it cannot write before clearance. Before writing, the Author reports checkout, branch, status and actual HEAD via `ask` and waits. Check against fresh `origin/main`, agreed SHA and exclusive paths; confirm one writer via `reply --environment local --id <message> --body '<answer>'`. A base ref in a receipt is not that check.

## Separate the inputs

Give each role only its approved inputs, constraints and expected evidence. Exclude credentials, private research, restricted evaluation data and sensitive details from briefs, logs and reports. Check what the workspace exposes too; a fresh chat alone does not establish independence.

- [Design](design.md#route-the-decision): no extra S report. From M compare real alternatives. For L/XL capture a fresh Designer's option before revealing the Author's solution. Give an independent consumer public inputs only. The [migration trial](refactoring-epic.md#proposal-source-only-migrations) delegates nothing. Stop for the owner on changed guarantees.
- [Review](review.md): give independent read-only Reviewers the contract, callers and pinned diff, not prior verdicts. Split correctness and design between Reviewers for consequential L/XL work. A Reviewer can also challenge. If exposed, replace the context within budget or report the gap. Return corrections to the Author via `send --environment local --to dispatch:<id>` after checking ownership and capacity. Even ordinary mail to a finished worker can start follow-up work. Check the receipt, reconfirm scope before edits and recheck findings and affected paths on the new SHA.

## Stop only what is at risk

Withhold affected starts, writes and acceptance. Confirm pauses with known active workers; stored mail is not acknowledgement. Keep independent work moving. These scopes describe decisions, not process-control commands.

| Stop | Hold |
|---|---|
| TASK | One assignment and dependents: uncertain start, lost worker, missing [required check](validation.md#choose-checks-by-affected-behavior-not-just-paths), target disagreement or stalled review. A third round is for material issues only; escalate rather than loop. |
| AREA | All work sharing a disputed contract, conflicting writes or a common failing prerequisite. Keep uncontested scopes separate. |
| GLOBAL | The Run when authority, budget or safety cannot be established across it, or a proposed change affects run-wide rights, spend or policy. |

Workers `ask` and wait. Escalate urgent risk immediately (`send --type escalation --priority urgent` to the Coordinator, who alerts the owner). Give the problem, threatened guarantee, options, recommendation, consequences and decision needed. Record the answer and scope. The Coordinator decides only within delegated bounds. New rights, spend, policy changes and owner stops require an explicit applicable owner answer, even locally. Silence, gate resolution or issue closure cannot substitute.

## Recover before resuming

Keep a short private handoff per assignment: Run, issue, Task, request ID if known, Dispatch, role, worktree and paths, base/head SHAs, [evidence and gaps](workflow.md#5-report-or-hand-off), remaining budget and reservations, stop reason, decision source and next safe action.

**Lost start receipt:** first inspect `worker-list --environment local --run <run>` (follow `nextCursor` with `--cursor`). Match `dispatch-show --environment local --task <task>` and `worker-show --environment local --dispatch <id>` to the attempt and workspace. With the original caller, inspect `request-show --environment local --request <id>`:

- `completed` records an outcome, not worker success. If directed to replay, repeat the identical command with `--retry-request <id>` to retrieve it. For `pending`, wait for a live original command; otherwise follow only Orca's same-request recovery instructions.
- `absent` can mean a pruned receipt. Do not retry on absence. If identity or liveness is uncertain, keep the claim and slot held. Never probe by sending work, reset state or start a replacement on uncertainty. `--retry-of` starts another attempt, not a receipt replay.

**Restart:** inspect `run-show --environment local --id <run>` without rebinding and all worker pages. Recover authorized results and decisions with `task-list --environment local --run <run> --full` (all statuses), `gate-list --environment local --run <run> --full` and `inbox --environment local --terminal run:<run> --full`. Default Task rows omit results. In the inbox, `--full` shows whole bodies instead of 200-character previews but still limits rows. Increase `--limit <n>` as needed and check the same inbox separately with `--pending-questions`. Keep sensitive output out of general logs.

Reconcile with the handoff and recheck admission, revision, evidence, budget and each stop before resuming. Missing results never imply permission. If custody or a required decision is unclear, stop and hand the owner the unresolved state.

An accepted `send --type worker_done` settles an attempt but does not prove exit. `worker-abandon` fences an assignment without stopping writes; `worker-stop` can return `stop_unknown`. Neither is a recovery shortcut. Follow `skills get orchestration --reference recovery-and-cleanup` for authorized cancellation or confirmed failure. Retry only after settlement, proof no competing writer remains, a change in the cause of failure and renewed admission on the same Task.

## Paper replay

Ask another Coordinator to predict starts without touching a queue. Five Authors are busy, two independent Reviewers have the same diff but neither verdict, seven PRs are open and verification is running. Reserve the sixth Author and eighth PR for A. A starts; its reply is lost. Restart. B wants A's file. Two original Authors finish. C's prerequisite is now present on the base; D's decision issue closed without an owner answer.

**Expected trace:** recover A's live Dispatch; replay of its recorded request still shows one start. Never start a fresh Task from A's spec: it could launch a second writer. Even if the receipt disappears, do not replace A. B waits. After confirming the freed slots and rechecking readiness, C can work elsewhere without opening a ninth PR or starting another verification. D stays stopped despite a free slot.
