# Last Slice

A guardian agent that lives on a [Sprite](https://sprites.dev) and decides who gets
your finite attention, then publishes what it decided where everyone can see it.

Attention is the only thing you can't buy more of. Three slices a week, twelve
hours committed, that's the whole budget. Last Slice takes every ask that arrives,
scores it against that budget and against what the person has already taken from
you, drafts the reply it would send, and holds it until a human says yes or no.
Every decision lands on a public ledger as a pseudonym, a verdict, a score, and
one sentence of reasoning. No names, no addresses, no message text.

Built for [Fly.io Hacksgiving](https://fly.io/hacksgiving/).

## The loop

1. **A door opens.** An ask arrives by email webhook, a Slack event, a GitHub
   issue comment, the desk's own form, or a text message on the operator's Mac.
   Five doors, one record.
2. **The agent scores it.** Relationship, history with you, upside, and this
   week's remaining capacity, weighted and then shrunk by scarcity.
3. **It drafts the reply.** Template voice by default: short, warm, unambiguous.
   An OpenRouter model can sharpen the wording when a key is wired.
4. **It holds, or acts.** Anything pre-approved for its category can be granted
   without a human. Everything else waits on the desk.
5. **The ledger publishes.** Clicking grant or refuse writes one anonymous row,
   visible to anyone, in real time.

The person on the other side never sees the score. The ledger never sees the
person. That asymmetry is the product.

## Scoring, in full

```
score = 100 × (0.35·relationship + 0.25·history + 0.20·upside + 0.20·capacity)
```

- **Relationship** comes from what you told the agent someone is: co-founder,
  family, investor, colleague, recruiter, stranger. You can change it from the
  desk and every held ask from that person is re-scored immediately.
- **History** is their record with you, shrunk toward neutral (`PRIOR_WEIGHT`)
  so one grant or one refusal never reads as a pattern.
- **Upside** is what the category is worth: an intro or money outrank a review.
- **Capacity** is what is left this week: slices remaining and hours already
  committed.

`≥ 65` is a grant, `≤ 35` is a refuse, and the ground in between is the honest
answer: borderline, which is what a human is for. Every number is deterministic
and reproducible, so the agent can always say which factor decided the case.

## Memory

When a new sender's ask reads like something from someone already in the book,
the reason line says so. That matching uses Pinecone's own embedding model
(`llama-text-embed-v2`) through integrated inference: this process writes text,
never vectors, so no embedding model ships with it. Without a Pinecone key the
same check runs on local hashing similarity over the SQLite file, and one line in
the log says it fell back. Nothing about the decision depends on it.

## Voice and judgement

Replies come from templates in `app/voice.py`: two packs, plain and a
Thanksgiving dinner-table pack you can switch on from the desk settings. The
templates are the tested, guaranteed path, and they are what a judge sees unless
a key is deliberately wired.

With a key, `app/llm.py` adds two things and never becomes a dependency. It
speaks to any OpenAI-compatible gateway (`LLMAPI_BASE_URL`, default
`https://api.llmapi.ai/v1`) on two tiers:

- **main** (`LAST_SLICE_MODEL`) rewrites a drafted reply. The rewrite is kept
  only if it comes back the right length and the same decision; otherwise the
  template stands.
- **cheap** (`LAST_SLICE_CHEAP_MODEL`) reads each incoming ask once and reports
  its category, stakes, and how much the asker actually stands to gain. That
  reading replaces the keyword heuristics, and the score records
  `upside_source: llm` so a decision can always be traced to its source.

The gateway has two modes. With `LLMAPI_API_KEY` set it sends
`Authorization: Bearer …` to any OpenAI-compatible base. Pointed at a Sprites
Custom API connector (`LLMAPI_BASE_URL` containing `/v1/gateway/`) it is wired
with **no key on the Sprite at all** and sends no credential, because the Sprite
identifies itself to the gateway. Startup logs one line naming the mode, and
`/healthz` reports it as `llm`, so a deploy can prove which door is open without
reading logs.

Every call has an eight-second timeout, exactly one retry, and silence on
failure: the log says one line and the deterministic path finishes the job.

## Run it locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python scripts/seed.py
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

Then open `/` for the public ledger and `/desk` for the operator console. The
seed fills the database with a cast, eight weeks of history, and ten ledger rows
so the first screen is not empty.

The whole arc, on one terminal, against a running server:

```bash
BASE_URL=http://127.0.0.1:8080 ./scripts/demo.sh
```

That files three asks (a co-founder who has taken the last slice three times this
month, a teammate, a recruiter), decides two of them, and prints the two new
ledger rows as a stranger would see them.

Tests:

```bash
.venv/bin/pytest -q
```

## Deploy to a Sprite

One command, idempotent, safe to run twice:

```bash
SPRITES_TOKEN="<org>/<id>/<token>" ./deploy/sprite.sh
```

It uploads the app, installs dependencies, writes the Sprite's environment file
with mode `0600`, seeds the demo data only on the first run, registers a
`sprite-env` service so the process survives the Sprite sleeping, makes the URL
public, and polls `/healthz` until it answers. Re-running it redeploys and
restarts the service without touching the database.

`./deploy/sprite.sh --dry-run` prints every command it would send, and
`--reseed` resets the demo data on purpose.

Optional variables, all forwarded when present in your shell:
`LLMAPI_BASE_URL`, `LLMAPI_API_KEY` (or `LLM_API_KEY`), `LAST_SLICE_MODEL`,
`LAST_SLICE_CHEAP_MODEL`, `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`,
`PINECONE_API_KEY`, `PINECONE_HOST`, `LAST_SLICE_TOKEN`, `LAST_SLICE_SIGNOFF`,
`SPRITE_CONNECTORS`.

`.env.example` lists every variable with empty values. No key is required for
Last Slice to work; each one only adds a door.

## The iMessage door

An ask that arrives by text is the real thing: no form, no paste, no typed name.
`tools/imessage_bridge.py` watches the Mac's Messages database and files each
message from someone else through the same intake the desk form uses, so the
agent scores it exactly as it scores an email. `deploy/imessage.sh` is the
launcher; it lives on the Mac, not on the Sprite, because that is where the
messages are.

The bridge only reads. `chat.db` is opened with `mode=ro&immutable=1`, so nothing
is written back and no copy is taken. Nothing logs a message body at any level:
the log line carries the sender, the body's length, and the claim id. The body
travels exactly one place, as the `text` field of the POST to Last Slice. The
public ledger still anonymises the sender, because the ledger pseudonymises every
claimant whatever door they came through — that contract is unchanged by this.

**Full Disk Access is the only setup step.** macOS protects
`~/Library/Messages/chat.db`, so the program that runs the bridge must be granted
access: **System Settings → Privacy & Security → Full Disk Access → `+`**, add
`/usr/bin/python3` (or whichever `python3` the launcher picks, or the terminal app
you start it from), then quit and reopen that terminal. Without it the bridge
prints `operation not permitted` for `chat.db` and exits having touched nothing.

Rehearse with `--dry-run`, which prints what it would post and posts nothing:

```bash
./deploy/imessage.sh --dry-run
```

Then, against the live app, the one line:

```bash
LAST_SLICE_URL=https://last-slice-app-bnchn.sprites.app ./deploy/imessage.sh --watch
```

`--once` files whatever is waiting and exits; `--watch` polls every five seconds
(`--interval 10` to change that). `LAST_SLICE_TOKEN` is sent as
`X-Last-Slice-Token` when the app requires it, and `IMESSAGE_DB` /
`IMESSAGE_STATE` override the database and watermark paths for a rehearsal
against a synthetic database.

On its first run the bridge sets the watermark to the newest message already in
the database, so installing it does not file months of history; after that it
posts only what is newer, and a message that fails to deliver stays unfiled and
is retried on the next poll rather than silently skipped. Text is read from
`message.text` on older macOS and from `message.attributedBody`, the typedstream
blob modern macOS writes instead, on current macOS. Sender names come from
`~/Library/Application Support/AddressBook` when that is readable and fall back
to the raw phone number or email when it is not.

### The same door from a phone, with no Mac

An iPhone Shortcut can POST to `/api/intake/manual` directly, which is the path to
show when the Mac is shut or when the ask arrives on a phone:

1. Shortcuts → **+** → add **Ask for Input** (question: "Who is asking?"), then
   **Get Contents of URL** pointing at
   `https://last-slice-app-bnchn.sprites.app/api/intake/manual`, method `POST`,
   header `content-type: application/json`, request body `JSON` with three fields:
   `name` = the *Provided Input* from Ask for Input, `text` = *Shortcut Input*,
   `relationship` = an empty text.
2. In the shortcut's settings turn on **Show in Share Sheet** and accept text.
3. In Messages, share the ask → Last Slice. It lands on the desk scored like any
   other claim; the desk marks it `via manual` rather than `via imessage`, which
   is the honest difference between the two doors.

If the app runs with `LAST_SLICE_TOKEN` set, add an `X-Last-Slice-Token` header to
the same request in step 1.

## Endpoints

| Route | What it does |
| --- | --- |
| `GET /` | The public ledger. Polls `/ledger.json` every three seconds. |
| `GET /ledger.json` | Every published row: pseudonym, verdict, score, reason. |
| `GET /desk` | The operator console: the queue, the drafting, the week's budget. |
| `POST /desk/decide/{id}` | `send`, `grant`, or `refuse`. One decision per claim. |
| `POST /desk/relationship/{id}` | Tell the agent who someone is and re-score their held asks. |
| `POST /desk/add` | File an ask by hand. |
| `POST /desk/settings` | Slices, hours, pre-approved categories, voice pack. |
| `POST /api/intake/email` | An AgentMail `message.received` webhook, or a plain `{from,name,subject,text}` post. |
| `POST /api/intake/slack` | A Slack `event_callback` carrying a message. |
| `POST /api/intake/github` | A GitHub issue comment. |
| `POST /api/intake/manual` | `{name, text, relationship?}` for scripts and the demo. |
| `GET /healthz` | Counts, the week's budget, and which doors are wired. |

Intake routes require `X-Last-Slice-Token` when `LAST_SLICE_TOKEN` is set. `/` and
`/desk` stay reachable, which is what makes the ledger public.

## The anonymity contract

The ledger carries a stable pseudonym (`THE CO-FOUNDER (01)`), the verdict, the
score, and one generated sentence. It carries no names, no email addresses, no
handles, no message bodies, and no ask summaries. Tests assert this over the
whole surface, and the pseudonym is derived from the claimant's id, so it never
changes even when their relationship does.

## What is verified, and what is not

Verified on this machine, with the command in the repository history:

- `pytest -q` passes — 110 tests over schema, scoring, identity, intake, voice,
  ledger anonymity, the desk's decisions, and the connector, memory, and model
  layers against mocked transports.
- `./scripts/seed.py` and `BASE_URL=… ./scripts/demo.sh` run clean end to end
  against a live uvicorn on the same code.
- `./deploy/sprite.sh --dry-run` prints the exact commands, and the deploy path
  was rehearsed against local shims for the `sprite` and `sprite-env` CLIs,
  including a second run that skips the seed and restarts the service.
- The app boots from a fresh `data/` with no keys at all.
- The iMessage bridge was run end to end against a synthetic `chat.db`: a
  `--dry-run` printed the two inbound messages and skipped the one sent by the
  account owner, then a real `--once` filed them to a live uvicorn
  (`claim=16`, `claim=17`, both `held`), and `--watch --interval 2` picked up a
  message inserted while it ran (`claim=18`). `via imessage` appears on the desk
  and neither body appears anywhere in `/ledger.json`.

Not verified here: a real deploy to a Sprite (that needs a `SPRITES_TOKEN`, and
its health poll is the only honest proof), live calls to the model gateway
and Pinecone (no keys in this environment; their request shapes are pinned by
tests, and the fallback path is the one exercised end to end), and the iMessage
bridge against a real Messages database — that needs Full Disk Access on the Mac
he is demoing from, which this machine cannot be granted. Both the plain `text`
column and the typedstream `attributedBody` fallback are covered by the fixture,
but the only proof of the real database is Tobi running `./deploy/imessage.sh
--dry-run` once.

OpenRouter is wired but not the live path for this entry: that account returns
`402 insufficient credits`, so every reply it would have rewritten comes from the
template, which is the path the tests cover anyway.

## Doors that need more than a key

Email replies need an AgentMail connection whose key can create and read an
inbox (`inbox_create`, `inbox_read`), or a Resend connection. Without either the
reply is still drafted, the decision still stands, and the claim is marked
`held` so nobody believes a message went out.
