# Design decisions

## 1. Plain httpx, no provider SDKs

Upstream calls are plain httpx requests against each provider's documented wire format. The
`openai`, `anthropic`, and `google-genai` packages are not dependencies. Translation between the
OpenAI shape and each native API is explicit code in `app/providers/`, which keeps it testable
with `httpx.MockTransport` fixtures of recorded wire shapes and keeps every provider-specific
branch inside its adapter. The rest of the codebase speaks canonical OpenAI shapes only.

## 2. Adapters emit stream events, one serializer owns the chunk format

Each adapter translates its provider's stream into a small `StreamEvent` (role, content,
finish reason, token counts), and `services/streaming.py` renders the OpenAI chunk frame. The
chunk envelope varies only by request id, model, and created timestamp, none of which depend on
the provider, so building it in three adapters would have triplicated the framing rules fixed in
`docs/api-contracts.md`. `schemas.chunk_json` is the single place that knows the wire shape.

## 3. The failover boundary is the first byte sent to the client

Before any byte reaches the client, every failover trigger (timeout, connection failure, 5xx,
429) is safe for the client: the failed attempt produced no visible output. It is not always free:
a read timeout or a malformed 200 can come after the provider did, and billed, the work, and the
gateway cannot see that cost. After the
first byte, switching providers would emit duplicated or inconsistent content and could bill two
providers for one request. So a mid-stream failure ends the stream with an SSE error event and
commits cost for the tokens actually consumed. The streaming attempt row is written once, at
stream end, with the outcome the stream reached. Cost always derives from exactly one attempt,
so the gateway never records two providers' costs for one request.

## 4. Provider credential errors fail over and are never relayed

A provider 401 or 403 fails over to the next route instead of being returned to the caller. A
smoke run against the real OpenAI API with a bad key showed why: the caller got a 400 that
blamed them and quoted a masked fragment of the operator's provider key. A rejected credential is
the operator's problem, nothing was billed, so failover is safe. The event is logged as
`upstream.credentials_rejected`, and if every route is exhausted the caller gets the generic 502.

A provider 404 is handled the same way. The gateway calls a fixed endpoint per provider, so a 404
means the route's `provider_model` does not exist there: retired, misspelled, or not enabled for
the account. That is route configuration, not the caller's request, and returning it as a 400
would both blame the caller and stop failover to a route that works. It is logged as
`upstream.model_not_found`.

## 5. Budgets use reservations, not check-then-write

Check-then-write has an unavoidable race window under concurrency. Instead, an estimate is held
against the key's monthly period by one conditional UPDATE, the actual cost is committed on
success, and the hold is released on failure. SQLite has no `SELECT ... FOR UPDATE`, but its
single-writer model makes the conditional UPDATE atomic, which is a real benefit of choosing
SQLite here. Stale holds are swept after a TTL by a task scheduled in the app lifespan. Commit,
release, and sweep all guard on `state = 'held'`, and the sweep's update of the request row
guards on `in_flight`, so exactly one transition wins. Two bugs were found while wiring this into
the request path: SQLAlchemy's generic `insert` has no `on_conflict_do_nothing`, so the period
upsert needs the SQLite dialect insert, and the estimate multiplied a float by a `Decimal`. A
test fires 10 concurrent requests at a budget that affords fewer and asserts the cap holds.

A third bug was found in review: a request that outlived `LGW_RESERVATION_TTL_SECONDS` was swept
while it ran, and its later success then found no `held` reservation and no `in_flight` row, so the
cost it incurred upstream was never added to `spent_usd` or to the request row. The late commit now
moves the swept reservation from `released` to `committed` once, adds the actual cost to
`spent_usd` without touching `reserved_usd` (the sweep already refunded the hold), and writes the
outcome over the `failed(swept)` row, which keeps `spent_usd == SUM(requests.cost_usd)`.

Money columns are `numeric(12,6)`, which SQLite stores as 8-byte floats; SQLAlchemy reads them
back as `Decimal` rounded to 6 places. Every amount written is a whole number of micro-dollars:
costs are rounded when computed, and holds are rounded up when reserved (an unrounded hold was
added to `reserved_usd` in full but taken off as its rounded stored amount, which left a
remainder of up to $0.0000005 per request; migration 0005 recomputes `reserved_usd` from the
held reservations once). What remains is float error in the running `spent_usd + cost` sums,
measured at $0.000000004 after 2,000,000 requests, far below the 6th decimal that budgets,
`usage --verify` and reports work at. Moving to integer micro-dollar columns was considered and
not done: it would change the stored value of every money column by a factor of 1,000,000 under
the same column names, so any dashboard or script reading the database directly would silently
report wrong amounts, for no gain at the volumes a single SQLite file serves.

