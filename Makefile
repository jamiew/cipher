.PHONY: serve app test check

serve:
	./serve.sh

app:
	./app.sh

test:
	uv run pytest

check:
	uv run python check_repo.py
	uv run ruff check .
	uv run ruff format --check .
	uv run basedpyright
	uv run pytest
