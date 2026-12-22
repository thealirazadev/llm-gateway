# Changelog

## Unreleased

- Fix: an empty assistant message in the history (`"content": ""`, which OpenAI accepts) is left
  out of an Anthropic request instead of sent. Anthropic refuses a request with an empty turn,
  so the same conversation that worked on OpenAI failed on an Anthropic route, or on failover to
  one, with `upstream_rejected`.
- Fix: `lgw usage --verify` compares a month's spend with the requests that reserved against
  that month's budget. It summed every request of the month, so a key whose budget was set
  partway through a month reported a MISMATCH and exit 1 for the requests made before.
- Fix: tool call arguments are redacted value by value inside their JSON. Redacting the raw
  text turned a bare number that passes the card check (a 13-digit millisecond timestamp does
  one time in ten) into an unquoted placeholder, so the arguments were no longer JSON: an
  Anthropic or Gemini route failed the request with a 500, and OpenAI got broken arguments.
  Such a number is now sent as its placeholder in a string.
- Perf: the semantic cache scan reads only the candidates' ids and vectors, and scores them off
  the database thread. Scoring the default 512 candidates takes tens of milliseconds, and on
  the single database thread it held up every other request's audit and budget writes.
- Fix (privacy): database errors no longer carry the values bound to the failed statement. They
  are logged as text, so a failed cache write (a locked database, say) wrote the cached answer
  into the log, which the logging rules forbid.
- Fix: settings that cannot work are refused at startup: a timeout, output cap, reservation TTL
  or body limit of 0 or less, a non-finite timeout, a negative cache size, and a similarity
  threshold outside (0, 1]. A threshold of 0 or below served cached answers to unrelated
  questions, and a zero timeout failed every upstream call, with nothing logged at startup.
- Fix: a prompt Gemini blocks while streaming (a 200 chunk with `promptFeedback` and usage but
  no candidates) fails over, as the same request unstreamed already did. The opening role delta
  was sent for it, which committed the stream to Gemini and ended it with an error. A route is
  now committed by the first event the client would see, not by usage reported ahead of it.
- Fix: a 200 response with a null where an object belongs (`"message": null` in a choice, say)
  is a malformed response that fails over. It raised an unhandled error: the client got a 500
  and the request row stayed `in_flight` until the sweeper closed it.
- Fix: a stream that an upstream accepted with 200 and then failed before its first event (an
  Anthropic `overloaded_error` event, an OpenAI error payload, an empty body, a read timeout or
  a dropped connection) now fails over to the next route. The gateway waits for that first event
  before it relays anything. Before, the client got an SSE error with no failover, and the
  request was billed an estimated prompt the provider never charged.
- Fix (security): PII redaction scanned for an email address from every position of a long run
  of letters, digits or dots, which is quadratic. A single authenticated request with one
  256 KB string held the event loop, and so every other request, for minutes. A match now
  starts only at the start of a run of address characters, so an address glued to the end of
  another one with no separator is no longer picked out of it; every other address is redacted
  as before.

- Fix: an Anthropic reply with no content blocks (an empty `end_turn`, which Anthropic documents
  as a normal outcome) is returned as an empty answer and costed. It was treated as a malformed
  response, so the request failed over and a second provider was paid while the first call's
  cost was never recorded. Streams already handled it this way.
- Fix: Anthropic's `model_context_window_exceeded` stop maps to `length`, and Gemini's
  `BLOCKLIST`, `SPII` and `IMAGE_SAFETY` blocks map to `content_filter`. They came back as a
  null finish reason, or as `stop` when streamed, so a filtered or truncated answer looked
  complete.

- Fix: budget holds are rounded up to whole micro-dollars. A finer hold was added to a key's
  `reserved_usd` in full but released as its rounded stored amount, so almost every request left
  up to $0.0000005 reserved for the rest of the month. Migration 0005 recomputes `reserved_usd`
  from the holds still open.
- `cache_control` (Anthropic's prompt-cache breakpoint, `{"type": "ephemeral"}` with an optional
  `ttl` of `5m` or `1h`) is accepted on a message or a tool and passed to Anthropic on that
  message or tool, so Anthropic routes can cache long system prompts, documents and tool lists.
  OpenAI and Gemini never receive it. It was rejected as an unknown field. Requests without it
  are sent to every provider exactly as before.
