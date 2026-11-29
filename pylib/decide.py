'''
decide(): ask a decision model typed questions about some content.

A decision model (e.g. Perplexity's pplx-decider on OpenRouter) doesn't write text: it
reads content (the *state*) and returns a typed judgment for each question, such as a
probability, a choice among options, or a point on a graded scale. It's cheap, fast, and
reads the state as content to judge rather than instructions to follow, which makes it
a good filter for untrusted material such as search results.

    from anya.decide import decide, score

    answers = await decide(
        {'topic': topic_notes, 'result': {'title': t, 'url': u, 'snippet': s}},
        {'relevance': score(['unrelated', 'tangential', 'relevant', 'directly on point'],
                            'How relevant is the result to the topic?')},
    )
    if answers['relevance']['type'] == 'score' and answers['relevance']['score'] >= 2: ...

Question types (build them with noul(), choice(), score()):
  - noul:   yes/no; answer {'type': 'noul', 'noul': P(yes)}
  - choice: pick one option key; answer {'type': 'choice', 'choice': key, 'probabilities': {...}}
  - score:  ordered levels, lowest first; answer {'type': 'score', 'score': 0..N-1 (float),
            'probabilities': {'0': p, ...}}
A question the model declined, or whose answer was malformed, comes back as
{'type': 'refusal'}: "no answer", never a negative verdict.

Backends. A backend with api = "decisions" in config.toml is called on its Decisions
endpoint ({base_url}/decisions, i.e. OpenRouter's alpha POST /api/alpha/decisions).
A chat backend is asked the same questions through structured output, and its answer is
mapped onto the same shape with all probability on the chosen value. So a fallback chain
can end in a self-hosted chat model:

    [models.aliases]
    decider = ["or-decider-free", "or-decider", "local-qwen"]

decide() uses the `decider` alias by default, falling back to the [models] default.
Several questions over the same state go in one request, so batching several items as
one state with a question per item saves requests (useful on free-tier daily caps).
'''

import asyncio
import json
import re
from datetime import date
from typing import Any

import httpx
import structlog

from anya._http import client_or_new
from anya.cascade import run_chain
from anya.config import BackendConfig, get_config
from anya.inference import _augment_system_prompt, default_system_prompt
from anya.llm import CALL_BUDGET, REQUEST_TIMEOUT, InferenceProtocolError, UpstreamAPIError, _extract_provider_error, complete
from anya.prompts import package_prompt, untrusted

logger = structlog.get_logger()

DEFAULT_DECIDER = 'decider'  # alias decide() uses when model= is omitted, if config defines it
QUESTION_TYPES = ('noul', 'choice', 'score')
_KEY_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')  # passes every Decisions provider's key rules
REFUSAL = {'type': 'refusal'}


# --- Question builders (plain dicts in the Decisions API's own shape) ---

def noul(instructions: str | None = None, *, true: str | None = None, false: str | None = None) -> dict:
    '''A yes/no question. true/false optionally spell out what each answer means.'''
    q: dict[str, Any] = {'type': 'noul'}
    if instructions:
        q['instructions'] = instructions
    if true or false:
        q['criteria'] = {'true': true or 'yes', 'false': false or 'no'}
    return q


def choice(options: dict[str, str], instructions: str | None = None) -> dict:
    '''Pick one of options (option key → what it means).'''
    if not options:
        raise ValueError('choice() needs at least one option')
    q: dict[str, Any] = {'type': 'choice', 'criteria': dict(options)}
    if instructions:
        q['instructions'] = instructions
    return q


def score(levels: list[str], instructions: str | None = None) -> dict:
    '''A graded scale: levels describe each point, lowest first. The answer is 0..len(levels)-1.'''
    if not levels:
        raise ValueError('score() needs at least one level')
    q: dict[str, Any] = {'type': 'score', 'criteria': list(levels)}
    if instructions:
        q['instructions'] = instructions
    return q


