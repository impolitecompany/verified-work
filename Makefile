# Every component's checks. Needs Foundry (forge) and uv.
.PHONY: ci contracts client service auditor

ci: contracts client service auditor

contracts:
	cd contracts && forge fmt --check && forge test

client:
	cd client && uv run ruff check . && uv run mypy --strict src && uv run pytest -q

service:
	cd service && uv run ruff check . && uv run mypy --strict src && uv run pytest -q

auditor:
	cd auditor && uv run ruff check . && uv run mypy --strict vw_auditor && uv run pytest -q
