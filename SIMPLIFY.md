# Simplicity pass (2026-12-06)

Branch `claude/nice-sagan-aqw29m`. Class R work only (refactors, dead-code deletion, lint config). The CI lint job
touches a gate definition (Class C), so it was split out of this branch into its own pull request, which waits for a
human key (see "Conflicts" below).

**Result: no 2x cut.** Code lines went up 0.3%. The 2-4x target needs whole subsystems removed, and this
repository's `AGENTS.md` says to keep those subsystems green and makes removing one an owner decision. What this pass
did instead: deleted the dead code it could prove dead, broke up the six worst functions, and added lint rules so the
complexity cannot grow back unnoticed.

## Before and after

Code lines: `git ls-files '*.py' '*.js' '*.mjs' '*.ts' | xargs wc -l` (tests included, docs and data excluded).
Decision points: the sum of (CCN - 1) over every function, from `lizard -l python --csv` on `syberlabs syberwork
scripts benchmarks examples case_studies conformance adapters` (tests are not counted because they did not change).

| Measure | Before (`f5f4a1b`) | After | Change |
|---|---:|---:|---|
| Code lines | 91,120 | 91,393 | +273 (+0.3%) |
| Code files | 271 | 271 | 0 |
| Decision points (non-test) | 11,610 | 11,494 | -116 (-1.0%) |
| Functions (non-test) | 2,183 | 2,260 | +77 |
| Functions over CC 10 (non-test) | 364 | 367 | +3 |
| Highest CC of any function | 141 (`mapcheck`) | 85 (`scripts/run_shards.py: _run`) | |
| ruff rule set below, files clean | not configured | 217 files on the ratchet list | |
| `mypy --strict` clean modules | not configured | 21 | |

Lines went up because breaking a 140-branch function into ten named functions adds a `def` line and a docstring for
each piece. The functions over CC 10 went up by 3 for the same reason: one function at CC 141 became several at
CC 11 to 18.

## Abstractions questioned

| Abstraction | Decision |
|---|---|
| `syberlabs` (SDK core) and `syberwork` (application) as two packages | Kept. The split is a canonical seam (`AGENTS.md`, Class C); `tests/test_package.py` enforces it. |
| Four copies of the `NoRedirect` urllib handler | Collapsed into one, `syberlabs.targets.NoRedirect`. `syberwork.core.NoRedirect` still imports. |
| `syberlabs/cli.py`: one 127-branch `if args.command ==` chain | Collapsed into two dispatch tables (`_KIT_COMMANDS`, `_THREAD_COMMANDS`) of one function per subcommand. |
| `syberwork/server.py`: route `if/elif` chains | Reads are `match` statements over path segments. Case writes are a table of one-line calls. `reconcile` stays a spelled-out branch because factory gate G6 reads that exact code. |
| `benchmarks/scenarios/host.py` stand-in hosts (`_StandIn` and three subclasses) | Deleted. Their only runner was removed in #166. The recorded rows stay in `benchmarks/results/`. |
| `factory/harness.journal_digest`, `factory/policy.SOURCES` | Deleted. No caller (`ledger._file_digest` does the same job). |
| `syberlabs/factory` (Space-Time Parsing, 5,843 lines) | Kept. It is reachable from the CLI and CI (`factory-gates.yml`), and no consumer outside this repository is named. **Candidate for removal by owner decision.** |
| `syberlabs/eval` (SyberEval, 3,276 lines) | Kept, same reason. Candidate for removal by owner decision. |
| GitHits client, query guard, Claude Code provider (3,438 lines) | Kept. They are part of the pilot's arm B; see `docs/GITHITS.md`. |
| `evolve.py`, `exchange.py`, `evolution.py` (1,651 lines), `mappings.py`, `economic_http`, `resolutions`, `reference_system.py` | Kept. `AGENTS.md` "Scope discipline" names these and says to keep them green. |
| Builder substrate (`builder.py`, `syberwork/builder_*`, `coordination.py`; 2,442 lines) | Kept. Implemented as a substrate for a UI that is not built (`docs/ROADMAP_STATUS.md`). Candidate for owner review. |
| Gate scripts `scripts/g2`-`g8` (1,998 lines) and `scripts/run_shards.py` (1,219 lines) | Kept. Each is a CI gate definition (Class C). |
| `packages/agent-ts` (1,238 lines of TypeScript) | Kept. `tests/test_agent_ts.py` and the G8 gate run it. |

