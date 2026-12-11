# dbops-mcp-agent

**Safe database operations for AI agents — read-only by default, guardrailed, audited.**

An [MCP](https://modelcontextprotocol.io) (Model Context Protocol) server in Python that exposes the database operations I actually reach for during an incident or a cost review — health, slow queries, backup freshness, connections, right-sizing — as tools an LLM can call, without giving the LLM a SQL prompt and hoping for the best.

```bash
git clone <this-repo> && cd dbops-mcp-agent
python -m dbops_mcp_agent --demo     # zero setup, zero credentials, seeded demo data
python -m unittest discover -s tests # 41 tests, offline, stdlib only
```

No dependencies for the core. No DSN configured means demo mode. The one write tool is disabled until an operator turns two independent switches.

---

## The problem

I've spent 20+ years running database estates — SQL Server, AWS RDS (PostgreSQL, MySQL, SQL Server), Oracle-to-Postgres migrations via AWS DMS, estates of 350+ instances. Two things are true at once:

1. **The questions are repetitive.** "Is it healthy? What's slow? Did backups run? Who's holding connections? Are we over-provisioned?" I have answered these thousands of times with the same catalog queries. They are exactly the kind of well-scoped, evidence-gathering work an AI agent should do.
2. **The blast radius is not.** Handing an LLM a generic `run_sql` tool against production is how you get a `DELETE` without a `WHERE` clause at 2 a.m., or a well-meaning `SELECT *` that melts a replica. Prompt injection makes this worse: the model reads untrusted text (tickets, logs, query output) and can be talked into actions the operator never intended.

The interesting engineering problem is not "connect an LLM to a database." It's **designing the trust boundary** so an agent is genuinely useful inside it and structurally incapable of stepping outside it. That boundary is the product here; the tools are almost incidental.

## What it does

| Tool | What it answers | Access |
|---|---|---|
| `health_check` | Engine metrics, stale-backup and idle-in-transaction warnings, connection pressure, overall status | read-only |
| `slow_query_digest` | Top queries by **total** time (calls × mean) with fingerprints and tuning hints | read-only |
| `backup_status` | Backup freshness per database vs. a 24h RPO target, recent failures | read-only |
| `connection_report` | Sessions by state/application, longest idle session, connection utilization | read-only |
| `right_sizing_recommendation` | Downsize/upsize/keep assessment from CPU p95, memory, storage, connections — with rationale and illustrative savings | read-only |
| `kill_idle_session` | Terminate one **idle** session | **write — disabled by default**, two-switch gate, dry-run default |

Backends behind one interface: **PostgreSQL** (psycopg), **SQL Server** (pyodbc, DMV-based), and a **demo backend** (seeded SQLite) that is the default when no DSN is configured — so a reviewer sees every tool work before trusting it with a real connection string.

Assessments are rule-based and explainable on purpose. When `right_sizing_recommendation` says "downsize candidate," it shows the p95 numbers that produced that conclusion. An agent (or a human) should never have to take the tool's word for it.

## Architecture

```mermaid
flowchart LR
    subgraph Client["MCP client (Claude, IDE, agent runtime)"]
        LLM["LLM"]
    end
    subgraph Server["dbops-mcp-agent"]
        T["Transport<br/>official mcp SDK if installed,<br/>else built-in JSON-RPC stdio"]
        G["Guardrails<br/>read-only validator · row caps<br/>statement timeout · write gate"]
        Tools["Tools<br/>fixed, parameterized<br/>catalog queries"]
        A["Audit log<br/>JSONL, every call,<br/>denials included"]
    end
    subgraph Backends["Backends (one interface)"]
        D["Demo<br/>seeded SQLite"]
        P["PostgreSQL<br/>read-only session"]
        S["SQL Server<br/>DMVs via pyodbc"]
    end
    LLM <-->|"MCP / JSON-RPC 2.0 over stdio"| T
    T --> Tools
    Tools --> G
    G --> D & P & S
    Tools -.-> A
```

Request flow for every call: transport → tool → guardrail validation → backend catalog query (parameterized, timeout-bounded, row-capped) → structured result with evidence + assessment → audit record appended. Denied calls take the same path and are audited too — they are the most interesting lines in the log.

## The guardrails (the headline)

Defense in depth, because no single layer is trustworthy alone:

1. **No arbitrary SQL tool exists.** Tools run fixed, parameterized catalog queries. The model chooses *which question to ask*, never *what SQL to run*.
2. **Every statement passes a read-only validator** before execution — including the backends' own queries, so the guardrail is exercised on every call, not just in tests. It rejects non-SELECT statements, multi-statement batches, data-modifying CTEs (`WITH x AS (DELETE … RETURNING …) SELECT …`), `SELECT … INTO`, `EXPLAIN ANALYZE` (which executes), procedure invocation (`xp_`/`sp_`), and comment-obfuscated writes (`/* harmless */ DELETE …`, nested block comments, `--` line comments). String literals and quoted identifiers are stripped first, so `WHERE note = 'delete me'` still works.
3. **The database session itself is read-only** where the engine supports it (PostgreSQL `default_transaction_read_only=on`), with a statement timeout (default 5s). A validator bug should not become a write.
4. **Row caps** (default 100, hard ceiling 1,000 that configuration cannot raise) bound what reaches the model's context.
5. **The one write tool needs two switches**: the operator sets `DBOPS_ALLOW_WRITES=1` *and* the caller presents a token matching `DBOPS_APPROVAL_TOKEN` (constant-time comparison). Either alone does nothing. It defaults to `dry_run=true`, refuses active sessions, simulates in demo mode, and **fails closed if the audit log isn't writable** — no record, no mutation.
6. **Audit everything.** Append-only JSONL: timestamp, tool, backend, arguments (tokens redacted), outcome (`ok` / `error` / `denied`), duration.

## Design decisions and trade-offs

| Decision | Why | Trade-off accepted |
|---|---|---|
| Fixed tools instead of `run_sql` | The model can't invent a destructive statement; each tool is reviewable and testable | Less flexible — new questions need new tools. That's the point |
| Official `mcp` SDK when installed, built-in JSON-RPC stdio otherwise | SDK is the supported path (v1 `FastMCP` and v2 `MCPServer` both handled); the fallback keeps clone-and-run at zero dependencies | Two transports to maintain; both dispatch to identical tool code and both are smoke-tested |
| Demo mode is the default | A reviewer verifies behavior before handing over credentials; CI needs no database | Seeded data can drift from real-engine quirks — mitigated by keeping demo shapes identical to real backends |
| Rule-based assessments, not an LLM in the loop | Deterministic, explainable, auditable; the calling LLM does the reasoning | Rules need tuning per estate (thresholds are named constants) |
| Denials returned as structured results | The model must *see why* a write was denied to reason about it (the SDK masks exception messages, so the SDK path returns an error payload; the JSON-RPC path also sets `isError`) | Slight inconsistency between transports, documented in code |
| Audit failure blocks writes, warns on reads | Accountability for mutations is non-negotiable; observability shouldn't die because a disk filled | A read could go unrecorded in a disk-full scenario |
| Flat package layout | `python -m dbops_mcp_agent --demo` works from a fresh clone with no install step | Less conventional than `src/` layout; `pyproject.toml` still supports `pip install .` |

## Run it

### Demo (no setup)

```bash
python -m dbops_mcp_agent --demo
```

Exercises all six tools against the seeded estate — including a stale backup and an idle-in-transaction session the health check flags, and a live demonstration of the write gate denying, then simulating:

```text
1. health_check
{ "status": "warning",
  "warnings": [
    "latest successful backup for 'reporting' is 30.1h old",
    "session 105 idle in transaction for 5400s on 'reporting' (nightly-etl) — holding locks/snapshot" ] }

6. kill_idle_session — the write gate
Default posture (writes disabled, no token):
  denied as designed [write_disabled]: write tools are disabled (set DBOPS_ALLOW_WRITES=1 to enable)
```

### As an MCP server

```bash
python -m dbops_mcp_agent            # stdio transport, demo backend
pip install ".[mcp]"                 # optional: official SDK transport
pip install ".[mcp,postgres]"        # optional: + PostgreSQL backend
pip install ".[mcp,sqlserver]"       # optional: + SQL Server backend
```

Client config example: [`examples/mcp-client-config.json`](examples/mcp-client-config.json).

### Configuration (environment only — secrets never in source)

| Variable | Default | Meaning |
|---|---|---|
| `DBOPS_BACKEND` | inferred / `demo` | `demo` \| `postgres` \| `sqlserver` |
| `DBOPS_PG_DSN` / `DBOPS_MSSQL_DSN` | — | Connection string. **Use a least-privilege read-only login** |
| `DBOPS_STATEMENT_TIMEOUT_MS` | `5000` | Per-statement timeout |
| `DBOPS_MAX_ROWS` | `100` | Row cap (hard ceiling 1,000) |
| `DBOPS_AUDIT_LOG` | `dbops-audit.jsonl` | JSONL audit path (`off` disables) |
| `DBOPS_ALLOW_WRITES` | unset (off) | Write-tool master switch |
| `DBOPS_APPROVAL_TOKEN` | unset | Token the caller must present for the write tool |
| `DBOPS_FORCE_JSONRPC` | unset | Pin the built-in transport even if the SDK is installed |

See [`.env.example`](.env.example).

### Tests

```bash
python -m unittest discover -s tests
```

41 tests, stdlib `unittest`, fully offline: write-rejection suite (including obfuscated variants), write-gate combinations, audit writing + token redaction, row caps, demo tool shapes, and a subprocess MCP handshake (initialize → tools/list → tools/call → ping) over real stdio.

## Threat model

| Threat | Mitigation | Residual risk |
|---|---|---|
| Prompt injection talks the model into a destructive action | No arbitrary-SQL tool; write tool disabled by default and token-gated; active sessions refused | An injected model can still *read* operational metadata — scope the login accordingly |
| Model generates a write through a read tool | Fixed parameterized queries; read-only validator; read-only DB session; least-privilege login | Validator is a belt, not the boundary — the login's privileges are the real boundary |
| Runaway query / context flooding | Statement timeout; row caps with hard ceiling; digest ranked and limited | A slow catalog query can still cost the timeout budget per call |
| Credential leakage | DSN/token from environment only; tokens redacted in audit log; `.env` gitignored | Operator must still protect the environment the server runs in |
| Unaccountable mutation | Audit-before-execute for writes; fail closed if audit is unwritable; denials logged | Local JSONL can be tampered with by anyone with host access — ship it to your SIEM at scale |
| Approval token guessed / leaked | Long random token, constant-time compare, plus the operator flag must also be on | Token is a shared secret; per-operator identity is a scale-out item (below) |

## What I'd do at scale

This is a single-instance server by design. Running it across an estate of hundreds of instances — the environment I come from — changes the shape:

- **Fleet registry + routing.** One server per instance doesn't scale operationally. I'd put a registry (engine, region, criticality, owner) behind the tools so "health of the billing fleet" is one call, with per-instance fan-out, concurrency limits, and partial-failure reporting. Observability across 100+ RDS instances taught me the registry *is* the product; the queries are commodities.
- **Platform metrics join.** CPU/memory/IOPS live in CloudWatch/Azure Monitor, not the engine. The right-sizing tool says so honestly today; at scale it joins engine signals with platform metrics and cost data (CUR/billing export) so recommendations carry real dollars — right-sizing and storage tiering are where I found a large share of ~$1.2M in annualized savings.
- **Identity and approval workflow.** Replace the shared approval token with per-operator identity (OIDC), short-lived scoped grants, and a human approval step in chat/ticket for writes — the two-switch idea, grown up. Every write gets a change record.
- **Audit pipeline.** Ship JSONL to the SIEM with alerting on `denied` outcomes; a spike in denials is either a misconfigured agent or an injection attempt, and both deserve a page.
- **Policy as code.** Thresholds (RPO target, idle limits, right-sizing bands) move from constants to versioned policy per estate tier, reviewed like code.
- **Read-replica preference.** Route digest/health reads to replicas where lag permits, with lag reported in the result so the agent knows how stale its evidence is.
- **More engines, same interface.** MySQL (`performance_schema`), and warehouse engines, behind the existing backend ABC — the guardrail and audit layers don't change.

## About me

I'm Hasib Ahmed, a Senior Cloud Database Architect with 20+ years across SQL Server and AWS RDS/PostgreSQL. I've run hybrid estates of 350+ instances, built observability across 100+ RDS instances, led EC2→RDS and Oracle/Postgres→RDS PostgreSQL migrations via AWS DMS, and driven ~$1.2M in annualized savings through right-sizing and platform standardization. Lately I've been building AI-assisted DBOps tooling — this project is the clean-room, public version of the pattern: give agents real operational leverage inside a trust boundary a DBA would sign.

## License

MIT — see [LICENSE](LICENSE).
