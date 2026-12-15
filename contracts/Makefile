# Verified work market: contracts. Run from contracts/.
# Nothing here deploys or broadcasts. `deploy-dry-run` simulates against an anvil it starts and stops itself.

ECHIDNA ?= echidna
HALMOS  ?= uvx halmos
SLITHER ?= uvx --from slither-analyzer slither

.PHONY: build test fmt fmt-check ci gas storage-check storage-snapshot \
        fuzz-deep fuzz-stats echidna echidna-reach halmos smt slither deploy-dry-run upgrade-dry-run mutation

build:
	forge build

# Default suite: unit, regression, adversarial, upgrade tests and the invariant suite at 256 runs x depth 100.
test:
	forge test

fmt:
	forge fmt

fmt-check:
	forge fmt --check

# What must pass before every commit.
ci: fmt-check build test storage-check

# Execution gas of openJob / commit / reveal / finalize as fresh transactions.
gas:
	forge test --match-contract GasTest -vv

# Fails if the ERC-7201 storage layout of AgreementEvaluator differs from storage-layout.snapshot.json.
storage-check: build
	python3 tools/storage-layout.py --check storage-layout.snapshot.json

# Only after a reviewed, append-only layout change.
storage-snapshot: build
	python3 tools/storage-layout.py > storage-layout.snapshot.json

# Heavy stateful campaign (profile `deep` in foundry.toml), with call-distribution statistics.
fuzz-deep:
	rm -f cache/invariant-stats.csv
	FOUNDRY_PROFILE=deep INVARIANT_STATS=1 forge test --match-path 'test/invariant/*'
	./tools/invariant-stats.sh cache/invariant-stats.csv

# Call-distribution statistics of the default-depth invariant run.
fuzz-stats:
	rm -f cache/invariant-stats.csv
	INVARIANT_STATS=1 forge test --match-path 'test/invariant/*'
	./tools/invariant-stats.sh cache/invariant-stats.csv

# Echidna property campaign (500k calls) on the same differential harness.
echidna:
	$(ECHIDNA) . --contract EchidnaMarket --config test/echidna/echidna.yaml

# Reachability canaries: these properties are expected to FAIL, proving the campaign reaches every outcome.
echidna-reach:
	-$(ECHIDNA) . --contract EchidnaReach --config test/echidna/echidna.yaml --test-limit 50000

# Symbolic proofs (test/symbolic, check_ prefix). Uses its own build directory (profile `halmos`).
halmos:
	FOUNDRY_PROFILE=halmos $(HALMOS) --forge-build-out out-halmos --match-contract Symbolic --loop 3 \
		--solver-timeout-assertion 600000 --solver-timeout-branching 2000

# solc SMTChecker (CHC) on AgreementEvaluator alone. Needs a z3 that solc can load; see VERIFICATION.md.
smt:
	FOUNDRY_PROFILE=smt forge build --force src/AgreementEvaluator.sol

slither:
	$(SLITHER) . --skip-clean --filter-paths "lib/|vendor/|test/|script/" --exclude-informational --exclude-optimization || true

deploy-dry-run:
	./tools/deploy-dry-run.sh

# Simulates script/Upgrade.s.sol (new implementation + upgradeToAndCall) on an anvil it starts and stops.
upgrade-dry-run:
	./tools/upgrade-dry-run.sh

# Mutation test of the default suite. Works in a temporary copy; never touches this tree.
mutation:
	python3 tools/mutation-test.py
