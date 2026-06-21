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
import os
import logging
import json
import google.auth
from fastapi import FastAPI, Request, Response, status
from google.adk.cli.fast_api import get_fast_api_app, create_session_service_from_options
from google.adk.runners import Runner
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.genai import types

from expense_agent.agent import root_agent
from expense_agent.app_utils.telemetry import setup_telemetry
from expense_agent.app_utils.typing import Feedback

# Configure standard Python logging for console logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

setup_telemetry()

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",") if os.getenv("ALLOW_ORIGINS") else None
)

# Artifact bucket for ADK (created by Terraform, passed via env var)
logs_bucket_name = os.environ.get("LOGS_BUCKET_NAME")

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Configure per-agent local SQLite database pointing to the shared sessions.db path
db_path = os.path.join(AGENT_DIR, "expense_agent", ".adk", "sessions.db")
os.makedirs(os.path.dirname(db_path), exist_ok=True)
session_service_uri = f"sqlite:///{db_path}"

# Construct the sharing session service
session_service = create_session_service_from_options(
    base_dir=AGENT_DIR,
    session_service_uri=session_service_uri,
)

artifact_service_uri = f"gs://{logs_bucket_name}" if logs_bucket_name else None

app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
    artifact_service_uri=artifact_service_uri,
    allow_origins=allow_origins,
    session_service_uri=session_service_uri,
    otel_to_cloud=False,  # disabled cloud telemetry
)
app.title = "ambient-expense-agent"
app.description = "API for interacting with the Agent ambient-expense-agent"

# Construct the runner globally using the same session service
runner = Runner(
    agent=root_agent,
    session_service=session_service,
    app_name="expense_agent",
)


@app.post("/feedback")
def collect_feedback(feedback: Feedback) -> dict[str, str]:
    """Collect and log feedback.

    Args:
        feedback: The feedback data to log

    Returns:
        Success message
    """
    logger.info(f"Feedback received: {feedback.model_dump()}")
    return {"status": "success"}


@app.post("/pubsub")
async def handle_pubsub(request: Request):
    """Endpoint for GCP Pub/Sub push triggers.

    Accepts Pub/Sub messages, normalizes the subscription path down to a short name,
    initializes the workflow session using the message ID, and feeds the payload
    into the workflow.
    """
    try:
        body = await request.json()
    except Exception as e:
        logger.error(f"Failed to parse JSON body: {e}")
        return Response(status_code=status.HTTP_400_BAD_REQUEST, content="Invalid JSON")

    # Pub/Sub payload structure:
    # {
    #   "message": {
    #     "data": "...",
    #     "messageId": "...",
    #     "publishTime": "..."
    #   },
    #   "subscription": "projects/my-project/subscriptions/my-subscription-name"
    # }
    
    subscription = body.get("subscription", "")
    # Normalize subscription path down to short name to keep session records readable
    normalized_sub_name = subscription.split("/")[-1] if subscription else "expense_subscription"
    
    message = body.get("message")
    if not isinstance(message, dict):
        # Fallback to checking top level if flat payload
        message = body

    message_id = message.get("messageId", message.get("message_id"))
    if not message_id:
        import uuid
        message_id = str(uuid.uuid4())
        
    data = message.get("data")
    if data is None:
        logger.error("Pub/Sub message contains no data field")
        return Response(status_code=status.HTTP_400_BAD_REQUEST, content="Missing message.data")

    # Rebuild the event payload structure so parse_expense_email can correctly find data
    payload_to_feed = {
        "data": data
    }

    try:
        # Retrieve or create session using normalized subscription name as user_id
        # and message_id as the session_id
        session = await session_service.get_session(
            app_name="expense_agent",
            user_id=normalized_sub_name,
            session_id=message_id,
        )
        if not session:
            session = await session_service.create_session(
                user_id=normalized_sub_name,
                app_name="expense_agent",
                session_id=message_id,
            )

        new_message = types.Content(
            role="user",
            parts=[types.Part.from_text(text=json.dumps(payload_to_feed))],
        )

        logger.info(f"Triggering workflow for subscription: {normalized_sub_name}, session: {message_id}")

        # Execute the workflow by running the runner generator
        events = []
        async for event in runner.run_async(
            user_id=normalized_sub_name,
            session_id=session.id,
            new_message=new_message,
            run_config=RunConfig(streaming_mode=StreamingMode.NONE),
        ):
            events.append(event)

        logger.info(f"Workflow execution completed. Event count: {len(events)}")
        return {
            "status": "triggered",
            "session_id": session.id,
            "events_processed": len(events),
        }
    except Exception as e:
        logger.exception(f"Error executing workflow: {e}")
        return Response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=f"Workflow execution error: {e}",
        )


# Main execution
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
