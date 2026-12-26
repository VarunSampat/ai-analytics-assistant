"""The Agents SDK import, the shared event loop every agent run uses, and the
model configuration."""
import contextvars
import os
import threading

from agents import Agent, RunConfig, Runner, function_tool

from app import settings
# LitellmModel is the SDK's adapter for non-OpenAI providers (Claude here).
# Requires: pip install "openai-agents[litellm]"
try:
    from agents.extensions.models.litellm_model import LitellmModel
    _LITELLM_AVAILABLE = True
except Exception as _litellm_err:
    print(f"[STARTUP][WARNING] LiteLLM adapter not available ({_litellm_err}). "
          f"Install with: pip install \"openai-agents[litellm]\". "
          f"All queries will use GPT until then.")
    _LITELLM_AVAILABLE = False


# ----------------------------------------------------------------------
#  ONE EVENT LOOP FOR EVERY AGENT RUN
#
#  Runner.run_sync starts a fresh event loop per call, but the SDK's shared
#  OpenAI client keeps pooled connections bound to the loop that first used
#  them. When the next question arrives on a different thread (Django's dev
#  server and threaded gunicorn workers use one per request), it fails with
#  "... is bound to a different event loop". So every run goes to this one
#  long-lived loop instead. Runs still overlap: the loop interleaves them, and
#  the SDK moves sync tools onto worker threads.
# ----------------------------------------------------------------------
import asyncio
import concurrent.futures

_agent_loop = asyncio.new_event_loop()
threading.Thread(target=_agent_loop.run_forever, name="agent-loop", daemon=True).start()


# A run that takes longer than this is cancelled and the user is told so
# (several tool calls at up to 60-180 s each can otherwise hold a worker).
AGENT_TIMEOUT_SECONDS = int(os.getenv("AGENT_TIMEOUT_SECONDS", "300"))
settings.register("limits.agent_timeout_seconds", default=AGENT_TIMEOUT_SECONDS, kind="int",
                  group="Limits", label="Answer time limit (seconds)", minimum=30, maximum=900,
                  help="A question still running after this long is stopped and the user is told so.")


class AgentTimeout(Exception):
    """The run was stopped after the answer time limit."""


def _run_agent(agent, agent_input, context=None, model: str = None):
    """Runner.run on the shared loop, blocking the calling request until done
    (at most the answer time limit). The task starts inside a copy of the
    caller's context, so the per-request capture (_capture_var) reaches this
    run's tools and no one else's. `model` overrides the agent's own model for
    this run only (the admin portal's model settings)."""
    timeout = settings.get("limits.agent_timeout_seconds", AGENT_TIMEOUT_SECONDS)
    run_config = RunConfig(model=model) if model else None
    caller_ctx = contextvars.copy_context()
    done = concurrent.futures.Future()
    started = {}

    def start():
        task = caller_ctx.run(_agent_loop.create_task,
                              Runner.run(agent, agent_input, context=context, run_config=run_config))
        started["task"] = task

        def finish(t):
            if t.cancelled():
                done.cancel()
            elif t.exception() is not None:
                done.set_exception(t.exception())
            else:
                done.set_result(t.result())
        task.add_done_callback(finish)

    _agent_loop.call_soon_threadsafe(start)
    try:
        return done.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        task = started.get("task")
        if task is not None:
            _agent_loop.call_soon_threadsafe(task.cancel)
        # Worded without "timeout" so ask_agent does not retry it.
        raise AgentTimeout(f"agent run stopped after {timeout}s")


# ======================================================================
#  TWO AGENTS + HEURISTIC ROUTER
# ----------------------------------------------------------------------
#  Both agents share the SAME tool and SAME instructions; they differ only in
#  the model. A simple keyword heuristic (no extra LLM call) decides which to
#  use per question. Bias is toward Claude when uncertain, because a misroute
#  UP costs a little money while a misroute DOWN risks a wrong answer.
#
#  Models (override via .env if you like):
#    SIMPLE_MODEL  -> cheap, for plain lookups        (default gpt-4o-mini)
#    COMPLEX_MODEL -> strong, for hard queries         (default Claude via LiteLLM)
# ======================================================================
SIMPLE_MODEL = os.getenv("SIMPLE_MODEL", "gpt-5.6-luna")     # cheap, high-volume tier
# COMPLEX tier now also defaults to Luna: testing (FNDA RAG + attachment
# attribution — the two hardest queries) showed Luna produces IDENTICAL results
# to Terra, so the extra cost of Terra isn't justified. The two-tier structure is
# kept so a stronger model can be restored via env var if a future query needs it:
# set COMPLEX_MODEL=gpt-5.6-terra (or another model) in .env to escalate again.
COMPLEX_MODEL = os.getenv("COMPLEX_MODEL", "gpt-5.6-luna")

# Claude is kept as an OPTIONAL fallback. It's OFF by default (OpenAI-only).
# To re-enable Claude for the complex tier later: set USE_CLAUDE=true in .env,
# provide ANTHROPIC_API_KEY, and set CLAUDE_MODEL (e.g. claude-sonnet-4-6).
# When USE_CLAUDE is off, the complex tier uses COMPLEX_MODEL (an OpenAI model).
USE_CLAUDE = os.getenv("USE_CLAUDE", "false").lower() == "true"
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6")

# Used when the complex tier keeps failing with a temporary provider error.
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "gpt-5.6-terra")

# The admin portal can change the OpenAI models without a redeploy; the
# environment values above stay the defaults. (Claude, when USE_CLAUDE is on,
# is configured only through the environment.) Suggestions shown in the
# portal; any model name OpenAI accepts can be saved after a check.
MODEL_SUGGESTIONS = ["gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol"]
settings.register("models.simple", default=SIMPLE_MODEL, kind="model", group="Models",
                  label="Simple tier",
                  help="Short lookups (\"show / list …\") with no conversation yet. Also writes the "
                       "running conversation summary.")
settings.register("models.complex", default=COMPLEX_MODEL, kind="model", group="Models",
                  label="Complex tier",
                  help="Everything else: metrics, targets, trends, follow-ups. Most questions use this tier.")
settings.register("models.fallback", default=FALLBACK_MODEL, kind="model", group="Models",
                  label="Fallback",
                  help="Tried once when the complex tier keeps failing with a temporary provider error.")
