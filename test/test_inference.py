'''Unit tests for the inference() library call.'''

import asyncio
import importlib
from datetime import date

# Grab the submodule explicitly: `anya.__init__` rebinds the name `anya.inference`
# to the inference() function, so `import anya.inference as inf` yields the
# function, not the module. importlib returns the actual module object.
inf = importlib.import_module('anya.inference')


class _Backend:
    name = 'fake'
    api = 'chat'


def test_augment_system_prompt_appends_date():
    out = inf._augment_system_prompt('BASE PROMPT', date(2026, 6, 23))
    assert out == 'BASE PROMPT\nThe current date is 2026-06-23.'


def test_inference_injects_current_date_into_system_prompt(monkeypatch):
    '''The model is told today's date, so a near deadline can't read as a year out.'''
    captured: dict = {}

    async def fake_complete(backend, sys_prompt, user, **kwargs):
        captured['system'] = sys_prompt
        captured['user'] = user
        return 'ok'

    class _Cfg:
        def resolve_chain(self, model):
            return [_Backend()]

    # Patch anya's own boundaries (config / prompt rendering / completion).
    monkeypatch.setattr(inf, '_get_config', lambda: _Cfg())
    monkeypatch.setattr(inf, 'render_prompt', lambda *a, **k: 'USER PROMPT')
    monkeypatch.setattr(inf, 'complete', fake_complete)

    result = asyncio.run(inf.inference('some-prompt', now=date(2026, 6, 23)))

    assert result == 'ok'
    assert 'The current date is 2026-06-23.' in captured['system']
    # the default safety prompt is preserved alongside the date
    assert inf.default_system_prompt() in captured['system']
    assert 'read-only analysis assistant' in captured['system']


def test_inference_date_augments_custom_system_prompt(monkeypatch):
    captured: dict = {}

    async def fake_complete(backend, sys_prompt, user, **kwargs):
        captured['system'] = sys_prompt
        return 'ok'

    class _Cfg:
        def resolve_chain(self, model):
            return [_Backend()]

    monkeypatch.setattr(inf, '_get_config', lambda: _Cfg())
    monkeypatch.setattr(inf, 'render_prompt', lambda *a, **k: 'USER')
    monkeypatch.setattr(inf, 'complete', fake_complete)

    asyncio.run(inf.inference('p', system='Custom system.', now=date(2026, 1, 2)))

    assert captured['system'] == 'Custom system.\nThe current date is 2026-01-02.'


def test_inference_skips_decision_backends_and_uses_chain(monkeypatch):
    from anya import cascade
    from anya.llm import UpstreamAPIError

    cascade.reset_tripped()
    order = []

    class _B:
        def __init__(self, name, api='chat'):
            self.name, self.api = name, api

    async def fake_complete(backend, sys_prompt, user, **kwargs):
        order.append((backend.name, kwargs['max_retries']))
        if backend.name == 'free':
            raise UpstreamAPIError('rate limited', status=429)
        return 'ok'

    class _Cfg:
        def resolve_chain(self, model):
            return [_B('decider', 'decisions'), _B('free'), _B('local')]

    monkeypatch.setattr(inf, '_get_config', lambda: _Cfg())
    monkeypatch.setattr(inf, 'render_prompt', lambda *a, **k: 'USER')
    monkeypatch.setattr(inf, 'complete', fake_complete)
    assert asyncio.run(inf.inference('p', model='sturdy')) == 'ok'
    assert order == [('free', 0), ('local', None)]
    cascade.reset_tripped()


def test_inference_refuses_tool_kwargs_before_any_backend(monkeypatch):
    import pytest
    from anya.llm import InferenceProtocolError

    monkeypatch.setattr(inf, '_get_config', lambda: (_ for _ in ()).throw(AssertionError('should not resolve')))
    with pytest.raises(InferenceProtocolError):
        asyncio.run(inf.inference('p', tools=[{}]))
