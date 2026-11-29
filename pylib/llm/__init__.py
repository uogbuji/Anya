'''
LLM provider abstraction. Supports Anthropic and OpenAI-compatible APIs
(including local oMLX deployments fronted as OpenAI-compatible servers).

The dispatcher accepts:
- system + user prompt text
- optional JSON schema for response_schema-constrained output
- standard params (max_tokens, temperature, ...)

Tool use is NOT exposed. Callers cannot pass tools=; the dispatcher refuses
to forward any tool/function-call kwarg. Inference is text-in / text-or-JSON-out.
'''

import asyncio
import json
from typing import Any
from urllib.parse import urlparse

from anya.config import BackendConfig


# Time limits, all well under the executor's 600s controller ceiling, so a stalled
# provider fails as UpstreamAPIError instead of silently eating the job's whole budget.
# - REQUEST_TIMEOUT: one HTTP attempt (the SDKs' own default is 600s).
# - MAX_RETRIES: SDK retries on timeouts/429/5xx (default 2). Each retry can take a
#   full REQUEST_TIMEOUT, so this multiplies the worst case.
# - CALL_BUDGET: the whole complete() call, including the JSON-repair second request
#   on OpenAI-compatible backends, so retries can't stack past it.
REQUEST_TIMEOUT = 90.0
MAX_RETRIES = 1
CALL_BUDGET = 240.0


_DISALLOWED_KWARGS = frozenset({
    'tools',
    'tool_choice',
    'functions',
    'function_call',
})


class InferenceProtocolError(Exception):
    '''Raised when a caller violates inference() invariants (e.g. passes tools=).'''


class UpstreamAPIError(Exception):
    '''
    Raised when the upstream LLM provider returns an error (HTTP non-2xx), times out,
    or can't be reached. Wraps the provider's response in a single concise message so
    a controller failure doesn't print a 50-line traceback into the user's email.

    status is the HTTP status, or None for a timeout or connection failure. Model
    fallback chains use it to tell an unavailable backend from a bad request.
    '''

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _extract_provider_error(payload: Any) -> str:
    '''
    Walk a provider error payload (often nested for routers like OpenRouter)
    and return the most specific human-readable message we can find.
    '''
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            return payload
    if isinstance(payload, dict):
        if 'error' in payload:
            inner = _extract_provider_error(payload['error'])
            if inner:
                return inner
        if 'message' in payload and isinstance(payload['message'], str):
            base = payload['message']
            meta = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else None
            if meta and 'raw' in meta:
                deeper = _extract_provider_error(meta['raw'])
                if deeper and deeper != base:
                    return f'{base} ({deeper})'
            return base
    return ''


def _wrap_openai_error(backend: BackendConfig, exc: Exception) -> UpstreamAPIError:
    '''Translate an openai.APIStatusError (or similar) into UpstreamAPIError.'''
    status = getattr(exc, 'status_code', None)
    body = getattr(exc, 'body', None) or getattr(exc, 'response', None)
    if hasattr(body, 'json'):
        try:
            body = body.json()
        except Exception:  # noqa: BLE001
            body = None
    msg = _extract_provider_error(body) or str(exc)
    where = backend.base_url or '(openai)'
    return UpstreamAPIError(f'{backend.name} via {where}: HTTP {status} — {msg}', status=status)


def _wrap_anthropic_error(backend: BackendConfig, exc: Exception) -> UpstreamAPIError:
    '''Translate an anthropic.APIStatusError into UpstreamAPIError.'''
    status = getattr(exc, 'status_code', None)
    body = getattr(exc, 'body', None)
    if hasattr(body, 'json'):
        try:
            body = body.json()
        except Exception:  # noqa: BLE001
            body = None
    msg = _extract_provider_error(body) or str(exc)
    return UpstreamAPIError(f'{backend.name} (anthropic): HTTP {status} — {msg}', status=status)


def strict_compatible(schema: Any) -> bool:
    '''
    Whether a JSON schema meets OpenAI's strict structured-output rules: every object
    lists all of its properties in `required` and sets `additionalProperties: false`.
    Sending strict=True with any other schema gets an HTTP 400 instead of an answer.
    '''
    if isinstance(schema, list):
        return all(strict_compatible(s) for s in schema)
    if not isinstance(schema, dict):
        return True
    if schema.get('type') == 'object' or isinstance(schema.get('properties'), dict):
        props = schema.get('properties', {})
        if schema.get('additionalProperties') is not False or set(schema.get('required', [])) != set(props):
            return False
    return all(strict_compatible(v) for k, v in schema.items() if k != 'required')


def _token_limit_param(backend: BackendConfig) -> str:
    '''
    OpenAI's own API deprecated max_tokens (its reasoning models reject it) in favor of
    max_completion_tokens. Local servers and routers such as OpenRouter expect max_tokens.
    '''
    host = urlparse(backend.base_url).hostname if backend.base_url else 'api.openai.com'
    return 'max_completion_tokens' if host == 'api.openai.com' else 'max_tokens'


def _check_kwargs(extra: dict[str, Any]) -> None:
    '''Refuse tool-call related kwargs at dispatch time.'''
    bad = sorted(k for k in extra if k in _DISALLOWED_KWARGS)
    if bad:
        raise InferenceProtocolError(
            f'inference() refuses tool-call kwargs: {bad}. '
            'Anya inference is text-in/text-out by design.'
        )


