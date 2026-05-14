PORT ?= 8765

.PHONY: help analyze chop serve all clean

help:
	@echo "usage:"
	@echo "  make analyze INPUT='song.mp3'           analyze a file or url"
	@echo "  make chop TARGET='<slug-or-dir>'         chop stems into samples (MODE=all|grid|oneshots|loops)"
	@echo "  make chop ALL=1                          chop every analyzed song"
	@echo "  make serve                               open the newest report in your browser (PORT=$(PORT))"
	@echo "  make all INPUT='song.mp3'                analyze then chop then serve"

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
	./analyze.sh --serve

all: analyze chop serve
