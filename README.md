# Nuri-Quant

<div align="center">

[![CI/CD](https://github.com/researcherhojin/nuri-quant/actions/workflows/main-ci-cd.yml/badge.svg)](https://github.com/researcherhojin/nuri-quant/actions/workflows/main-ci-cd.yml)
[![codecov](https://codecov.io/gh/researcherhojin/nuri-quant/graph/badge.svg)](https://codecov.io/gh/researcherhojin/nuri-quant)
[![License](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)

**A quantitative decision-support platform that records and scores the evidence behind each investment recommendation.**

</div>

> **Project status.** This overview follows `main`. GitHub Releases is currently empty. [Releases](https://github.com/researcherhojin/nuri-quant/releases) · [Architecture reference](docs/ARCHITECTURE.md)
>
> **What a green CI badge means.** The linked GitHub Actions run passed the checks selected for that commit. The run details show which jobs exercised code. Production service health and investment evaluation have their own evidence. [CI and testing](docs/ARCHITECTURE.md#cicd-pipeline-main-ci-cdyml) · [Runtime topology](docs/ARCHITECTURE.md#runtime-topology) · [Evaluation policy](docs/STRATEGY.md#311-small-stake--measurement-mode--the-systems-burden-of-proof-for-alpha-824828-2026-07-07)

> [!IMPORTANT]
> - **Recommendations only.** The system never places an order; the operator places every order by hand.
> - **No performance claim.** The project claims no investment edge unless a pre-registered evaluation passes ([`docs/STRATEGY.md`](docs/STRATEGY.md) §3.11).
> - **Not investment advice.** The output is a research record for one operator's own decisions.

## What it produces

| Output | Where |
|--------|-------|
| A dated BUY / SELL / HOLD decision with its supporting votes, or UNKNOWN when no agent has a usable vote | Dashboard `/decisions` |
| Forward returns when the required prices are available, with the observed benchmark and settlement date in the decision detail | Dashboard `/decisions`; `recommendations` and `decision_outcomes` tables |
| BUY candidates outside the portfolio | US pre-market brief on Discord |
| Market overview: indices, regime, macro score, data freshness | Dashboard `/` |
| US post-market brief around 16:30 Eastern on scheduled weekdays | Discord `#brief` |
| Korean post-market brief with dated US market and FX context, account stop breaches, and a pre-17:00 review checklist | Discord `#brief` |
| Delivery attempts for queued Discord digests, searchable by the outbox number in the message footer | Dashboard `/pipeline` |
| Exploratory single-ticker local thesis (`/thesis`), with a private HTML evidence viewer on the execution host | Discord thread; [Reading a Discord thesis](docs/THESIS_DISCORD.md) |
| Read-only market data for AI clients, without holdings | MCP server (`nuri/mcp`) |

## Quick start

The development setup uses Python 3.12, uv, TA-Lib and Node.js `^22.22.2 || ^24.15.0 || >=26.0.0` (the `engines` range of the locked jsdom). On macOS, run `brew install uv ta-lib fnm && fnm install 22`. [uv documentation](https://docs.astral.sh/uv/) · [Node.js releases](https://nodejs.org/en/about/previous-releases)

Install:

```bash
git clone https://github.com/researcherhojin/nuri-quant.git && cd nuri-quant
cp config/portfolio.example.yaml config/portfolio.yaml  # your holdings (gitignored)
make setup                                              # dependencies, database, git hooks
cd frontend && npm ci && cd ..
```

Run:

```bash
make start        # API on :8001, dashboard on :3000
make full-scan    # collect data, run the consensus, record decisions
make test-fast    # backend tests
make verify-doc-counts  # verify counts in the architecture and strategy guides
make spellcheck   # spelling for tracked code, configuration and docs
make help         # every target
```

- `make setup` creates `.env` from the template when needed. Every API key is optional. A collector without credentials is skipped or falls back to a keyless source.
- Leave the Discord and Telegram environment variables unset on development machines so that only the production host sends messages.
- Full walkthrough: [`docs/FRESH_CLONE_SETUP.md`](docs/FRESH_CLONE_SETUP.md).

## Architecture

![Nuri-Quant architecture showing dashboard requests, scheduled jobs, SQLite, Discord delivery and CI-gated deployment](.github/assets/architecture.svg)

The browser connects to Next.js on port 3000. Next.js forwards API requests to FastAPI on the same host. The scheduler runs independently and updates the production SQLite ledger, which also holds the queue for Discord briefs and alerts. The operator places every order by hand. [Processes and deployment](docs/ARCHITECTURE.md#processes-and-deployment)

### Research stages

The scheduler registers independent jobs. Consensus passes its result to `record_decisions()` in memory and uses completed recommendation outcomes to weight the agents. The analysis job supplies the US pre-market BUY-candidate screen. [System flow](docs/ARCHITECTURE.md#system-flow)

| Stage | Package | Runs as | Writes |
|-------|---------|---------|--------|
| **Collect** | `nuri/collectors` | Collector jobs, every 5 minutes to weekly | `prices`, `signals`, `fundamentals`, `macro`, … |
| **Analyze** | `nuri/analysis` | `factors` job | `factors` |
| **Consensus** | `nuri/trading/agents` | `consensus` job | `recommendations` |
| **Decide** | `nuri/trading/engine` | Inside the consensus job | `decisions`, `decision_evidence` |
| **Track** | `nuri/trading/recommend` | Outcome and P&L jobs | `recommendations.outcome_*`, `decision_outcomes` |

**Stack** · Python 3.12, FastAPI, APScheduler, SQLite and Next.js. **Universe** · US equities and the KOSPI 200.

## Documentation

| Document | Contents |
|----------|----------|
| [`docs/STRATEGY.md`](docs/STRATEGY.md) | Principles, decisions and investment rules (authoritative) |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Pipeline, schedule, data sources, database, deployment, CI/CD |
| [`docs/RESEARCH_BRIEFING.md`](docs/RESEARCH_BRIEFING.md) | Public ticker briefings (external model, public data only) and local thesis modes |
| [`docs/THESIS_DISCORD.md`](docs/THESIS_DISCORD.md) | Reading Discord `/thesis` cards and inspecting saved evidence locally |
| [`docs/OVERVIEW.md`](docs/OVERVIEW.md) | Dashboard home screen: layout, API contract and data refresh |
| [`docs/KIS_INTEGRATION.md`](docs/KIS_INTEGRATION.md) | Korea Investment & Securities Open API setup |
| [`docs/FRESH_CLONE_SETUP.md`](docs/FRESH_CLONE_SETUP.md) | Setup from a fresh clone |
| [`docs/DEVELOPER_GUIDE.md`](docs/DEVELOPER_GUIDE.md) | Checks to run before a push, by failure pattern |
| [Dashboard README](frontend/README.md) | Frontend setup, API routing and browser tests |
| [Scripts index](scripts/README.md) | Development, verification and operations commands |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Workflow, required checks, pull request rules |
| [`SECURITY.md`](SECURITY.md) | Security policy and rules governing data sent to large language models (LLMs) |

Korean editions of the guides in `docs/` are in [`docs/ko/`](docs/ko/).

## Acknowledgements

- The consensus approach follows [TradingAgents](https://github.com/TauricResearch/TradingAgents), using rule-based specialist agents in place of LLM agents.
- Data freshness policies follow [Dagster](https://docs.dagster.io/guides/observe/asset-freshness-policies).
- Portfolio optimization uses [Riskfolio-Lib](https://riskfolio-lib.readthedocs.io/).
- The investment rules are based on O'Neil (CAN SLIM) and Minervini (SEPA).

## Contributing

Open an issue to agree on scope before submitting a pull request. See [`CONTRIBUTING.md`](CONTRIBUTING.md).

## License

[AGPL-3.0-or-later](LICENSE) · Maintained by [@researcherhojin](https://github.com/researcherhojin)