Removing the owner-decision candidates above would take about 11,000 product lines, plus about 11,700 test lines for
factory, eval and GitHits. That is roughly a 25% cut, still short of 2x. Getting to 2x means removing most of the
listed subsystems, and that is a product decision for the owners (Mateo; Seth for technical canon), not a refactor.

## Complexity report

CCN from lizard (it counts `and`, `or` and comprehension `if`s, so its numbers run higher than ruff's mccabe).

| Function | Before | After (largest piece) | Extracted |
|----------|-------:|----------------------:|-----------|
| `factory/featuremap.mapcheck` | 141 | 17 (`_scope_findings`); `mapcheck` itself 14 | `_header_findings`, `_feature_id`, `_trace_findings`, `_scope_findings`, `_overlap_findings`, `_criterion_findings`, `_criteria_findings`, `_hidden_findings`, `_risk_ok`, `_reference_findings`, `_coverage_findings`, `_pair_findings`, `_graph_findings` |
| `metrics._thread` | 135 | 21 (`_githits_lookups`); `_thread` itself 18 | `_turns`, `_opened`, `_pull_request`, `_delivered`, `_agent_time`, `_fix_rounds`, `_declared_lookups`, `_githits_lookups`, `_blocked`, `_review_rejections`, `_interventions`, `_runner`, `_facts` |
| `cli._run` | 127 | 6 (`_propose`); `_run` itself 4 | one function per subcommand, `_proposer`, `_search_line`, `_evolve_policy` |
| `evolution.check_evolution` | 66 | 15 (`_check_promotion`); `check_evolution` itself 2 | `_check_scope`, `_check_operators`, `_check_budget`, `_check_evaluation`, `_check_check`, `_check_promotion`, `_optional_int` |
| `githits._filter` | 63 | 11 (`_filter_search`); `_filter` itself 2 | `_filter_example`, `_filter_read`, `_filter_search`, `_filter_grep`, `_filter_list`, `_grep_hit_excluded`, `_entry_excluded` |
| `server.make_server.do_GET` | 58 | 10 (`_registry_read`); `do_GET` itself 9 | `_api_read`, `_case_read`, `_registry_read`, `_read`, `_work_items`, `_builder_read`, `_profile` |
| `server.make_server.do_POST` | 45 | 10 (`_write`); `do_POST` itself 5 | `_write`, `_install`, `_case_operation`, `CASE_OPERATIONS`, `_ask_witness` |
| `cli._records` | 23 | 4 | `_export_records`, `_export_record`, `_verify_chains`, `_journal_records` |

Behavior verified: the full unit suite, the conformance golden traces and the G6 lint (commands below). Finding
text, refusal order, HTTP statuses and CLI output are unchanged.

## Lint rules added

`pyproject.toml` configures ruff with the standard's thresholds: mccabe complexity 8, nested blocks 3, statements 30,
arguments 4, branches 8, returns 4. It also turns on `ANN`, `B`, `SIM`, `RET`, `PIE`, `UP`, `F` and `E`. `E501` (line
length) and `I` (import order) are off. The repository has no formatter, so turning either on would rewrite most files
without removing a single branch. Tests may exceed the size limits only.

Files that broke a rule when the rules were adopted are listed per file under `[tool.ruff.lint.per-file-ignores]`.
That list is the ratchet: 217 files and 5,673 findings. Remove an entry once its file is fixed, and never add one. The
ratchet works per file and per rule, so a new complex function inside a file already listed for `C901` still passes.
Reviewers should watch for that until the file comes off the list.

`mypy --strict` runs over the 21 modules listed in `[tool.mypy] files`. Add each module to the list once it is clean.
The `lint` extra pins `ruff==0.16.9` and `mypy==2.3.1`, the versions installed where this pass ran. A `lint` job in
`ci.yml` that runs `ruff check .` and `mypy` is drafted in a separate pull request (Class C).

The cyclomatic-complexity skill is vendored at `.claude/skills/cyclomatic-complexity/`.

## Verified

| Command | Result |
|---|---|
| `ruff check .` | pass |
| `mypy` | pass (21 files) |
| `PYTHONPATH=. python3 scripts/g6_bridge_mapping_lint.py` | pass |
| `PYTHONPATH=. python3 -m unittest discover -s tests -q` (CPython 3.13, Linux) | 1503 run; 1 failure (the browser test below), 25 skipped, 8 expected failures |
| `PYTHONPATH=. python3 -m conformance.run` | pass (23 golden traces matched) |

The baseline run of the full suite was invalid. I edited files while it ran. Its seven errors came from a half-written
import (`NoRedirect`), and its six G6 lint failures came from an unfinished server edit that was later corrected. The
seven erroring tests pass on a clean `origin/main` checkout and on this branch. One test,
`test_console.ConsoleBrowser.test_the_purchase_order_path_completes_in_a_browser` (a Playwright run that times out after
30 s), also fails on a clean `origin/main` checkout on this machine, so it is environmental, not a regression.

Not verified: Windows, CPython 3.11 and 3.12, PostgreSQL, the Compose cell, and `conformance.clean_install`.

## Conflicts with the standard (the repository's rules won)

- The standard asks for a 2-4x cut. `AGENTS.md` "Scope discipline" says to keep the named subsystems green, and makes
  adding or removing a subsystem an owner decision. No subsystem was removed.
- Adding the `lint` job to `.github/workflows/ci.yml` changes a gate definition (Class C). It was removed from this
  branch and drafted as its own pull request, which needs Mateo's key (or Seth's, for technical canon) before it merges.
