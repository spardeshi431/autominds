"""Test doubles shared across the suite."""
from __future__ import annotations

from pydantic import BaseModel

from autominds.llm import extract_json


class FakeLLM:
    """Scripted stand-in for LLM. `script` maps agent -> responses consumed in order.

    A scripted exception instance is raised instead of returned.
    """

    def __init__(self, script: dict[str, list[str | BaseModel | Exception]]):
        self.script = {agent: list(items) for agent, items in script.items()}
        self.calls: list[dict] = []

    def _pop(self, agent: str):
        queue = self.script.get(agent)
        if not queue:
            raise AssertionError(f"FakeLLM: no scripted response left for agent {agent!r}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def text(self, agent, messages, task_id=None, model_key=None, max_tokens=4096,
             temperature=0.2, prompt_name=None) -> str:
        self.calls.append(dict(agent=agent, messages=messages, task_id=task_id,
                               model_key=model_key, kind="text", prompt_name=prompt_name))
        return self._pop(agent)

    def json(self, agent, messages, schema, task_id=None, model_key=None, max_tokens=8192,
             prompt_name=None):
        self.calls.append(dict(agent=agent, messages=messages, task_id=task_id,
                               model_key=model_key, kind="json", prompt_name=prompt_name,
                               schema=schema))
        item = self._pop(agent)
        if isinstance(item, BaseModel):
            return item
        return schema.model_validate(extract_json(item))
