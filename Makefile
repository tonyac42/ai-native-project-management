.PHONY: dev test check up down

PYTHON ?= python3

dev:            ## run on a throwaway data directory with the sample fixture
	PM_DATA_DIR=$$(mktemp -d) sh -c 'pm init --confirm-storage && pm sample load --as-human --yes && pm serve --port 8080'

test:
	$(PYTHON) -m pytest -q

check: test
	sh scripts/check-no-private.sh --history

up:
	docker compose up -d --build

down:
	docker compose down