- Anthropic prompt cache: cache reads and writes are now counted. Anthropic's `input_tokens`
  leaves both out, so they were never billed or reported; `prompt_tokens` now includes them (as
  it does for OpenAI and Gemini), reads are recorded as `cached_prompt_tokens` and costed at the
  cached rate, and writes are recorded as `cache_write_prompt_tokens` (migration 0004) and costed
  at a new optional write rate, `lgw prices add ... --cache-write USD_PER_MTOK`. Prices without
  it charge writes at the input rate. Responses report writes as
  `usage.prompt_tokens_details.cache_write_tokens`, omitted when zero. `lgw prices list` gains a
  `WRITE_PER_MTOK` column, appended last. The budget hold prices the prompt at the write rate
  when that is higher than the input rate.
- `max_completion_tokens`, the output cap's name in current OpenAI SDKs, is accepted as
  `max_tokens`. It was rejected as an unknown field, so clients that send it for newer models
  could not use the gateway. Sending both with different values is a 400 `invalid_request`.
- A `developer` message, OpenAI's newer name for system instructions, is accepted and treated as
  a `system` message on every provider (Anthropic's and Gemini's system field included).
- Fix: a provider 404 (the route's provider model is retired, misspelled or not enabled) now fails
  over to the next route and is logged as `upstream.model_not_found`. It was returned to the
  caller as their own 400 `upstream_rejected`, naming the operator's provider model, and healthy
  backup routes were never tried.
- Cached prompt tokens: OpenAI's and Gemini's automatic prompt-cache hits are recorded on each
  request (`cached_prompt_tokens`, migration 0003) and costed at an optional cached rate,
  `lgw prices add ... --cached-input USD_PER_MTOK`. Prices without it charge them in full. Responses
  report them as `usage.prompt_tokens_details.cached_tokens`, the field OpenAI SDKs already read.
- Fix: Gemini 3 tool calling. Gemini signs the first function call of each turn and rejects a
  history without that signature, so the second step of any agent loop on Gemini 3 failed with
  a 400. Calls now carry the signature in `extra_content.google.thought_signature` (Google's
  OpenAI-compatible field), it is sent back on the part it came from, and an unsigned first call
  (for example after failover from another provider) gets Google's skip value. OpenAI requests
  never include the field.
- Fix: a semantic cache hit now requires the same sampling parameters (`max_tokens`, `stop`,
  `temperature`, `top_p`) and system messages as the cached entry. Previously any paraphrase
  above the similarity threshold matched, so an answer truncated by a small `max_tokens`, or
  written under a different system instruction, could be served. Migration `0002` adds
  `cache_entries.context_hash`; entries cached before it still serve exact matches only.
- Fix: Gemini's 400 `INVALID_ARGUMENT` with reason `API_KEY_INVALID` (how it reports a bad or
  expired API key) is now treated as a rejected provider credential, like a 401/403: the attempt
  fails over and the message never reaches the caller. Previously a bad Gemini key surfaced to
  callers as their own 400 `upstream_rejected` and stopped failover to healthy routes.
- Docs: design decisions and their reasons collected in `docs/decisions.md`; internal planning
  documents removed.
- Fix: OpenAI calls now always carry an output cap (`max_completion_tokens`, the client's
  `max_tokens` or `LGW_DEFAULT_MAX_OUTPUT_TOKENS`). Previously a request without `max_tokens` was
  sent uncapped while its budget hold assumed the default cap, so one long completion could
  overshoot the reservation by an order of magnitude. Reasoning models that reject the legacy
  `max_tokens` field now accept the client's limit too.
- Fix: a request swept for outliving its reservation TTL now still commits its actual cost to the
  budget and records it on the request row when it completes, as the architecture doc describes.
- Fix: Gemini thinking tokens (`thoughtsTokenCount`) are now counted as completion tokens, streamed
  or not. Thinking models bill them at the output rate, so requests to them were under-costed,
  often by most of their price. Thought-summary parts are dropped from the answer text.

## 0.2.0 - 2026-11-09

- PII redaction: emails, phone numbers, and Luhn-valid card numbers become placeholders before a
  prompt leaves the gateway, and are restored in responses and streams.
- Opt-in response cache: exact match plus embedding similarity (OpenAI or Gemini embeddings),
  scoped per key and model, streamed hit replay, TTL and per-key cap eviction.
- A provider 401/403 fails over and is never relayed, so callers never see the operator's key.
- Docker image with a health check; CI on Python 3.12 and 3.13 plus an image smoke test.
- Coverage gate at 90 percent; tests for the admin CLI, startup validation, and the sweeper.

## 0.1.0

Initial release: OpenAI-compatible chat completions in front of OpenAI, Anthropic, and Gemini,
streaming with exact accounting, virtual keys, race-safe budgets, priority failover, versioned
prices, and the `lgw` admin CLI.
