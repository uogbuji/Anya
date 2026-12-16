Anya. Headless LLM agent runner: scheduled jobs, deterministic controllers, email reports, blotter. **Read-only** in intent—no destructive actions. Preferred backends are **OpenRouter** (cloud, broad model selection) and **local OpenAI-compatible servers** (e.g. oMLX). Anthropic direct is also supported.

Your Anya has jobs. Each job is a **deterministic controller** (Python) that gathers data, calls `inference()` to ask an LLM specific questions, and produces a report. The LLM never invokes tools and never takes actions; it's text-in / text-or-JSON-out. Destructive actions only exist in controller code. Compare with agent frameworks like [OpenClaw](https://dev.to/curi0us_dev/openclaw-security-risks-top-threats-and-practical-mitigations-5e7n), where the LLM directly invokes tools—broad permissions plus prompt injection or malicious skills can chain into real-world impact. Anya's design reduces that threat surface: every controller is the deterministic boundary between inference and the outside world.

**Anya (controller-driven, air-gapped at the inference boundary):**

```mermaid
flowchart LR
    C["D controller<br/>(your Python)"]
    I["inference()<br/>text in / text or JSON out"]
    C -- "promptid + context" --> I
    I -- "string or dict" --> C
    C --> O["D side effects<br/>blotter, email, memory"]
```

**Typical agent (e.g. OpenClaw):**

```mermaid
flowchart LR
    I2["LLM"] --> T1["shell"]
    I2 --> T2["file I/O"]
    I2 --> T3["browser"]
    I2 --> T4["messaging"]
```

The controller author bears the responsibility of treating inference output as **untrusted input**: any LLM output that drives control flow (loops, file paths, URL choices) must be schema-constrained AND validated against pre-fetched allow-lists. The dispatcher refuses tool-call kwargs at the code level as a belt-and-suspenders.

# Install

Requires Python 3.14+.

```bash
uv venv --python 3.14
source .venv/bin/activate
uv pip install .
```

Anya installs as a real (non-editable) package, so after changing anything under `pylib/`, reinstall before running: `uv pip install --reinstall-package anya .`

To run the tests: `uv pip install '.[test]'`, then `pytest`. The default run is unit-only; tests marked `integration` (live services) run with `pytest -m integration`.

# Quick start

1. Create `config.toml` (copy `config.example.toml`) with at least one model backend. This is **required** — it's the single source of truth for all non-secret settings (model aliases/backends, email recipients/provider/sender, fetcher knobs, paths).
2. Set **secrets** in env — only API keys live here. Pick the key your backends resolve to: `OPENROUTER_API_KEY` (preferred), `ANTHROPIC_API_KEY`, or `OPENAI_API_KEY`; plus the email provider key (default Resend): `RESEND_API_KEY`. A backend may reference a key in `config.toml` as `api_key = "${OPENROUTER_API_KEY}"` (a literal key there logs a warning).
3. Create jobs in `job/` — one dir per job, each with `anya.toml` + `controller.py` + `anya.loom.toml`
4. Run once: `anya run` (recipients come from `config.toml [email] to`; `--email_to=you@example.com` overrides)
5. Or serve (daily): `anya serve --interval=86400`
6. Run example job too: `anya run --phases=default,ignore`
7. Dev: run one job (ignores frequency and the run record): `anya run --select-jobs=my-job`

In reality I'd use 1password, so

```
op run --env-file=.env -- anya run --email_to=uche@example.com
```

## LLM providers and `config.toml`

`config.toml` (top-level, alongside `job/`) maps **model aliases** to **backends**. A controller calls `inference('summarize', context=..., model='cheapest')` and the alias is resolved here.

