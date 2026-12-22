"""Cache-friendly chat prompts with a token budget.

llama.cpp (Ollama) reuses KV for the longest *exact prefix* shared with an
earlier prompt, the same rule as hosted prompt caching. So the prompt is laid
out from most to least stable:

    [system prompt]          static: identical for every turn and conversation
    [history...]             append-only; the window start moves in big steps
    [final user turn]        this turn's memories + document context + question

Per-turn context (memory search hits, RAG excerpts) used to live in the system
prompt, which changed the very first tokens on every message: nothing was ever
reused. History used to be "the last 12 messages", so in longer chats the
first history message changed every turn as well.

The history window is chosen without looking at the new message (it reserves a
fixed budget for it), so a re-primed cache and the next real request produce
byte-identical prefixes.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from app.core.config import settings
from app.services.prompts import get_prompt, render_prompt

# Conservative: most tokenizers average ~3.5-4 chars per English token. Over-
# estimating only makes the history window a little shorter than it could be.
CHARS_PER_TOKEN = 3.0
MESSAGE_OVERHEAD_TOKENS = 6  # role markers / separators of the chat template

def _max_message_chars() -> int:
    # Same cap as accepted user input: a message must read the same in history
    # as when it was sent, or the cached prefix breaks inside it.
    return settings.max_input_chars


class HistoryRow(Protocol):
    role: str
    content: str


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) + MESSAGE_OVERHEAD_TOKENS


@dataclass
class PromptPlan:
    messages: list[dict[str, Any]]
    estimated_tokens: int
    history_total: int
    history_used: int
    context_window: int

    @property
    def history_dropped(self) -> int:
        return self.history_total - self.history_used


def system_prompt() -> str:
    return get_prompt("chat_system").strip()


def history_messages(rows: Sequence[HistoryRow]) -> list[dict[str, Any]]:
    """Chat history as Ollama messages: user/assistant only, each capped (deterministically)."""
    return [
        {"role": row.role, "content": row.content[: _max_message_chars()]}
        for row in rows
        if row.role in ("user", "assistant") and row.content
    ]


def history_budget(context_window: int, system: str) -> int:
    reserve = settings.chat_reserve_output_tokens + settings.chat_reserve_turn_tokens
    return max(0, context_window - reserve - estimate_tokens(system))


def window(history: list[dict[str, Any]], budget: int, step: int | None = None) -> list[dict[str, Any]]:
    """Newest messages that fit `budget`, dropping the oldest in blocks of `step`.

    The start index is always a multiple of `step` (counted from the start of
    the conversation), so it stays put for many turns and the cached prefix with
    it; it only jumps when the window overflows. Starts on a user message.
    """
    step = max(2, step or settings.chat_history_step)
    sizes = [estimate_tokens(m["content"]) for m in history]
    start = 0
    while start < len(history) and sum(sizes[start:]) > budget:
        start += step
    while start < len(history) and history[start]["role"] != "user":
        start += 1
    return history[start:]


def final_user_turn(question: str, memories: str = "", rag_context: str = "") -> str:
    parts: list[str] = []
    if memories.strip():
        parts.append(render_prompt("chat_memory", memories=memories.strip()).strip())
    if rag_context.strip():
        parts.append(render_prompt("rag_answer", context=rag_context, question=question).strip())
    else:
        parts.append(question)
    return "\n\n".join(parts)


def plan_chat(
    rows: Sequence[HistoryRow],
    question: str,
    context_window: int,
    memories: str = "",
    rag_context: str = "",
) -> PromptPlan:
    system = system_prompt()
    history = history_messages(rows)
    kept = window(history, history_budget(context_window, system))
    user_turn = final_user_turn(question, memories, rag_context)
    messages = [{"role": "system", "content": system}, *kept, {"role": "user", "content": user_turn}]
    return PromptPlan(
        messages=messages,
        estimated_tokens=sum(estimate_tokens(m["content"]) for m in messages),
        history_total=len(history),
        history_used=len(kept),
        context_window=context_window,
    )


def prefix_for_cache(rows: Sequence[HistoryRow], context_window: int) -> list[dict[str, Any]]:
    """The exact prefix the conversation's next request will start with.

    Sent with num_predict=1 to rebuild the KV cache after the model was reloaded.
    Ends on the last assistant reply (a trailing unanswered user message is
    dropped: the next request will not contain it verbatim).
    """
    system = system_prompt()
    history = history_messages(rows)
    while history and history[-1]["role"] != "assistant":
        history.pop()
    kept = window(history, history_budget(context_window, system))
    return [{"role": "system", "content": system}, *kept]
