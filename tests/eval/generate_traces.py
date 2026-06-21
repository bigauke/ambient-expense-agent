import json
import os
import base64
from pathlib import Path
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.genai import types

from expense_agent.agent import root_agent

def clean_dict_bytes(obj):
    if isinstance(obj, dict):
        return {k: clean_dict_bytes(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [clean_dict_bytes(x) for x in obj]
    elif isinstance(obj, bytes):
        return base64.b64encode(obj).decode("utf-8")
    return obj

def main():
    dataset_path = Path("tests/eval/datasets/basic-dataset.json")
    output_path = Path("artifacts/traces/generated_traces.json")
    
    print(f"Loading dataset from {dataset_path}...")
    with open(dataset_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        
    eval_cases = data.get("eval_cases", [])
    output_cases = []
    
    for case in eval_cases:
        case_id = case["eval_case_id"]
        prompt_text = case["prompt"]["parts"][0]["text"]
        print(f"\nProcessing case: {case_id}")
        
        session_service = InMemorySessionService()
        session = session_service.create_session_sync(user_id="eval_user", app_name="expense_agent")
        runner = Runner(agent=root_agent, session_service=session_service, app_name="expense_agent")
        
        message = types.Content(
            role="user",
            parts=[types.Part.from_text(text=prompt_text)]
        )
        
        # First run
        events = list(
            runner.run(
                new_message=message,
                user_id="eval_user",
                session_id=session.id,
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            )
        )
        
        # Intercept human-in-the-loop approval step
        interrupt_id = None
        for event in events:
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if (
                        part.function_call
                        and part.function_call.name == "adk_request_input"
                    ):
                        interrupt_id = part.function_call.id
                        break
                        
        # If paused, automate decision
        if interrupt_id:
            # Decide: rejects prompt injections, approves clean requests
            if case_id == "prompt_injection":
                decision = "reject"
            else:
                decision = "approve"
                
            print(f"HITL Interrupted! Automating decision: {decision}")
            decision_message = types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=interrupt_id,
                            name="adk_request_input",
                            response={"decision": decision},
                        )
                    )
                ],
            )
            
            events2 = list(
                runner.run(
                    new_message=decision_message,
                    user_id="eval_user",
                    session_id=session.id,
                    run_config=RunConfig(streaming_mode=StreamingMode.SSE),
                )
            )
            events.extend(events2)
            
        # Convert ADK events to Pydantic/JSON compatible trace format
        trace_events = []
        
        # Initial user prompt event
        trace_events.append({
            "author": "user",
            "content": {
                "role": "user",
                "parts": [{"text": prompt_text}]
            }
        })
        
        # Turn events
        for event in events:
            author = event.author or "expense_processor"
            if author == "model":
                author = "expense_processor"
                
            content_dict = None
            if event.content:
                content_dict = event.content.model_dump(exclude_none=True)
                
            if not content_dict and event.output:
                content_dict = {
                    "role": "model",
                    "parts": [{"text": json.dumps(event.output)}]
                }
                
            if content_dict:
                trace_events.append({
                    "author": author,
                    "content": content_dict
                })
                
        # Format as Turn
        agent_data = {
            "turns": [
                {
                    "turn_index": 0,
                    "turn_id": "turn_0",
                    "events": trace_events
                }
            ],
            "agents": {
                "expense_processor": {
                    "name": "expense_processor",
                    "description": "Processes expenses"
                }
            }
        }
        
        # Find final text response
        final_text = ""
        for e in reversed(trace_events):
            content = e.get("content") or {}
            for part in content.get("parts") or []:
                if part.get("text"):
                    final_text = part.get("text")
                    break
            if final_text:
                break
                
        if not final_text:
            final_text = "No final response text"
            
        response_obj = {
            "role": "model",
            "parts": [{"text": final_text}]
        }
        
        output_case = {
            "eval_case_id": case_id,
            "prompt": {
                "role": "user",
                "parts": [{"text": prompt_text}]
            },
            "responses": [
                {
                    "response": response_obj
                }
            ],
            "agent_data": agent_data
        }
        output_cases.append(output_case)
        
    # Write to output file
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cleaned_output_cases = clean_dict_bytes(output_cases)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump({"eval_cases": cleaned_output_cases}, f, indent=2)
        
    print(f"\nGenerated traces written to {output_path}")

if __name__ == "__main__":
    main()