## 6. Over budget is 429 `insufficient_quota`

A rejected reservation returns 429 with `error.type: "insufficient_quota"` rather than 402.
OpenAI signals an exhausted account the same way, so existing SDKs classify it as a
non-retryable quota error instead of retry-looping against a hard cap, which a 402 or a plain
rate-limit 429 would invite.

## 7. Provider-reported token counts, not a local tokenizer

Token counts always come from the provider, including in streams: OpenAI's `include_usage`,
Anthropic's `message_start` and `message_delta`, Gemini's `usageMetadata`. tiktoken only matches
OpenAI models, so local counting would be wrong for two of three providers and add a dependency.
Where no provider count exists, a conservative local estimate stands in: it sizes the budget
hold before the call, and bills a stream that dies before usage arrives, with the row flagged
`tokens_estimated` so reports stay honest. It errs high on purpose, because an undercount lets a
key spend past its limit. A flat `chars/4` ratio undercounted code by about 2x and CJK or Indic
text by 4x or more, so the estimate counts ASCII the way BPE pre-tokenizers split it (a
punctuation mark or a digit is a token, a word is a third of its letters) and every non-ASCII
byte as a token, capped at the UTF-8 byte length that no supported tokenizer exceeds, plus 4
tokens of chat framing per message. The gateway always sends
`stream_options.include_usage` to OpenAI, but forwards the usage chunk to the client only when
the client asked for it: accounting must not depend on a client flag, and the client contract
must not change because of an internal need.

## 8. Streams are finalized in a background task

When a client disconnects, Starlette cancels the sending task and leaves the relay generator
suspended at a `yield`; it is only closed later by garbage collection. Finalizing in the
generator's `finally` would commit cost late or not at all. The response's `BackgroundTask` is
the one point every ending passes through, and it runs after cancellation is absorbed, so it can
still close the upstream. A live test showed the row marked `cut_off` two seconds in while the
mock upstream still had frames queued. A related bug: Starlette runs the background task only if
the body iterator ends without raising, and the relay caught only provider and httpx errors. A
malformed usage chunk (token counts of `null`) raised `TypeError`, so the row stayed `in_flight`,
no attempt was written, and generated tokens were never billed. The relay now catches
`Exception` last and records `bad_response`; disconnects raise `BaseException` subclasses and
still reach the `cut_off` path. Because the request-id context variable is reset before the body
streams, streaming log lines carry the request id explicitly.

## 9. Provider stream quirks

Anthropic's `message_start` carries the final input token count but only the output tokens
emitted so far, which is 1. Reporting both meant a stream cut off before `message_delta` was
billed for one output token and flagged as exact. Only the input count is taken from
`message_start` now, so the estimate applies and is flagged. Gemini's `usageMetadata` can arrive
before any output, and an absent `candidatesTokenCount` was read as zero, billing the output as
free; counts are now used only when the chunk carries them. Unknown stop reasons map to `null`
on a non-streaming response but to `"stop"` inside a stream, because a stream without a
terminating chunk hangs SDK parsers, which is worse than an imprecise reason.

## 10. Synchronous SQLAlchemy with short-lived sessions

Database access is synchronous SQLAlchemy. Sessions are scoped per operation and never held
across an upstream call or a stream. Async code never runs them itself: it awaits `run_db`
(`app/db.py`), which hands the unit of work to one dedicated worker thread. A local SQLite call is
usually fast, but a commit waits on fsync, a semantic cache lookup scores embeddings in Python,
and a writer can wait up to `busy_timeout` (5 s) for the lock while the admin CLI or another
process writes. Run on the event loop, any of those froze every request and open stream in the
process. A single worker matches SQLite's single writer: units of work run in arrival order with
no lock contention, so concurrent reservations stay as strictly ordered as they were on the loop,
without the busy handler's sleep-and-retry latency that a wider pool runs into. Each admission
(route lookup, audit row, budget hold) and each settlement is one unit of work, so a request
cancelled while it waits cannot leave half of it behind. This avoids adding an async driver as a
dependency.

## 11. Redaction runs first, and the cache never holds PII

