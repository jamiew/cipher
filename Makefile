.PHONY: serve app test check promo

serve:
	./serve.sh

app:
	./app.sh

# Use reviewed two-bar WAVs and both demo edits. Inline audio works from file://.
promo: .build/Cipher-landscape.mp4 .build/Cipher-portrait.mp4 .build/drums.wav .build/bass.wav .build/other.wav
	mkdir -p dist/promo
	cp packaging/promo.html dist/promo/index.html
	cp docs/cipher-banner.jpg assets/icon.png assets/hato-listening.png $(filter %.mp4,$^) dist/promo/
	uv run --no-project python -c 'import base64,json,pathlib,sys; print("const samples =",json.dumps({p.stem:base64.b64encode(p.read_bytes()).decode() for p in map(pathlib.Path,sys.argv[1:])}))' $(filter %.wav,$^) > dist/promo/samples.js

test:
	uv run pytest

check:
	uv run python check_repo.py
	uv run ruff check .
	uv run ruff format --check .
	uv run basedpyright
	uv run pytest
