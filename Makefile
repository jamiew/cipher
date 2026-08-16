PORT ?= 8765

.PHONY: help analyze chop serve all test check

help:
	@echo "usage:"
	@echo "  make analyze INPUT='song.mp3'           analyze a file or url"
	@echo "  make chop TARGET='<slug-or-dir>'         chop stems into samples (MODE=all|grid|oneshots|loops|highlights)"
	@echo "  make chop ALL=1                          chop every analyzed song"
	@echo "  make serve                               open the newest report in your browser (PORT=$(PORT))"
	@echo "  make all INPUT='song.mp3'                analyze then chop then serve"
	@echo "  make test                                run the rating-math smoke tests"
	@echo "  make check                               ruff lint + tests"

analyze:
	@test -n "$(INPUT)" || (echo "INPUT is required: make analyze INPUT='song.mp3'"; exit 1)
	./analyze.sh "$(INPUT)"

chop:
ifeq ($(ALL),1)
	./chop.sh --all $(if $(MODE),--mode $(MODE),)
else
	@test -n "$(TARGET)" || (echo "TARGET is required: make chop TARGET='<slug-or-dir>' (or ALL=1)"; exit 1)
	./chop.sh "$(TARGET)" $(if $(MODE),--mode $(MODE),)
endif

serve:
	./serve.sh

test:
	uv run python rate.test.py
	uv run python pipeline.test.py

check:
	uv run ruff check .
	uv run python rate.test.py
	uv run python pipeline.test.py

all: analyze chop serve
