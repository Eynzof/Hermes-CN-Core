"""Context-window-scaled tool-result budget for the tool executor (``_budget_for_agent``).

Split out of ``agent/tool_executor.py`` (code-health line cap): ``agent.tool_executor``
re-exports the name so existing seams — ``patch("agent.tool_executor._budget_for_agent")``
in tests and the sequential/concurrent batch callers — keep working unchanged.
"""

from __future__ import annotations

from tools.budget_config import BudgetConfig, DEFAULT_BUDGET, budget_for_context_window


def _budget_for_agent(agent) -> BudgetConfig:
    """Tool-result BudgetConfig scaled to the agent's context window. Unknown length goes
    through ``budget_for_context_window(None)`` (not DEFAULT_BUDGET) so the MCP threshold
    override still applies.

    Large-context models keep the historical 100K/200K char defaults; small models (e.g. a 65K-token local
    model switched into mid-session) get a budget proportional to their window so a single large tool result
    can't push the request past the model's limit (#23767). Falls back to the default budget when the
    context length isn't resolvable. Explicit ``token_budget.*`` config wins over the window-scaled
    defaults (``agent.token_budget.load_token_budget``).
    """
    try:
        ctx = getattr(getattr(agent, "context_compressor", None), "context_length", None)
        from agent.token_budget import load_token_budget
        return load_token_budget(int(ctx) if ctx else None)
    except Exception:  # health: allow BLE001 -- config-aware budget failed; the window-scaled fallback follows
        try:
            ctx = getattr(getattr(agent, "context_compressor", None), "context_length", None)
            return budget_for_context_window(int(ctx) if ctx else None)
        except Exception:  # health: allow BLE001 -- an unresolvable window keeps the default budget
            return DEFAULT_BUDGET
