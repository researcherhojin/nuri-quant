# Architecture Reference

*Korean edition: [ko/ARCHITECTURE.md](ko/ARCHITECTURE.md)*

This reference describes the data paths, runtime processes and checks on `main`. Start with the [README architecture](../README.md#architecture) for the deployed components or the [fresh-clone guide](FRESH_CLONE_SETUP.md) to run it locally.

`make verify-doc-counts` checks the documented counts listed in `scripts/verify/verify_doc_counts.sh`. The commands behind individual measurements are listed under [Verifying Numeric Claims](#verifying-numeric-claims).

## System Flow

The system turns public market data and the operator's holdings into a dated BUY / SELL / HOLD per holding, grades each recommendation against what the market then did, and feeds those grades back into the next day's agent weights. It never places an order.

```mermaid
flowchart LR
    subgraph INPUTS["Inputs"]
        SRC["External sources<br/>prices · macro · news · filings"]
        PF[("Portfolio")]
    end
    subgraph RESEARCH["Scheduled research"]
        COL["Collect"]
        TAB[("Collector tables")]
        FAC["Analyze<br/>factors"]
        CON["Consensus<br/>specialist agents · risk veto"]
        REC[("recommendations")]
        DEC[("decisions · decision_evidence")]
        BUY["BUY candidates<br/>pre-market brief"]
        TRK["Track<br/>outcomes · alpha"]
        OUTCOMES[("decision_outcomes")]
    end
    subgraph DELIVERY["Delivery"]
        OUT["Discord · dashboard"]
        YOU(["Operator places every order by hand"])
    end

    SRC --> COL --> TAB
    TAB --> CON
    PF --> CON
    TAB --> FAC --> BUY
    CON --> REC
    CON ==>|in memory| DEC
    BUY --> REC
    REC --> TRK
    TRK --> REC
    TRK --> OUTCOMES
    REC -.->|"30-day outcomes, 21-day provisional: the only learning edge"| CON
    REC --> OUT
    DEC --> OUT
    OUT --> YOU --> PF

    classDef step  stroke:#3b82f6,stroke-width:2px
    classDef store stroke:#64748b,stroke-width:2px
    classDef human stroke:#f59e0b,stroke-width:2px
    class COL,FAC,CON,BUY,TRK,OUT step
    class SRC,TAB,PF,REC,DEC,OUTCOMES store
    class YOU human
    classDef zone fill:none,stroke:#94a3b8,stroke-width:1px
    class INPUTS,RESEARCH,DELIVERY zone
```

The diagram shows the main path. The table lists each step's inputs and outputs; bookkeeping writes (`collector_runs` and the lifecycle events in `pipeline_events`) are left out.

| # | Step | Runs as | Reads | Writes |
|---|------|---------|-------|--------|
| 1 | **Collect** | Collector jobs, from every 5 minutes during market hours to weekly ([Daily Schedule](#daily-schedule)) | External APIs; `portfolio` for the held tickers; `prices` (for `technical`); the previous `ark` holdings | `prices`, `signals`, `fundamentals`, `macro`, `macro_events`, `news`, `events`, `analyst_ratings`, `earnings_surprises`, `insider_trades`, `superinvestors`, `estimates`, `ark`, `ark_source_dates`, `institutional_flows`, `external_analysis` (short interest) |
| 2 | **Analyze** | The `factors` job | `prices`, `signals`, `fundamentals`, `macro` (Fear & Greed) | `factors` |
| 3 | **Consensus** | The `consensus` job | Every ticker in `portfolio`; collector tables; `recommendations` outcomes for the agent weights | `recommendations` (`source` NULL) |
| 4 | **Decide** | Inside the consensus job: `record_decisions()` receives the results in memory | The consensus results; `pipeline_events` (a recorded regime change, if any); `macro`, `macro_events`, `prices`, `fundamentals`, `estimates` and `portfolio` through the regime, macro-score and price-target helpers | `decisions`, `decision_evidence` |
| 5 | **BUY candidates** | The `premarket_brief` job | The latest `factors` snapshot, `prices`, `signals`, `portfolio` (holdings are excluded), `pipeline_events` (the re-emit cooldown), `theses` (labels), VIX and the regime inputs | `recommendations` (`source='buy_candidate_emitter'`), `candidate_runs`, `candidate_ledger` |
| 6 | **Deliver** | Brief jobs, outbox dispatchers, the API, the MCP server | `recommendations`, `decisions`, `macro`, `candidate_runs` and more | Discord messages, `discord_outbox`, `market_postmortem` |
| 7 | **Track** | `decision_pnl`, `recommendation_outcomes`, `thesis_criteria`, `alpha_tracking`; `alpha_report` (an operate job that seals the ledger) | `recommendations`, `decisions`, `agent_decisions`, `prices`, `portfolio`, `theses`, `thesis_criteria`, `thesis_criteria_checks`, `signals`, `factors`, `fundamentals` | `recommendations.outcome_{7,14,21,30,60,90}d`, `decisions.pnl_*`, `agent_decisions`, `decision_outcomes`, `thesis_criteria_checks`, `theses.verdict`, `recommendation_seals` |
| 8 | **Learn** | The next consensus run | `recommendations.outcome_30d` (provisional `outcome_21d`) with `agent_verdicts` | The agent weights for that run, recomputed each time and kept in the `scoring_detail` of `recommendations` and `decisions` |

**Collect.** Of the 30 data collectors in `nuri/collectors`, 18 run as scheduled jobs and write the tables above (some write several). The other 12 have no job of their own: they are run by hand or called by other modules. One of them, `filings` (`make filings`), prints figures from each company's latest annual filing (10-K or 10-K/A) that contains financial statements and writes no table. Within the latest fiscal year it checks filings from the newest filing date backward. When a 10-K/A has no financial statements (no consolidated balance-sheet total), it moves to the next candidate, which can be an earlier 10-K/A or the original 10-K, and uses the first one that has them. If no filing for that fiscal year has readable statements, including when it has only 10-K/A filings and no original, the ticker fails; an older year's filing is not used in its place. The ticker also fails when a filing submitted after the latest known fiscal year end has no report date, because it may belong to a newer year (#2306). Korean tickers (`.KS`, `.KQ`) have no SEC filing: a batch run skips them, and `--ticker` with one exits with status 1 (#2277, #2278). A failed fetch or parse is reported as a failure, not as a missing 10-K. It matches specific XBRL concepts, uses only values the filing reports for the fiscal year without a dimension (not a segment or other breakdown), and omits a figure it cannot identify. If the filing has no line for net income attributable to the parent, it subtracts the noncontrolling share from consolidated net income (#2261). The `technical` collector computes TA-Lib indicators from `prices`. The operator imports holdings from `config/portfolio.yaml` (`scripts/ops/import_portfolio.py`, run by `make setup` or by hand) or edits them through the portfolio API; database triggers log every insert and delete, and every update that changes a quantity, account or ticker, to `portfolio_changes`.

**Data sources.** The universe is US equities and the KOSPI 200. Korean prices come from pykrx; the KOSPI 200 list is approximated by the 200 largest KOSPI listings by market cap from FinanceDataReader (`nuri/collectors/universe_sync.py`); Korean fundamentals come from yfinance. When KIS Open API credentials are set, KIS supplies the Korean P/E, P/B and market cap and the optional real-time quotes ([KIS_INTEGRATION.md](KIS_INTEGRATION.md)). Code that needs only one market classifies tickers with `is_kr_ticker()` (`nuri/core/ticker_names.py`), which covers both `.KS` and `.KQ`. The US-only paths (`estimates`, the strategy and variant walk-forward panels, and pair trading) exclude both suffixes (#2296).

**Analyze.** The daily `factors` job computes the factor composite (see [Scoring Model](#scoring-model)) for every ticker with at least 14 closing prices. Its readers include the BUY-candidate emitter, the held-add shadow check, the thesis criteria and the rebalance advisor. No consensus agent reads `factors`, and the job runs after the consensus job. No scheduled job maintains a regime or macro-score table: each consumer computes them when it needs them (see [Regime Classifier](#regime-classifier-6-base--4-special)), and the decision record and the candidate runs keep the values they used.

**Consensus and the decision record.** The consensus job runs the specialist agents for every ticker in `portfolio`, weights their verdicts, applies the risk veto and the divergence penalty (see [Scoring Model](#scoring-model)), and writes one `recommendations` row per ticker per day. It then hands the same results to `record_decisions()` as Python objects; that function adds the market context and price levels and writes `decisions` and `decision_evidence`. It applies no gate.

**BUY candidates.** Candidates outside the portfolio come from a different job: the pre-market brief, scheduled in `US/Eastern`, scores the latest `factors` snapshot under the gates in `config/buy_signals.yaml` and `config/rules.yaml` (`vix_gate`), writes the emitted candidates to `recommendations` with `source='buy_candidate_emitter'`, records the run in `candidate_runs` and `candidate_ledger` (one `candidate_runs` row per day, also when the run is blocked), and posts the brief to Discord.

**Deliver.** The pre-market brief, the daily report and the holdings monitor post directly using `DISCORD_WEBHOOK_BRIEF` with `DISCORD_WEBHOOK_URL` as fallback. The post-market briefs, the monthly alpha report and collector-failure alerts are staged in `discord_outbox` and posted by the channel dispatcher jobs to per-channel webhooks. The dashboard reads the API (see [Dashboard API](#dashboard-api-projection-based-5s)); AI clients read the MCP server (see [MCP Integration](#mcp-integration)).

The US close brief uses two KST schedules, 05:30 and 06:30, and runs in the one that matches its 16:30 Eastern window. That window follows daylight saving time and uses the regular close time.

The Korean close brief covers `.KS` and `.KQ` holdings; the US brief covers all others (#2279). The Korean brief leads with dated SPY and USD/KRW observations and lists account stop breaches separately from other SELL signals. The weekday job starts at 16:00 KST. If any covered holding lacks the current session close, the brief withholds aggregate holdings PnL and lists a price check before 17:00 KST. When prices are complete, it points to existing account risk alerts. The 17:00 scheduler job tracks realized outcomes.

Direct webhook sends request a receipt with `wait=true` and count a delivery only after receiving a message ID. A rate-limit rejection (HTTP 429) can be retried. A timeout, server error or missing receipt leaves delivery unknown because Discord may already have stored the message. Check the destination channel before resending. Failure logs and `agent_messages` audit entries record only the HTTP status code or exception type, never raw upstream bodies or exception strings that could expose webhook URLs or tokens. [Discord webhook receipts](https://docs.discord.com/developers/resources/webhook#execute-webhook)

![Direct and queued Discord delivery](../.github/assets/discord-delivery.svg)

**Delivery history.** Look up the outbox number in a Discord digest footer under **Pipeline → Discord delivery history** to see each attempt and its timestamps. The dispatcher records `sent` after Discord returns a message ID. If the response or local acknowledgement is lost after the send starts, `delivery_unknown` stops automatic replay. Check the Discord channel for the outbox number. The migration preserves previously claimed or failed rows as unknown because their remote outcome cannot be recovered. Historical attempt timestamps are unavailable.

Daily investment and risk cards and post-market briefs expire at the next Korean midnight after their issue date. Replaying an old decision retains its original issue date. This deadline controls notification delivery. Monthly research reports keep their separate publication policy. Direct webhook messages are outside this history.

For the v80 rollout, stop existing dispatchers and take a consistent snapshot with `make backup` before migration. Restoring a snapshot can requeue messages Discord received after the backup. Reconcile the queue with channel history before restarting dispatch. The restore procedure is in the [scripts index](../scripts/README.md#db-복원).

**Track.** Outcome jobs grade what was recommended:

- `recommendation_outcomes` fills `recommendations.outcome_{7,14,21,30,60,90}d` with raw returns for every row with an entry price, and sets the hit flags from the 30-day outcome.
- `decision_pnl` fills `decisions.pnl_{7,30,60,90}d` and sets `decisions.outcome` at 90 days.
- `alpha_tracking` mirrors current BUY and SELL publications and eligible original §3.11 BUYs into `agent_decisions` and records direction-adjusted returns as decimals in `decision_outcomes`. Alpha is the asset return minus the benchmark return in the same direction over the same window. If benchmark prices arrive later, the tracker can fill the missing benchmark return and alpha using the asset return already recorded.
- `alpha_report` records a daily run event. The production scheduler seals closed ledger days and publishes monthly §3.11 progress. The registered final has its own outbox key, `alpha-final:2027-06-30`. If the scheduler misses that date it catches up at the next run with the original cutoff. Later monthly briefs publish the ledger seal hashes.

**Measurement.** The §3.11 report counts an original US consensus BUY once under `rec_{id}`. The tracker can still settle its 30-day outcome after a same-day reissue. Outcome rows must match the original ID, action, ticker and issue date, with a recorded SPY return. A settled BUY whose original sample membership cannot be established is reported under `n_ambiguous_publications` and prevents an official verdict. The report date bounds outcome records and placebo prices. Reproducing a past data vintage requires the corresponding snapshot. The production ledger supplies the adjudication sample on 2027-06-30. Earlier official reports describe progress. [Pre-registered criteria, Korean original](ko/STRATEGY.md)

![Final adjudication and local replay](../.github/assets/adjudication.svg)

The first official final freezes the SQLite inputs, effective criteria, random seed and code revision under `data/backups/adjudications/2027-06-30/`. The brief includes the actual capture time and the SHA-256 digest of the result manifest. A delayed capture may include corrections received after the cutoff. Subsequent official calls reuse the archived result. This private directory persists beyond ordinary backup rotation. To verify it locally, use the digest from the final brief with the archived code revision. [SQLite Online Backup API](https://www.sqlite.org/backup.html)

```sh
python -m nuri.quant.validation.alpha_archive data/backups/adjudications/2027-06-30 --expect-sha256 DIGEST
```

**Learn.** There is exactly one feedback edge. When the consensus job computes agent weights, learning memory (`nuri/trading/agents/consensus/learning_memory.py`) reads recommendations that carry `agent_verdicts` and a 30-day outcome within the look-back window, falls back to the provisional 21-day outcome, and moves each agent's default weight within a capped range by its hit rate (`config/agents.yaml` `consensus.learning_memory`). The weights are then normalized to sum to one. `decision_outcomes`, `decisions.pnl_*` and `strategy_memory` do not feed the weights.

**Operate.** The operator executes every trade by hand ([`docs/STRATEGY.md`](STRATEGY.md) §7.1). No other module imports `nuri/trading/execution/`; its brokers are reachable only through that package's own smoke-test command (`python -m nuri.trading.execution.broker`, dry run by default). The `trades` table is written through `POST` / `PUT /api/trades` and the `make trade-log` command.

### Where an LLM is involved

Verdicts are rule-based: the agents, the consensus and the decision record call no LLM. One input and three side features can involve one, always through the logged gateway `nuri/llm/openai_client.py` or a local model:

- **Macro headline classification.** The `macro_news` collector classifies headlines with an external model when `OPENAI_API_KEY` is set (regex fallback; `NURI_DISABLE_EXTERNAL_LLM=1` turns it off) and writes the result to `macro_events`. Those categories reach the Korean-market agent, the event component of the macro score, and the special-regime check.
- **Ticker research briefings** ([`docs/RESEARCH_BRIEFING.md`](RESEARCH_BRIEFING.md)), the optional **portfolio report** on a local model, and the post-market brief's optional local-model **lessons** from similar past sessions do not feed the recommendation pipeline.

### Manual research path

`make validate`, `make regime`, `make strategy` and `make full-scan` are the research entry points: the signal backtest (`make validate`) writes `signal_results.csv` and `signal_scorecard.csv` to `data/reports/YYYY-MM-DD/`; the strategy map (`make regime`) labels each backtest trade with its entry regime; the strategy monitor (`make strategy`) records `regime_transitions`; and `candidates.py` calibrates confidence from those regime statistics. `make full-scan` runs the backtest, the strategy map and the candidate screen in one pass. The weekly `memory_snapshot` job (Sunday 04:15 KST) runs the same function as `make validate` (`nuri/trading/engine/validation_run.py`): the gate, the signal, superinvestor and analyst backtests, the scorecard, and then the `strategy_memory` snapshot, with the same signal-by-regime analysis, from the results it just produced (#2211). The files are built outside `data/reports/` and moved in only when every step has succeeded. If the gate blocks, a step fails or the backtest has no trades, the last good scorecard stays in place, no snapshot is stored for that week, and the failed `collector_runs` row reaches `#ops` through `collector_health`.

The candidate screen reads the newest scorecard with a calendar date on or before today in Korea. The signal backtest and verification command both record the return direction in the CSV. The verification summary counts only actionable candidates that fit the current regime.

Walk-forward validation reserves the holdout before building the training and test windows. If the remaining history cannot supply a complete window, or the evaluation period lacks a starting exchange rate, `make verify` records `not_measurable` and the reason in `walkforward.json`. A completed run that misses a registered threshold produces a failed gate. Both the baseline and variant permutation tests use only pre-holdout prices.

The local LLM report command preserves the existing daily report if generation fails and exits with status 1. A successful generation writes `llm_report.md` under the KST report date.

## Runtime Topology

At runtime there is no orchestrator: `nuri/scheduler.py` registers independent APScheduler jobs, and each job reads its inputs from tables written by earlier jobs.

```mermaid
flowchart TB
    CLOCK["APScheduler cron jobs<br/>no job calls another"]

    subgraph JOBS["What those jobs are"]
        JC["collect"]
        JA["analyze"]
        JD["consensus"]
        JT["track"]
        JO["operate<br/>briefs · dispatchers · watchdogs · backup"]
    end

    DB[("SQLite WAL · 75 tables")]
    RD["record_decisions()<br/>inside the consensus job"]
    OUT["Discord · dashboard · MCP"]

    CLOCK --> JOBS
    JC <--> DB
    JA <--> DB
    JD <--> DB
    JD ==> RD
    RD <--> DB
    JT <--> DB
    JO <--> DB
    JO --> OUT

    classDef step  stroke:#3b82f6,stroke-width:2px
    classDef store stroke:#64748b,stroke-width:2px
    classDef out   stroke:#14b8a6,stroke-width:2px
    classDef zone  fill:none,stroke:#94a3b8,stroke-width:1px
    class CLOCK,JC,JA,JD,JT,JO,RD step
    class DB store
    class OUT out
    class JOBS zone
```

Every job reads its inputs from the database and writes its results back. The thick arrow marks the one in-memory hand-off: the consensus job passes its result to `record_decisions()` as a Python object rather than through a table. Operate jobs write too: the pre-market brief writes BUY candidates, the alpha report writes ledger seals, and the dispatchers update the outbox.

`decide` (named `certify` until #1619) has no job of its own: `record_decisions()` runs inside the consensus job. The portfolio-wide certifier that used to live in this stage is gone — the brief, the dashboard health and violations endpoints and `/api/certify` were detached and the engine module deleted; dashboard violations come from `rebalance_advisor.detect_violations()` (prudential constraints only, execution fields stripped). The `certifications` table stays as a historical ledger.

The inputs and outputs of each stage are in the [System Flow](#system-flow) table. Their schedules are:

| Stage | Scheduled as |
|-------|--------------|
| **Collect** | Collector jobs, from every 5 minutes during market hours to weekly |
| **Analyze** | 1 job: `factors` at `10 8 * * *` |
| **Consensus** | 1 job: `consensus` at `5 7 * * *` |
| **Decide** | No dedicated job; `record_decisions()` runs inside the consensus job (see above) |
| **Track** | `decision_pnl`, `recommendation_outcomes`, `thesis_criteria`, `alpha_tracking` |

The stage directories are `nuri/collectors`, `nuri/analysis`, `nuri/trading/agents`, `nuri/trading/engine` and `nuri/trading/recommend`. Imports that cross these boundaries are allowed only inside function bodies, never at module level, and each one must be listed in an allowlist with a stated reason. `tests/core/test_cross_stage_imports.py` enforces this in both directions.

### Daily Schedule

The stage names describe data dependencies, not execution order. Because nothing chains the jobs, the schedule runs them in a different order:

```mermaid
flowchart LR
    T0["07:00<br/>decision_pnl<br/>track"]
    T1["07:02<br/>recommendation_outcomes<br/>track"]
    T2["07:05<br/>consensus<br/>consensus"]
    T3["08:10<br/>factors<br/>analyze"]
    T4["08:20<br/>thesis_criteria<br/>track"]
    T5["17:00<br/>alpha_tracking<br/>track"]
    T6["22:00–23:00 KST<br/>premarket_brief<br/>09:00 US/Eastern"]

    RECS[("recommendations")]

    T1 -->|closes| RECS
    RECS -.->|reads| T2
    T2 -->|writes| RECS

    classDef step  stroke:#3b82f6,stroke-width:2px
    classDef store stroke:#64748b,stroke-width:2px
    class T0,T1,T2,T3,T4,T5,T6 step
    class RECS store
```

Outcome tracking is scheduled at 07:02, before the consensus job at 07:05, so the agent weights can include the outcome windows that closed by that morning. Nothing waits for it to finish, and a window whose closing price is not yet collected stays empty until a later run. `factors` runs after consensus, which is harmless because no agent reads it; its readers (thesis criteria at 08:20, the held-add shadow check at 08:30, the pre-market brief in the evening) all run later. `premarket_brief` is scheduled in `US/Eastern`, which places it at 22:00 KST under EDT and 23:00 KST under EST.

Times are host-local; the production host runs on KST. Weekday crons do not consult a holiday calendar, so they also fire on exchange holidays. US-session jobs that fall after midnight KST (the price polls and refreshes, `technical`, `ark` and the US post-market brief) run Tuesday to Saturday KST; the weekly batch (fundamentals, 13F filings, estimates, analyst ratings and the price backfills) runs on Sunday. Any stage job can be re-run on its own, because it reads its inputs from the database or an external API. The decision record is the exception: it receives its input in memory, so it is re-created only by re-running consensus (`make consensus`).

### Processes and Deployment

![Nuri-Quant production services, data paths and deployment](../.github/assets/architecture.svg)

Production runs on one host under launchd (`scripts/launchd/`): LaunchAgents for the scheduler, the API, the dashboard (`npm run start`), the Discord bot, the autopull receiver, the state replicator, the heartbeat watchdog and the SRE scan, plus a system LaunchDaemon (`system/com.nuri-quant.machine-alive.plist`) that reports the machine itself. The `health-check` plist stays in the directory but is not installed: its schema, table and writer-role checks run as SRE detectors (#939, #952), and `scripts/ops/health_check.sh` runs on demand from the Discord `/health` command.

- **Autopull** (`scripts/deploy/autopull_receiver.sh`, every 5 minutes) fast-forwards to `origin/main` and refuses a dirty tree or a non-fast-forward. It deploys a new commit only after main CI for that commit has succeeded (the push run, or the run `main-ci-catchup.yml` dispatches for a merge made with `GITHUB_TOKEN`, #1812); while the run is missing, in progress or red, or the API cannot be read, it holds and checks again next cycle (#1808). When `pyproject.toml` or `uv.lock` changes it runs `uv sync`; when Python code under `nuri/` or the dependencies change it restarts the scheduler, the API and the Discord bot. If one of those restarts fails, only that service is retried on later cycles, still behind the CI and thesis-batch gates (#2115). After a successful fetch, each cycle also rebuilds and restarts the dashboard when the last `frontend/` commit is newer than the current build (`scripts/deploy/build_frontend.sh`, #1462); a commit whose build failed is not retried until a new `frontend/` commit or `--retry`. Pending migrations are applied by `init_db()` when the restarted scheduler starts; autopull itself only logs a reminder. A commit that changes only `config/` restarts nothing; `rules.yaml` and `agents.yaml` are read at import, so each process picks them up at its next restart (the scheduler restarts itself daily at 08:40).
- **Replicas** (`scripts/deploy/state_replicator.sh`, hourly) copy a `VACUUM INTO` snapshot to the development host's `data/replicas/`, which the MCP server reads.
- **Heartbeats.** On the host, the scheduler writes a heartbeat file every minute; the watchdog alerts and restarts the scheduler when the file is older than 30 minutes, and alerts on a stale backup and on dead API and dashboard ports. Off the host, the scheduler (`NURI_ROLE=production` only) and the machine LaunchDaemon each force-push an empty commit to their own ref (`refs/nuri/heartbeat-mini`, `refs/nuri/machine-mini`) every 10 minutes. `heartbeat-watch.yml` posts to `#ops` when the scheduler's ref is older than 45 minutes, and uses the machine ref's age to tell a silent scheduler apart from a machine that is down. It only checks when GitHub starts its schedule, which can be hours apart, so a dead host can go unreported for hours; that latency is accepted (#1848).

## Decision Axes

Rules that respond to a broken investment thesis are kept separate from rules that respond to position sizing (`nuri/core/axis.py`).

| Axis | Values | Triggered by |
|------|--------|--------------|
| **alpha** | `LONG` / `SHORT` / `FLAT` | A change in the thesis. A stop-loss breach is the only mechanical path to `FLAT`. |
| **portfolio** | `REBALANCE` / `TRIM` / `HEDGE` / `NONE` | Sizing. Concentration, sector-cap and experiment-sleeve breaches are resolved here and never produce an urgent SELL. |

```mermaid
flowchart LR
    TR1["Stop-loss level breached"]
    TR2["Position · sector · sleeve<br/>over its cap"]
    AL["alpha_action<br/>LONG · SHORT · FLAT<br/>Should this position exist?"]
    PO["portfolio_action<br/>REBALANCE · TRIM · HEDGE · NONE<br/>Is the book the right shape?"]
    C1["Risk veto may fire —<br/>operator sees a SELL to consider"]
    C2["Rebalance advice —<br/>never an urgent SELL"]

    TR1 --> AL
    TR2 --> PO
    AL -->|FLAT| C1
    PO --> C2

    classDef step  stroke:#3b82f6,stroke-width:2px
    classDef stop  stroke:#dc2626,stroke-width:2px
    classDef calm  stroke:#f59e0b,stroke-width:2px
    class TR1,TR2,AL,PO step
    class C1 stop
    class C2 calm
```

The risk veto reads `alpha_action` (it falls back to a SELL action only for a verdict that carries no alpha action), so an oversized position can lead to rebalancing advice but never to a sell instruction.

## Scoring Model

- **Consensus** (`nuri/trading/agents/consensus/scoring.py`): each agent's vote counts as its weight × confidence. The **risk veto** overrides the vote: when the risk agent's `alpha_action` is `FLAT` (or, on a verdict without an alpha action, its action is SELL) with a confidence at or above `consensus.risk_veto_threshold`, the result is SELL. A degraded or abstaining risk verdict cannot veto, and `scoring_detail` records that the veto was unavailable. The **divergence penalty** downgrades a BUY or SELL to HOLD when the technical agent opposes it with a confidence at or above `consensus.divergence_technical_threshold` (both in `config/agents.yaml`). `scoring_detail.final_action_source` records `weighted_sum`, `risk_veto`, `divergence_penalty` or `no_valid_votes`. An unavailable panel produces `UNKNOWN` when every agent failed or abstained, or when directional votes have zero total weight. A participating panel with only zero-weight HOLD votes can still produce HOLD. Confidence expresses voting strength.
- **Factor composite** (`nuri/quant/factors/composite.py`): momentum 0.30, value 0.25, quality 0.25, sentiment 0.20. Sentiment is the market-wide Fear & Greed value, so it shifts the score level rather than the ranking. The `factors` job computes and stores it daily at 08:10.
- **BUY-candidate score** (`config/buy_signals.yaml`): combines the factor composite with 5-day momentum, RSI and 30-day breakout. Cross-sectional relative strength and dollar-volume surge are computed and shown as evidence but carry a weight of 0 until validated by a walk-forward test. A VIX above the `vix_gate` block level stops the run; an unknown or stale VIX, or one in the caution band, halves the allocation.
- **Signals** (`config/signals.yaml`): 19 per-ticker, actionable signals used by the backtest detectors, plus 3 shadow signals marked `actionable: false`: 2 market-wide ones surfaced as warnings only (yield-curve inversion and HY-OAS widening) and the per-ticker `short_squeeze`, which is scored but never becomes a candidate (#1911).

The registry keeps 10 specialist slots, but `retail` is a retired compatibility slot (#1979). Its verdict is always HOLD/0 with `abstained=True`, even if historical Reddit rows exist. The Reddit collector and scheduled/manual collection paths were removed; historical rows and configured weights were retained. Agreement and panel coverage count only live, non-abstaining opinions. When the panel has a live opinion, a positive-confidence abstaining vote can still add to the weighted HOLD score.

## Database Access

`nuri/core/db/connection.py` is the only module that imports `sqlite3`. The DB file is `data/portfolio.db` (WAL mode; override with `NURI_DB_PATH`). All upsert functions accept an optional `db_path`, which tests set to a `tmp_path` file for isolation. Schema versioning uses the `schema_version` table and the `_MIGRATIONS` list. Jobs exchange data through tables, with the one in-memory exception described in [Runtime Topology](#runtime-topology).

Key DB access patterns:

- `get_db()`: context manager; commits on success, rolls back on exception.
- `query(sql, params)` → `list[dict]` (`readonly=True` blocks writes at the engine level).
- `query_df(sql, params)` → pandas DataFrame. Both readers raise the sqlite error types re-exported by `nuri.core.db`.
- `upsert_*()`: one function per table (prices, portfolio, fundamentals, etc.).
- `replace_portfolio_account(account, records)`: DELETE + INSERT in one transaction for the YAML → DB sync.

## Signal System (22 signals: 19 actionable + 3 shadow, YAML-driven registry)

`signal_backtest.py` uses a detector registry: Python detector functions are kept separate from their metadata (thresholds, classification, hold_days). The metadata lives in `config/signals.yaml` and is loaded by `nuri/core/signal_config.py`. The YAML holds 22 entries: the per-ticker signals below (19 actionable, plus `short_squeeze` as a per-ticker shadow) and 2 market-wide shadow signals (`actionable: false`, detectors in `nuri/quant/validation/market_signals.py`). The per-ticker signals fall into 4 categories:

- **Price-based** (10): rsi_oversold/overbought, macd_golden/dead, sma_golden/dead, bb_bounce, volume_spike, gap_up, gap_down
- **Macro-based** (3): vix_reversal, pcr_reversal, yield_curve_recovery (require `merge_macro_data()`)
- **Data-dependent** (2): insider_cluster, short_squeeze (require `merge_data_signals()`; short_squeeze is shadow — its reader used the wrong key until #1911 and short-interest history starts 2026-04)
- **Chart pattern** (5): macd_bullish_turn, macd_bearish_turn, bb_squeeze_breakout, near_52w_low_bounce, volume_profile_resistance

`SIGNAL_DEFINITIONS` is built by `_build_signal_definitions()` from the YAML and the detector registry. Threshold changes require a YAML edit only. The backtest runs on the [manual research path](#manual-research-path), not on the schedule.

**Macro data quirk**: `us_3m_yield` (FRED) is absent in the yfinance fallback, where `^IRX` (13-week T-Bill) is stored as `us_2y_yield`. `merge_macro_data()` therefore queries `us_2y_yield` when `us_3m_yield` is empty.

## Regime Classifier (6 base + 4 special)

Base regimes are `{bull,bear,sideways}_{low,high}_vol`, derived from SPY's position relative to SMA50/200 and from VIX, with adaptive hysteresis (5 days normally, 2 days when VIX ≥ 25).

Special regimes, in priority order, override the base `regime` field: euphoria, stagflation, recovery, sector_rotation. See `nuri/quant/regime/classifier.py`. When no detector fires, a strong `macro_events` score can still promote a special regime. The sector-rotation check compares SPY's 20-day return with each sector ETF's only when both windows end on the same date; an ETF whose collection has stalled is skipped rather than compared against a stale window (#1631).

The regime is computed on demand by each consumer (`classify_regime()`, memoized per scope) rather than stored by a scheduled job. In live mode it returns `None` when the newest SPY bar is more than 120 hours old or SPY has fewer than 200 bars; consumers report that as `unknown`.

`RegimeState.trend` and `.volatility` always reflect the base classification. `details["special_regime"]` is `None` or the special regime name, and `details["base_regime"]` always holds the base regime name. The signal × regime cross-analysis labels trades with the 6 base regimes only, so under a special regime `nuri/quant/regime/strategy_map.py::resolve_stats_regime` looks its stats up under the base regime (`details["base_regime"]`, else trend × volatility; #2242). To label each day, `strategy_map.py` reads the VIX series once and takes the last row on or before that day; a row without a value counts as no VIX (#2274).

`REGIME_ALLOCATION` covers all 10 regimes. `position.py` looks the regime up in `REGIME_ALLOCATION`; an unregistered regime fails closed (entry is treated as misaligned).

## Decision Engine

`nuri/trading/engine/` holds the decision record (`decisions.py`), a data-readiness gate that checks a phase's required data exists (`gate.py`, `REQUIRED_BY_PHASE`), the symmetric-amplifier gate (`amplifier_gate.py`; a shadow skeleton that no production code calls, switched off by `symmetric_amplifier.enabled: false` in `config/rules.yaml`), conflict detection, learning memory and the thesis verdict roll-up. The hard veto is not here: it is the risk veto in consensus scoring ([Scoring Model](#scoring-model)). The portfolio-wide certification layer was retired in 2026-10 ([`docs/STRATEGY.md` §6](STRATEGY.md), #1619).

Confidence scoring on the [manual research path](#manual-research-path) lives in `nuri/trading/recommend/candidates.py` and combines regime win rate, profit factor, learning-memory drift, conflict penalties and regime fit. Formula: [`docs/STRATEGY.md` §3.3](STRATEGY.md).

## Pipeline Observability

`nuri/core/events.py` is an append-only event journal. `emit_event()` records state transitions and always writes valid JSON to `payload` (#935). `get_pipeline_status()` returns the 5-stage status, and `get_timeline()` returns the history with `causation_id` for chain tracing.

`nuri/core/freshness.py` implements the data-freshness SLA. `check_freshness(key)` returns PASS, WARN or FAIL. The thresholds (`warn_hours` / `fail_hours` per source) live in `config/freshness.yaml` (#1181). `_load_config()` injects them at import and cross-checks the key set against `FRESHNESS_POLICIES` in both directions; a missing or extra key raises `ValueError`. Queries and labels stay in code. `VERDICT_GATE_KEYS` and `stale_verdict_inputs()` feed the stale gate of the dashboard verdict, the only live place where freshness blocks anything; elsewhere it is displayed or raised as an incident (the blocking `FreshnessGatekeeper` actor is dormant). Only FAIL blocks; WARN passes because weekend and holiday data age is normal.

`nuri/core/pipeline.py` records stage lifecycle events; it does not orchestrate. `STEP_DEPENDENCIES` declares which stage must have completed before another: analyze and consensus each depend on collect, and decide and track each depend on consensus. `run_step()` checks this and records events but does not enforce it in practice: the scheduler and the Overview's data-refresh worker pass `warn_only=True`, so an unmet dependency is recorded as a dependency warning and the job runs anyway (#894). The scheduler runs every job listed in `_STAGE_OF_JOB` (collect, analyze, consensus and track) through `run_step()`; decide has no job, so it records no lifecycle event of its own.

Pipeline control APIs (`nuri/api/routes/pipeline.py` and `nuri/api/routes/pipeline_refresh.py`):

- `GET /api/pipeline/status`: 5-stage lifecycle status and record counts; Decide also carries `execution_mode` and a separate latest-ledger `artifact` (date/count/status)
- `GET /api/pipeline/deliveries` returns publication metadata and attempts by outbox ID, channel, status or exact key. Send the UTF-8 percent-encoded exact key in the `X-Outbox-Key` header.
- `GET /api/pipeline/timeline`: event log; `?step=` takes any `pipeline_events.step` value (the five stages and domain steps such as `recommend` and `alpha_report`), and an unknown value returns no events
- `GET /api/freshness`: data freshness report
- `GET /api/pipeline/refresh`: supported data-refresh jobs and process-local request state
- `POST /api/pipeline/refresh`: authenticated background data collection/recalculation; HTTP 202, ordered jobs, lifecycle events and a heavy slot. Does not run consensus, decision recording or outcome tracking.

Trade execution API (`nuri/api/routes/trades.py`):

- `POST /api/trades`: record a trade execution
- `GET /api/trades`: list trades (optional ticker filter)
- `PUT /api/trades/{id}`: update exit info

## Dashboard API (Projection-based, <5s)

`/api/dashboard` reads the latest consensus rows from `recommendations` (written daily by the scheduled consensus job, or by `make consensus`) together with the same-date `decisions`, and computes the regime and the macro score at request time; the whole response is cached in-process for five minutes and dropped early when the portfolio changes. The response includes `freshness` and `pipeline_status` so the dashboard can show data age. The one-line `verdict` is stale-gated (#1181): when any `verdict_gate` input (`config/freshness.yaml`) is FAIL-stale, the response carries `verdict_level: "stale"` and `verdict_stale_inputs`, and the verdict text names the stale inputs instead of giving advice.

### Overview

`/` is Overview (`frontend/src/app/(overview)/`). It began as the `/dashboard-next` preview (#1658) and replaced the original dashboard in #1698; the old address redirects to `/`. It combines market context, holding reviews, portfolio composition, freshness and pipeline observations. The portfolio donut includes every group, uses API-provided Korean names and preserves unknown valuation inputs. Its viewport-based layout is scoped to Overview; every other page keeps the 1,600px container cap. See [Overview implementation and operations](OVERVIEW.md) for data contracts, refresh behavior, responsive thresholds, tests and limitations.

The decision detail page (`/decisions/{id}`) displays the recorded benchmark, tracking date and measured returns for each window. A stored decision whose action disagrees with the current recommendation has no linked outcome rows in this view. A single outcome threshold describes that decision only. Strategy adjudication uses the full §3.11 sample.

### Ticker research preview

The ticker detail API keeps the five largest conviction weights. For equal weights, newer
report periods come first. Each 13F row separates nullable `report_period` (quarter end)
from `filing_date` (latest filing included in that quarter). Neither is a publication timestamp.
Migration 82 adds an empty display projection. Only independently reconciled, complete
filing chains belong in `store_verified_filings`. Load all quarters sharing a filing date together.
Apply amendments in sequence. NEW HOLDINGS supplements the quarter and RESTATEMENT replaces it
([SEC FAQ 58b–58c](https://www.sec.gov/rules-regulations/staff-guidance/frequently-asked-questions-about-form-13f)).
Reject conflicting accessions, incomplete sequences, mismatched totals or ambiguous mappings.
Publish lines and weights in one [SQLite transaction](https://www.sqlite.org/lang_transaction.html).
The scheduled collector still writes the legacy table. Unmatched rows keep an unknown period.
Both ticker pages show a dash for missing weights and preserve zero.

The Sunday job still calls `SuperinvestorCollector.run()` and keys the legacy rows by
manager, filing date and ticker. The [offline rehearsal](../scripts/README.md#13f)
replays Berkshire's public filings into temporary SQLite only. It checks the pinned
[SEC submissions index](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
against the complete texts and reconciles the full manager archive before each commit.
The separate `scripts.ops.refresh_13f` command downloads and checks the full history before
updating the three display tables in an explicit database. It requires a reviewed mapping
and its SHA-256. Neither command is scheduled. Decision and portfolio inputs stay unchanged.

`/ticker-next/[symbol]` separates public research from stored system judgments. Company, fund and
fallback reports share `ReportFrame` / `ReportSection`; public briefing generation uses the central
LLM gateway and never reruns consensus. Research routes live in `ticker_research.py`, public data
and generated reports in `external_analysis`, and source registration in `config/research_sources.json`.
See [Ticker research and public briefings](RESEARCH_BRIEFING.md) for the v9 prompt, evidence checks,
cache states and known limitations.

## API (71 endpoints)

`nuri/api/routes/` — 71 REST endpoints on port 8001, counted from `@router.get/post/put/delete/patch` decorators across the route modules; `nuri/api/main.py` declares three more (`GET /`, `GET /api/health`, `POST /api/auth/token`). FastAPI's `/docs`, `/redoc`, `/openapi.json` and `/docs/oauth2-redirect` are excluded. Swagger UI is at `http://localhost:8001/docs`. Server-sent events are served at `/api/stream` (a status snapshot every 30 seconds) and `/api/consensus/{ticker}/stream` (one ticker's agent verdicts as they arrive). Both send a comment line after 10 seconds without an event, because the Next.js rewrite proxy drops a connection that is silent for 30 seconds, and both send `Cache-Control: no-cache, no-transform`, so that the gzip compression in `next start` does not hold back small events (#2267). Several read routes compute live rather than project stored results: the regime, the macro score, `/api/opportunities` (it re-runs the BUY-candidate evaluation read-only) and the candidate screen.

### Endpoints the Overview reads

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/api/dashboard` | GET | Market context, the one-line verdict with its stale gate, freshness and pipeline status (see [Dashboard API](#dashboard-api-projection-based-5s)) |
| `/api/actions` | GET | Today's actions by priority (urgent / check / portfolio / hold). Pension and IRP accounts are excluded and duplicates removed. Each item carries `decision_id` and `as_of` (a same-date LEFT JOIN on `decisions`, #1182) so the frontend can link to the `/decisions/{id}` evidence chain |
| `/api/opportunities` | GET | Candidates outside the portfolio: scanner observations (`observations`) plus the BUY-candidate emitter's classification (`system`: qualified / below_threshold / excluded / blocked / not_scored, #1683) |
| `/api/backtest/equity` | GET | Equity curve, drawdown and metrics (a lightweight payload for Recharts) |

`/api/coverage` (#297) and `/api/market-context` were retired in #1816: nothing had called them since the old dashboard was deleted in #1698. The universe coverage check lives on as `scripts/verify/check_universe_coverage.py`, and the Explore page's `/api/tickers/market-context` is a separate route.

### Portfolio CSV import

`POST /api/portfolio/import` requires write authentication and accepts UTF-8 CSV. A row with fewer values than headers treats the missing values as empty (#2100). Empty required fields produce a row-numbered validation error. Omitted `currency` defaults to `USD`, and omitted `sector` stays empty. [Python CSV reader](https://docs.python.org/3.12/library/csv.html#csv.DictReader)

## Scheduler

`nuri/scheduler.py` defines 57 cron jobs in the `SCHEDULES` list, plus a 1-minute `heartbeat` interval job. Times are host-local (KST on the production host) unless a job sets its own timezone (`premarket_brief` runs on `US/Eastern`; `thesis_pilot` and `thesis_pilot_check` pin `Asia/Seoul` so they keep their KST times on a UTC host). Collector imports are deferred inside `_dispatch_collector()` to avoid import-time side effects. A job's pipeline stage comes from `_STAGE_OF_JOB`, and only staged jobs record lifecycle events. Cron jobs allow a 5-minute misfire grace, and a fire time missed while the process is down is not run later. A daily `self_restart` job (08:40 KST) recycles the process to reclaim leaked yfinance file descriptors. A weekly `prune_reports` job (Sunday 03:30 KST) removes `data/reports/` date directories older than 30 days, keeping the newest one, the newest directory holding each consumed artifact (`signal_scorecard.csv`, `signal_results.csv`, `superinvestor_scorecard.csv`, `evidence/` — the scorecards and results are rewritten only by the weekly `memory_snapshot` job, `make validate` or `make full-scan`) and the non-date subdirectories (#1654). The `stock_us_freshness` job (06:10 and 06:40 KST, Tuesday to Saturday) keeps the SPY measurement benchmark and the `freshness_tickers` current (§3.11).

## Environment Variables

Configured in `.env` (see `.env.example`) unless noted otherwise. Every key is optional in development; a collector without credentials is skipped or falls back to a keyless source.

**Data sources**

- `FRED_API_KEY`: FRED macro data (yfinance fallback)
- `FINNHUB_API_KEY`: US institutional flows
- `KIS_PROD_APP_KEY` / `KIS_PROD_APP_SECRET`, `KIS_PAPER_APP_KEY` / `KIS_PAPER_APP_SECRET`, `KIS_PROD_ACCOUNT` / `KIS_PAPER_ACCOUNT` / `KIS_HTS_ID`: KIS Open API; credentials are looked up in the environment, then `config/kis/kis_devlp.yaml` (gitignored), then a home-directory fallback ([KIS_INTEGRATION.md](KIS_INTEGRATION.md))
- `TOSS_API_KEY` / `TOSS_SECRET_KEY` / `TOSS_ACCOUNT_SEQ`: Toss Open API (IP allowlist: on other machines the token is issued but data calls return 401. The macro collector then takes USD/KRW from FRED `DEXKOUS`, which is published weekly and can be more than a week old; yfinance `KRW=X` is used only when FRED returns nothing, e.g. without a key)

**Delivery**

- `DISCORD_WEBHOOK_URL`: the webhook for the `make full-scan` notice, and the fallback for the watchdog and for the pre-market brief, the daily report and holdings-monitor alerts when `DISCORD_WEBHOOK_BRIEF` is empty
- `DISCORD_WEBHOOK_BRIEF` / `_OPS` / `_INCIDENTS` / `_ROLLOUT` / `_AGENT_CONTROL` / `_AGENT_DEV_LOG`: per-channel webhooks used by the outbox dispatchers; the direct sends above also use `_BRIEF`, and the watchdog uses `_INCIDENTS`, then `_OPS`
- `DISCORD_BOT_TOKEN` / `DISCORD_GUILD_ID`: the inbound Discord bot; `DISCORD_CHANNEL_AGENT_CONTROL_ID` / `DISCORD_CHANNEL_AGENT_DEV_LOG_ID` are the channel IDs it listens to
- `DISCORD_TOKEN` / `DISCORD_CHANNEL_ID`: the bot mode of the manual sender `python -m nuri.alerts.discord_bot --bot`
- `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`: Telegram notice from `make full-scan` only

**LLM**

- `OPENAI_API_KEY`: the external gateway (`nuri/llm/openai_client.py`): macro headline classification and research briefings
- `NURI_DISABLE_EXTERNAL_LLM`: set to `1` to turn the external gateway off; callers fall back
- `OLLAMA_HOST` / `OLLAMA_MODEL`: local Ollama backend for LLM reports. `OLLAMA_HOST` must point to localhost and enables this backend when set. `OLLAMA_MODEL` defaults to `gemma4:26b-a4b-it-qat`. See [local thesis modes](RESEARCH_BRIEFING.md#local-thesis-modes) for backend selection.
- `LLAMA_MODEL_PATH`, `NURI_LLM_LOCAL_URL`, `NURI_LLM_LOCAL_MODEL`, `NURI_LLM_CODEX_MODEL`: local-model and consult tooling

**API and dashboard**

- `API_SECRET_KEY`: JWT signing key (required in production, optional in dev). When unset, `nuri/api/auth.py` generates a new `secrets.token_hex(32)` at each start, so all JWTs issued by `POST /api/auth/token` become invalid on restart. The dashboard login does not use this key: its cookie is signed with a key derived from `DASHBOARD_PASSWORD` and `AUTH_SECRET`. Generate one with `python3 -c "import secrets; print(secrets.token_hex(32))"`. Because `make deploy-mini` copies the local `.env` onto the Mac mini, the same value must exist in both `.env` files; otherwise a deploy reverts production to a random per-start key.
- `API_AUTH_ENABLED` (default `false`), `API_KEY`, `API_PORT`, `NURI_API_HOST` (default `127.0.0.1`), `CORS_ORIGINS`, `NURI_API_HEAVY_SLOTS`: API authentication (all `/api` routers plus `/docs`, `/redoc`, `/openapi.json`; `/api/health` and `/api/auth/token` stay open), port, development bind host, CORS and the heavy-route slot count. With `API_AUTH_ENABLED=true` the dashboard needs the same `API_KEY` and `DASHBOARD_PASSWORD` in `frontend/.env.local`: the Next.js server adds the key as a Bearer to `/api/*` requests with a valid login cookie and to Server Component calls (`frontend/src/lib/backend-auth.ts`), and adds nothing while `DASHBOARD_PASSWORD` is unset
- `NURI_API_ALLOWED_HOSTS` (default empty): extra host names, comma-separated without ports, that callers may use to reach the API. `nuri/api/request_guard.py` applies to every route regardless of `API_AUTH_ENABLED`: `localhost`, IP addresses and the `NURI_API_HOST` value are always accepted and any other `Host` gets 400. A state-changing request whose `Origin` is neither in `CORS_ORIGINS` nor the address it was sent to gets 403; calls without an `Origin`, such as curl and scripts, pass. Through the Next.js rewrite that address is `X-Forwarded-Host`, so dashboard addresses need no setting. Set this variable when `NEXT_PUBLIC_API_URL` or a LAN client reaches the API directly by name. `CORS_ORIGINS=*` also turns the origin check off.
- `DASHBOARD_PASSWORD`: Next.js auth. While it is unset, `next dev` serves the dashboard without sign-in, `next start` answers 503 on every path except the static assets the proxy matcher skips (`frontend/src/proxy.ts`) and `POST /api/auth/token` returns 503. The frontend's cookie signing secret `AUTH_SECRET` lives in `frontend/.env.local`.

**Runtime and deployment**

- `NURI_DB_PATH`: SQLite DB location override (default `data/portfolio.db`)
- `NURI_ROLE`: the value `production` gates two things: §3.11 ledger-backed surfacing (the monthly alpha progress report is staged to `#brief` only when set) and the off-box dead-man heartbeat push (`nuri/alerts/offbox_heartbeat.py`, #1191 option C; a no-op on dev machines). Adjudication runs on the Mac mini DB; the MBP is a read replica, so dev numbers must not reach the brief. Set it in `scripts/launchd/com.nuri-quant.scheduler.plist` under `EnvironmentVariables`, not in `.env`: `make deploy-mini` copies the MBP `.env` over the mini's, so a value kept in `.env` is overwritten by the next deploy (the same applies to `DEV2_HOST`).
- `NURI_SCHEDULER_LOG_DIR` / `NURI_SCHEDULER_LOG_DISABLE_FILE`, `NURI_DISCORD_INBOUND_DIR`: log and inbound-message locations
- `FRONTEND_PORT` (default `3000`): the dashboard port the heartbeat watchdog checks
- `THESIS_DEFER_HOURS` (default `6`): how long autopull holds a deploy while a thesis batch is open, and when the scheduled pilot check reports the batch as stuck (#1989). Autopull does not read `.env`; set the value for it under `EnvironmentVariables` in `scripts/launchd/com.nuri-quant.autopull.plist`
- `MACMINI_HOST` / `MACMINI_USER` / `MACMINI_PATH`, `DEV2_HOST`: deploy and replication targets
- `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` / `ALPACA_BASE_URL` are used by the broker adapter. Its HTTP requests are restricted to the [Alpaca paper endpoint](https://docs.alpaca.markets/us/docs/paper-trading). The offline CLI is the default. `--paper` checks the paper account and positions and accepts `--live` as a legacy alias. Invalid configuration falls back to DryRun in the broker factory.

## DB Schema (SQLite, WAL mode)

The total table count appears once, in the [Runtime Topology](#runtime-topology) diagram, where `make verify-doc-counts` checks it (82 migrations as of 2026-12-20). Key tables:

| Table | Purpose |
|-------|---------|
| `prices` | OHLCV daily bars per ticker. Scheduled runs fetch the last few days, a weekly backfill covers a year, and longer history is loaded on demand. `source` names the writer (`yfinance` / `pykrx` / `kis`, #1727 — a later writer of the same (ticker, date) replaces it). `close` is never NULL: `upsert_prices` drops yfinance's unsettled half rows (#1480) and migration 66 purged the rows written before that (#1630) |
| `portfolio` | Holdings (account, ticker, quantity, avg_price, currency, sector) |
| `portfolio_changes` | #1720 append-only holdings quantity log, written by SQLite triggers on every `portfolio` INSERT and DELETE and every UPDATE that changes quantity, account or ticker (any writer), KST wall-clock `changed_at`. An account import (DELETE+INSERT) leaves a −old/+new pair per holding, which nets to zero when the quantity is unchanged. Holdings data: production DB only, not in MCP `ALLOWED` |
| `macro` | FRED indicators, VIX, USD/KRW, Fear & Greed, put/call ratio, crypto series and retained historical retail-sentiment rows (Reddit collection retired in #1979) |
| `signals` | TA-Lib technical indicators |
| `fundamentals` | PE, ROE, margins, growth, beta |
| `superinvestors` | 13F holdings (Buffett, etc.) |
| `estimates` | Analyst consensus + target prices |
| `recommendations` | One row per (date, ticker): the consensus verdict for each holding (`source` NULL) and the emitted BUY candidates (`source='buy_candidate_emitter'`), with `outcome_{7,14,21,30,60,90}d` filled by the tracker |
| `recommendation_seals` | #1718 per-day hash chain over closed `recommendations` dates (frozen field list v1, excludes `outcome_*` / `hit*` / `tracked_at` / `regime`). Sealed daily by the production `alpha_report` job; `python -m nuri.core.db.ledger_seal` verifies (read-only); the monthly alpha line carries the chain head off-machine |
| `decisions` | #178 Decision Intelligence — rich record (regime/macro/event/agent_verdicts/scoring_detail/dissent/pnl_7/30/60/90d) |
| `recommendation_history` | Append-only snapshots of superseded recommendation revisions. The view `current_recommendation_publications` exposes the current revision and its decision ID. |
| `agent_decisions` | The forward tracker mirrors current BUY/SELL publications here. The manual DecisionCompiler uses the same table for its own decision lifecycle. |
| `decision_evidence` | #178 lineage — per-decision evidence rows for audit reproducibility |
| `decision_outcomes` | Forward-outcome ledger: realized return, benchmark return, alpha and hit threshold at 7/14/30 days |
| `positions` | Long/Short strategy positions |
| `swing_trades` | Market-wide swing trade positions |
| `strategy_memory` | Snapshots, one set per date: signal performance from the backtest the weekly `memory_snapshot` job runs first (#2211; before that, from the newest existing `signal_results.csv`). Since migration 81 each row also stores `excess_win_rate` (win rate minus the rate of entering the same ticker on every day of a ±30-trading-day window with the same holding period), `baseline_trades` (trades that had such a baseline) and `entry_dates`; signal drift is the change in excess win rate, last 90 days minus all time, judged only with 30 or more recent trades with a baseline on 15 or more entry dates (#2241). `/api/scorecard` (only when the scorecard date equals the snapshot date) and `/api/candidates` return the all-time and 90-day values with their sample sizes for display; they change no confidence or order (#2259). `drift_pct` in `/api/memory` is a change in percentage points when the snapshot has a baseline and a relative change in % for snapshots without the baseline columns; the Engine page shows it as %p or % accordingly, and as a dash when a row is `insufficient` because it has no baseline value (#2253). The `agent_<name>_accuracy` rows with regime `all` are history from a weekly job retired in #1772 |
| `analyst_ratings` | Upgrade/downgrade history |
| `earnings_surprises` | EPS actual vs estimate |
| `insider_trades` | Insider buy/sell transactions |
| `schema_version` | Migration version tracking |
| `pipeline_events` | Append-only event journal |
| `trades` | Trade execution records, written through `POST` / `PUT /api/trades` and `make trade-log` |

Additional: `agent_audit_ledger`, `agent_messages`, `agent_run_ledger`, `ark`, `ark_source_dates`, `audit_log`, `backtests`, `candidate_ledger`, `candidate_runs`, `causal_audits`, `certifications`, `challenger_attempts`, `collector_runs`, `discord_outbox`, `discord_outbox_attempts`, `dr_replicas`, `drift_alerts`, `etf_flows`, `events`, `execution_blocks`, `external_analysis`, `external_llm_calls`, `factors`, `feature_flags`, `foundation_benchmarks`, `held_add_shadow`, `held_add_would_fire`, `hypotheses`, `incidents`, `institutional_flows`, `macro_events`, `maintenance_candidates`, `market_postmortem`, `news`, `regime_posteriors`, `regime_transitions`, `theses`, `thesis_batches`, `thesis_criteria`, `thesis_criteria_checks`, `thesis_evidence`, `thesis_pilot_nights`, `thesis_pilot_samples`, `thesis_reflections`, `thesis_returns`, `thesis_run_seals`, `thesis_runs`, `walkforward_runs`.

`etf_flows` is historical: no production code reads or writes the table, and the thesis evidence packet no longer includes ETF flows (#2288).

### Three decision-related tables — intentional, not duplicate

The `recommendations`, `decisions` and `agent_decisions` tables look redundant but serve distinct purposes:

| Table | Era | Role | Cardinality | Lifecycle |
|---|---|---|---|---|
| `recommendations` | Pre-#178 | Current recommendation and outcome backfill. Discord delivery has its own ledger. | 1 row per (date, ticker) emit; the original publication supplies §3.11 membership (`source IS NULL`); `code_rev` · `execution_config_sha_v1` stamped by all three writers (#1716) | `outcome_{7,14,21,30,60,90}d` filled by `tracker.py` |
| `decisions` | #178 Decision Intelligence (2026) | Analytical record with rich features (regime, macro_score, event_score, scoring_detail, dissent, agent_verdicts) for backtest/learning. | 1 row per (date, ticker) decision computation; `code_rev` · `execution_config_sha_v1` self-measured by the writer (#1714, same frozen closure as `decision_outcomes`) | `outcome` enum + `pnl_7/30/60/90d` |
| `agent_decisions` | #33 + #529 Phase 2 actor #8 | Foreign-key target for forward outcomes, also used by the manual `make phase2-chain` | One mirror per tracked publication revision | `alpha_tracking` inserts missing current mirrors and original §3.11 BUY mirrors. Archived mirrors carry superseded status. Earlier outcomes retain their original decision IDs. |

Migration 79 keeps the original ID `rec_{id}` for revision 1 and assigns `rec_{id}_v2`, `_v3` and later suffixes when publication fields change. If a pre-upgrade mirror conflicts with today’s row, the migration archives the surviving mirror fields with origin `legacy_mirror`. Details overwritten before the upgrade can remain unknown.

Why all three coexist:

- `recommendations` is the user-facing contract; its format must not break.
- `decisions` is the research dataset: it keeps each decision's full context. `python -m nuri.trading.engine.decisions --accuracy` scores its `agent_verdicts` against the realized 90-day return (`pnl_90d`) on demand; nothing stores the result.
- `agent_decisions` anchors the forward-outcome ledger: `decision_id` joins to `decision_outcomes` for the #529 closed-loop validation, and the same schema can hold DecisionCompiler's audited state machine when that path runs.

The overlap between `decisions` and `agent_decisions` is intentional. Removing either would lose research expressiveness or the outcome ledger's anchor.

## DB Migrations

Add incremental schema changes to `_MIGRATIONS` in `nuri/core/db_migrations.py` (extracted from `db.py` in PR #553 P2 Stage 1). Each entry is a `(version, description, sql)` tuple written over several lines, numbered one above the last entry:

```python
    (
        73,
        "add column foo to prices",
        "ALTER TABLE prices ADD COLUMN foo TEXT;",
    ),
```

`init_db()` applies any unapplied migrations and records them in the `schema_version` table. Migrations are forward-only; never edit an existing entry.

## Config Files (`config/`)

- `portfolio.yaml`: accounts and holdings (gitignored; see `portfolio.example.yaml` for the shape)
- `rules.yaml`: investment rules (stop-loss, take-profit, VIX gate, measurement mode); loaded via `nuri/core/rules.py`
- `agents.yaml`: agent thresholds, confidence normalization scales and the consensus settings (risk veto, divergence penalty, learning memory; `smart_money.freshness` per-source max age, #1187); loaded via `nuri/core/agent_config.py`
- `buy_signals.yaml`: BUY-candidate weights, quality bar, gates, allocation and exclusions
- `signals.yaml`: signal metadata (thresholds, categories, hold_days)
- `freshness.yaml`: data-freshness SLA thresholds (`warn_hours` / `fail_hours` per source) and the `verdict_gate` input list; loaded by `_load_config()` in `nuri/core/freshness.py`
- `universe.yaml`: the scan universe (US core, S&P 500 extension, KOSPI 200)
- `stock_types.yaml`: growth/value override per ticker; controls stop-loss and take-profit thresholds
- `alerts.yaml`: alert thresholds and report timing
- `research_sources.json`: registered public document sources and issuer identity checks; output style lives in `nuri/llm/research_briefing.py`
- `walkforward*.yaml`, `eval/thesis_prompts.yaml`: walk-forward validation and thesis evaluation settings
- `evidence.yaml`, `llm_runtime.yaml`: local thesis evidence freshness/budgets and runtime identity/options; interactive and report settings are separate blocks
- `llm_interactive.yaml`: the backend of the interactive thesis run (`backend: strata`)
- `thesis_pilot.yaml`, `thesis_freeze.yaml`: pilot enablement and declared arm fingerprints plus the evidence-packet fingerprint `P` (#2066); see [local thesis modes](RESEARCH_BRIEFING.md#local-thesis-modes) for the operational boundary

## Scripts (`scripts/`)

Scripts are grouped in category subdirectories since #557. The [scripts index](../scripts/README.md) is the canonical list, with the purpose and command of every script, plist and hook. Day-to-day entry points are `make` targets (`make help`).

## Data Directory

```text
data/
├── portfolio.db      # Main SQLite DB (WAL mode)
├── reports/          # Pipeline outputs, date directories pruned after 30 days
│   ├── YYYY-MM-DD/   # signal_results.csv, signal_scorecard.csv, evidence/
│   ├── briefs/       # pre-market briefs
│   └── postmarket/   # post-market briefs
├── replicas/         # production snapshots (development host; read by the MCP server)
├── backups/          # 30-day rolling DB backups
├── exports/          # CSV exports from the analysis modules
└── logs/             # scheduler and job logs
```

## Testing

10,879 backend tests across 482 files (collection) + frontend vitest (119 files) + Playwright E2E (10 spec files). `verify_doc_counts.sh` verifies these collection and file counts. The collection consists of 10,836 fast, 28 `slow` and 15 `integration` tests.

Results of the [main CI run for `9b37740e`](https://github.com/researcherhojin/nuri-quant/actions/runs/51605105767) on 2026-12-24 (UTC):

| Scope | Result |
|---|---|
| Backend, 8 fast shards | 10,510 passed, 72 skipped |
| Backend, 2 slow shards | 28 passed |
| Backend coverage, all shards combined | 5 of 30,488 statements missed; 6 of 9,412 branches partial |
| [Frontend Tests](https://github.com/researcherhojin/nuri-quant/actions/runs/51605105767/job/159503289812) | 1,613 Vitest tests across 119 files passed; coverage 99.87% statements, 100% branches, 99.63% functions, 100% lines |
| [Frontend E2E](https://github.com/researcherhojin/nuri-quant/actions/runs/51605105767/job/159503289861) | 93 Playwright tests in 10 spec files: 88 passed, 5 skipped |

Tests run with `pytest-xdist`. The fast CI shards use `-n 8 --dist worksteal` because the suite is wait-bound (2x oversubscription on 4-core runners, #1414); the slow shards and local runs keep `-n auto`. In CI, tests marked `@pytest.mark.slow` run only in the slow shards of `main` runs, push or the catch-up's dispatch (#1812) (PR CI and `make test-fast` use `-m "not slow and not integration"`; locally `make test` includes them and `make test-slow` selects them), and tests marked `integration` are deselected by default (`addopts`) because they call real services.

Coverage is measured with `--cov-branch`. Codecov reports a project check with a 1-percentage-point threshold against `target: auto`; it is advisory. The patch target in `codecov.yml` (100%) is enforced by the required `Patch Coverage` check, which recomputes Codecov's patch figure inside CI from the same inputs (#1766). Pull requests measure backend coverage on the fast shards only. `make ci-cov` combines every coverage shard of the latest main CI run and is the reference measurement, because a local run measures a different statement set.

```python
@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    return path
```

Pass `db_path` to all DB functions. An autouse fixture in `tests/conftest.py` mocks `yfinance.download` (empty DataFrame) and `yfinance.Ticker` (stub), so the default test run (integration tests excluded) needs no network. The same file fixes the API authentication, CORS and allowed-host variables before the app is imported, so a developer's `.env` cannot change test results (#2285). Random fixtures in `tests/quant/conftest.py` each use their own seeded generator, so their data does not depend on test order (#2300).

### Verifying Numeric Claims

```bash
# Tests
.venv/bin/python -m pytest tests/ --collect-only -q | tail -1   # backend
find tests -name "test_*.py" -type f | wc -l                     # backend files
cd frontend && npx vitest run | tail -5                          # frontend
cd frontend && npx playwright test --list | tail -1              # Playwright E2E (loop-generated tests included)
# Architecture
ls nuri/collectors/*.py | grep -vE 'base|__init__' | wc -l       # collector modules
ls nuri/trading/agents/*.py | grep -vE 'base|__init__|consensus|config' | wc -l  # agents
.venv/bin/python -c "from nuri.quant.validation.signal_backtest import SIGNAL_DEFINITIONS; print(len(SIGNAL_DEFINITIONS))"
.venv/bin/python -c "from nuri.trading.strategy.longshort import REGIME_ALLOCATION; print(len(REGIME_ALLOCATION))"
grep -rhE "@router\.(get|post|put|delete|patch)" nuri/api/routes/ | wc -l
make verify-doc-counts   # DB tables — live init_db count (DDL lives in nuri/core/db_migrations.py)
find frontend/src/app -name "page.tsx" | wc -l
```

If a count disagrees with this document, fix the document.

## CI/CD Pipeline (`main-ci-cd.yml`)

On push and pull request to `main`. A `Detect Changes` job decides which areas a pull request touches; the jobs for untouched areas fast-pass so their required checks still report. The required set is defined by branch protection and summarized in [`CONTRIBUTING.md`](../CONTRIBUTING.md#required-ci-checks).

Open the run for the commit you want to verify and inspect the individual jobs. Pull requests run fast backend shards when selected, and runs on `main` also run the slow shards. On a documentation-only pull request the code test jobs can fast-pass. For runtime status, check the [runtime topology](#runtime-topology) and the [pipeline health surfaces](#pipeline-observability).

1. **Lint**: `ruff check nuri/ tests/ scripts/` + `pyright` with zero errors (`Backend Lint`); `eslint && oxlint` (`Frontend Lint`); shellcheck (`Shell Lint`)
2. **Test**: pytest with xdist in a fast-shard matrix, plus 2 slow shards that run on every `main` run, push or dispatch, never on PRs (shard counts are defined in `main-ci-cd.yml`); `Backend Tests` aggregates them and `Backend Tests · Coverage Aggregate` combines their coverage. TA-Lib is cached. Dependencies are installed with `uv sync --frozen --extra dev`; the `local-llm` extra is excluded on purpose (#1406, sdist compile). A separate `Local-LLM Build Gate` job (required check) builds and imports the locked `llama-cpp-python` once — on a PR only when `pyproject.toml`, `uv.lock` or `main-ci-cd.yml` changes, and on every non-PR run (push to main, manual dispatch). Per-test DB isolation copies go to tmpfs via `NURI_TEST_DB_DIR=/dev/shm/nuri-test-db` (#1414). On a push to main, each fast shard starts with a temporary copy of the checked-in timings and uploads its measurements as `durations-fast-N`. The `make sync-test-durations-from-ci` command rebuilds `.test_durations` from the latest runs (fail-closed merge + cross-run median, `scripts/ci/merge_test_durations.py`).
3. **Frontend**: `tsc --noEmit` + vitest with coverage (`Frontend Tests`), the production build (`Frontend Build`); Playwright E2E runs in the `Frontend E2E` job, which is not a required check
4. **Patch Coverage**: recomputes the `codecov.yml` patch target from the frontend lcov, the combined backend coverage and the pull-request diff (#1766)
5. **Privacy**: `check_privacy_leak.py` on all files
6. **Security**: Trivy CRITICAL vulnerability scan
7. **Quick Checks**: `make spellcheck-ci` checks tracked files with the shared editor dictionary. The job also enforces a 5MB file-size limit.
8. **Doc counts and universe**: `Doc Count Drift Check` (`make verify-doc-counts`) and `Universe Coverage Validation`
9. **Lock boundaries**: `uv.lock Major Boundary` / `package-lock.json Major Boundary` reject a major (or direct-dependency 0.x minor) bump without the `lock-bump-reviewed` label (#1364/#1367/#1551)

PR-specific (`pr-discipline.yml`): commit-count gate (at most 3 commits; escape label `scope-expand-approved`). Other workflows: `auto-label.yml`, `dependabot-auto-merge.yml` and `stale.yml`. `dependabot-auto-merge.yml` enables auto-merge for Dependabot patch and minor updates whose `uv.lock` stays inside the major boundary; an npm PR with an open Dependabot alert on one of its packages, or whose alert lookup fails, waits for a person (#2223).

On PR close (`cache-cleanup.yml`): deletes the GitHub Actions caches stored under that PR's `refs/pull/N/merge` ref so they do not crowd live `main` caches out of the 10GB repository cache limit. A merge made with `GITHUB_TOKEN` (Dependabot auto-merge) starts no workflows, so the same file also sweeps the caches of every closed PR once a day (#1812).

Scheduled (`main-ci-catchup.yml`, #1812): each scheduled run (cron `53 * * * *`, #1841) dispatches `main-ci-cd` on `main` when HEAD is older than 10 minutes and has no run, which is the case after a `GITHUB_TOKEN` merge. GitHub starts only some scheduled runs (see `heartbeat-watch.yml` below): from 2026-10-12T18:15Z to 2026-10-19T01:52Z there were 39 scheduled catch-up runs, all successful, a median 3.3 h and at most 8 h apart (#1865). So a bot merge can wait hours, or until the next human merge, for its main CI run; the #1853 merge on 2026-10-19 was dispatched 49 minutes later. Dispatched runs also run the slow tests.

Scheduled (`heartbeat-watch.yml`, #1191 option C): on a 20-minute cron (`7,27,47 * * * *`; off-peak minutes are used because `*/N` schedules can be delayed or dropped under load, yet GitHub ran it only 3–8 times a day from 2026-09-03 to 2026-10-11) the workflow reads two custom refs, `refs/nuri/heartbeat-mini` (the scheduler) and `refs/nuri/machine-mini` (the machine LaunchDaemon). These are non-branch refs, so they do not appear in the branch list; each sender updates its ref every 10 minutes by force-pushing an empty-tree commit with `git push --force`. When the scheduler's heartbeat is older than 45 minutes, the workflow posts to `#ops` via the `DISCORD_WEBHOOK_OPS` secret; the machine ref's age decides whether the message reports a silent scheduler or a machine that is down. The alarm is triggered by the sender's silence, because a host that is down cannot report itself.

## Investment Rules

Investment thresholds are defined in `config/rules.yaml`, `config/agents.yaml` and `config/buy_signals.yaml`. Runtime enforcement depends on the consumer. For example, the candidate emitter uses the VIX caution and block thresholds, while `entry_rules.vix_gate.normal_below` has no runtime reader. Changes that activate an unused threshold and affect decisions require a STRATEGY PR. [Strategy §§3.4–3.5](STRATEGY.md)

## Currency Handling

USD/KRW is quoted in won per dollar. Portfolio weights use quantity × local share price, divided by USD/KRW for positions marked KRW or listed with a `.KS` or `.KQ` suffix. The portfolio summary’s `get_exchange_rate()` warns on a database rate over seven days old and can query yfinance `KRW=X` when the rate is missing.

Risk analysis and portfolio optimization use daily USD returns from `nuri/analysis/portfolio_returns.py`. For each price date they use the last recorded rate on or before that date. With holdings present and insufficient prices or FX, `analyze_risk()` reports `NOT_MEASURABLE`. Its historical portfolio metrics apply current holding weights across the return series. Account stop-loss alerts use the account threshold and the local price change from cost.

## MCP Integration

The Tier 1 read-model MCP server `nuri-read` (#1306) runs over stdio. To register it for your local Claude Code session, run this command from the repository root.

```bash
claude mcp add --scope local --transport stdio nuri-read -- uv run --no-sync python -m nuri.mcp.server
```

Tools: `buy_candidates` · `macro_facts` · `data_freshness` · `live_quote` (#1626: caller-supplied tickers, up to 10, yfinance `fast_info`, reads no database; `siege_status` removed with the certifier, #1619; `macro_facts` reads its regime from `candidate_runs`). The server reads `NURI_DB_PATH` when set, otherwise the newest production replica in `data/replicas/` (hourly, from `state_replicator.sh`), otherwise the default DB — on a development machine that default is not the ledger and can be weeks old (#1617). `data_freshness` reports the source kind, the replica file age and the latest VIX / candidate-run dates, and flags the source as stale when the replica is older than 3 hours, when the latest VIX date is more than 5 days old or the latest candidate run more than 3 days old (KST calendar; `premarket_brief` writes a candidate run every weekday, so it doubles as a heartbeat), or when the file cannot be read (an interrupted `rsync --partial` push can leave a truncated replica); it never returns a path, because the replica filename contains the mini's hostname. Every query runs with `readonly=True` (`mode=ro` URI + `PRAGMA query_only=ON`, enforced by the engine), and only the columns in the module's `ALLOWED` dict reach a response (the SQL also uses fixed internal keys and filters such as `id`, `run_id` and `disposition`). The `decisions` table is excluded entirely because it would reveal holdings, and candidates expose `disposition='emitted'` rows only. The raw SQLite server (`nuri-db` → `mcp-server-sqlite`) is a per-machine opt-in. Arbitrary SQL can reach `portfolio` and `trades` (#1306).
