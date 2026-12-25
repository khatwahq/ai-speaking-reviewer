PYTHON ?= $(shell test -x .venv/bin/python && echo .venv/bin/python || echo python3)

.PHONY: voice-check
# The Khatwa voice on 40 made-up readings: make voice-check PROVIDER=anthropic|deepseek|openai|fake
# A real provider needs its key in the environment and costs a few cents.
voice-check:
	@PYTHONPATH=src $(PYTHON) scripts/voice_check.py "$(PROVIDER)"
