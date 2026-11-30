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
   issue comment, an iMessage through Inkbox, mail through that same Inkbox
   mailbox, or the desk's own form. Six doors, one record.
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
| `POST /api/webhooks/inkbox` | An Inkbox `imessage.received` or `message.received` webhook. A replay of the same envelope is a 200 no-op. |
| `GET /healthz` | Counts, the week's budget, and which doors are wired. |

Intake routes require `X-Last-Slice-Token` when `LAST_SLICE_TOKEN` is set. `/` and
`/desk` stay reachable, which is what makes the ledger public. The Inkbox webhook
is the one exception: a provider callback cannot carry that header, so its only
guard is the envelope id, which makes a replay free and a forger cheap.

## The anonymity contract

The ledger carries a stable pseudonym (`THE CO-FOUNDER (01)`), the verdict, the
score, and one generated sentence. It carries no names, no email addresses, no
handles, no message bodies, and no ask summaries. Tests assert this over the
whole surface, and the pseudonym is derived from the claimant's id, so it never
changes even when their relationship does.

## What is verified, and what is not

Verified on this machine, with the command in the repository history:

- `pytest -q` passes — 248 tests over schema, scoring, identity, intake, voice,
  ledger anonymity, the desk's decisions, the iMessage and email doors, the
  read-only inbox, the chat/ask classifier, and the connector, memory, and model
  layers against mocked transports. `tests/test_deploy.py` reads `deploy/sprite.sh`
  and fails if any variable the reader reads is missing from its forwarding
  allowlist, because that allowlist is the only source of the Sprite's `.env`.
- `./scripts/seed.py` and `BASE_URL=… ./scripts/demo.sh` run clean end to end
  against a live uvicorn on the same code.
- `./deploy/sprite.sh --dry-run` prints the exact commands, and the deploy path
  was rehearsed against local shims for the `sprite` and `sprite-env` CLIs,
  including a second run that skips the seed and restarts the service.
- The app boots from a fresh `data/` with no keys at all.

Not verified here: a real deploy to a Sprite (that needs a `SPRITES_TOKEN`, and
its health poll is the only honest proof), and live calls to the model gateway and
Pinecone (no keys in this environment; their request shapes are pinned by tests,
and the fallback path is the one exercised end to end).

The inbox reader, though, has now been run against the real account once, with this
code, from a machine that holds the real credentials: ten messages read, three filed
as asks, seven recorded and dropped, and a replay of the same ten skipped all ten. So
the field names, the unwrapping, the dedupe, and the machine-sender rule are pinned
by a live call and not only by fixtures. Two honest caveats: those three filed claims
were scored by the heuristic, because the model key on that machine is out of credit —
none of those scores is model output — and the size of the real bodies (one ran to
53k characters) is why the reader now keeps only `MAX_BODY` (4000) characters of a
message before anything downstream reads it.

OpenRouter is wired but not the live path for this entry: that account returns
`402 insufficient credits`, so every reply it would have rewritten comes from the
template, which is the path the tests cover anyway.

The inbox reader has not been run against a live Composio account: neither
`COMPOSIO_BASE_URL` nor `COMPOSIO_CONNECTED_ACCOUNT_ID` exists here, so its
request shapes, unwrapping, dedupe, redaction, and filing are pinned by three
recorded Gmail responses under `tests/fixtures/inbox/` instead. The one thing
that cannot be checked that way is whether the deployed gateway accepts the call
exactly as the fixtures assume.

## The iMessage door

A text lands as an ask and leaves as a text, with a human in between. Inkbox owns
the number and the Apple-side connection; this app only ever sees a JSON envelope
and a conversation id:

    POST {INKBOX_BASE_URL}/imessage/messages?agent_identity_id=<id>
    {"conversation_id": "conv_…", "text": "…"}

An `imessage.received` envelope becomes a claim with `source = "imessage"`, the
sender's number and conversation id stored on the claimant. Outbound echoes, our
own numbers, group messages with no attributable sender, and every other event
type are a 200 no-op. A stranger's first text gets a receipt instead of a drafted
reply — the ledger link and a line saying a human is reading — and an iMessage
claim is always held, even when its category is pre-approved, because the whole
point is that a person decides before the phone answers.

