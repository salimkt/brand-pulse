setup:
	uv venv -p 3.12 .venv && uv pip install -p .venv -r requirements.txt
run:
	.venv/bin/uvicorn app.api:app --reload --port 8000
test:
	.venv/bin/python -m pytest -q
