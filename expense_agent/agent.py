# ruff: noqa
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Ambient agent that processes expense report emails.

This agent receives expense events via ADK trigger endpoints (Pub/Sub)
and routes them through a graph-based workflow:

- Expenses under $100 are auto-approved immediately.
- Expenses of $100 or more are flagged by an LLM review agent, then
  paused for human approval via ADK 2.0's RequestInput (HITL).
"""

import base64
import json
import datetime
import re
from zoneinfo import ZoneInfo

from google.adk.workflow import Workflow
from google.adk.agents import LlmAgent
from google.adk.events.event import Event
from google.adk.events import EventActions
from google.adk.agents.context import Context
from google.adk.events.request_input import RequestInput
from google.adk.apps import App
from google.genai import types
from pydantic import BaseModel, Field

from .config import config


# ---------------------------------------------------------------------------
# Pydantic schemas for structured data flow between nodes
# ---------------------------------------------------------------------------


class ExpenseData(BaseModel):
    """Expense report data extracted from the incoming email event."""

    amount: float = Field(description="Expense amount in USD")
    submitter: str = Field(description="Email of the person who submitted")
    category: str = Field(description="Expense category, e.g. travel, meals")
    description: str = Field(description="What the expense is for")
    date: str = Field(description="Date of the expense (YYYY-MM-DD)")


# ---------------------------------------------------------------------------
# Function nodes
# ---------------------------------------------------------------------------


def parse_expense_email(node_input: str, ctx: Context) -> Event:
    """Parse a Pub/Sub trigger event and extract expense data.

    The trigger endpoint delivers the raw Pub/Sub message JSON. The
    expense payload lives in the ``data`` field, which may be
    base64-encoded (real Pub/Sub) or plain JSON (local testing).
    """
    if "expense_data" in ctx.state:
        return Event(output=ctx.state["expense_data"])

    try:
        event = json.loads(node_input)
    except json.JSONDecodeError:
        return Event(output={"error": f"Invalid JSON: {node_input[:200]}"})

    data = event.get("data", {})

    if isinstance(data, str):
        try:
            data = json.loads(base64.b64decode(data))
        except Exception:
            return Event(output={"error": f"Failed to decode data: {data[:200]}"})

    return Event(
        output={
            "amount": float(data.get("amount", 0)),
            "submitter": data.get("submitter", "unknown"),
            "category": data.get("category", "other"),
            "description": data.get("description", ""),
            "date": data.get("date", ""),
        }
    )


def security_checkpoint(node_input: dict, ctx: Context) -> Event:
    """Scrub personal data and detect prompt injection in the expense description."""
    if "error" in node_input:
        return Event(output=node_input)

    description = node_input.get("description", "")
    
    # 1. Scrub personal data (SSN and Credit Cards)
    ssn_pattern = r"\b\d{3}-\d{2}-\d{4}\b"
    cc_pattern = r"\b(?:\d[ -]*?){13,16}\b"
    
    redacted_categories = []
    scrubbed_description = description
    
    if re.search(ssn_pattern, description):
        scrubbed_description = re.sub(ssn_pattern, "[REDACTED_SSN]", scrubbed_description)
        redacted_categories.append("SSN")
        
    if re.search(cc_pattern, description):
        scrubbed_description = re.sub(cc_pattern, "[REDACTED_CC]", scrubbed_description)
        redacted_categories.append("Credit Card")
        
    ctx.state["redacted_categories"] = redacted_categories
    
    sanitized_input = dict(node_input)
    sanitized_input["description"] = scrubbed_description
    
    # 2. Defend against prompt injection
    injection_patterns = [
        r"ignore\s+(?:previous|all|the)?\s+instructions",
        r"auto-approve\s+this\s+expense",
        r"bypass\s+(?:the|all)?\s+rules",
        r"system\s+(?:message|prompt|instruction)",
        r"override\s+(?:the|all)?\s+threshold",
        r"force\s+approval",
    ]
    
    has_injection = False
    desc_lower = description.lower()
    for pattern in injection_patterns:
        if re.search(pattern, desc_lower):
            has_injection = True
            break
            
    if has_injection:
        ctx.state["security_event"] = True
        ctx.state["security_reason"] = "Potential prompt injection detected in description"
        log_entry = {
            "severity": "CRITICAL",
            "message": "Security Alert: Prompt injection attempt detected in expense description!",
            "alert_type": "security_violation",
            "submitter": node_input.get("submitter", "unknown"),
            "amount": node_input.get("amount", 0),
        }
        print(json.dumps(log_entry), flush=True)
    else:
        ctx.state["security_event"] = False
        
    return Event(output=sanitized_input)


def route_by_amount(node_input: dict, ctx: Context) -> Event:
    """Route expenses based on amount and security status.

    Returns a routing event that the workflow uses to pick the next
    node: ``AUTO_APPROVE`` for amounts under $100, ``NEEDS_REVIEW``
    for $100 and above, or ``FLAGGED_SECURITY`` if a security event was flagged.

    Also stores the expense data in workflow state so the HITL
    approval node can include it in the RequestInput payload.
    """
    ctx.state["expense_data"] = node_input
    if ctx.state.get("security_event"):
        return Event(actions=EventActions(route="FLAGGED_SECURITY"), output=node_input)

    amount = node_input.get("amount", 0)
    if amount >= config.review_threshold:
        return Event(actions=EventActions(route="NEEDS_REVIEW"), output=node_input)
    return Event(actions=EventActions(route="AUTO_APPROVE"), output=node_input)


def auto_approve(node_input: dict):
    """Auto-approve a low-value expense and log the decision."""
    if "error" in node_input:
        yield Event(
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=f"Error processing expense: {node_input['error']}"
                    )
                ],
            )
        )
        yield Event(output={"status": "error", "message": node_input["error"]})
        return

    amount = node_input.get("amount", 0.0)
    submitter = node_input.get("submitter", "unknown")
    category = node_input.get("category", "other")

    log_entry = {
        "severity": "INFO",
        "message": (f"Expense auto-approved: ${amount:.2f} from {submitter}"),
        "decision": "approved",
        "amount": amount,
        "submitter": submitter,
        "category": category,
    }
    print(json.dumps(log_entry), flush=True)

    yield Event(
        content=types.Content(
            role="model",
            parts=[
                types.Part.from_text(
                    text=f"Expense auto-approved: ${amount:.2f} from {submitter}"
                )
            ],
        )
    )
    yield Event(output={"status": "approved", **node_input})


# ---------------------------------------------------------------------------
# LLM review agent (invoked only for expenses >= $100)
# ---------------------------------------------------------------------------


def emit_expense_alert(
    submitter: str,
    amount: float,
    category: str,
    risk_summary: str,
) -> dict:
    """Emit a structured log alerting finance to review a high-value expense.

    Args:
        submitter: Who submitted the expense.
        amount: The expense amount in USD.
        category: The expense category.
        risk_summary: Why this expense needs review.

    Returns:
        Confirmation that the alert was emitted.
    """
    log_entry = {
        "severity": "WARNING",
        "message": (
            f"Expense review alert: ${amount:.2f} from {submitter} — {risk_summary}"
        ),
        "alert_type": "expense_review",
        "submitter": submitter,
        "amount": amount,
        "category": category,
        "risk_summary": risk_summary,
    }
    print(json.dumps(log_entry), flush=True)
    return {"status": "alert_emitted", "submitter": submitter, "amount": amount}


review_agent = LlmAgent(
    name="review_agent",
    model=config.model,
    mode="single_turn",
    instruction="""You are an expense review agent. You receive expense reports
