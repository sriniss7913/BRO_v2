"""DeepSeek V4.1 Flash (`deepseek-flash`) async client for Windows PC worker."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from typing import Any, Callable


class DeepSeekPCConfigError(RuntimeError):
    """Raised when DEEPSEEK_API_KEY is missing from PC .env/environment."""


def _callable_to_openai_tool(fn: Callable[..., Any]) -> dict[str, Any]:
    sig = inspect.signature(fn)
    props: dict[str, Any] = {}
    req: list[str] = []
    for name, param in sig.parameters.items():
        ann = param.annotation
        t_str = "string"
        if ann in (int, "int"):
            t_str = "integer"
        elif ann in (float, "float"):
            t_str = "number"
        elif ann in (bool, "bool"):
            t_str = "boolean"
        props[name] = {"type": t_str}
        if param.default is inspect.Parameter.empty:
            req.append(name)
    return {
        "type": "function",
        "function": {
            "name": fn.__name__,
            "description": (inspect.getdoc(fn) or fn.__name__)[:300],
            "parameters": {
                "type": "object",
                "properties": props,
                "required": req,
            },
        },
    }


class DeepSeekPCClient:
    """AsyncOpenAI client targeting https://api.deepseek.com (`deepseek-flash`)."""

    MODEL_ID = "deepseek-4-1-flash-1214"
    BASE_URL = "https://inference.verda.com/v1"

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = (api_key or os.getenv("DEEPSEEK_API_KEY", "")).strip()
        self._client: Any = None

    def is_configured(self) -> bool:
        self._api_key = (self._api_key or os.getenv("DEEPSEEK_API_KEY", "")).strip()
        return bool(self._api_key)

    def _get_client(self) -> Any:
        if not self.is_configured():
            raise DeepSeekPCConfigError("DEEPSEEK_API_KEY is not configured in Windows PC .env.")
        if self._client is None:
            from openai import AsyncOpenAI
            self._client = AsyncOpenAI(api_key=self._api_key, base_url=self.BASE_URL, timeout=75.0)
        return self._client

    async def run_turn(
        self,
        *,
        system_instruction: str,
        user_text: str,
        tools: list[Callable[..., Any]],
        image_b64_list: list[str] | None = None,
        reasoning_effort: str = "high",
        max_tokens: int = 16384,
        max_tool_calls: int = 6,
    ) -> str:
        client = self._get_client()
        tool_schemas = [_callable_to_openai_tool(fn) for fn in tools]
        tool_map = {fn.__name__: fn for fn in tools}

        user_content: Any
        if image_b64_list:
            blocks: list[dict[str, Any]] = [{"type": "text", "text": user_text or "Analyze the attached image(s)."}]
            for item in image_b64_list:
                if isinstance(item, dict):
                    b64_val = item.get("b64", "")
                    mime_val = item.get("mime", "image/jpeg")
                else:
                    b64_val = str(item)
                    mime_val = "image/jpeg"
                if b64_val:
                    blocks.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_val};base64,{b64_val}"},
                    })
            user_content = blocks
        else:
            user_content = user_text

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_content},
        ]

        for _ in range(max_tool_calls):
            resp = await client.chat.completions.create(
                model=self.MODEL_ID,
                messages=messages,
                tools=tool_schemas if tool_schemas else None,
                max_tokens=int(max_tokens),
                reasoning_effort=reasoning_effort,
                extra_body={"thinking": {"type": "enabled"}},
            )
            msg = resp.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls:
                return (getattr(msg, "content", None) or "").strip()

            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": getattr(msg, "content", None) or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in tool_calls
                ],
            }
            rc = getattr(msg, "reasoning_content", None)
            if rc is not None:
                assistant_msg["reasoning_content"] = rc
            messages.append(assistant_msg)

            for tc in tool_calls:
                fn_name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except Exception:
                    args = {}
                fn = tool_map.get(fn_name)
                if fn is None:
                    out_val: Any = {"ok": False, "error": f"Unknown tool: {fn_name}"}
                else:
                    try:
                        if inspect.iscoroutinefunction(fn):
                            out_val = await fn(**args)
                        else:
                            out_val = await asyncio.to_thread(fn, **args)
                    except Exception as exc:
                        out_val = {"ok": False, "error": str(exc)}

                # If tool returned a base64 screenshot, surface as text summary + optional vision follow-up
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(out_val, default=str, ensure_ascii=False)[:6000],
                })

        messages.append({
            "role": "user",
            "content": "Maximum tool steps reached. Summarize clearly what you found so far and what remained unfinished, without claiming unexecuted steps succeeded.",
        })
        final_resp = await client.chat.completions.create(
            model=self.MODEL_ID,
            messages=messages,
            tools=None,
            max_tokens=1024,
            extra_body={"thinking": {"type": "disabled"}},
        )
        return (getattr(final_resp.choices[0].message, "content", None) or "").strip() or "Reached tool step limit before finishing."