Replies go back through the same conversation. A failed send is recorded on the
claim (`reply_status`, `reply_error`, and the desk's `reply failed`), never raised
to the person clicking the button.

`INKBOX_BASE_URL` should point at the Sprites Custom API connector, in which case
no key exists anywhere in the deployment. A direct key is the alternative and is
the only case that reads `INKBOX_API_KEY`. `INKBOX_AGENT_ID` names the identity
that owns the number, `INKBOX_OWN_NUMBERS` lists any other number that is us, and
`LAST_SLICE_PUBLIC_URL` is the ledger a stranger is pointed at. All of them show
up under `imessage` on `/healthz`.

## The email door

The same Inkbox identity that owns the number owns a mailbox, so a mail and a text
are one account and one webhook URL. A `message.received` envelope becomes a claim
with `source = "email"`, and the agent answers from the address the ask was sent
to:

    POST {INKBOX_BASE_URL}/mail/mailboxes/{mailbox}/messages
    {"recipients": {"to": ["…"]}, "subject": "Re: …", "body_text": "…",
     "in_reply_to_message_id": "<CAF1x9r2@mail.example.com>"}

Two envelope fields do the threading: the RFC 5322 `message_id` is quoted back as
`in_reply_to_message_id`, so the reply lands inside the conversation instead of
arriving beside it, and `thread_id` is stored on the claim as `thread_ref`. A reply
in a thread that still has an open card is appended to that card rather than filed
as a second ask, and a reply after the decision is a new ask, because the first one
has already been answered. A subject that comes back as `RE: RE:` is matched on the
bare subject when the thread id changes.

Mail arrives with the whole previous conversation quoted underneath it, and scoring
that text reads the same sentence twice and calls it a new ask. Everything from the
first quote marker or signature delimiter down is cut before anything is scored;
`strip_quotes` is the whole of that rule, and it is why a one-line "Tuesday works"
scores as a tiny favour and not as Friday's urgent deadline. Outbound echoes, our
own address, and every event type that is not inbound mail are a 200 no-op, and the
envelope id makes a replay free.

`INKBOX_MAILBOX` names the address (`slice-ai@inkboxmail.com` by default), and it
shows up under `email` on `/healthz` beside `wired` and `chat_replies`.

## The read-only inbox

The owner's own mailbox is a door that can only read. `app/inbox.py` makes one
Gmail list call through the Composio gateway, files what reads like an ask through
the same intake path every other door uses, and never writes, sends, drafts,
labels, or archives anything: the mailbox belongs to the person whose slice is
being spent, so the tool that spends it may look but not touch.

Two variables wire it, both from the deploy:

    COMPOSIO_BASE_URL                 the gateway base, used exactly as given
    COMPOSIO_CONNECTED_ACCOUNT_ID     the connected account holding the Gmail grant

Composio names a mailbox by the pair (connected account, **user**), not by the
account alone: an execute call without a `user_id` is refused with `code 1811`.
So a third variable, `COMPOSIO_USER_ID`, rides in the body whenever it is set. It
is deliberately not part of what "wired" means — a missing user id is a failure the
panel reports, not a reader that quietly pretends to be switched off — and the
failure it produces names the variable:

    POST {COMPOSIO_BASE_URL}/tools/execute/GMAIL_FETCH_EMAILS
    {"connected_account_id": "…",
     "user_id": "…",
     "arguments": {"max_results": 20, "query": "in:inbox newer_than:7d", "verbose": true}}

A refused call is reported with the gateway's status, its numeric code, and its own
one-line reason ("the gateway refused (400, code 1811): User ID is required with
connected account… Set COMPOSIO_USER_ID beside the connected account."), in the log
and on the panel, because a bare "it did not answer" sends the next person reading
it to the wrong place.

The base is joined, not rebuilt: whether it already ends in a version suffix is the
deploy's business. The tool slug is discovered once from
`GET {base}/tools?tool_slugs=GMAIL_FETCH_EMAILS` and falls back to the known slug,
so a discovery failure costs nothing. `INBOX_QUERY` overrides the search,
`INBOX_POLL_SECONDS` sets the interval (300 by default, `0` switches the loop off
while leaving the panel wired), and `INBOX_OWN_ADDRESSES` lists any other address
that is us. Our own mail and anything labelled `SENT` or `DRAFT` is skipped. All six
of those variables are in `deploy/sprite.sh`'s forwarding allowlist, and a test keeps
them there: that list is the only thing that fills the Sprite's environment.

Mail from a machine — `no-reply`, `notifications@`, `mailer-daemon`, security
alerts — is counted and remembered but never filed: a notification is something the
owner reads and does not answer, so turning it into a claim would spend a slice on
nobody's ask.

Someone who appears only because their mail was read is never anybody's closest
memory. The neighbour line on a card names other people, and the agent line renders a
memory built by a door that could answer, so both are empty for an inbox claim, and a
claimant who exists only through the reader is skipped when other cards ask for their
nearest neighbours. A test made that concrete: before this rule, a sender the reader
had pulled showed up on another claimant's card as the closest memory, at 0.08.

Messages are remembered by Gmail's own message id in `inbox_messages`, so a
restart, a second poll, or a second process can never file the same ask twice.
Every message read is stored once, `filed` or not, with the claim it produced and
its score. The poll runs inside the app's existing process, beside `lifespan`, on
a thread of its own, and a failed poll is one log line and the next interval.

An inbox claim has `source = "inbox"` and the handle `gmail:<address>`, which is
not a channel anything can send to: `_deliver` has no branch for it, so a decision
spends the slice and answers nobody, and a greeting is answered with nothing at
all. What the reader read is never written into the claimant's agent memory,
because that memory is rendered on cards a public page can reach.

The desk carries an inbox panel — how many were read, how many were asks, their
scores and hours, the time of the last look, and the last error — and not one word
of any message. Mail content renders on `/desk` only when the request presents
`LAST_SLICE_TOKEN`; with no token set there is nothing to prove against and every
inbox card stays redacted. `/healthz` reports the reader under `inbox`: whether it
is wired, its tool, its interval, and its last poll.

## Not every message is an ask

"Hoping the week is going well" is not a decision, and holding it for a human costs
a slice of attention for nothing. A message is classified before it is scored, and
only a `chat` one is answered immediately, in the thread it came from, without a
desk click. The rules run cheapest first and every one of them leans towards `ask`:

- the `chat_replies` setting is on (the desk has a checkbox for it),
- the text is under 60 words and carries no marker that asks for something to be
  done (`can you`, `please`, `deadline`, and the rest of `actions.ACTION_MARKERS`);
  the softer ones — a bare `?`, `hours`, `budget` — only count once no topic rule
  has claimed the message,
- the keyword scorer filed it as no more than a favour,
- the message asks about the agent itself, the ledger, the budget, or the queue
  (`CHAT_TOPICS`), matched anywhere in the text rather than at the first word,
  and is answered from live state,
- a greeting pattern matches, or the cheap-tier model says so.

Anything else, including a silent model, is an ask and waits for a person. A chat
claim is stored with status `chatted` and a line of conversation, but it never
reaches `_finish` and never publishes a ledger row: nothing was granted, refused,
or spent, so a public row would be a fiction. Its reply is written from the agent
that belongs to whoever wrote in (below), so the figures in it are that one
person's own record plus the week's budget, which is everybody's.

A chat that arrives inside a thread that already has an open card is appended to
that card and gets no conversational reply, because the human is about to answer
there anyway.

## One agent per number

Every number and address that writes in gets an agent of its own, not a turn on one
global voice. `app/agents.py` is the whole of it, and the table behind it is
`claimant_agents`, one row per claimant keyed by `claimant_id`: a `read` (the short
note the agent keeps about this person), when it last changed, and a `turns` count
that goes up every time the agent answers or a decision lands. The row is created on
first contact and is deleted with the claimant, so the memory cannot outlive the
person it describes.

`agents.view` assembles what that one agent knows, and it is careful about what it
does not know: this person's identity and their own notes and tags, their asks with
the verdict, score, and date on each, how many of theirs were granted or refused,
the run of recent decisions, what they already hold this week, the last few lines of
conversation, and the note the agent has written for itself. The only shared facts
are the week's slices left, the hours still open, and that the ledger is public with
the names off — those are true of everybody and so leak nothing. Another claimant's
name, handle, or count is reached for nowhere, which is why two people asking the
same question get two different sentences: one gets its own refusal quoted back and
the other gets its own, or, if neither has a history, "Nothing of yours on my ledger
yet."

`agents.figures` turns that view into the block the cheap tier reads and, from the
same block, the set of numbers the answer is allowed to contain, so a number cannot
appear in the prompt without also being legal in the reply. `voice.chat_answer` keeps
its guards: a written answer that is silent, too long, unfinished, or carrying a
number outside that set is thrown away and the template stands. The template is the
floor, and it answers in about a third of a millisecond because it reads the view and
writes a sentence.

The read grows from what happens. `agents.remember` is called after every answered
chat and after every decided ask, and it asks the cheap tier for a two-sentence note
in third person. That call is bounded — `READ_TIMEOUT` of six seconds, one attempt —
and it is a no-op when the model does not answer: the turn is still counted, the note
simply keeps its last value. A gateway that is slow or down costs the memory, never
a decision or a reply. `_tidy` keeps the note to one line and two sentences and
strips anything that looks like an email address or a phone number, so the note
cannot become a way to reach someone.

The desk shows the agent on the card that is waiting (`Ada's agent · 3 turns ·
<the note>`), `/healthz` reports how many claimants have an agent that has taken a
turn as `agents`, and nothing else about the pages changed.

## Doors that need more than a key

Email replies need an AgentMail connection whose key can create and read an
inbox (`inbox_create`, `inbox_read`), or a Resend connection. Without either the
reply is still drafted, the decision still stands, and the claim is marked
`held` so nobody believes a message went out.
