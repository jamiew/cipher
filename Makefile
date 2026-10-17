.PHONY: serve test check

serve:
	./serve.sh

test:
	uv run pytest

check:
	uv run ruff check .
	uv run basedpyright
	uv run pytest
