"""Autonomous Plan -> Execute -> Verify Task Engine."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Callable

from google import genai
from google.genai import types

from autonomy.router_and_guard import AuditLogger, BudgetAndCircuitBreaker, ModelRouter
from config import JarvisConfig
from memory_engine import MemoryEngine
from safety import ApprovalRequest, SafetyError, SafetyGate, SafetyTier

logger = logging.getLogger(__name__)


class TaskRunner:
    """Executes multi-step goals via Plan -> Execute -> Verify with budget, step, and Tier-3 guardrails."""

    def __init__(
        self,
        config: JarvisConfig,
        memory: MemoryEngine,
        safety: SafetyGate,
        router: ModelRouter,
        budget: BudgetAndCircuitBreaker,
        audit: AuditLogger,
        tool_provider: Callable[[], dict[str, Any]],
        tier_classifier: Callable[[str, dict[str, Any]], SafetyTier],
        client: genai.Client | None = None,
    ) -> None:
        self.config = config
        self.memory = memory
        self.safety = safety
        self.router = router
        self.budget = budget
        self.audit = audit
        self._tool_provider = tool_provider
        self._tier_classifier = tier_classifier
        self.client = client

    @staticmethod
    def _extract_json_array(raw: str) -> list[dict[str, Any]]:
        match = re.search(r"\[[\s\S]*\]", raw)
        if not match:
            return []
        try:
            parsed = json.loads(match.group(0))
            return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            return []

    async def _plan_goal(self, goal: str, max_steps: int) -> tuple[list[dict[str, Any]], float]:
        """Use GEMINI_REASONING_MODEL to decompose goal into a numbered JSON checklist."""
        if self.client is None:
            return ([{"step": 1, "action": goal, "tool": "", "args": {}, "verify": "Check output"}], 0.0)

        model = self.router.select_model(
            complexity="reasoning",
            budget_exceeded=self.budget.is_budget_exceeded(),
        )
        tool_names = sorted(self._tool_provider().keys())
        prompt = (
            f"Decompose this goal into at most {max_steps} concrete steps as a JSON array.\n"
            f"Available tools: {', '.join(tool_names)}\n"
            'Each item must have keys: "step" (int), "action" (str), "tool" (str), '
            '"args" (object), "verify" (str).\n'
            f"Goal: {goal}"
        )
        resp = await asyncio.to_thread(
            self.client.models.generate_content,
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.2),
        )
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        cost = self.budget.record_usage(model, in_tok, out_tok, source="task_plan")

        plan = self._extract_json_array(resp.text or "")
        return plan[:max_steps], cost

    async def _diagnose_retry(
        self,
        step: dict[str, Any],
        error_msg: str,
    ) -> tuple[dict[str, Any] | None, float]:
        """Escalate to reasoning model to adjust tool args after a step failure."""
        if self.client is None:
            return None, 0.0
        model = self.router.select_model(
            complexity="reasoning",
            failed_previously=True,
            budget_exceeded=self.budget.is_budget_exceeded(),
        )
        prompt = (
            f"Step failed: {json.dumps(step)}\nError: {error_msg}\n"
            'Return a single JSON object with adjusted "tool" and "args" to retry, or {} if unrecoverable.'
        )
        resp = await asyncio.to_thread(
            self.client.models.generate_content,
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.2),
        )
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        cost = self.budget.record_usage(model, in_tok, out_tok, source="task_retry_diagnose")

        match = re.search(r"\{[\s\S]*\}", resp.text or "")
        if not match:
            return None, cost
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict) and obj.get("tool"):
                return obj, cost
        except json.JSONDecodeError:
            pass
        return None, cost

    @staticmethod
    def _verify_step_result(result: Any) -> tuple[bool, str]:
        if isinstance(result, dict):
            if result.get("ok") is False or result.get("error"):
                return False, str(result.get("error", "Tool returned ok=False"))
            return True, "verified"
        if result is None:
            return False, "Tool returned None"
        return True, "verified"

    async def run_autonomous_task(
        self,
        goal: str,
        max_steps: int | None = None,
    ) -> dict[str, Any]:
        """Execute a goal via Plan -> Execute -> Verify with step, budget, and Tier-3 guardrails."""
        if self.budget.is_budget_exceeded():
            return {
                "ok": False,
                "status": "budget_exceeded",
                "error": "Daily INR budget cap exceeded; autonomous task aborted.",
            }

        step_cap = min(max_steps or self.config.autonomy_max_steps, self.config.autonomy_max_steps)
        run_id = self.memory.create_task_run(goal)
        self.audit.log_event("autonomous_task_start", {"run_id": run_id, "goal": goal, "max_steps": step_cap})

        plan, task_cost_inr = await self._plan_goal(goal, step_cap)
        if not plan:
            self.memory.update_task_run(run_id, "failed", "[]", "Planner produced no steps.", task_cost_inr)
            return {"ok": False, "run_id": run_id, "status": "failed", "error": "Empty plan."}

        self.memory.update_task_run(
            run_id,
            "running",
            "[]",
            "",
            task_cost_inr,
            plan_json=json.dumps(plan, ensure_ascii=False),
        )

        tools = self._tool_provider()
        executed_steps: list[dict[str, Any]] = []

        for idx, step in enumerate(plan, start=1):
            if idx > step_cap:
                summary = f"Aborted: reached AUTONOMY_MAX_STEPS ({step_cap})."
                self.memory.update_task_run(
                    run_id, "aborted_max_steps", json.dumps(executed_steps), summary, task_cost_inr
                )
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": "aborted_max_steps",
                    "steps": executed_steps,
                    "estimated_inr": round(task_cost_inr, 4),
                    "summary": summary,
                }

            if task_cost_inr >= self.config.autonomy_task_budget_inr or self.budget.is_budget_exceeded():
                summary = f"Aborted: reached task/daily INR budget cap (₹{task_cost_inr:.2f})."
                self.memory.update_task_run(
                    run_id, "aborted_budget", json.dumps(executed_steps), summary, task_cost_inr
                )
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": "aborted_budget",
                    "steps": executed_steps,
                    "estimated_inr": round(task_cost_inr, 4),
                    "summary": summary,
                }

            tool_name = str(step.get("tool", "")).strip()
            args = dict(step.get("args") or {})
            tier = self._tier_classifier(tool_name, args)

            if tier == SafetyTier.TIER_3_CRITICAL:
                req = ApprovalRequest(
                    action=f"autonomous:{tool_name}",
                    tier=tier,
                    reason=f"Autonomous task step {idx} requires explicit Tier-3 approval",
                    required_phrase="APPROVE ACTION",
                    details={"goal": goal, "tool": tool_name, "args": json.dumps(args)},
                )
                approved = await asyncio.to_thread(self.safety.request_approval, req)
                self.audit.log_event(
                    "autonomous_tier3_gate",
                    {"run_id": run_id, "step": idx, "tool": tool_name, "approved": approved},
                )
                if not approved:
                    summary = f"Paused/aborted at step {idx}: Tier-3 tool '{tool_name}' denied by user."
                    self.memory.update_task_run(
                        run_id, "blocked_tier3", json.dumps(executed_steps), summary, task_cost_inr
                    )
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "status": "blocked_tier3",
                        "steps": executed_steps,
                        "summary": summary,
                    }

            fn = tools.get(tool_name)
            if fn is None:
                err = f"Unknown tool '{tool_name}'"
                executed_steps.append({"step": idx, "tool": tool_name, "ok": False, "error": err})
                self.memory.update_task_run(run_id, "failed", json.dumps(executed_steps), err, task_cost_inr)
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": "failed",
                    "steps": executed_steps,
                    "summary": err,
                }

            step_ok = False
            last_err = ""
            last_res: Any = None
            cur_tool = tool_name
            cur_args = args

            for attempt in range(1, 4):  # initial attempt + up to 2 retries
                cur_fn = tools.get(cur_tool)
                if cur_fn is None:
                    last_err = f"Unknown tool '{cur_tool}'"
                    break
                try:
                    last_res = await asyncio.to_thread(cur_fn, **cur_args)
                    step_ok, verify_msg = self._verify_step_result(last_res)
                    if step_ok:
                        break
                    last_err = verify_msg
                except SafetyError as exc:
                    last_err = str(exc)
                    break
                except Exception as exc:
                    last_err = str(exc)

                if attempt < 3:
                    adjusted, diag_cost = await self._diagnose_retry(
                        {"step": idx, "tool": cur_tool, "args": cur_args},
                        last_err,
                    )
                    task_cost_inr += diag_cost
                    if adjusted and adjusted.get("tool"):
                        cur_tool = str(adjusted["tool"])
                        cur_args = dict(adjusted.get("args") or {})

            record = {
                "step": idx,
                "tool": cur_tool,
                "ok": step_ok,
                "attempts": attempt,
                "error": "" if step_ok else last_err,
            }
            executed_steps.append(record)
            self.audit.log_event("autonomous_step", {"run_id": run_id, **record})

            if not step_ok:
                summary = f"Step {idx} ({cur_tool}) failed after retries: {last_err}"
                self.memory.update_task_run(
                    run_id, "failed", json.dumps(executed_steps), summary, task_cost_inr
                )
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": "failed",
                    "steps": executed_steps,
                    "estimated_inr": round(task_cost_inr, 4),
                    "summary": summary,
                }

        summary = f"Completed {len(executed_steps)} steps successfully."
        self.memory.update_task_run(
            run_id, "completed", json.dumps(executed_steps), summary, task_cost_inr
        )
        self.audit.log_event("autonomous_task_complete", {"run_id": run_id, "steps": len(executed_steps)})
        return {
            "ok": True,
            "run_id": run_id,
            "status": "completed",
            "steps": executed_steps,
            "estimated_inr": round(task_cost_inr, 4),
            "summary": summary,
        }
