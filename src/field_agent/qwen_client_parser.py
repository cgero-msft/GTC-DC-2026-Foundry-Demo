"""Bounded, local-only Qwen client-parsed calls, never direct tool invocation.

Grammar: tool_call contains exactly one function=NAME, containing zero or more
parameter=NAME elements. Outside element values only whitespace is allowed.
Names are literal identifiers; nested/reserved markup, repeated parameters,
duplicate JSON keys, non-finite JSON and incomplete elements are refused.
String values are literal Unicode (no entity expansion); other values are JSON.
One template framing newline is removed from either end of parameter values.

The cached template is read-only and hash-pinned. Its literal system instructions
are extracted, not rewritten. Jinja's default htmlsafe/tojson encoding is matched
without introducing a template-engine dependency. Audit records are private to
the owning client/callback, never answer content or stdout.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from uuid import uuid4

from .bounds import (
    CLOUD_INVOCATION_LIMITS,
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    RuntimeLimitError,
    bounded_json,
)

MODEL = "qwen3.5-9b-cuda-gpu:4"
QWEN_VARIANTS = {
    MODEL: "CUDAExecutionProvider",
    "qwen3.5-9b-generic-gpu:4": "WebGPUExecutionProvider",
}
TEMPLATE_SHA256 = "a4aee8afcf2e0711942cf848899be66016f8d14a889ff9ede07bca099c28f715"
CALL_MODE = {"field_tool_calling": "client-parsed"}
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}\Z")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_RESERVED = (
    "<tool_call", "</tool_call", "<function", "</function", "<parameter", "</parameter",
    "<think", "</think", "<tool_response", "</tool_response", "<|",
)


class _CallRefusal(ValueError):
    """A fixed audit code, never a provider or schema error containing arguments."""


def strict_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise _CallRefusal("duplicate_json_key")
            result[key] = item
        return result

    def constant(_value):
        raise _CallRefusal("nonfinite_json")

    result = json.loads(value, object_pairs_hook=pairs, parse_constant=constant)
    bounded_json(result, MAX_OUTPUT_BYTES)
    return result


def _tojson(value):
    result = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
    for character, replacement in (("<", "\\u003c"), (">", "\\u003e"),
                                   ("&", "\\u0026"), ("'", "\\u0027")):
        result = result.replace(character, replacement)
    return result


class QwenTemplate:
    def __init__(self, path=None, *, model=MODEL, sha256=None):
        if model not in QWEN_VARIANTS:
            raise ValueError("Only the two reviewed exact Qwen variant IDs are supported.")
        if path is None and model != MODEL:
            raise ValueError("An explicitly verified cached Qwen template path is required.")
        if sha256 is not None and sha256 != TEMPLATE_SHA256:
            raise ValueError("The configured Qwen template SHA-256 has not been reviewed.")
        self.path = Path(path) if path is not None else (
            Path.home() / ".foundry" / "cache" / "models" / "Microsoft"
            / "qwen3.5-9b-cuda-gpu-4" / "v4" / "chat_template.jinja"
        )
        source = self.path.read_bytes()
        self.sha256 = hashlib.sha256(source).hexdigest()
        if self.sha256 != TEMPLATE_SHA256:
            raise ValueError("The cached Qwen template does not match the reviewed SHA-256.")
        lines = source.decode("utf-8").splitlines()
        literals = []
        self.source_lines = []
        for number, line in enumerate(lines, 1):
            expression = line.strip()
            if expression.startswith("{{- ") and expression.endswith(" }}"):
                try:
                    literal = ast.literal_eval(expression[4:-3])
                except (ValueError, SyntaxError):
                    continue
                if isinstance(literal, str):
                    literals.append(literal)
                    self.source_lines.append(number)
        self.tools_open = next(item for item in literals if item.startswith("# Tools\n"))
        self.tools_close = next(item for item in literals if item == "\n</tools>")
        self.instructions = next(
            item for item in literals if item.startswith("\n\nIf you choose to call a function")
        )
        self.result_open = next(item for item in literals if item == "\n<tool_response>\n")
        self.result_close = next(item for item in literals if item == "\n</tool_response>")

    def prepare(self, options):
        result = dict(options)
        tools = result.pop("tools", []) or []
        for key in ("tool_choice", "top_k", "parallel_tool_calls"):
            result.pop(key, None)
        messages = []
        source = result.get("messages", [])
        for message in source:
            message = dict(message)
            content = message.get("content") or ""
            if isinstance(content, list) and all(
                isinstance(item, dict) and item.get("type") == "text" for item in content
            ):
                content = "".join(item["text"] for item in content)
            if not isinstance(content, str):
                raise TypeError("The Qwen client permits text-only messages.")
            role = message["role"]
            if role == "tool":
                wrapped = self.result_open.lstrip("\n") + content.strip() + self.result_close
                if messages and messages[-1].get("_tool_results"):
                    messages[-1]["content"] += "\n" + wrapped
                else:
                    messages.append({"role": "user", "content": wrapped, "_tool_results": True})
                continue
            if role == "assistant" and message.get("tool_calls"):
                blocks = []
                for call in message["tool_calls"]:
                    function = call["function"]
                    arguments = strict_json(function["arguments"])
                    blocks.append(self.call(function["name"], arguments))
                content = content.strip() + ("\n\n" if content.strip() else "")
                content += "\n".join(blocks)
            messages.append({"role": role, "content": content})
        if any(message["role"] in {"system", "developer"} for message in messages[1:]):
            raise ValueError("The cached Qwen template requires the system message first.")
        if tools:
            prefix = self.tools_open + "".join("\n" + _tojson(tool) for tool in tools)
            prefix += self.tools_close + self.instructions
            if messages and messages[0]["role"] == "system":
                original = messages.pop(0)["content"].strip()
                if original:
                    prefix += "\n\n" + original
            messages.insert(0, {"role": "system", "content": prefix})
        for message in messages:
            message.pop("_tool_results", None)
        result["messages"] = messages
        bounded_json(result, MAX_INPUT_BYTES, bound="model_input_bytes")
        return result

    @staticmethod
    def call(name, arguments):
        if not _NAME.fullmatch(name) or not isinstance(arguments, dict):
            raise ValueError("Invalid Qwen call history.")
        text = f"<tool_call>\n<function={name}>\n"
        for key, value in arguments.items():
            if not _NAME.fullmatch(key):
                raise ValueError("Invalid Qwen parameter history.")
            value = _tojson(value) if isinstance(value, (dict, list)) else str(value)
            text += f"<parameter={key}>\n{value}\n</parameter>\n"
        return text + "</function>\n</tool_call>"


class QwenCallParser:
    """One response's state; calls are released only after the response completes.

    Initial text is buffered to recognize Qwen's implicit <think> prefix (the
    template supplies it). After a closing reasoning block, safe ordinary text
    streams incrementally. Partial special tags are always retained across chunks.
    Nested malformed calls are quarantined as a whole, never mined for subcalls.
    """

    def __init__(self, tools, record):
        from jsonschema import FormatChecker
        from jsonschema.validators import validator_for
        from referencing import Registry

        self.record = record
        self.response_id = "client-parsed-" + uuid4().hex
        self.validators = {}
        self.pending = ""
        self.mode = "initial"
        self.reasoning_depth = 0
        self.call_depth = 0
        self.block = ""
        self.nested = False
        self.calls = []
        self.bytes = 0
        self.visible = False
        self.finished = False
        self.block_count = 0
        for tool in tools:
            function = tool.get("function", {})
            name = function.get("name", "")
            if tool.get("type") != "function" or not _NAME.fullmatch(name):
                raise ValueError("Only declared function tools are supported by the Qwen client.")
            if name in self.validators:
                raise ValueError("Duplicate declared Qwen tool name.")
            schema = function.get("parameters", {"type": "object", "properties": {}})
            self._local_refs(schema)
            cls = validator_for(schema)
            cls.check_schema(schema)
            self.validators[name] = cls(
                schema, registry=Registry(), format_checker=FormatChecker(),
            )

    @classmethod
    def _local_refs(cls, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"$ref", "$dynamicRef"} and (
                    not isinstance(item, str) or not item.startswith("#")
                ):
                    raise ValueError("Qwen tool schemas must not resolve external references.")
                cls._local_refs(item)
        elif isinstance(value, list):
            for item in value:
                cls._local_refs(item)

    def _event(self, kind, **value):
        self.record({"kind": kind, "parser_response_id": self.response_id, **CALL_MODE, **value})

    def _refuse(self, reason, raw):
        self._event("refused_call", reason=reason, raw=raw, execute=False)

    def refuse_native(self, content):
        raw = bounded_json(content, MAX_OUTPUT_BYTES, bound="model_output_bytes")
        self._refuse("unexpected_native_call", raw)

    def _parse_call(self, block):
        text = block[len("<tool_call>"):-len("</tool_call>")].strip()
        if not text.startswith("<function=") or not text.endswith("</function>"):
            raise _CallRefusal("malformed_function")
        end = text.find(">")
        name = text[len("<function="):end]
        if end < 0 or not _NAME.fullmatch(name):
            raise _CallRefusal("malformed_function")
        if name not in self.validators:
            raise _CallRefusal("undeclared_function")
        validator = self.validators[name]
        schema = validator.schema
        remaining = text[end + 1:-len("</function>")].strip()
        arguments = {}
        while remaining:
            if not remaining.startswith("<parameter="):
                raise _CallRefusal("malformed_parameter")
            end = remaining.find(">")
            key = remaining[len("<parameter="):end]
            if end < 0 or not _NAME.fullmatch(key) or key in arguments:
                raise _CallRefusal("malformed_or_repeated_parameter")
            close = remaining.find("</parameter>", end + 1)
            if close < 0:
                raise _CallRefusal("truncated_parameter")
            value = remaining[end + 1:close]
            if any(marker in value.translate(_ASCII_LOWER) for marker in _RESERVED):
                raise _CallRefusal("nested_parameter_markup")
            value = value.removeprefix("\n").removesuffix("\n")
            property_schema = schema.get("properties", {}).get(
                key, schema.get("additionalProperties", True),
            )
            if validator.evolve(schema=property_schema).is_valid(value):
                arguments[key] = value
            else:
                parsed = strict_json(value)
                if isinstance(parsed, str):
                    raise _CallRefusal("string_values_are_literal")
                arguments[key] = parsed
            remaining = remaining[close + len("</parameter>"):].strip()
        if not validator.is_valid(arguments):
            raise _CallRefusal("schema_validation")
        bounded_json(arguments, MAX_OUTPUT_BYTES, bound="streamed_arguments_bytes")
        encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False)
        return {"name": name, "arguments": encoded, "raw": block}

    def _accept_block(self):
        self.block_count += 1
        if self.block_count > CLOUD_INVOCATION_LIMITS["max_function_calls"]:
            self.calls.clear()
            self._refuse("call_count_bound", self.block)
            raise RuntimeLimitError("Qwen client-parsed call count exceeded its bound.")
        if self.nested:
            self._refuse("nested_tool_call", self.block)
        else:
            try:
                self.calls.append(self._parse_call(self.block))
            except _CallRefusal as error:
                self._refuse(error.args[0], self.block)
            except (ValueError, TypeError, RecursionError, RuntimeLimitError):
                # Schema exceptions may include private argument values; do not log their text.
                self._refuse("malformed_undeclared_or_schema_invalid", self.block)
        self.block = ""
        self.mode = "text"

    def feed(self, text, *, final=False):
        if self.finished:
            raise ValueError("A completed Qwen parser cannot be reused.")
        try:
            self.bytes += len(text.encode("utf-8"))
        except UnicodeError:
            self.calls.clear()
            self._event("parser_bound", bound="valid_unicode", execute=False)
            raise RuntimeLimitError("Qwen model output must be valid Unicode.") from None
        if self.bytes > MAX_OUTPUT_BYTES:
            self.calls.clear()
            self._event("parser_bound", bound="model_output_bytes", execute=False)
            raise RuntimeLimitError("Qwen model output exceeded its bounded size.")
        self.pending += text
        output = []
        while self.pending:
            if self.mode == "initial":
                lowered = self.pending.translate(_ASCII_LOWER)
                matches = [(lowered.find(tag), tag) for tag in (
                    "<think>", "</think>", "<tool_call>", *_RESERVED,
                ) if tag in lowered]
                if not matches:
                    if not final:
                        break
                    self.mode = "text"
                    continue
                position, tag = min(matches, key=lambda match: match[0])
                candidate = lowered[position:]
                if not final and any(
                    token.startswith(candidate) and token != candidate
                    for token in ("<think>", "</think>", "<tool_call>")
                ):
                    break
                # A bare closing think tag belongs to the prefix supplied by the template.
                # Natural-language preambles before calls are optional reasoning, not answers.
                self.pending = self.pending[position:]
                self.mode = "text"
                if tag == "</think>":
                    self.pending = self.pending[len(tag):]
                continue
            if self.mode == "quarantine":
                if final:
                    self._refuse("orphan_or_incomplete_markup", self.pending)
                    self.pending = ""
                break
            if self.mode == "tool":
                matches = [(self.pending.find(tag), tag) for tag in (
                    "<tool_call>", "</tool_call>",
                ) if tag in self.pending]
                if not matches:
                    if final:
                        self.block += self.pending
                        self.pending = ""
                        self._refuse("truncated_tool_call", self.block)
                        self.block = ""
                    else:
                        # Keep a possible split delimiter, consuming everything else once.
                        keep = min(len(self.pending), len("</tool_call>") - 1)
                        self.block += self.pending[:-keep] if keep else self.pending
                        self.pending = self.pending[-keep:] if keep else ""
                    break
                position, tag = min(matches)
                self.block += self.pending[:position + len(tag)]
                self.pending = self.pending[position + len(tag):]
                if tag == "<tool_call>":
                    self.call_depth += 1
                    self.nested = True
                else:
                    self.call_depth -= 1
                    if self.call_depth == 0:
                        self._accept_block()
                continue
            if self.mode == "think":
                matches = [(self.pending.find(tag), tag) for tag in (
                    "<think>", "</think>",
                ) if tag in self.pending]
                if not matches:
                    if final:
                        self.pending = ""
                    else:
                        self.pending = self.pending[-(len("</think>") - 1):]
                    break
                position, tag = min(matches)
                self.pending = self.pending[position + len(tag):]
                self.reasoning_depth += 1 if tag == "<think>" else -1
                if self.reasoning_depth == 0:
                    self.mode = "text"
                continue
            position = self.pending.find("<")
            if position == -1:
                output.append(self.pending)
                self.pending = ""
                break
            output.append(self.pending[:position])
            self.pending = self.pending[position:]
            if self.pending.startswith("<think>"):
                self.pending = self.pending[len("<think>"):]
                self.mode = "think"
                self.reasoning_depth = 1
            elif self.pending.startswith("<tool_call>"):
                self.pending = self.pending[len("<tool_call>"):]
                self.mode = "tool"
                self.block = "<tool_call>"
                self.call_depth = 1
                self.nested = False
            elif not final and any(
                token.startswith(self.pending) for token in ("<think>", "<tool_call>")
            ):
                break
            elif any(
                self.pending.translate(_ASCII_LOWER).startswith(marker) for marker in _RESERVED
            ):
                self.mode = "quarantine"
            elif any(
                marker.startswith(self.pending.translate(_ASCII_LOWER)) for marker in _RESERVED
            ):
                if final:
                    self.mode = "quarantine"
                else:
                    break
            else:
                output.append("<")
                self.pending = self.pending[1:]
        visible = "".join(output)
        if not self.visible:
            visible = visible.lstrip()
        self.visible = self.visible or bool(visible)
        return visible

    def finish(self, *, incomplete=False):
        if incomplete and self.mode == "initial":
            self.pending = ""
            self._event("hidden_reasoning", closed=False, implicit=True)
        tail = self.feed("", final=True)
        if self.mode == "tool" and self.block:
            self._refuse("truncated_tool_call", self.block)
            self.block = ""
        if self.mode == "think":
            self._event("hidden_reasoning", closed=False)
        self.finished = True
        signatures = Counter((item["name"], item["arguments"]) for item in self.calls)
        calls = []
        for item in self.calls:
            if signatures[item["name"], item["arguments"]] > 1:
                self._refuse("duplicate_call", item["raw"])
                continue
            call = {"name": item["name"], "arguments": item["arguments"],
                    "call_id": "client-parsed-" + uuid4().hex}
            self._event("accepted_call", **call, raw=item["raw"], execute="framework-only")
            calls.append(call)
        return tail, calls
