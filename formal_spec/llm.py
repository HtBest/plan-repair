from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any


@dataclass
class Response:
    content: str
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    tool_calls: list | None = None


class OpenAIClient:
    """Small provider adapter; credentials never appear in persisted requests."""
    def __init__(self, model: str, max_tokens: int = 3000, base_url: str | None = None):
        import openai
        self.model=model;self.max_tokens=max_tokens
        self.timeout=float(os.environ.get('FORMAL_SPEC_API_TIMEOUT','240'))
        self.base_url=base_url or os.environ.get('OPENAI_API_BASE_URL') or os.environ.get('OPENAI_API_BASE') or os.environ.get('OPENAI_BASE_URL')
        self.modern=hasattr(openai,'OpenAI')
        self.client=openai.OpenAI(api_key=os.environ.get('OPENAI_API_KEY'),base_url=self.base_url,max_retries=2,timeout=self.timeout) if self.modern else openai

    def complete(self,system: str,prompt: str) -> Response:
        request={'model':self.model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'response_format':{'type':'json_object'}}
        if self.modern:
            response=self.client.chat.completions.create(**request,max_completion_tokens=self.max_tokens)
        else:
            kwargs={'api_key':os.environ.get('OPENAI_API_KEY'),'request_timeout':self.timeout}
            if self.base_url:kwargs['api_base']=self.base_url
            response=self.client.ChatCompletion.create(**request,max_tokens=self.max_tokens,**kwargs)
        usage=response.usage
        return Response(response.choices[0].message.content or '',usage.prompt_tokens if usage else 0,usage.completion_tokens if usage else 0,response.model)

    def chat(self,messages: list,tools: list) -> Response:
        """One tool-calling turn; tool calls are returned as plain dicts."""
        if not self.modern:raise RuntimeError('Tool calling requires the modern OpenAI SDK')
        response=self.client.chat.completions.create(model=self.model,messages=messages,tools=tools,max_completion_tokens=self.max_tokens)
        message=response.choices[0].message;usage=response.usage
        calls=[{'id':c.id,'type':'function','function':{'name':c.function.name,'arguments':c.function.arguments}} for c in (message.tool_calls or [])]
        return Response(message.content or '',usage.prompt_tokens if usage else 0,usage.completion_tokens if usage else 0,response.model,calls or None)


def parse_json(raw: str) -> dict[str, Any]:
    raw=raw.strip()
    if raw.startswith('```'):
        raw=raw.split('\n',1)[1].rsplit('```',1)[0]
    value=json.loads(raw)
    if not isinstance(value,dict):raise ValueError('Expected JSON object')
    return value