- `tests/test_g6_bridge_mapping.py` pins the exact text of the server's reconcile route. That route stays a spelled-out
  `elif` branch rather than an entry in the operation table.
- `README.md` (Class P) is unchanged.

## Remaining work

- Hotspots still over CC 40: `scripts/run_shards.py: _run` (85), `claude_code.ClaudeCodeProvider._call` (70),
  `experiment.report` (61), `examples/critic_rules.py: visit_Call` (57), `factory/cli._run` (55),
  `experiment._run` (54), `builder.normalize_world_definition` (53), `factory/space.index` (50),
  `claude_code.ClaudeCodeProvider.__init__` (50), `evolution.candidate_record` (49), `evolution.search_record` (48).
- `syberlabs/cli.py`, `featuremap.py` and `server.py` are not yet `mypy --strict` clean. In `cli.py` the provider
  classes do not satisfy the `SearchProvider` protocol, and `featuremap.py`'s graph helpers have no annotations.
- The ratchet list: 217 files.
- Owner decisions on the candidate subsystems listed above.

## Round 2 (2026-12-07): factory, eval and Builder removed

The owner's round-2 dispatch made the owner decision the first round left open: remove the three candidate
subsystems. It also asked for a fix of the two CodeQL alerts on this pull request.

### Cuts

| Cut | Removed | Lines removed (code, tests, docs) |
|---|---|---|
| `syberlabs/factory` (Space-Time Parsing) | the package, `syberlabs factory` CLI, `syberlabs/static/factory.html`, `examples/factory_self_check.py`, `tests/test_factory*.py`, the factory simulation campaign, `docs/FACTORY*.md`, `docs/architecture.declared.json` | 9,336 |
| `syberlabs/eval` (SyberEval) | the package, `syberlabs eval` CLI, `tests/test_eval_*.py`, `tests/test_evaluation_worlds.py`, `docs/EVAL.md`, `docs/EVALUATION_WORLDS.md`, `RepairProvider`'s `feedback_filter` (eval was its only user) | 6,719 |
| Builder substrate | `syberlabs/builder.py`, `syberwork/builder_http.py`, `builder_rows.py`, `coordination.py`, the `/api/builder/*` routes, `tests/test_builder_*.py` | 3,881 |

- **Removed URLs:** every `/api/builder/...` GET and POST now answers 404 `not_found`. `actor_of` moved into
  `server.py`. Other forbidden console reads still answer 403.
- **Saved data still loads:** storage migrations 0004 and 0005 and their tables, `SNAPSHOT_TABLES` and the backup
  groups are kept, so an existing database and snapshot open as before. The pre-registered `evals/` data is kept.
- **Frozen files untouched:** `spec/` schemas and `spec/BUILDER.md`. `spec/GAPS.md` gains "closed by removal" notes
  on entries 24, 25, 60, 62 and 67, which `tests.test_gaps` reads.
- **Outside callers:** Syber's bench (`lib/bench/mine.mjs`, `lib/bench/swebench.mjs`, `test/bench-sets.test.mjs`)
  writes the `syberlabs.eval/task.v1` schema. Nothing here reads it now. No code in Syber, MasterMind or
  process-compiler imports the removed modules or calls `/api/builder`.
- **Archive:** commit `3fb583c` (the round-1 head) holds the removed code. The tags `archive/factory-2026-12-07`,
  `archive/eval-2026-12-07` and `archive/builder-2026-12-07` could not be pushed from this session (the proxy
  refuses tag pushes).

### CodeQL