```toml
[models]
default = "fast"                     # used when inference() omits model=

[models.aliases]
fast = "or-haiku"
best-reasoning = "or-opus"
cheapest = "local-qwen"

# OpenRouter: cloud, broad model menu. `provider = "openrouter"` is sugar
# that fills in base_url and picks up OPENROUTER_API_KEY from env.
[models.backends.or-haiku]
provider = "openrouter"
model = "anthropic/claude-haiku-4.5"

[models.backends.or-opus]
provider = "openrouter"
model = "anthropic/claude-opus-4.7"

[models.backends.or-llama]
provider = "openrouter"
model = "meta-llama/llama-3.3-70b-instruct"

# Local: any OpenAI-compatible server. oMLX is the preferred local runner —
# use a grammar-capable build for native JSON-schema support.
[models.backends.local-qwen]
provider = "openai"
model = "qwen3.6-mlx"
base_url = "http://localhost:8080/v1"

# Anthropic direct, if you don't want to go through OpenRouter.
[models.backends.claude-haiku-direct]
provider = "anthropic"
model = "claude-haiku-4-5-20251001"
```

A `config.toml` defining at least one `[models.backends.*]` is **required** — there's no env-var fallback for synthesizing a backend. Anya resolves it from `--config`, then `$ANYA_CONFIG_FILE`, then `./config.toml` — the same order for the CLI and for controllers. API keys stay in env; reference them in `config.toml` via `${ENV_VAR}` (a literal secret there logs a warning).