async def complete(
    backend: BackendConfig,
    system: str,
    user: str,
    *,
    response_schema: dict | None = None,
    max_tokens: int = 4096,
    temperature: float | None = None,
    max_retries: int | None = None,
    budget: float | None = None,
    **extra: Any,
) -> str | dict:
    '''
    Run a single inference call. Returns str (when no schema) or dict (when schema given).

    On schema requests where the backend doesn't return parseable JSON, we retry
    once with a "your previous reply was not valid JSON" nudge, then raise.

    max_retries (SDK retries) and budget (seconds for the whole call) default to the
    module limits; a fallback chain lowers them so one dead backend can't use up the
    time the next one needs.
    '''
    _check_kwargs(extra)
    max_retries = MAX_RETRIES if max_retries is None else max_retries
    budget = CALL_BUDGET if budget is None else budget

    match backend.provider:
        case 'anthropic':
            call = _anthropic
        case 'openai':
            call = _openai
        case _:
            raise ValueError(f'Unknown provider: {backend.provider!r}')
    try:
        async with asyncio.timeout(budget):
            return await call(backend, system, user, response_schema, max_tokens, temperature, max_retries)
    except TimeoutError:
        raise UpstreamAPIError(
            f'{backend.name}: no complete response within {budget:.0f}s (including retries)') from None


async def _anthropic(
    backend: BackendConfig,
    system: str,
    user: str,
    schema: dict | None,
    max_tokens: int,
    temperature: float | None,
    max_retries: int = MAX_RETRIES,
) -> str | dict:
    from anthropic import APIConnectionError, APIStatusError, APITimeoutError, AsyncAnthropic

    params: dict[str, Any] = {
        'model': backend.model,
        'max_tokens': max_tokens,
        'system': system,
        'messages': [{'role': 'user', 'content': user}],
    }
    if temperature is not None:
        params['temperature'] = temperature

    tool_name = 'emit_result'
    try:
        async with AsyncAnthropic(api_key=backend.api_key, base_url=backend.base_url,
                                  timeout=REQUEST_TIMEOUT, max_retries=max_retries) as client:
            if schema is None:
                msg = await client.messages.create(**params)
                return msg.content[0].text

            # Schema requested → coerce via tool-use (Anthropic's native way to force JSON).
            tool = {
                'name': tool_name,
                'description': 'Emit the structured result.',
                'input_schema': schema,
            }
            msg = await client.messages.create(
                **params,
                tools=[tool],
                tool_choice={'type': 'tool', 'name': tool_name},
            )
    except APITimeoutError as e:
        raise UpstreamAPIError(f'{backend.name} (anthropic): request timed out after {REQUEST_TIMEOUT}s') from e
    except APIConnectionError as e:  # after APITimeoutError, its subclass
        raise UpstreamAPIError(f'{backend.name} (anthropic): could not connect: {e}') from e
    except APIStatusError as e:
        raise _wrap_anthropic_error(backend, e) from None

    for block in msg.content:
        if getattr(block, 'type', None) == 'tool_use' and getattr(block, 'name', None) == tool_name:
            return block.input
    raise InferenceProtocolError(
        f'Anthropic tool-use did not return a {tool_name} block; got: {msg.content!r}'
    )


async def _openai(
    backend: BackendConfig,
    system: str,
    user: str,
    schema: dict | None,
    max_tokens: int,
    temperature: float | None,
    max_retries: int = MAX_RETRIES,
) -> str | dict:
    from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

    if not backend.model:
        raise ValueError(f'Backend {backend.name!r}: model is required for OpenAI-compatible provider')

    params: dict[str, Any] = {
        'model': backend.model,
        _token_limit_param(backend): max_tokens,
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': user},
        ],
    }
    if temperature is not None:
        params['temperature'] = temperature

    try:
        async with AsyncOpenAI(base_url=backend.base_url, api_key=backend.api_key or 'not-needed',
                               timeout=REQUEST_TIMEOUT, max_retries=max_retries) as client:
            if schema is None:
                resp = await client.chat.completions.create(**params)
                return resp.choices[0].message.content or ''

            # Schema requested → ask for structured JSON. Many servers (including
            # grammar-capable oMLX builds) honor response_format json_schema. If a
            # backend ignores it, we fall back to one post-hoc parse-and-retry.
            # strict only when the schema qualifies; otherwise OpenAI answers HTTP 400.
            schema_params = dict(params)
            schema_params['response_format'] = {
                'type': 'json_schema',
                'json_schema': {'name': 'result', 'schema': schema, 'strict': strict_compatible(schema)},
            }
            resp = await client.chat.completions.create(**schema_params)
            raw = resp.choices[0].message.content or ''
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                pass

            # Retry once, more explicit about the JSON contract.
            nudge = f'{user}\n\nYour reply MUST be a single JSON object matching this schema:\n{json.dumps(schema)}'
            retry_params = dict(params)
            retry_params['messages'] = [
                {'role': 'system', 'content': system},
                {'role': 'user', 'content': nudge},
            ]
            retry_params['response_format'] = schema_params['response_format']
            resp = await client.chat.completions.create(**retry_params)
            raw = resp.choices[0].message.content or ''
    except APITimeoutError as e:
        raise UpstreamAPIError(f'{backend.name} via {backend.base_url or "(openai)"}: '
                                f'request timed out after {REQUEST_TIMEOUT}s') from e
    except APIConnectionError as e:  # after APITimeoutError, its subclass
        raise UpstreamAPIError(f'{backend.name} via {backend.base_url or "(openai)"}: could not connect: {e}') from e
    except APIStatusError as e:
        raise _wrap_openai_error(backend, e) from None

    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise InferenceProtocolError(
            f'Backend {backend.name!r} did not return valid JSON after retry. Raw: {raw[:500]!r}'
        ) from e