- `syberlabs/targets.py` (critical, SSRF at line 85): `_dialed_host` built a `urllib.request.Request` from a URL
  not yet accepted, which CodeQL reads as a request to it. It now runs the same parsing steps `Request` runs
  (`unwrap`, drop the fragment, split scheme, split host, unquote) and builds no request. Same answer as before
  on 201,944 generated URLs. The allowlist check (`trusted_origin`) is unchanged.
- `syberwork/server.py` (high, path injection at line 489): the static path is now the `ASSETS` key itself, never
  the requested text, and `_static` resolves it and refuses anything outside `static/`.
- No alert was dismissed.

### Before and after (`git ls-files '*.py' '*.js' '*.mjs' '*.ts'`, lizard on non-test files, measured the same way both times)

| Measure | Round-1 head | Round 2 | Original (`f5f4a1b`) |
|---|---|---|---|
| Code lines | 91,393 | 72,835 (-20.3%) | 91,120 |
| Code files | 271 | 230 | 271 |
| Functions (non-test) | 2,958 | 2,417 | |
| Decision points (non-test) | 13,087 | 9,765 (-25%) | |
| Functions over CC 10 (non-test) | 413 | 303 | |

Against the original: 0.80x code lines. (The round-1 table above used a narrower lizard file set, so its
complexity numbers are not comparable with these.)

### Verified

`ruff check .` clean; `mypy` clean (18 files); `scripts/g6_bridge_mapping_lint.py` ok; `conformance.run` matched
23 golden traces; `unittest discover` 1,288 run, 1 failure: the Playwright test
`test_the_purchase_order_path_completes_in_a_browser`, which fails the same way on the round-1 head on this machine.

## Round 3 (2026-12-08): structural pass

The owner asked for "more", by collapsing structure rather than removing features. Class R work only (a refactor
and a lint ratchet entry); nothing is removed that a user or a test sees.

- **The store-class layer, inlined.** `syberwork/storage.py` held six thin classes (`ContractStore`, `PolicyStore`,
  `ActionRegistry`, `SourceRegistry`, `CaseStore`, `EventStore`), each method one SQL statement, with
  `syberwork/core.py` as their only caller. `Work` now runs those statements itself. The contract, action and
  source installs share one `_publish` (the policy install keeps its own version checks): read the stored body
  under the key, refuse a different one, insert once. The statements touch the same rows as before, and the refusal
  codes and their order are unchanged.
  `ReservationStore` stays: two test files drive it directly. One red-team test read an action through
  `ActionRegistry`; it now reads the same row with the same `SELECT`. -131 code lines.
- **Ratchet:** `syberwork/server.py` no longer breaks `PLR0912`, so that entry is gone.
- **Looked at and kept:** jscpd (12 lines, 80 tokens) finds 414 duplicated lines in 72,000. The largest are the
  unittest result classes in `scripts/g2`/`g3` (gate definitions, Class C) and the bridge red-team tests that G2
  and G3 count by name; neither was touched. `vulture` at 60% finds no dead code outside HTTP handler overrides,
  registered admission rules and protocol names. The SDK modules (`syberlabs/*`) are imported by tests and by
  callers as a public surface, so merging small modules would change import paths.
- **CodeQL:** `_document` and `_publish` build `SELECT`/`INSERT` text from table and column names that are string
  literals at every call; values stay bound parameters.

### Before and after (same commands as round 2)

| Measure | Round 2 | Round 3 | Original (`f5f4a1b`) |
|---|---|---|---|
| Code lines | 72,835 | 72,704 (-0.2%) | 91,120 |

Against the original: 0.80x. **2x is out of reach without removing features.** Candidates for the owner, with sizes
(code + tests):

| Candidate | Lines |
|---|---:|
| GitHits pilot: `githits.py`, `githits_pace.py`, `githits_cli_entry.py`, `query_guard.py`, `claude_code.py`, `scripts/pilot_dry_run.py`, `scripts/githits_engineering_smoke.py` and their tests | 12,115 |
| Evolutionary search: `evolve.py`, `exchange.py`, `evolution.py`, `search.py`, `examples/evolve.py` and tests | 3,560 |
| Benchmarks: `benchmarks/` and its scenario tests | 3,173 |
| Experiment report: `experiment.py` and its tests (`metrics.py` stays; the cell's work-item view uses it) | 1,618 |
| Reference ERP and its case study | 674 |

AGENTS.md "Scope discipline" names most of these and says to keep them green, so each is an owner decision. All of
them together would leave about 51,500 lines: 1.77x of the original, still short of 2x.
