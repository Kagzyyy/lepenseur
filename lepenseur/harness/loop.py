"""The agent loop: call the model, run requested tools, repeat until a structured answer."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError

from ..llm.client import ModelClient, ProviderError, request_hash
from ..trace import Tracer
from .tools import ToolContext, ToolRegistry

# stop reasons: done | max_steps | repeated_call | schema_fail | provider_error


@dataclass
class Role:
    name: str
    prompt: str
    output_model: type[BaseModel]
    tools: list[str] = field(default_factory=list)
    fast: bool = False     # writing, not judging: ask the model to skip its hidden reasoning


@dataclass
class AgentResult:
    stop_reason: str = "max_steps"
    output: BaseModel | None = None
    steps: int = 0
    tokens: int = 0
    error: str = ""
    tool_log: list[dict] = field(default_factory=list)  # {name, args, result, error}


# LaTeX commands whose first letter makes a valid JSON escape (\b \f \n \r \t), so a model that
# forgets to double the backslash produces JSON that parses but silently corrupts the maths.
_LATEX_AMBIGUOUS = frozenset("""bar beta big Big bigg binom bf begin boldsymbol bullet backslash bmod
frac forall flat nabla neq nu not notin neg nmid nolimits rho right rightarrow Rightarrow rangle rm
rceil rfloor tau theta text textbf textit times to top tilde tfrac triangle tan tanh""".split())


def repair_backslashes(text: str) -> str:
    """Double the backslashes of LaTeX commands a model wrote with a single backslash inside JSON."""
    def fix(m: re.Match) -> str:
        tail = m.group(1)
        if tail in ("\\", '"', "/"):
            return m.group(0)                               # a correct JSON escape
        if tail[0].isalpha():
            if tail[0] in "bfnrt":                          # \n could be a newline or the start of \nabla
                return "\\\\" + tail if tail in _LATEX_AMBIGUOUS else m.group(0)
            if tail[0] == "u" and re.match(r"u[0-9a-fA-F]{4}", tail):
                return m.group(0)                           # a unicode escape
        return "\\\\" + tail                                # not valid JSON as written: \sigma, \{, \,
    return re.sub(r'\\(\\|"|/|u[0-9a-fA-F]{4}|[A-Za-z]+|.)', fix, text, flags=re.DOTALL)


def extract_json(text: str) -> dict:
    """Pull one JSON object out of a model reply (tolerates thinking tags, fences, chatter)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    if fenced:
        text = fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in the reply")
    obj = json.loads(repair_backslashes(text[start:end + 1]))
    if not isinstance(obj, dict):
        raise ValueError("reply JSON is not an object")
    return obj


def run_agent(role: Role, user_input: str, *, client: ModelClient, model: str,
              registry: ToolRegistry, tracer: Tracer, ctx: ToolContext | None = None,
              node_id: int | None = None, max_steps: int = 8) -> AgentResult:
    ctx = ctx or ToolContext()
    schema = json.dumps(role.output_model.model_json_schema())
    messages = [
        {"role": "system", "content": f"ROLE: {role.name}\n{role.prompt}\n\n"
                                      f"When you are finished, reply with ONLY a JSON object holding your answer, "
                                      f"shaped like this JSON Schema. Fill the fields with real content; "
                                      f"never repeat the schema itself ($defs, properties, type).\n{schema}"},
        {"role": "user", "content": user_input},
    ]
    tools = registry.specs(role.tools) if role.tools else None
    result = AgentResult()
    last_call: tuple[str, str] | None = None
    schema_retries = 0

    with tracer.span("agent_run", role.name, node_id) as agent_span:
        for _ in range(max_steps):
            result.steps += 1
            key = request_hash(messages, tools, model, 0.0)
            with tracer.span("model_call", model, node_id) as sp:
                try:
                    resp = client.complete(messages, tools, model=model, temperature=0.0)
                except ProviderError as e:
                    sp["status"] = "error"
                    tracer.model_call(sp["id"], model=model, request_hash=key, request=messages,
                                      response=None, error=str(e))
                    result.stop_reason, result.error = "provider_error", str(e)
                    break
                tracer.model_call(
                    sp["id"], model=model, request_hash=key, request=messages,
                    response={"content": resp.content, "tool_calls": [tc.raw for tc in resp.tool_calls],
                              "provider": resp.provider},
                    tokens_in=resp.tokens_in, tokens_out=resp.tokens_out,
                    latency_ms=resp.latency_ms, cached=resp.cached,
                )
            result.tokens += resp.tokens_in + resp.tokens_out

            if resp.tool_calls:
                messages.append({
                    "role": "assistant", "content": resp.content or "",
                    "tool_calls": [{"id": tc.id, "type": "function",
                                    "function": {"name": tc.name, "arguments": tc.raw}}
                                   for tc in resp.tool_calls],
                })
                stalled = False
                for tc in resp.tool_calls:
                    if (tc.name, tc.raw) == last_call:
                        stalled = True  # same tool, same arguments, twice running
                        break
                    last_call = (tc.name, tc.raw)
                    with tracer.span("tool_call", tc.name, node_id) as sp:
                        started = time.time()
                        out, err = registry.dispatch(tc.name, tc.arguments, ctx, role.tools)
                        if err:
                            sp["status"] = "error"
                        tracer.tool_call(sp["id"], tool=tc.name, args=tc.arguments, result=out,
                                         latency_ms=int((time.time() - started) * 1000), error=err)
                        if err and err.startswith("invalid_tool_args"):
                            tracer.failure("invalid_tool_args", f"{role.name}: {err}", node_id)
                    result.tool_log.append({"name": tc.name, "args": tc.arguments, "result": out, "error": err})
                    messages.append({"role": "tool", "tool_call_id": tc.id,
                                     "content": f"ERROR: {err}" if err else out})
                if stalled:
                    result.stop_reason = "repeated_call"
                    break
                continue

            try:
                result.output = role.output_model.model_validate(extract_json(resp.content))
                result.stop_reason = "done"
                break
            except (ValueError, ValidationError) as e:
                if schema_retries >= 2:
                    result.stop_reason, result.error = "schema_fail", str(e)[:500]
                    break
                schema_retries += 1
                head = resp.content or ""
                echoed = '"$defs"' in head[:400] or '"properties"' in head[:200]
                messages.append({"role": "assistant", "content": head})
                messages.append({"role": "user", "content":
                                 ("You repeated the schema instead of answering. Write your actual answer as one JSON "
                                  "object with the fields the schema describes, filled with content. No $defs, no "
                                  "properties, no types.") if echoed else
                                 f"That reply was not valid: {str(e)[:500]}\n"
                                 f"Reply again with ONLY the JSON object."})
        agent_span["status"] = result.stop_reason
    return result
