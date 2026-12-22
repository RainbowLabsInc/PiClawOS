"""
PiClaw OS – Requests an das Token-Budget eines Backends anpassen

Groqs kostenlose Stufe erlaubt 8000 Tokens pro Minute und lehnt größere
Einzel-Requests mit HTTP 413 ab. Denselben Request beim nächsten Backend zu
versuchen hilft nicht, wenn alle beim selben Anbieter liegen: am 22.12.2026
fielen so drei Groq-Backends nacheinander aus und das lokale Modell sprang ein.

Statt zu scheitern wird der Request verkleinert, in dieser Reihenfolge:
  1. weniger Platz für die Antwort (max_tokens)
  2. ältester Gesprächsverlauf, dann lange Tool-Ergebnisse
  3. Tools, die zur Anfrage am wenigsten passen
"""

import json
import logging
import re
from dataclasses import replace

from piclaw.llm.base import Message, ToolDefinition
from piclaw.llm.toolfilter import ALWAYS_TOOLS, matching_object_tools

log = logging.getLogger("piclaw.llm.budget")

# Grobe Token-Schätzung: ~4 Zeichen pro Token für deutsch/englisch gemischten
# Text. Bewusst kein Tokenizer – wir brauchen nur die Größenordnung, und ein
# tiktoken-Import pro Request wäre auf dem Pi teurer als der Nutzen.
_CHARS_PER_TOKEN = 4
# Sicherheitszuschlag, damit wir bei knappen Fällen nicht doch ins 413 laufen.
_TOKEN_ESTIMATE_MARGIN = 1.15

# Anteil des Budgets, der für die Antwort frei bleibt
_OUTPUT_SHARE = 0.4
# So viel bleibt für Tools reserviert, bevor Verlauf wegfällt
_MIN_TOOL_TOKENS = 1500
_TRUNCATED_RESULT_CHARS = 800

# Nützlich bei fast jeder Anfrage; gewinnen gegen gänzlich unpassende Tools
_CORE_TOOLS = frozenset({
    "system_info", "memory_write", "reminder_create", "web_suche",
    "ha_turn_on", "ha_turn_off", "ha_get_state", "ha_list_entities",
    "agent_create", "shell",
})

_RE_LIMIT = re.compile(r"\bLimit\s+(\d+)", re.IGNORECASE)
_RE_RETRY = re.compile(
    r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?(?:([\d.]+)ms)?",
    re.IGNORECASE,
)
_RE_REQUESTED = re.compile(r"\bRequested\s+(\d+)", re.IGNORECASE)


def _tokens(chars: int) -> int:
    return int(chars / _CHARS_PER_TOKEN * _TOKEN_ESTIMATE_MARGIN)


def _tool_chars(t: ToolDefinition) -> int:
    chars = len(t.name) + len(t.description or "")
    try:
        return chars + len(json.dumps(t.parameters, ensure_ascii=False))
    except (TypeError, ValueError):
        return chars + len(str(t.parameters))


def estimate_prompt_tokens(
    messages: list[Message], tools: list[ToolDefinition] | None = None
) -> int:
    """Schätzt die Input-Größe eines Requests in Tokens (Obergrenze).

    Die Tool-Definitionen zählen mit: sie werden als JSON-Schema mitgesendet
    und machen bei PiClaw den Großteil des Prompts aus.
    """
    chars = sum(len(m.content or "") for m in messages)
    return _tokens(chars + sum(_tool_chars(t) for t in tools or []))


def parse_too_large(error: str) -> tuple[int, int] | None:
    """(Limit, angefragt) aus einer 413-Meldung, None wenn nicht erkennbar."""
    limit, requested = _RE_LIMIT.search(error), _RE_REQUESTED.search(error)
    if not limit or not requested:
        return None
    return int(limit.group(1)), int(requested.group(1))


def parse_retry_after(error: str) -> float | None:
    """Wartezeit in Sekunden aus "try again in 1m2.5s" / "850ms"."""
    m = _RE_RETRY.search(error)
    if not m or not any(m.groups()):
        return None
    hours, minutes, seconds, millis = (float(g or 0) for g in m.groups())
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def _last_user_index(messages: list[Message]) -> int:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role == "user":
            return i
    return len(messages) - 1


def _trim_messages(messages: list[Message], target: int) -> list[Message]:
    """Kürzt den Verlauf. System-Prompt und aktuelle Frage bleiben immer."""
    out = list(messages)
    start = 0
    while start < len(out) and out[start].role == "system":
        start += 1
    while estimate_prompt_tokens(out) > target and start < _last_user_index(out):
        del out[start]
        # Tool-Ergebnisse ohne den zugehörigen Aufruf lehnen die APIs ab
        while start < _last_user_index(out) and out[start].role == "tool":
            del out[start]
    # Ergebnisse der laufenden Runde: die ältesten zuerst kürzen
    for i, m in enumerate(out):
        if estimate_prompt_tokens(out) <= target:
            break
        if m.role == "tool" and len(m.content or "") > _TRUNCATED_RESULT_CHARS:
            out[i] = replace(
                m, content=m.content[:_TRUNCATED_RESULT_CHARS] + "\n[… gekürzt]"
            )
    return out


def _pick_tools(
    tools: list[ToolDefinition], messages: list[Message], target: int
) -> list[ToolDefinition]:
    """Die zur Anfrage passendsten Tools, die in `target` Tokens passen."""
    if not tools or _tokens(sum(map(_tool_chars, tools))) <= target:
        return tools
    text = (messages[_last_user_index(messages)].content or "") if messages else ""
    objects = matching_object_tools(text)
    in_use = {tc.name for m in messages for tc in (m.tool_calls or [])}
    words = {w[:6] for w in re.findall(r"[a-zäöüß]{4,}", text.lower())}

    def score(t: ToolDefinition) -> int:
        hay = f"{t.name} {t.description or ''}".lower()
        return (
            1000 * (t.name in in_use)
            + 100 * (t.name in objects)
            + 60 * (t.name in ALWAYS_TOOLS)
            + 20 * (t.name in _CORE_TOOLS)
            + 10 * min(sum(w in hay for w in words), 5)
        )

    chosen: set[str] = set()
    used = 0
    for t in sorted(tools, key=score, reverse=True):
        size = _tool_chars(t)
        if _tokens(used + size) <= target:
            chosen.add(t.name)
            used += size
    return [t for t in tools if t.name in chosen]


def fit_request(
    messages: list[Message],
    tools: list[ToolDefinition] | None,
    max_tokens: int,
    budget: int,
) -> tuple[list[Message], list[ToolDefinition] | None, int] | None:
    """Verkleinert einen Request, bis Prompt + Antwort in `budget` passen.

    Passt er schon, kommt er unverändert zurück. None, wenn selbst der
    gekürzte Prompt das Budget sprengt.
    """
    if estimate_prompt_tokens(messages, tools) + max_tokens <= budget:
        return messages, tools, max_tokens

    room = budget - min(max_tokens, int(budget * _OUTPUT_SHARE))
    if estimate_prompt_tokens(messages, tools) > room:
        before = len(tools or [])
        tool_floor = min(_MIN_TOOL_TOKENS, estimate_prompt_tokens([], tools))
        messages = _trim_messages(messages, room - tool_floor)
        tools = _pick_tools(
            list(tools or []), messages, room - estimate_prompt_tokens(messages)
        ) or None
        log.info(
            "Request auf Budget %d gekürzt: %d → %d Tools",
            budget, before, len(tools or []),
        )
    prompt = estimate_prompt_tokens(messages, tools)
    if prompt > room:
        return None
    return messages, tools, min(max_tokens, budget - prompt)
