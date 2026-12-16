"""The operator's tools for market mode: the measurement run and the admin commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from market_harness import running_market
from test_market_api import specs
from vw_client.selection_eval import load

from vw_service import admin, measure


def test_a_measurement_run_that_pays_refuses_to_start_without_confirmation_and_every_cap(
    capsys: pytest.CaptureFixture[str],
) -> None:
    caps = ["--daily-cap-usd", "3.00", "--per-call-max-usd", "0.02", "--session-deposit-cap-usd", "1.00"]
    assert measure.main(["--tasks", "2"], {}) == 2
    assert measure.main(["--tasks", "2", "--confirm-spend"], {}) == 2
    assert measure.main(["--tasks", "2", *caps], {}) == 2  # caps without the confirmation
    for missing in range(0, len(caps), 2):
        assert measure.main(["--tasks", "2", "--confirm-spend", *caps[:missing], *caps[missing + 2 :]], {}) == 2
    assert capsys.readouterr().err.count("refusing to start") == 6
    with pytest.raises(SystemExit):
        measure.main(["--confirm-spend", "--daily-cap-usd", "0", *caps[2:]], {})
    # With everything given it still does not start without a wallet key in the environment.
    if load() is not None:
        assert measure.main(["--tasks", "2", "--confirm-spend", *caps], {}) == 2
        assert "TEMPO_PRIVATE_KEY" in capsys.readouterr().err


def test_worst_case_estimate_is_computed_from_the_recorded_quotes() -> None:
    estimate = measure.worst_case(measure.LOW_COST, 1024, "charge", 180)
    assert estimate["all_quotes_known"]
    # two dearest low-cost quotes (554 and 270) + the middle (600) + the trusted model (14370)
    assert estimate["per_job_units"] == 554 + 270 + 600 + 14_370 and estimate["run_units"] == 180 * 15_794


@pytest.mark.skipif(load() is None, reason="the recorded model calls are not on this machine")
def test_dry_run_pays_nothing_and_labels_every_job_as_operator_traffic(tmp_path: Path) -> None:
    out = tmp_path / "report.json"
    assert measure.main(["--dry-run", "--tasks", "12", "--quiet", "--db", str(tmp_path / "m.sqlite3"), "--out", str(out)], {}) == 0
    report = json.loads(out.read_text())
    assert report["jobs"] == 12 and report["upstream_spend_total_usd"] == 0.0 and report["origin"] == "operator"
    stats = report["stats"]
    assert stats["operator"]["jobs_settled"] == 12 and stats["third_party"]["jobs_settled"] == 0
    assert stats["settlement_transactions"] == 0
    assert all(not provider["payments"] for provider in report["providers"].values())


def test_admin_approves_providers_and_lists_unsent_batches(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with running_market(tmp_path, specs(), register=False, auto_approve=False) as world:
        provider = world.providers["a"]
        world.relayer.register(provider.node.registration(provider.endpoint))
        db = ["--db", str(tmp_path / "market.sqlite3")]
        assert admin.main([*db, "list-providers"]) == 0
        listed = capsys.readouterr().out
        assert f"{provider.hex}\tpending\tindependent" in listed
        reviewed = listed.strip().rsplit("issued_at=", 1)[1]  # what the operator saw
        assert int(reviewed) == world.market_store.providers()[0].issued_at
        approve = [*db, "set-provider", "--address", provider.hex, "--status", "approved", "--kind", "wrapped"]
        # Approving names the registration that was reviewed.
        assert admin.main(approve) == 2 and "issued_at" in capsys.readouterr().err
        # The provider registers again, with other roles, between the operator's look and the approval.
        world.clock.advance(5)
        provider.node.roles = ("low_cost", "trusted")
        world.relayer.register(provider.node.registration(provider.endpoint))
        assert admin.main([*approve, "--issued-at", reviewed]) == 2
        error = capsys.readouterr().err
        assert "registered again" in error and "Nothing was changed" in error
        stored = world.market_store.providers()[0]
        assert (stored.status, stored.kind, stored.roles) == ("pending", "independent", ("low_cost", "trusted"))
        assert world.market_store.providers("approved") == []
        # Approving what is stored now, having seen it, works.
        assert admin.main([*db, "list-providers"]) == 0
        line = capsys.readouterr().out.strip()
        assert "low_cost,trusted" in line
        assert admin.main([*approve, "--issued-at", line.rsplit("issued_at=", 1)[1]]) == 0
        assert world.market_store.providers("approved")[0].kind == "wrapped"
        # Suspending needs no such binding: it only takes away.
        assert admin.main([*db, "set-provider", "--address", provider.hex, "--status", "suspended"]) == 0
        assert admin.main([*db, "set-provider", "--address", provider.hex, "--status", "nonsense"]) == 2
        assert admin.main([*db, "set-provider", "--address", "0x" + "00" * 20, "--status", "approved", "--issued-at", "1"]) == 2
        batch = world.market_store.add_batch(3, {"to": "0xabc", "data": "0x01", "chainId": 42431}, False)
        capsys.readouterr()
        assert admin.main([*db, "list-batches"]) == 0
        assert f"{batch}\tsettle\tjobs=3\ttx=not sent" in capsys.readouterr().out
        assert admin.main([*db, "show-batch", "--id", str(batch)]) == 0
        assert json.loads(capsys.readouterr().out)["chainId"] == 42431
        assert admin.main([*db, "show-batch", "--id", "99"]) == 2
