'''Unit tests for model fallback chains (anya.cascade) and chain resolution in config.'''

import asyncio

import pytest

from anya import cascade
from anya.cascade import run_chain
from anya.config import AnyaConfig, BackendConfig, _parse_backend
from anya.llm import InferenceProtocolError, UpstreamAPIError


def _b(name, api='chat'):
    return BackendConfig(name=name, provider='openai', model=f'{name}-model', api=api)


@pytest.fixture(autouse=True)
def _fresh_trips():
    cascade.reset_tripped()
    yield
    cascade.reset_tripped()


def _scripted(outcomes: dict):
    '''An attempt() that raises or returns per backend name, recording each call's arguments.'''
    calls = []

    async def attempt(backend, *, max_retries, budget):
        calls.append((backend.name, max_retries, budget))
        out = outcomes[backend.name]
        if isinstance(out, Exception):
            raise out
        return out

    return attempt, calls


def test_single_backend_propagates_its_own_error_with_default_limits():
    err = InferenceProtocolError('bad json')
    attempt, calls = _scripted({'a': err})
    with pytest.raises(InferenceProtocolError, match='bad json'):
        asyncio.run(run_chain([_b('a')], attempt))
    assert calls == [('a', None, None)]  # module defaults: usual retries and per-call budget
    assert cascade.tripped() == {}       # a lone backend is never skipped later


def test_falls_back_and_only_last_link_retries():
    attempt, calls = _scripted({'free': UpstreamAPIError('rate limited', status=429),
                                'paid': UpstreamAPIError('boom', status=502), 'local': 'answer'})
    assert asyncio.run(run_chain([_b('free'), _b('paid'), _b('local')], attempt)) == 'answer'
    assert [(n, r) for n, r, _ in calls] == [('free', 0), ('paid', 0), ('local', None)]


def test_unavailable_backend_is_skipped_for_rest_of_run():
    attempt, calls = _scripted({'free': UpstreamAPIError('rate limited', status=429), 'local': 'ok'})
    chain = [_b('free'), _b('local')]
    asyncio.run(run_chain(chain, attempt))
    asyncio.run(run_chain(chain, attempt))
    assert [n for n, _, _ in calls] == ['free', 'local', 'local']
    assert 'free' in cascade.tripped()


@pytest.mark.parametrize('err, trips', [
    (UpstreamAPIError('timeout'), True),                 # status None: no connection / timeout
    (UpstreamAPIError('server', status=503), True),
    (UpstreamAPIError('no credits', status=402), True),
    (UpstreamAPIError('bad request', status=400), False),  # this request, not the backend
    (UpstreamAPIError('too big', status=413), False),
    (InferenceProtocolError('bad json'), False),
])
def test_which_failures_trip_a_backend(err, trips):
    attempt, _ = _scripted({'a': err, 'b': 'ok'})
    asyncio.run(run_chain([_b('a'), _b('b')], attempt))
    assert ('a' in cascade.tripped()) is trips


def test_all_fail_reports_every_link():
    attempt, _ = _scripted({'a': UpstreamAPIError('down', status=503), 'b': InferenceProtocolError('junk')})
    with pytest.raises(UpstreamAPIError, match=r'every backend.*a: down.*b: junk'):
        asyncio.run(run_chain([_b('a'), _b('b')], attempt, what='test'))


def test_all_tripped_fails_fast_without_calling():
    attempt, calls = _scripted({'a': UpstreamAPIError('down', status=503), 'b': UpstreamAPIError('down', status=503)})
    with pytest.raises(UpstreamAPIError):
        asyncio.run(run_chain([_b('a'), _b('b')], attempt))
    calls.clear()
    with pytest.raises(UpstreamAPIError, match='skipped'):
        asyncio.run(run_chain([_b('a'), _b('b')], attempt))
    assert calls == []


def test_chain_budget_caps_each_link(monkeypatch):
    monkeypatch.setattr(cascade, 'CHAIN_BUDGET', 30.0)
    attempt, calls = _scripted({'a': UpstreamAPIError('x', status=500), 'b': 'ok'})
    asyncio.run(run_chain([_b('a'), _b('b')], attempt))
    assert all(budget <= 30.0 for _, _, budget in calls)


# --- config: alias chains ---

def _cfg(aliases):
    return AnyaConfig(backends={n: _b(n) for n in ('a', 'b', 'c')}, aliases=aliases, default='main')


def test_resolve_chain_flattens_nested_aliases_and_dedupes():
    cfg = _cfg({'main': ['fast', 'c', 'a'], 'fast': ['a', 'b']})
    assert [b.name for b in cfg.resolve_chain('main')] == ['a', 'b', 'c']
    assert [b.name for b in cfg.resolve_chain(None)] == ['a', 'b', 'c']  # default
    assert cfg.resolve('main').name == 'a'                               # first link


def test_resolve_chain_plain_alias_and_backend():
    cfg = _cfg({'main': 'b'})
    assert [b.name for b in cfg.resolve_chain('main')] == ['b']
    assert [b.name for b in cfg.resolve_chain('c')] == ['c']


def test_resolve_chain_errors():
    with pytest.raises(ValueError, match='cycle'):
        _cfg({'main': ['x'], 'x': ['main']}).resolve_chain('main')
    with pytest.raises(ValueError, match=r"Unknown model selector 'nope' \(in alias 'main'\)"):
        _cfg({'main': ['a', 'nope']}).resolve_chain('main')


def test_parse_decisions_backend():
    b = _parse_backend('d', {'provider': 'openrouter', 'api': 'decisions', 'model': 'perplexity/pplx-decider-v1.2'})
    assert b.api == 'decisions'
    assert b.base_url == 'https://openrouter.ai/api/alpha'
    assert _parse_backend('c', {'provider': 'openrouter', 'model': 'm'}).api == 'chat'
    with pytest.raises(ValueError, match='api must be'):
        _parse_backend('x', {'provider': 'openrouter', 'api': 'telepathy', 'model': 'm'})
    with pytest.raises(ValueError, match='decisions backend needs'):
        _parse_backend('x', {'provider': 'anthropic', 'api': 'decisions', 'model': 'm'})
