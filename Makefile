# One entry point. The loop and CI both call `make check`; if it is green the
# round is shippable, and if it is not the round does not land.
.PHONY: check test lint fmt test-docker

check: lint test

test:
	uv run pytest packages services cli -q -m "not docker"

# Anything needing a real multi-gigabyte image. Never runs in CI.
test-docker:
	uv run pytest packages services cli -q -m docker

lint:
	uv run ruff check .
	uv run ruff format --check .

fmt:
	uv run ruff format .
	uv run ruff check --fix .
