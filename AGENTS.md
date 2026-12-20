# AGENTS.md: working on Harvey

This file is for anyone changing Harvey's code, coding agents first (Claude
Code, Codex, Cursor, Aider). `CLAUDE.md` guides someone *using* Harvey and
points here. `CONTRIBUTING.md` has the rules for what may be published; read it
before your first commit.

Harvey is a fork of the MIT-licensed [Harvey](https://github.com/ethanplusai/harvey)
by Ethan Rogers, taken from its `main` at commit `4237f07` (27 Oct 2026). It is
shared as a tool that each person runs on their own machine, with their own
mailboxes, keys and data. Nothing in this repository is a hosted service.

## The one thing that matters most

**Harvey sends email to real people.** A bug here can put a wrong, duplicate or
unwanted email in a stranger's inbox, and that can't be undone. So:

1. **Tests never send.** Tests use fake providers (`tests/test_outbox_native.py`
   `FakeProvider`), `.example`/`.test`/`.invalid` addresses and a temporary
   database. Never point a test, a script or a manual check at a real mailbox
   with real recipients.
2. **Don't run `harvey run` against a real setup to "see what happens".** Use
   `harvey run --dry-run` (below), or the test suite.
3. **Nothing sends without approval by default.** With a native provider
   (Gmail, Microsoft 365, SMTP) every email waits in the Outbox as
   `pending_review`. Autopilot (`channels.email.require_approval: false`) is a
   decision for the operator, never for an agent. Don't switch it on, and
   don't weaken the pre-send gate (`harvey/gate.py`) to make a test pass.
4. **The kill switch wins.** `harvey sending pause` (or the dashboard) sets the
   `sending_paused` setting; the Sender checks it before every send
   (`Sender._sending_hold`). A bounce-rate spike trips it automatically. Never
   clear it from code.
5. **Opt-outs, stop-on-reply and relationship holds are absolute.** A reply from
   anyone at a company stops the sequence for everyone there. Code that sends
   must go through the Outbox and the Sender, never straight to a provider.

### Dry run

`harvey run --dry-run` runs one heartbeat cycle and stops. During it
(`harvey/dry_run.py`):

- the Sender reports a sending hold, so no Outbox item reaches a provider;
- every `MailProvider.send_email` raises `DryRunBlocked` (a second guard that
  covers any path, added in `MailProvider.__init_subclass__`);
- Instantly write calls are skipped;
- the heartbeat stops where it would sleep.

It still reads websites and calls the model (prospecting and writing are what
you want to see). It changes nothing persistent about sending: the kill switch
in the database is left alone.

## Architecture

A heartbeat loop that wakes, decides, acts and sleeps. Everything is local:
SQLite in `data/`, model calls through the operator's Claude Code (or Codex)
subscription, mail through the operator's own mailbox.

| Path | What it does |
|---|---|
| `harvey/main.py` | Heartbeat: quiet hours → budget → decide → act → log → sleep. Priority: replies > send > write > prospect > idle. |
| `harvey/brain.py`, `claude_runtime.py`, `codex.py` | Headless, tool-less model calls; per-call usage records. |
| `harvey/state.py` | SQLite schema and migrations: companies, prospects, campaigns, outbox, conversations, observations, settings. |
| `harvey/signals.py` | The signal catalog. Facts are observations (rows), gated by human confirmation. |
| `harvey/collectors/` | Discovery providers (the only paid stage), the free HTTP profiler, ATS feeds, people finding. |
| `harvey/agents/` | Scout, Writer, Sender, Handler, Analyst. |
| `harvey/gate.py` | Deterministic pre-send checks. |
| `harvey/integrations/` | Gmail, Microsoft 365, SMTP/IMAP, Instantly, verifiers, Context.dev, quota. |
| `harvey/dashboard.py`, `harvey/web/` | FastAPI on `127.0.0.1:5555` with a private token; plain HTML/CSS/JS, no build step. |
| `skills/`, `prompts/` | Markdown knowledge and agent prompts, injected into model calls. |

Added in this fork (see README, "What's different from upstream Harvey"):

| Path | What it does |
|---|---|
| `harvey/mailboxes.py`, `mail_flow.py`, `mail_state.py`, `mail_migration.py`, `mailbox_api.py`, `web/mailboxes.js` | Several Gmail and Microsoft 365 mailboxes in one install. `docs/shared-mailboxes.md`. |
| `harvey/inbox_matching.py`, `outbox_senders.py` | Recipient MX → sender choice. Cross-provider on purpose: Google-hosted recipients get a Microsoft sender and the other way round; checked again at send time. |
| `harvey/integrations/microsoft.py` | M365 reply threading, loopback port, named auth profiles. |
| `harvey/follow_ups.py` | Follow-ups drafted when due (working-day gaps, out-of-office return dates), into the Outbox. |
| `harvey/relationship_holds.py` | Domains never to contact (customers, partners, open deals). |
| `harvey/campaign.py` | The campaign pack loader and feature switches (below). |
| `harvey/dry_run.py` | `harvey run --dry-run`. |
| Optional features | `lead_discovery.py` + `integrations/context_people.py` (Context.dev people search), `crm_contacts.py` (CRM export → Outbox), `funding_intake.py` (CRM funding snapshots → research), `hr_research.py`, `hr_daily.py`, `research_runtime.py` (HR-change research), `signal_hooks.py` + `permission_campaign.py` (signal-led first emails). |

### Configuration layers

| File | In git? | Holds |
|---|---|---|
| `.env` (from `.env.example`) | no | Keys and secrets. |
| `harvey.local.yaml` (written by `harvey train`), else `harvey.yaml` | local: no / template: yes | Product, persona (sender name, company), ICP, sending limits, quiet hours. |
| `campaign.local.yaml` (from `harvey/campaign.example.yaml`) | no | Operator-specific campaign copy, lead-discovery audience, CRM workspace ids, operator time zone, and the switches for the optional features. |
| `skills/product_knowledge.md`, `skills/competitive_intel.md` | no | Written by `harvey train`. |
| `data/` | no | The database, mailbox tokens, dashboard token. |

`harvey/campaign.py` reads `campaign.local.yaml`, or the file in
`HARVEY_CAMPAIGN_FILE`, else the example shipped in the package
(`harvey/campaign.example.yaml`), in which **every optional
feature is off**. Each optional entry point calls `campaign.require(feature)`
and raises `FeatureDisabled` when it's off; the CLI prints that cleanly and the
dashboard returns 403. Unknown keys in a pack are refused.

**Never hard-code an operator's audience, copy, names, CRM ids or time zone.**
Put it in the pack (add a field to `harvey/campaign.py`, a placeholder to
`harvey/campaign.example.yaml` and `tests/campaign.test.yaml`), or in `persona` in
`harvey.yaml`. The sender's name comes from `campaign.signature()`, which falls
back to the persona's first name.

## Run and test

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -m playwright install chromium     # browser tests and LinkedIn prospecting

python -m pytest -q                       # the whole suite, ~3 minutes, no network
python -m pytest -q tests/test_dry_run.py # one file
harvey run --dry-run                      # one cycle, nothing sent
harvey dashboard                          # prints a private link
```

- `tests/conftest.py` points `HARVEY_CAMPAIGN_FILE` at `tests/campaign.test.yaml`
  (fictional copy, every feature on), so your own `campaign.local.yaml` never
  changes what the tests see. `tests/test_campaign_pack.py` checks the example
  keeps every feature off.
- Tests stub the Claude CLI, never read `~/.claude`, never fetch job boards and
  never touch the checkout's `data/`.
- Browser tests (`*_browser.py`) are opt-in: `RUN_MAILBOX_BROWSER_TESTS=1
  python -m pytest -q` runs them too, with the Playwright Chromium above.
- CI runs the suite on push (`.github/workflows/tests.yml`).

## Conventions

- **No real contact data, anywhere it is published.** No real person's or
  business's name, email, phone, domain or address in code, tests, docs,
  commits or PR text. Fictional data on `example.com`, `.example`, `.test`,
  `.invalid`. Report live checks as counts. Full rules: `CONTRIBUTING.md`.
- **No secrets in git.** `.env`, `campaign.local.yaml`, `harvey.local.yaml`,
  `data/` and generated skills are git-ignored; keep it that way.
- **Comments say why**, especially for rules that protect recipients (holds,
  gaps, cross-provider). Write the reason, not who decided it.
- **Small modules, plain code.** Python 3.11+, async throughout, SQLite through
  `StateManager`. The dashboard has no build step.
- **Spend is explicit.** Anything that costs credits estimates first and has a
  cap (discovery `--max-spend`, Context credit limits in `.env`).
- **A test for every behaviour change**, red first where you can. The suite must
  stay green and offline.
