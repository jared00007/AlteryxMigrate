# AlteryxMigrate — Migration Strategy & Architecture

**Scope of this document:** `docs/TECHNICAL_OVERVIEW.md` covers how the converter
itself works (parser, dialects, tool coverage). This document covers the layer
above that: how a *program* of Alteryx retirement actually plays out once
individual workflows can be converted — specifically, the piece most migration
efforts get stuck on, which isn't the transformation logic at all.

---

## 1. The real blocker isn't the logic — it's the scheduler

An Alteryx workflow is really two coupled things:

1. **Transformation logic** — the tool DAG: clean, filter, join, roll up. This
   is what AlteryxMigrate converts to SQL or Snowpark today.
2. **Production scheduling** — Alteryx Server: cron-like schedules, run
   dependencies between workflows, run history, failure alerting, and
   credential/connection management for the data sources involved.

Converting (1) and stopping there doesn't retire anything. A team can have a
perfectly converted `.sql` file sitting in a repo, but if there's nothing to
run it on a schedule, in production, with the same dependency chain the old
Alteryx Server job had — the original workflow keeps running, Alteryx Server
keeps getting renewed, and the "migration" is a translation exercise with no
actual cost impact. This is why most Alteryx-to-warehouse efforts stall at a
handful of one-off workflows instead of compounding: nobody's replaced the
piece that makes a converted script *production infrastructure* instead of a
file on someone's laptop.

**The implication:** a migration program has to ship a replacement for
Alteryx Server's scheduling function before workflow-by-workflow conversion
can add up to a license reduction. That's the subject of the rest of this
document.

---

## 2. Replacing the scheduler: Snowflake Tasks

Snowflake has a native scheduled/event-driven execution primitive that covers
the same ground Alteryx Server's scheduler does, with no separate product to
buy or host:

- **A Task runs a single SQL statement or calls a stored procedure** on a
  schedule (cron syntax) or when triggered by a predecessor task or a stream
  (change-data-capture on a table). A generated SQL script from AlteryxMigrate
  becomes a Task body directly; a generated Snowpark script gets wrapped as a
  Python stored procedure and called from a Task the same way.
- **Task Graphs replace Alteryx Server's dependency chains.** Tasks declare an
  `AFTER <predecessor-task>` relationship, forming a DAG with a root task that
  governs the overall schedule — the same shape as chained Alteryx Server
  jobs, just declared in Snowflake instead of a separate orchestration layer.
- **Run history and alerting** are queryable natively
  (`INFORMATION_SCHEMA.TASK_HISTORY` / `TASK_HISTORY()`), and can feed
  whatever alerting/observability stack is already in place, the same way
  Alteryx Server's run history does today.
- **Compute** is either a dedicated virtual warehouse (predictable cost,
  reusable for other workloads) or Snowflake-managed **serverless** compute
  (no warehouse to size, billed for actual execution time only) — pick per
  workflow based on how much control over sizing is worth versus operational
  simplicity.

**Net effect:** once every workflow that depended on a given Alteryx Server
schedule has been converted and re-scheduled as a Task, that slice of Alteryx
Server has no remaining reason to exist. This is the mechanism that turns
individual conversions into an actual license reduction, not just a pile of
translated SQL.

---

## 3. Replacing the environment: a dedicated, team-owned Snowflake footprint

There's a second, quieter reason teams stay on Alteryx even after logic is
converted: **most analytics teams don't have real `CREATE`/`ALTER`/`DROP`
access to production Snowflake databases.** They can query, but a real
pipeline needs somewhere to land staging tables and intermediate results, and
that requires DDL/DML rights that are usually reserved for a central
data-platform or DBA team. Alteryx sidesteps this entirely — it runs against
whatever the Designer user's own credentials can reach, outside the
warehouse's governance model, which is a workaround, not something this
migration should reproduce.

**Recommended fix — standard Snowflake RBAC, not a new product:**

- A **dedicated database (or schema)** per migrating team, existing purely as
  their landing zone for staging/intermediate/output tables.
- A **role** scoped to full `CREATE`/`INSERT`/`UPDATE`/`DELETE`/`DROP` grants
  *only within that database* — real autonomy, but bounded and fully visible
  to platform/security teams (every object still lives inside governed
  Snowflake, unlike an Alteryx file share or a Designer user's local DB
  creds).
- A **small dedicated virtual warehouse** (or serverless Task compute, per
  §2) sized for that team's actual job volume, with auto-suspend so it costs
  nothing while idle.

This combination — dedicated database + scoped role + small warehouse — *is*
"their own environment." It reproduces the autonomy Alteryx gave teams
without reproducing the governance gap.

