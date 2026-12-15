#!/usr/bin/env python3
"""Small hand-written mutation test of src/AgreementEvaluator.sol.

NEVER touches the working tree: the project is copied to a fresh temporary directory and every mutant is
applied, built and tested there. (An earlier version of this tool mutated src/ in place; a deployment made
from the tree while it ran picked up a mutant. Do not bring that back.)

For each mutant it runs the default `forge test` in the copy, records which suites notice, and prints the
length of the mutant's deployed bytecode. A mutant is "killed" when at least one test fails.

    python3 tools/mutation-test.py > verification-logs/mutation.txt
    python3 tools/mutation-test.py --save-bytecode <dir>    # also keep each mutant's build artifact
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

SRC = "src/AgreementEvaluator.sol"
ZERO = "        if (answerHash == bytes32(0)) revert EmptyAnswerHash();\n"
ESCROW_ONLY = "        if (msg.sender != address($.escrow)) revert Unauthorized();\n"

# (name, old, new, which occurrence of old)
MUTANTS = [
    ("reveal accepts a zero answer hash", ZERO, "", 0),
    ("submitTrusted accepts a zero answer hash", ZERO, "", 1),
    ("refunded job: revealed provider still gets an Outcome", "bool unjudged = s == State.Escalated && !trustedDelivered;", "bool unjudged = false;", 0),
    ("treasury receives half instead of 2 * half", "$.token.safeTransfer($.treasury, 2 * half)", "$.token.safeTransfer($.treasury, half)", 0),
    ("provider B paid on any reveal after escalation", "matched[1] = j.revealed[1] && j.answerHash[1] == finalHash;", "matched[1] = j.revealed[1];", 0),
    ("commit allowed at the commit deadline", "if (block.timestamp >= j.commitDeadline) revert DeadlinePassed();", "if (block.timestamp > j.commitDeadline) revert DeadlinePassed();", 0),
    ("settlement uses the current fee, not the snapshot", "uint16 fee = j.feeBps;", "uint16 fee = $.feeBps;", 0),
    ("afterAction callable by anyone", ESCROW_ONLY, "", 1),
    ("finalize tries to pay after escrow expiry", "bool pay = funded && block.timestamp < ej.expiredAt && ", "bool pay = funded && ", 0),
    ("trusted answer allowed at the trusted deadline", "if (block.timestamp >= uint256(j.revealDeadline) + $.trustedWindow) revert DeadlinePassed();", "if (block.timestamp > uint256(j.revealDeadline) + $.trustedWindow) revert DeadlinePassed();", 0),
    ("commitment not bound to the provider", "return computeCommitment(block.chainid, address(this), jobId, provider, answerHash, salt);", "return computeCommitment(block.chainid, address(this), jobId, address(0), answerHash, salt);", 0),
    ("second reveal allowed", "        if (j.revealed[i]) revert AlreadyDone();\n", "", 0),
    ("half fee doubled", "return (price * feeBps_) / 20000;", "return (price * feeBps_) / 10000;", 0),
    ("reveal allowed while the other provider can still commit", "        if (s == State.Open && block.timestamp < j.commitDeadline) revert RevealNotOpen();\n", "", 0),
    ("anyone counts as provider A", "        revert Unauthorized();\n    }\n\n    /// @dev A reveal is missing", "        return 0;\n    }\n\n    /// @dev A reveal is missing", 0),
    ("budget must exceed the charges by one", "if (required > p.budget) revert", "if (required >= p.budget) revert", 0),
    ("finalize does not store the terminal state", "        j.state = end;\n", "", 0),
    ("trusted provider check removed", "        if (msg.sender != j.trustedProvider) revert Unauthorized();\n", "", 0),
    ("job never refunded to the client", '        if (funded) $.escrow.reject(jobId, bytes32(uint256(end)), "");\n', "", 0),
    ("upgrade open to anyone", "function _authorizeUpgrade(address newImplementation) internal override onlyOwner {}", "function _authorizeUpgrade(address newImplementation) internal override {}", 0),
    ("initialize can be repeated", ") external initializer {", ") external {", 0),
]


def nth_replace(text: str, old: str, new: str, n: int) -> str:
    idx = -1
    for _ in range(n + 1):
        idx = text.index(old, idx + 1)
    return text[:idx] + new + text[idx + len(old):]


def code_length(root: str) -> int:
    """Hex characters of AgreementEvaluator's deployed bytecode in the copy's build output (without 0x)."""
    with open(os.path.join(root, "out/AgreementEvaluator.sol/AgreementEvaluator.json"), encoding="utf-8") as handle:
        return len(json.load(handle)["deployedBytecode"]["object"]) - 2


def main() -> int:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    top = tempfile.mkdtemp(prefix="vw-mutation-")
    root = os.path.join(top, "contracts")
    ignore = shutil.ignore_patterns("out*", "cache*", "broadcast", "deployments", "crytic-export", "verification-logs")
    shutil.copytree(here, root, ignore=ignore)
    os.makedirs(os.path.join(root, "cache"), exist_ok=True)
    # the unit suite reads ../client/vectors.json (read only)
    os.makedirs(os.path.join(top, "client"))
    shutil.copy(os.path.join(here, "..", "client", "vectors.json"), os.path.join(top, "client", "vectors.json"))
    save = sys.argv[sys.argv.index("--save-bytecode") + 1] if "--save-bytecode" in sys.argv else None
    src = os.path.join(root, SRC)
    original = open(src, encoding="utf-8").read()
    for name, old, _, n in MUTANTS:
        if original.count(old) <= n:
            print(f"mutation target missing in the source: {name}")
            return 1
    base = subprocess.run(["forge", "test"], cwd=root, capture_output=True, text=True)
    if base.returncode != 0:
        print("the unmutated copy does not pass forge test; fix that first")
        print((base.stdout + base.stderr)[-3000:])
        return 1
    print(f"unmutated source: all tests pass, deployed bytecode {code_length(root)} hex chars")
    sys.stdout.flush()
    killed = 0
    for name, old, new, n in MUTANTS:
        open(src, "w", encoding="utf-8").write(nth_replace(original, old, new, n))
        run = subprocess.run(["forge", "test"], cwd=root, capture_output=True, text=True)
        out = run.stdout + run.stderr
        if "Compiler run failed" in out:
            print(f"BUILD-ERROR  {name}")
            continue
        failing = sorted(set(re.findall(r"\[FAIL[^\]]*\] (\w+)", out)))
        suites = sorted(set(re.findall(r"Encountered \d+ failing tests? in [\w/.]+:(\w+)", out)))
        size = code_length(root)
        if save:
            os.makedirs(save, exist_ok=True)
            shutil.copy(
                os.path.join(root, "out/AgreementEvaluator.sol/AgreementEvaluator.json"),
                os.path.join(save, f"mutant-{MUTANTS.index((name, old, new, n)) + 1:02d}.json"),
            )
        if run.returncode != 0 and failing:
            killed += 1
            print(f"KILLED       {name}: {len(failing)} failing test(s) in {', '.join(suites)} [bytecode {size}]")
        else:
            print(f"SURVIVED     {name} [bytecode {size}]")
        sys.stdout.flush()
    shutil.rmtree(top, ignore_errors=True)
    print(f"{killed}/{len(MUTANTS)} mutants killed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