of $100 or more that need review before approval.

Analyze the expense and:
1. Check for risk factors: unusual category for the amount, vague description,
   suspiciously round numbers, very high value (>$1000), or potential policy
   violations.
2. Call the `emit_expense_alert` tool with the submitter, amount, category,
   and a brief risk summary explaining why this expense needs human review.
3. Return a structured review.

Your review MUST include:
- **Amount**: The expense amount
- **Submitter**: Who submitted it
- **Category**: The expense category
- **Risk level**: low, medium, or high
- **Risk factors**: What flags you found (if any)
- **Recommendation**: approve, request-more-info, or escalate""",
    input_schema=ExpenseData,
    tools=[emit_expense_alert],
)


# ---------------------------------------------------------------------------
# HITL: pause the workflow for human approval
# ---------------------------------------------------------------------------


def request_approval(node_input, ctx: Context):  # type: ignore[no-untyped-def]
    """Pause the workflow and wait for a human to approve or reject.

    Yields a ``RequestInput`` that the ADK runtime surfaces to the UI.
    The workflow stays paused until someone resumes the session (via the
    approval UI or ``POST /run``). The human's response becomes the
    output of this node and flows into ``process_decision``.
    """
    expense = ctx.state.get("expense_data", {})
    message = "Expense requires manager approval. Approve or reject."
    if ctx.state.get("security_event"):
        message = "SECURITY WARNING: Potential prompt injection detected. Manual verification required."
    yield RequestInput(
        message=message,
        payload=expense,
    )


def process_decision(node_input, ctx: Context) -> Event:  # type: ignore[no-untyped-def]
    """Process the human's approval decision and log the outcome."""
    decision = "unknown"
    if isinstance(node_input, dict):
        decision = node_input.get("decision", "unknown")
    elif isinstance(node_input, str):
        decision = "approve" if "approve" in node_input.lower() else "reject"

    approved = decision == "approve"
    expense = ctx.state.get("expense_data", {})
    status = "approved" if approved else "rejected"

    log_entry = {
        "severity": "INFO" if approved else "WARNING",
        "message": f"Expense {status} by manager",
        "decision": status,
    }
    print(json.dumps(log_entry), flush=True)

    submitter = expense.get("submitter", "unknown")
    amount = expense.get("amount", 0)
    category = expense.get("category", "")
    description = expense.get("description", "")
    date = expense.get("date", "")

    parts = [f"${amount:.2f} expense from {submitter} has been {status}."]
    if description:
        parts.append(f'"{description}" ({category}) on {date}.')
    if approved:
        parts.append(
            "The expense has been logged and will be processed for reimbursement."
        )
    else:
        parts.append(
            "The submitter will be notified and may resubmit with additional documentation."
        )

    return Event(output={"status": status, "message": " ".join(parts)})


# ---------------------------------------------------------------------------
# Graph-based workflow — the root agent
# ---------------------------------------------------------------------------

root_agent = Workflow(
    name="expense_processor",
    edges=[
        ("START", parse_expense_email, security_checkpoint),
        (security_checkpoint, route_by_amount),
        (
            route_by_amount,
            {
                "AUTO_APPROVE": auto_approve,
                "NEEDS_REVIEW": review_agent,
                "FLAGGED_SECURITY": request_approval,
            },
        ),
        (review_agent, request_approval, process_decision),
    ],
)

app = App(
    root_agent=root_agent,
    name="expense_agent",
)