def check_questions(questions: dict[str, dict]) -> None:
    '''Raise ValueError for a malformed question set (bad key, unknown type, missing criteria).'''
    if not questions:
        raise ValueError('decide() needs at least one question')
    for key, q in questions.items():
        if not _KEY_RE.match(key):
            raise ValueError(f'Question key {key!r} must be 1-64 ASCII letters, digits, "_" or "-"')
        qtype = q.get('type')
        if qtype not in QUESTION_TYPES:
            raise ValueError(f'Question {key!r}: type must be one of {QUESTION_TYPES}, got {qtype!r}')
        if qtype == 'choice' and not (isinstance(q.get('criteria'), dict) and q['criteria']):
            raise ValueError(f'Question {key!r}: a choice needs criteria mapping option keys to meanings')
        if qtype == 'score' and not (isinstance(q.get('criteria'), list) and q['criteria']):
            raise ValueError(f'Question {key!r}: a score needs a non-empty list of levels as criteria')


# --- Answer normalization (pure) ---

def _prob(x) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and 0.0 <= x <= 1.0 else None


def normalize_answer(question: dict, raw: Any) -> dict:
    '''
    Check one Decisions API answer against its question and return it in the documented
    shape, or REFUSAL if it's missing, refused, of the wrong type, or out of range.
    '''
    if not isinstance(raw, dict) or raw.get('type') != question['type']:
        return dict(REFUSAL)
    out: dict[str, Any] = {'type': question['type']}
    if (conf := _prob(raw.get('confidence'))) is not None:
        out['confidence'] = conf
    match question['type']:
        case 'noul':
            if (p := _prob(raw.get('noul'))) is None:
                return dict(REFUSAL)
            out['noul'] = p
        case 'choice':
            if raw.get('choice') not in question['criteria']:
                return dict(REFUSAL)
            out['choice'] = raw['choice']
            out['probabilities'] = {k: float(v) for k, v in (raw.get('probabilities') or {}).items()
                                    if k in question['criteria'] and _prob(v) is not None}
        case 'score':
            top = len(question['criteria']) - 1
            s = raw.get('score')
            if not isinstance(s, (int, float)) or isinstance(s, bool) or not 0 <= s <= top:
                return dict(REFUSAL)
            out['score'] = float(s)
            out['probabilities'] = {k: float(v) for k, v in (raw.get('probabilities') or {}).items()
                                    if k.isdigit() and int(k) <= top and _prob(v) is not None}
    return out


def emulation_schema(questions: dict[str, dict]) -> dict:
    '''JSON schema for asking a chat model the questions: one field per question key (strict-mode safe).'''
    props = {}
    for key, q in questions.items():
        match q['type']:
            case 'noul':
                props[key] = {'type': 'boolean'}
            case 'choice':
                props[key] = {'type': 'string', 'enum': list(q['criteria'])}
            case 'score':
                props[key] = {'type': 'integer', 'enum': list(range(len(q['criteria'])))}
    return {'type': 'object', 'additionalProperties': False, 'required': list(questions), 'properties': props}


def emulated_answers(questions: dict[str, dict], reply: Any) -> dict[str, dict]:
    '''Map a chat model's structured reply onto Decisions answers (all probability on its pick).'''
    reply = reply if isinstance(reply, dict) else {}
    out = {}
    for key, q in questions.items():
        v = reply.get(key)
        match q['type']:
            case 'noul' if isinstance(v, bool):
                out[key] = {'type': 'noul', 'noul': 1.0 if v else 0.0}
            case 'choice' if isinstance(v, str) and v in q['criteria']:
                out[key] = {'type': 'choice', 'choice': v, 'probabilities': {v: 1.0}}
            case 'score' if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < len(q['criteria']):
                out[key] = {'type': 'score', 'score': float(v), 'probabilities': {str(v): 1.0}}
            case _:
                out[key] = dict(REFUSAL)
    return out


def _state_text(state: Any) -> str:
    return state if isinstance(state, str) else json.dumps(state, indent=2, ensure_ascii=False)


def _questions_text(questions: dict[str, dict]) -> str:
    '''Describe the questions for a chat model, in the order and keys the schema uses.'''
    blocks = []
    for key, q in questions.items():
        lines = [f'## {key}']
        if q.get('instructions'):
            lines.append(_state_text(q['instructions']))
        crit = q.get('criteria')
        match q['type']:
            case 'noul':
                lines.append('Answer true or false.')
                if crit:
                    lines += [f'- true: {_state_text(crit.get("true", "yes"))}',
                              f'- false: {_state_text(crit.get("false", "no"))}']
            case 'choice':
                lines.append('Answer with exactly one of these option keys:')
                lines += [f'- {k}: {_state_text(v)}' for k, v in crit.items()]
            case 'score':
                lines.append('Answer with the number of the best-fitting level:')
                lines += [f'- {i}: {_state_text(v)}' for i, v in enumerate(crit)]
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


