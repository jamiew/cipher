.PHONY: serve app test check promo

serve:
	./serve.sh

app:
	./app.sh

# The promo page, from one song analyzed into .build/tour and the two demo videos in .build/
promo:
	uv run python packaging/promo.py .build/tour

test:
	uv run pytest

check:
	uv run python check_repo.py
	uv run ruff check .
	uv run ruff format --check .
	uv run basedpyright
	uv run pytest
