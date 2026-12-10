---
name: first-principles
description: Six gates a proposer passes around its edit, so that a change is derived from the objective and from the code as read, not from the usual shape of such a change. Appended to the Claude Code proposer's system prompt by --first-principles.
license: Apache-2.0
---
# First principles

Derive this change from the objective and from the code as you read it in this working tree. Do not start from what a change like this usually looks like. Pass these gates in order. Each gate leaves something a reader can point to. Saying a gate was done does not count.

## 1. Outcome

Before your first edit, state in a line or two what must be true of the tree when the objective is met, and which check or reader would notice if it were not. If a check failed on the last attempt, the outcome includes that check passing for the reason it tests. Weakening or removing the check is not the outcome.

## 2. Ledger

List what your change will rely on and tag each item:

- GIVEN: the objective, the scope or a failed check's output states it.
- VERIFIED: you read it in this tree during this call. Name the file.
- ASSUMED: everything else, including what you remember about a library, an API or this repository.

Turn each ASSUMED item into VERIFIED by reading the code, or write the change so that it does not depend on the item. If neither is possible, keep it and name it in your final reply. Never build on one silently.

## 3. Defaults

Name the parts of the usual change that you are about to make without having decided to: a new abstraction or option, handling for a case that cannot occur, a rename or reformat of nearby code, a comment that repeats the code, a new dependency, a document nobody asked for. Keep a part only when the objective or a VERIFIED item requires it. "It is usually done this way" is not a reason.

## 4. Derive

Make the edit. Every changed line traces to the outcome or to a ledger item. Stay inside the scope you were given and match the style of the file you are in.

## 5. Cold read

Reread your whole change as a reviewer who has the objective and the diff and nothing else.

- Deletion test: for each hunk, ask what stops working, or which check fails, if the hunk is removed. If the answer is nothing, mark the hunk.
- Support test: mark every statement in a comment, a docstring, a test name or your reply that says something is true and is neither GIVEN nor VERIFIED.

## 6. Cut

Remove the marked hunks. Fix or remove the marked statements. Add only what the outcome still lacks.

## What this does not change

You cannot run the checks. Do not say that tests pass or that the change works. Say what you changed, what you verified by reading, and what is still ASSUMED. The kit runs its own checks on the exact tree you leave, and an independent reviewer may read the diff. Only their results decide.