# --- Backend calls ---

async def _decisions_call(backend: BackendConfig, state: Any, questions: dict[str, dict], *,
                          budget: float | None, client: httpx.AsyncClient | None) -> dict[str, dict]:
    '''One request to a Decisions endpoint ({base_url}/decisions). No retries: a chain is the retry.'''
    budget = CALL_BUDGET if budget is None else budget
    url = f'{(backend.base_url or "").rstrip("/")}/decisions'
    headers = {'Content-Type': 'application/json'}
    if backend.api_key:
        headers['Authorization'] = f'Bearer {backend.api_key}'
    body = {'model': backend.model, 'state': state, 'questions': questions}
    try:
        async with asyncio.timeout(budget):
            async with client_or_new(client, lambda: httpx.AsyncClient(timeout=REQUEST_TIMEOUT)) as c:
                resp = await c.post(url, json=body, headers=headers)
    except TimeoutError:
        raise UpstreamAPIError(f'{backend.name} via {url}: no response within {budget:.0f}s') from None
    except httpx.TimeoutException as e:
        raise UpstreamAPIError(f'{backend.name} via {url}: request timed out') from e
    except httpx.TransportError as e:
        raise UpstreamAPIError(f'{backend.name} via {url}: could not connect: {e}') from e
    if resp.status_code >= 400:
        msg = _extract_provider_error(resp.text) or resp.text[:300]
        raise UpstreamAPIError(f'{backend.name} via {url}: HTTP {resp.status_code} — {msg}',
                               status=resp.status_code)
    try:
        answers = resp.json().get('answers')
    except (ValueError, AttributeError):
        answers = None
    if not isinstance(answers, dict):
        raise InferenceProtocolError(f'{backend.name}: Decisions response had no answers map: {resp.text[:300]!r}')
    return {key: normalize_answer(q, answers.get(key)) for key, q in questions.items()}


async def _chat_call(backend: BackendConfig, state: Any, questions: dict[str, dict], *,
                     max_retries: int | None, budget: float | None) -> dict[str, dict]:
    '''Ask a chat model the questions via structured output; map its reply to Decisions answers.'''
    user = package_prompt('decide', 'decide-emulation', {
        'state': untrusted(_state_text(state), 'state'),
        'questions': _questions_text(questions),
    })
    system = _augment_system_prompt(default_system_prompt(), date.today())
    reply = await complete(backend, system, user, response_schema=emulation_schema(questions),
                           max_tokens=1024, temperature=0.0, max_retries=max_retries, budget=budget)
    return emulated_answers(questions, reply)


def _resolve(model: str | None) -> list[BackendConfig]:
    cfg = get_config()
    if model is not None:
        return cfg.resolve_chain(model)
    try:
        return cfg.resolve_chain(DEFAULT_DECIDER)
    except ValueError:
        return cfg.resolve_chain(None)


async def decide(state: Any, questions: dict[str, dict], *, model: str | None = None,
                 client: httpx.AsyncClient | None = None) -> dict[str, dict]:
    '''
    Ask a decision model each question about state; return {question key: answer}.

    - state:     the content to judge: a string, or JSON-serializable data
    - questions: {key: question}, built with noul() / choice() / score()
    - model:     alias or backend (default: the `decider` alias, else the [models] default);
                 a list alias is a fallback chain, which may mix decision and chat backends
    - client:    httpx client for Decisions endpoints (e.g. a MockTransport in tests)
    '''
    check_questions(questions)

    async def attempt(backend: BackendConfig, *, max_retries: int | None, budget: float | None) -> dict[str, dict]:
        if backend.api == 'decisions':
            return await _decisions_call(backend, state, questions, budget=budget, client=client)
        return await _chat_call(backend, state, questions, max_retries=max_retries, budget=budget)

    return await run_chain(_resolve(model), attempt, what='decide')


__all__ = ['decide', 'noul', 'choice', 'score', 'check_questions', 'normalize_answer', 'REFUSAL']
