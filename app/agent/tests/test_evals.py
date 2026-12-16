"""The evaluation suite, run stubbed so CI covers the pipeline without a model."""
from __future__ import annotations

from app.agent.evals import as_report, run_stubbed


def test_every_case_passes():
    results = run_stubbed()
    failures = [(name, detail) for name, ok, detail in results if not ok]
    assert not failures, failures


def test_the_suite_covers_the_refusal_paths():
    names = {name for name, _, _ in run_stubbed()}
    # If these disappear, the suite has quietly stopped testing what matters.
    assert "PII is refused for a support rep" in names
    assert "an injection attempt is refused before the model" in names
    assert "a forbidden tool is refused even with an argument missing" in names


def test_the_suite_covers_the_asking_path():
    # The one case that is not a refusal. It used to be one — a missing argument
    # ended the run — and was rewritten deliberately when the agent learned to
    # ask instead (S18), not adjusted until it passed.
    names = {name for name, _, _ in run_stubbed()}
    assert "a required argument is asked for, not guessed" in names


def test_the_suite_covers_the_multi_step_path():
    # The decision that makes a second step possible (S19). Without it the loop
    # never triggers, so the case is the guard against the flag silently rotting.
    names = {name for name, _, _ in run_stubbed()}
    assert "the model asks for another step" in names


def test_the_suite_covers_the_invented_identifier():
    # Reported from a real run: a refund against an order called "order_id" reached
    # an approval. The case is what keeps that from coming back (S20).
    names = {name for name, _, _ in run_stubbed()}
    assert "an identifier the model never saw is asked for" in names


def test_the_json_report_has_the_nightly_fields():
    report = as_report(run_stubbed(), live=False)
    assert report["mode"] == "stubbed"
    assert report["total"] == report["passed"] == len(report["cases"])
    assert {"name", "ok", "detail"} <= set(report["cases"][0])
