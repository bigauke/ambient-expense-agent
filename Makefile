# Makefile for Ambient Expense Agent

.PHONY: install playground test lint generate-traces grade

install:
	uv sync

playground:
	uv run uvicorn expense_agent.fast_api_app:app --host 127.0.0.1 --port 8080 --reload

test:
	uv run pytest

lint:
	uv run agents-cli lint --fix

generate-traces:
	uv run python tests/eval/generate_traces.py

grade:
	uv run agents-cli eval grade --config tests/eval/eval_config.yaml --traces artifacts/traces/generated_traces.json --output artifacts/eval_results/