**A clarification worth being explicit about, since the terminology
overlaps:** Snowflake also has a feature literally called **Workspaces** — a
git-integrated development surface inside Snowsight for authoring SQL and
Python files with version control. That's a genuinely useful *authoring*
tool for building out the stored procedures and Task definitions described
above, and worth adopting for that reason. But it is not the access-control
mechanism — the database/role/warehouse combination above is what actually
gives a team "their own environment." Don't conflate the two when scoping
this with a platform team: Workspaces is an editor, RBAC is the boundary.

---

## 4. Delivery mechanism: AlteryxMigrate as a self-service, low-code app

The existing Streamlit UI (`app.py`) is already the shape this needs to be to
scale past a central-engineering-led project: upload a `.yxmd`/`.yxmc` file,
pick a target (SQL dialect or Snowpark), get back generated code, a coverage
report, and a lineage diagram — no engineering ticket required to start.

**Deployment path: Streamlit in Snowflake (SiS).** Snowflake natively hosts
Streamlit apps inside a Snowflake account — no separate server, container, or
hosting bill to stand up. The app runs under standard Snowflake RBAC (the
same grants model as everything else in §3), so distributing it to a new team
is a grant, not a deployment. This is what makes "ship across the enterprise"
realistic: the same app object can be shared to every analytics team's role,
each team self-serves their own conversions inside their own environment, and
the platform team never has to manage bespoke hosting for it.

**What a team gets, self-service, day one:**

1. Upload their `.yxmd`/`.yxmc` file(s).
2. Get generated SQL or Snowpark code, plus a coverage percentage and an
   itemized report of exactly what didn't convert automatically and why.
3. Review the flagged items against the validation checklist in the report.
4. Land the result in their dedicated database (§3), wrap it as a Task (§2).
5. Their Alteryx Server dependency for that workflow is gone.

This is the loop that needs to repeat, team by team, workflow by workflow,
for the license-cost case in the companion executive summary to materialize.

---

## 5. End-to-end flow (reference)

```
.yxmd / .yxmc file
        |
        v
AlteryxMigrate (self-service, Streamlit in Snowflake)  --> coverage report + lineage
        |
        v
Generated SQL (Snowflake/Oracle) or Snowpark Python
        |
        v
Landed in team's dedicated database (own role, own warehouse)
        |
        v
Wrapped as a Snowflake Task (or Task Graph, for multi-step chains)
        |
        v
Scheduled to match the original Alteryx Server cadence
        |
        v
Alteryx Server dependency for that workflow retired
```

---

## 6. Cost model

This is a framework, not a dollar figure — turning it into real numbers needs
inputs this document doesn't have (current Alteryx Server/Designer licensing,
per-workflow run frequency and duration, current Snowflake credit price).

**No new licensing.** Tasks, RBAC, and Streamlit in Snowflake are all
included in a standard Snowflake account — nothing new to procure or contract
for. Given the org already runs substantial Snowflake usage, this is
additive consumption inside an existing relationship, not a new vendor
conversation.

**Marginal costs, both usage-based:**

- **Storage** for each team's dedicated database — small relative to existing
  warehouse footprint; staging/intermediate tables, not a duplicated copy of
  production.
- **Compute** for scheduled Task runs — either a small dedicated warehouse
  (auto-suspended between runs) or serverless Task compute billed for actual
  execution time. For batch jobs that run on a schedule rather than staying
  warm, this is typically a small fraction of an always-on service's cost,
  and often well under the compute footprint Alteryx Server itself required
  to run the same job.

**Offsetting savings (the actual case for doing this):**

- Alteryx Server licensing/hosting — a fixed, ongoing cost that only goes
  away once every workflow scheduled through it is migrated (§1–§2 is the
  mechanism that makes that possible).
- Designer seat costs, reducible over time as teams shift day-to-day work
  onto the self-service app instead of Designer.
- Operational overhead of maintaining a separate ETL server/scheduler
  alongside the warehouse that already does the actual computation.

**What's needed to turn this into a real number:** current Alteryx Server
license cost, current Designer seat count and cost, a sample of workflow run
frequency/duration to model incremental Snowflake credits, and current
Snowflake credit pricing. A single pilot team migrated end-to-end (§5) is the
fastest way to get real inputs for all four.

---

## 7. Risks and open items

- **Macros aren't inlined yet** (see `docs/TECHNICAL_OVERVIEW.md` §5) —
  workflows built heavily on macros need more manual work per conversion
  today than a straight-line clean/filter/join/rollup workflow.
- **Spatial, predictive/R/Python, and control-flow tools are a structural
  ceiling**, not a gap this roadmap closes — those workflows keep some
  Alteryx dependency regardless of scheduler/environment work.
- **This should roll out per-workflow, not as a big-bang cutover.** A
  workflow is only safe to retire from Alteryx Server once its Task is
  running in production and has been validated against the old output
  (row counts, checksums, null counts — see the validation checklist in
  every generated report). Migrating logic and decommissioning the old
  schedule are two separate steps with a validation gate between them.
