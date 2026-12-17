.PHONY: dev test check up down

dev:            ## run on a throwaway data directory with the sample fixture
	PM_DATA_DIR=$$(mktemp -d) sh -c 'pm init --confirm-storage && pm import fixtures/sample-learning.pm-bundle.jsonl --apply --as-human --yes && pm serve --port 8080'

test:
	python -m pytest -q

check: test
	sh scripts/check-no-private.sh

up:
	docker compose up -d --build

down:
	docker compose down