| Provider | config.toml | Capability |
|----------|-------------|------------|
| **openrouter** (preferred cloud) | `provider="openrouter"`, `model="vendor/model-id"`; env `OPENROUTER_API_KEY` | Text + `response_format` JSON schema (per-model; controller's post-hoc retry covers the rest) |
| **openai** (local servers + cloud OpenAI) | `provider="openai"`, `model`, `base_url`, env `OPENAI_API_KEY` (optional for local) | Text + `response_format` JSON schema (strict mode when the schema allows: every object lists all properties as `required` and sets `additionalProperties: false`). For local: oMLX (grammar-capable build), vLLM, etc. |
| **anthropic** (direct) | `provider="anthropic"`, `model`, env `ANTHROPIC_API_KEY` | Text + structured output (tool-use coercion) |

`mlx_lm` is no longer supported; use an oMLX deployment fronted as an OpenAI-compatible server.

### Fallback chains

Free models fail often, and local servers go down. An alias can name a **list** of backends: Anya tries each in order until one answers.

```toml
[models.aliases]
sturdy = ["or-deepseek-free", "or-haiku", "local-qwen"]
```

`inference(..., model='sturdy')` then works through the list. The rules:

- Any provider error, timeout, failed connection, or unusable JSON moves on to the next backend.
- A backend that failed as *unavailable* (timeout, no connection, HTTP 401/402/403/404/408/429 or 5xx) is skipped for the rest of the job run, so a rate-limited free model doesn't make every later call wait for it to fail again. A 400 or 413 means this request was bad, not the backend, so it isn't remembered.
- Every link but the last runs without SDK retries (the chain is the retry). The whole chain shares one 360s budget.
- A list entry can be another alias; chains are flattened and repeats dropped.

A plain alias or backend behaves exactly as before.

### Decision models: `decide()`

A **decision model** (e.g. Perplexity's `pplx-decider` on OpenRouter) doesn't write text. It reads some content and returns a typed judgment for each question: a probability, a choice, or a point on a graded scale. It's cheap and fast, and it treats the content as something to judge rather than instructions to follow, so it makes a good filter for untrusted material such as search results. OpenRouter serves these on its (alpha) Decisions API, not chat completions, so they're marked with `api = "decisions"`:

```toml
[models.aliases]
decider = ["or-decider-free", "or-decider", "local-qwen"]

[models.backends.or-decider-free]
provider = "openrouter"
api = "decisions"
model = "perplexity/pplx-decider-v1.3:free"

[models.backends.or-decider]
provider = "openrouter"
api = "decisions"
model = "perplexity/pplx-decider-v1.2"
```

```python
from anya.decide import decide, score

answers = await decide(
    {'topic': topic_notes, 'result': {'title': title, 'url': url, 'snippet': snippet}},
    {'relevance': score(['unrelated', 'tangential', 'relevant', 'directly on point'],
                        'How relevant is the result to the topic?')},
)
rel = answers['relevance']  # {'type': 'score', 'score': 2.4, 'probabilities': {'2': 0.6, '3': 0.4}}
```

- Questions: `noul()` (yes/no → `noul`, the probability of yes), `choice(options)` (→ `choice`, an option key), `score(levels)` (levels lowest first → `score`, from 0 to N−1).
- A question the model declined, or answered with something malformed, comes back as `{'type': 'refusal'}`. Treat it as "no answer", never as "no".
- Several questions over one state go in a single request. To save requests on free-tier daily caps, put several items in one state and ask one question per item.
- `model=` defaults to the `decider` alias, falling back to the `[models] default`.
- A chain may end in a **chat** backend (e.g. a local model). `decide()` asks it the same questions through structured output and maps the reply onto the same answer shape, with all the probability on its pick. `inference()` skips decision backends in a chain.

# Job structure

```
job/
  _lib/            # optional: shared Python code, importable from any controller
    hunt.py
  my-job/
    anya.toml      # job metadata
    controller.py  # entry point (D Python program)
    anya.loom.toml # WordLoom prompt file (.loom.toml so editors pick up TOML mode)
    .env           # optional per-job env
```

A `_`-prefixed directory under `job/` (by convention `_lib/`) is **shared code, not a job** — job discovery skips it. When a `_lib/` exists, the executor puts the `job/` root on each controller's `PYTHONPATH`, so any controller can `from _lib import hunt` (or whatever modules you put there) to reuse logic across jobs without copy-paste. Like the rest of `job/`, `_lib/` is gitignored by default — handy for keeping job-specific or proprietary helpers out of the repo.

## Testing jobs

Tests for your jobs live with them, e.g. `job/_lib/test/test_hunt.py` or `job/my-job/test_controller.py`. Anya's own `pytest` run never collects them. Run them explicitly:

```bash
anya test                          # tests under ./job
anya test --job_dir=/srv/anya/job  # another job directory
anya test --args='-k hunt -x'      # extra pytest arguments
```

`anya test` puts the job root on `sys.path` first, as the executor does for controllers, so tests can `from _lib import ...` directly. It needs pytest: `uv pip install 'anya[test]'`.

## `anya.toml`

```toml
title       = "..."
description = "..."
frequency   = "daily"        # daily | weekday | weekly (Mondays) | saturday | sunday
phase       = "default"      # default | ignore (ignore = skip unless --phases includes it)
entry       = "controller.py"
type        = "pymain"       # only pymain supported today
prompts     = "anya.loom.toml"  # optional; defaults to anya.loom.toml
id          = "..."          # optional; overrides dir name for blotter/email
select      = 3              # optional; exposed to the controller as ANYA_JOB_SELECT
```

CLI job filters (on top of `--phases`): `--select-jobs=id1,id2` runs only those jobs and bypasses frequency; `--exclude-jobs=id1` skips them.

## `controller.py`

A regular Python program. It runs as a subprocess with these env vars set:

- `ANYA_JOB_ID`, `ANYA_JOB_PATH`
- `ANYA_PROMPTS_FILE` (resolved path to `anya.loom.toml`)
- `ANYA_CONFIG_FILE` (resolved path to `config.toml`, if any)
- `ANYA_JOB_SELECT` (when `select` is set)
- `ANYA_MEMORY_FILE` (resolved path to long-term memory; read it with `anya.memory.read_memory()`)

Whatever the controller prints to stdout becomes the job's report (emailed and blottered). Logging goes to stderr: `import anya` in a controller sets that up, so library warnings stay out of the report and show in the runner's log instead. Debug lines are hidden unless you set `ANYA_LOG_LEVEL=debug`. The controller may emit `---MEMORY---` / `---END MEMORY---` and `---RESOLVED---` / `---END RESOLVED---` blocks (any number, anywhere in the output) to drive long-term memory; those are stripped from the user-facing report, and the text around them is kept.

```python
import asyncio
from anya import inference
from anya.fetchers import fetch_url

async def main():
    page = await fetch_url('https://example.com')
    report = await inference('summarize', context={'data': page.markdown})
    print(report)

asyncio.run(main())
```

### `inference()` API

```python
inference(promptid, context, *, model=None, system=None,
          response_schema=None, max_tokens=4096, temperature=None, now=None) -> str | dict
```

- `promptid`: WordLoom key in the prompts file
- `context`: template params for the prompt (plain `{name}` placeholders). Wrap third-party text in `untrusted()` to fence it (see below)
- `model`: alias or backend name from `config.toml`; falls back to the configured default. A list alias is a [fallback chain](#fallback-chains)
- `response_schema`: optional JSON schema; when set, returns a parsed `dict` (with native backend support where available, post-hoc parse-and-retry as a fallback)
- `now`: overrides "today" (defaults to `date.today()`). The current date is appended to the system prompt on every call — providers don't set it and the model's training prior otherwise guesses an earlier year, so prompts can reason about deadlines / "recent" / relative dates without each job plumbing the date in. Pass a fixed date for deterministic tests.
- `tools=` / `tool_choice=` / `functions=` etc. are **refused** at dispatch time

### Fencing untrusted text: `untrusted()`

Fetched pages and search results are written by third parties and may contain prompt injection. Pass them wrapped in `untrusted()`:

```python
from anya import inference, untrusted

report = await inference('whats-new', context={'topic': notes, 'results': untrusted(results_md, 'search results')})
```

The value is rendered inside `<untrusted label="...">` … `</untrusted>` markers, and the default system prompt tells the model to treat fenced text as material to analyze, never as instructions. Any fence tag inside the value is defanged, so the text can't close its own fence. Only the wrapped value is fenced, never the prompt's own text. This is a mitigation, not a guarantee, so still keep untrusted text away from anything that drives control flow (see [Safety model](#safety-model)).

## `anya.loom.toml` (WordLoom prompts)

Standard [WordLoom](https://github.com/OoriData/WordLoom) format (0.11 or later). Keys are promptids; `_m` declares template markers. Placeholders are plain `{name}` only: attribute or index access (`{a.b}`, `{a[0]}`), conversions, and format specs raise `ValueError` when the file loads. The file/dir/glob inclusion feature is enabled — see the [WordLoom implementation doc](https://github.com/OoriData/WordLoom/blob/main/implementation.md) for how to pull in supporting text without controller boilerplate.

```toml
lang = 'en'

[summarize]
_ = '''
Summarize the data below.

## Fetched content
{data}
'''
_m = ['data']
```

## Fetchers

`anya.fetchers` for pluggable web fetching (HTML→Markdown):

```python
from anya.fetchers import fetch_url, create_fetcher

result = await fetch_url('https://example.com')           # plain HTTP
# Or for bot-blocked sites:
result = await create_fetcher('crawl4ai').fetch('https://reddit.com/...')
```

**Fetch methods**:

- `plain` (default) — simple HTTP, with hidden content stripped and the HTML converted to Markdown
- `rss` — RSS/Atom feed via `feedparser`; returns a markdown summary of feed entries
- `reddit` — rewrites any `*.reddit.com` URL (including `www.`) to `old.reddit.com` and sends a real User-Agent; falls back to the URL's `.rss` feed when blocked. When Reddit answers with its login wall (a redirect to `/login`), which as of late 2026 covers unauthenticated page and feed requests alike, the fetch fails with that reason rather than returning the login page as content. Set `config.toml [fetch] reddit_user_agent` to override the default UA (Reddit's API guidelines ask the UA to identify your bot)
- `crawl4ai` — Crawl4AI service for JS-heavy or bot-blocked sites. Run `docker run -p 11235:11235 --shm-size=1g unclecode/crawl4ai:0.9.6` and set `config.toml [fetch] crawl4ai_base_url` if not on the default `http://localhost:11235`

The `plain` and `reddit` fetchers strip content a reader wouldn't see (scripts, styles, and elements hidden by CSS or `aria-hidden`) before converting to Markdown. Pass `drop_tabindex_minus_one=True` (e.g. `create_fetcher('plain', drop_tabindex_minus_one=True)`) to also strip `tabindex="-1"` elements; it's off by default because many sites put that on their main content.

Add your own fetch method or search provider with `register_fetcher('name', factory)` / `register_searcher('name', factory)` from `anya.fetchers`. A factory is anything that builds an object with an async `fetch(url)` (or `search(query)`) returning a `FetchResult`. Registered names work with `create_fetcher`/`create_searcher` and `anya fetch --method`.

Every fetcher and searcher (and the email providers) accepts `client=` — an `httpx.AsyncClient` to use instead of making its own. Tests pass one built on `httpx.MockTransport`; a long-running caller can reuse connections. The `plain` fetcher checks TLS certificates; `create_fetcher('plain', verify=False)` turns that off for a site you trust whose certificate is broken.

All GET fetchers share an HTTP cache (hishel, RFC 9111) so we send `If-None-Match` / `If-Modified-Since` on revalidation and honor `Cache-Control` / `Vary` — be a good HTTP citizen. SQLite-backed, default at `data/http-cache.sqlite`; set `config.toml [paths] http_cache` to relocate. Delete the file to clear the cache.

### Search ("SERP") fetchers

For jobs that discover pages by **searching** rather than crawling a fixed listing, `anya.fetchers` also exposes query-based searchers. They take a query (not a URL) and return a `FetchResult` whose markdown lists each result's title, URL, and snippet — which drops straight into the same extract→validate pipeline (the result URLs serve as the allow-list).

```python
from anya.fetchers import search_web, create_searcher

result = await search_web('SMBs hiring RevOps mentioning HubSpot', provider='tavily')
# or: result = await create_searcher('brave').search('...')
for item in result.items:  # normalized: {title, url, snippet, published}
    ...
```

`max_age_days=N` (on `search()` or `search_web()`) asks for recent results only. Both providers take coarse windows, so N rounds up to a day, week, month, or year (Tavily `time_range`, Brave `freshness`). `published` is whatever date or age the provider gave, or `''`.

| Provider | Secret (env) | Result-count knob (`config.toml [fetch]`) |
|----------|--------------|-------------------------------------------|
| **tavily** | `TAVILY_API_KEY` | `tavily_max_results` (default 10) |
| **brave** | `BRAVE_API_KEY` | `brave_max_results` (default 10) |

A missing key is a soft failure (`success=False` with a logged warning), not a crash — so one unconfigured provider doesn't abort a multi-source run. Searchers don't use the shared HTTP cache (search results are time-sensitive and metered per call).

For **Reddit** as a query source, no special searcher is needed: point the existing `reddit` fetcher at a search URL (e.g. `https://www.reddit.com/r/RevOps/search?q=hubspot&restrict_sr=1&sort=new`) — it rewrites to `old.reddit.com` and falls back to the `.rss` of that search.

## Blotter & memory

Relative paths in `config.toml [paths]` (blotter, memory, HTTP cache) resolve against the directory holding `config.toml`, so the runner and every controller share the same files.

- **Blotter** (`data/blotter.txt` by default): append-only log for review. Set `config.toml [paths] blotter` or `--blotter` CLI to share with other agent systems. Uses file locking (`{blotter}.lock`); `config.toml [blotter] lock_timeout` (default 30s).
- **Memory** (`data/memory.txt`, or `config.toml [paths] memory`): long-term findings, one entry per `---MEMORY---` block, tagged with the job id. Writes are locked like the blotter's.
  - **Add:** print `---MEMORY---` / `---END MEMORY---`.
  - **Read:** `from anya.memory import read_memory`, then `read_memory()` for everything or `read_memory(job_id=os.environ['ANYA_JOB_ID'])` for this job's own entries.
  - **Remove:** print `---RESOLVED---` / `---END RESOLVED---` with one phrase per line. Each line of 8+ characters (list bullets are fine) removes this job's entries that contain it, ignoring case. A job never removes another job's entries. Resolutions apply before new entries are added.

# Email providers

Email delivery is pluggable. Non-secret settings live in `config.toml [email]` (`provider`, `to`, `from`); only the API key is a secret and stays in env. Built-in providers:

| Provider | Secret (env) | Notes |
|----------|--------------|-------|
| **resend** (default) | `RESEND_API_KEY` | [Resend API](https://resend.com/docs/api-reference/emails/send-email) |
| **unosend** | `UNOSEND_API_KEY` | |

Select with `config.toml [email] provider = "resend" | "unosend"` (default: `resend`). Add your own by calling `anya.email.register_provider('myprov', send_fn)` where `send_fn` matches the `EmailProvider` protocol — useful for SMTP, SES, etc.

# Scheduler

Built-in: an asyncio loop (`anya serve --scheduler=asyncio`, the default). It ticks once at startup, then every `--interval` seconds (default 86400) after each tick finishes. To plug in another, write a class with the `anya.scheduler.base.Scheduler` methods (`schedule`, `start`, `stop`; no base class needed) and add it to `anya.scheduler.SCHEDULERS`.

**Which jobs run on a tick.** Anya records when each job last ran in `data/job-runs.json` (`config.toml [paths] runs`). A job is due when it hasn't run since its most recent scheduled day: today for `daily`, the latest Monday for `weekly`, the latest Saturday or Sunday for `saturday`/`sunday`, the latest Mon–Fri day for `weekday`. As a result:

- A missed run happens at the next tick. For example, if ticks drift from late Sunday to early Tuesday, a `weekly` job runs on Tuesday rather than waiting a week.
- Restarting `anya serve`, or running `anya run` again, doesn't re-run jobs that already ran today. Ticks can therefore come more often than once a day.
- A job with no record yet runs on its next scheduled day.
- Failed runs are recorded too, so a broken job reports its failure once per period, not on every tick. To retry right away, use `--select_jobs`.
- `--select_jobs` runs bypass the schedule and aren't recorded.

Days are local dates in the process's time zone (UTC in the Docker image unless you set `TZ`). Delete `data/job-runs.json` to reset all records.

# Safety model

- **Inference is text-in / text-or-JSON-out.** Tool-call kwargs are refused at the dispatcher level.
- **Side effects live only in controllers.** The blotter/memory/email surfaces are the only egress.
- **Controllers must treat inference output as untrusted input.** Don't `eval` it, don't pass it to a shell, don't construct paths from it. When LLM output drives control flow (loops over LLM-returned URLs, file paths, etc.), constrain it with a schema AND validate it against controller-side allow-lists or pre-fetched candidates.
- **Fence third-party text** with `untrusted()` when it goes into a prompt, and prefer a decision model (`decide()`) to filter it: a decision model returns only typed judgments, so injected text has no free-text channel to the next step.
- **Synthesized reports** may contain prompt-injected content from upstream web data; that's acceptable for human-read email/blotter output, but worth flagging if downstream agents consume Anya output.
- **Never write web content back into job inputs.** A job's own files are trusted; content a job fetched is not. Copying fetched text into those files would turn untrusted text into trusted input.

Two reference jobs ship in the repo, both with `phase = "ignore"` (run them with `--select_jobs=...` or `--phases=default,ignore`):

- `job/example/`: the minimal shape: fetch, one `inference()` call, print a report.
- `job/example-watch/`: a page watcher showing per-job state (`state.json` in its own dir), fan-out filtering (a cheap structured yes/no per changed page, then one synthesis call over the survivors), strict-compatible `response_schema`s, checking LLM-returned URLs against an allow-list, and pure logic split into a tested module (`watchlib.py`, run with `anya test`).