Emails, phone numbers, and Luhn-valid card numbers are replaced with placeholders before the
budget estimate, the cache lookup, or the upstream call. The placeholder map lives only in
request memory. Phone detection excludes date shapes, because a probe showed dates such as
2026-11-09 matching the phone pattern. The cache embeds and stores only redacted content, keeps
placeholders unrestored, and is scoped per key and model. A hit is discarded when the cached
answer references a placeholder absent from the current request's map, so one request's PII can
never be restored into another's response. The cost is a slightly lower hit rate on PII-heavy
prompts. In streams, a placeholder can be split across chunks, so a small tail buffer holds back
a possible partial placeholder, bounded by `MAX_PLACEHOLDER_CHARS`. When nothing was redacted
there is no buffering at all. The semantic layer is a pure-Python cosine scan over the newest
`LGW_CACHE_SCAN_LIMIT` entries rather than a vector index or numpy.

## 12. Append-only, versioned prices

Prices are append-only rows with an `effective_at` timestamp, and each request stores its cost
and the price row used, so a price change never rewrites history. If a successful call has no
price row, it is finalized `ok` with `cost_usd = 0` and a `prices.missing` error log rather than
failing a request the operator already paid for. Startup validation refuses to boot when a routed
model has no price row, which makes that branch unreachable in practice.

A price can carry a cached input rate. OpenAI and Gemini cache long prompt prefixes on their own
and bill the cached part at a fraction of the input rate, so an agent that resends the same
system prompt and tool list every turn would otherwise be costed several times over and hit its
budget early. Both report cached tokens inside the prompt total, so cost is
`(prompt - cached) * input + cached * cached_rate + completion * output`, and the cached count is
stored on the request. A price without the rate charges cached tokens in full, which can only
overstate.

Anthropic caches only a prefix the request marks, so a message or tool may carry Anthropic's
own `cache_control` object, the shape other OpenAI-compatible gateways accept. It is validated
(only `ephemeral`, with an optional `5m` or `1h` lifetime), placed on that message's last content
block or that tool for Anthropic, and dropped for OpenAI and Gemini, which cache without being
asked; a marked request therefore still fails over across providers. It is not part of the
gateway's own cache key, since it cannot change the answer.

Anthropic reports its prompt cache differently: `input_tokens` excludes the cached part, and
reads (`cache_read_input_tokens`) and writes (`cache_creation_input_tokens`) come beside it.
Writes cost more than plain input (1.25x for the 5-minute cache, 2x for the 1-hour one). The
gateway adds all three into `prompt_tokens`, so every provider reports prompt size the same way;
reads are stored as `cached_prompt_tokens` and writes as `cache_write_prompt_tokens`. A price can
carry a cache write rate; without one, writes cost the input rate. One write rate covers both
cache lifetimes, so a model used with the 1-hour cache should be priced at that rate. The budget
hold prices the prompt at the higher of the input and write rates, so a write can never push a
request past what it held.

## 13. Secrets, input, and logs

Virtual keys are stored only as a SHA-256 hash plus the last four characters; the CLI prints the
raw key once. Revocation is checked on every request. The request schema uses `extra="forbid"`
so unsupported OpenAI parameters fail with `unsupported_parameter` instead of being silently
dropped, and the body size limit is enforced before parsing. Outbound calls go only to the three
provider base URLs pinned in `app/config.py`, never to URLs taken from request content. Logs are
JSON lines with a request id and never contain prompt or response bodies, PII values,
placeholder maps, raw virtual keys, or provider keys.

## 14. Tool calling is translated, validated once, and never cached

Agents are the main reason teams put a gateway in front of several providers, so tool calls use
the OpenAI shape end to end and each adapter translates it: Anthropic `tool_use`/`tool_result`
blocks, Gemini `functionCall`/`functionResponse` parts. Tool arguments are parsed at the edge,
before any route is tried, because two providers need them as objects: a call only one route
could translate would make failover depend on which provider happened to answer. Both
providers want the results of parallel calls in one turn, so consecutive turns of one role are
merged. Gemini matches a result to its call by function name, which only the call carries, so
the adapter recovers it from the history by call id. Arguments are redacted and restored like
message text, per call when streamed. Agent turns bypass the response cache: the answer depends
on tool definitions and results, and replaying a stale tool call could repeat a side effect.

Gemini 3 signs the first function call of a turn and returns 400 if a later request drops the
signature. The gateway keeps no conversation state, so the signature travels with the call in
`extra_content.google.thought_signature`, the field Google's own OpenAI endpoint uses, which
clients already preserve. It goes back on the part it came from. A first call with no signature,
which is what a failover from OpenAI or Anthropic produces, gets Google's documented skip value,
so a conversation can move to Gemini mid-run. Storing signatures server-side by call id would
also work, but it would add a table and a lookup to every agent turn for state the client
already holds.
