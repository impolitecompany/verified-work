#!/usr/bin/env python3
"""Prints the storage layout that upgrades of AgreementEvaluator must stay compatible with.

Two parts, both from `forge inspect ... storage-layout --json`, with compiler AST ids removed so that the
output is stable across compilations:

  evaluator_regular_storage   ordinary state variables of AgreementEvaluator (must stay empty: all state
                              is in the ERC-7201 namespace verifiedwork.storage.AgreementEvaluator)
  evaluator_namespaced_struct layout of EvaluatorStorage and of every type it contains (JobData etc.),
                              read through test/utils/StorageLayoutProbe.sol; slots are relative to the
                              namespace location

Usage: tools/storage-layout.py            print the layout as JSON
       tools/storage-layout.py --check F  compare with snapshot file F; exit 1 with a diff on any change
"""
import difflib
import json
import re
import subprocess
import sys


def inspect(name: str) -> dict:
    out = subprocess.run(
        ["forge", "inspect", name, "storage-layout", "--json"], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out[out.index("{"):])


def strip_ids(text: str) -> str:
    # t_struct(JobData)1234_storage -> t_struct(JobData)_storage; array lengths (t_array(t_bool)2_storage) are kept
    return re.sub(r"(t_(?:struct|contract|enum|userDefinedValueType)\([^()]*\))\d+", r"\1", text)


def normalise(layout: dict) -> dict:
    storage = [
        {"label": e["label"], "slot": e["slot"], "offset": e["offset"], "type": strip_ids(e["type"])}
        for e in layout.get("storage", [])
    ]
    types = {}
    for key, value in (layout.get("types") or {}).items():
        entry = {"label": value["label"], "numberOfBytes": value["numberOfBytes"]}
        for field in ("key", "value", "base"):
            if field in value:
                entry[field] = strip_ids(value[field])
        if "members" in value:
            entry["members"] = [
                {"label": m["label"], "slot": m["slot"], "offset": m["offset"], "type": strip_ids(m["type"])}
                for m in value["members"]
            ]
        types[strip_ids(key)] = entry
    return {"storage": storage, "types": dict(sorted(types.items()))}


def current() -> str:
    doc = {
        "namespace": "erc7201:verifiedwork.storage.AgreementEvaluator",
        "location": "0x874ebe994e6d2c07fbb55a09444140fa41bf9dd458c7028b932ea50e9343aa00",
        "evaluator_regular_storage": normalise(inspect("AgreementEvaluator"))["storage"],
        "evaluator_namespaced_struct": normalise(inspect("StorageLayoutProbe")),
    }
    return json.dumps(doc, indent=2) + "\n"


def main() -> int:
    now = current()
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        with open(sys.argv[2], encoding="utf-8") as handle:
            want = handle.read()
        if now == want:
            print("storage layout matches", sys.argv[2])
            return 0
        sys.stdout.writelines(difflib.unified_diff(want.splitlines(True), now.splitlines(True), "snapshot", "current"))
        print("\nstorage layout differs from the snapshot. Only append-only changes are upgrade-safe;")
        print("if this change is one, review it and refresh the snapshot with `make storage-snapshot`.")
        return 1
    sys.stdout.write(now)
    return 0


if __name__ == "__main__":
    sys.exit(main())
