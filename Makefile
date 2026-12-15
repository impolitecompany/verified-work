.PHONY: test contracts client auditor ci

contracts:
	cd contracts && forge build && forge test

client:
	cd client && uv run pytest -q

auditor:
	cd auditor && uv run pytest -q

test: contracts client auditor

ci: test
