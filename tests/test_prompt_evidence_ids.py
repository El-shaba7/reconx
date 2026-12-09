"""Analyst prompt states the canonical evidence-id form unambiguously.

Regression guard for the forensic finding on
``runs/pilot-real-20261016-020531/pilot-v1``: rule 4 of ``ANALYST_SYSTEM``
used to exemplify evidence ids as the bare token ``run#obs0004``. Models in
``binint/armC_rep0`` and ``kvparse/armC_rep0`` copied that exemplar verbatim,
producing ids that match no ledger row under exact membership or run-scoped
suffix resolution (23 rejected claims total).

These tests are prompt-text + validator-behavior tests only: they assert the
prompt cannot reasonably be read as licensing a literal ``run`` prefix, and
that the validator still rejects fabricated ids. No model call, no network.
"""

from __future__ import annotations

import pytest

from reconx.ledger import Ledger, LedgerInvariantError
from reconx.observe import Observation
from reconx.prompts import ANALYST_SYSTEM, PROMPT_VERSION, analyst_user


@pytest.fixture()
def led(tmp_path):
    l = Ledger(str(tmp_path / "ledger.sqlite"))
    l.start_run("pktdec_armC_rep0", "pktdec", "C", 0, "model-x", 1,
                PROMPT_VERSION, {"k": "v"}, experimental=False)
    yield l
    l.close()


def _obs(led, oid):
    return led.add_observation(
        run_id="pktdec_armC_rep0", target_id="pktdec", input_bytes=b"in",
        obs=Observation(b"out", b"", 0), source="oracle", test_set="initial",
        round_no=0, seq=0, obs_id=oid)


# ---------------------------------------------------------------- prompt text
def test_rule_states_canonical_form_and_placeholder():
    assert "<run_id>#obsNNNN" in ANALYST_SYSTEM
    assert "<run_id>#cexNNN" in ANALYST_SYSTEM
    assert "PLACEHOLDER" in ANALYST_SYSTEM
    # <run_id> is explicitly distinguished from the literal text "run"
    assert 'NOT the literal text "run"' in ANALYST_SYSTEM


def test_example_not_readable_as_literal_run_prefix():
    """The old ambiguous exemplar must be gone and explicitly forbidden."""
    # The only surviving occurrence of the old token must be the prohibition.
    idx = ANALYST_SYSTEM.find("run#obs0004")
    assert idx != -1, "the explicit prohibition must name the bad token"
    assert "substitute" in ANALYST_SYSTEM[idx - 120:idx]
    # and it must never be presented as a copy-worthy example: no bare
    # "tokens like `run#obs0004`" phrasing remains.
    assert "bare tokens like" not in ANALYST_SYSTEM
    assert "`run#obs0004` or" not in ANALYST_SYSTEM


def test_prompt_requires_exact_copy_and_forbids_invention():
    assert "copy every id EXACTLY as it appears in the ledger" in ANALYST_SYSTEM
    assert "Never invent, shorten, abbreviate, or substitute" in ANALYST_SYSTEM
    assert "verbatim in the ledger you were given" in ANALYST_SYSTEM
    # label-prefix prohibition preserved
    assert '"obs_id:"' in ANALYST_SYSTEM
    assert '"oracle_obs_id:"' in ANALYST_SYSTEM
    assert '"cex_id:"' in ANALYST_SYSTEM
    # JSON schema example uses the placeholder, not a bare token
    assert '"supporting_evidence": ["<run_id>#obsNNNN", ...]' in ANALYST_SYSTEM


def test_no_target_name_or_source_leaks_into_analyst_prompt():
    """The placeholder must stay generic: no concrete target name appears."""
    for forbidden in ("pktdec", "binint", "kvparse", "cksum", "rld",
                      "targets/", ".c", "int main"):
        assert forbidden not in ANALYST_SYSTEM, forbidden


def test_rendered_analyst_user_prompt_shows_real_run_prefixed_ids():
    """End-to-end rendering: ids the model sees carry the real run_id."""
    rows = [{"obs_id": "pktdec_armC_rep0#obs0000", "input": b"in",
             "stdout": b"out", "stderr": b"", "exit": 0}]
    text = analyst_user(rows, [], [], is_initial=True)
    assert "obs_id: pktdec_armC_rep0#obs0000" in text
    # no placeholder leaks into rendered evidence
    assert "<run_id>" not in text


# ------------------------------------------------------- validator unchanged
def test_canonical_ids_remain_valid(led):
    _obs(led, "pktdec_armC_rep0#obs0000")
    cid, rev = led.upsert_claim(
        run_id="pktdec_armC_rep0", target_id="pktdec", claim_id=None,
        claim_text="c", scope="s", status="Supported",
        sup_evidence=["pktdec_armC_rep0#obs0000"], con_evidence=[])
    assert rev == 1
    assert led.list_claims("pktdec_armC_rep0")[0].sup_evidence == [
        "pktdec_armC_rep0#obs0000"]
    _obs(led, "pktdec_armC_rep0#obs0001")
    # unique run-scoped suffix resolution still works
    led.upsert_claim(run_id="pktdec_armC_rep0", target_id="pktdec",
                     claim_id=None, claim_text="c2", scope="s",
                     status="Supported", sup_evidence=["obs0001"],
                     con_evidence=[])
    assert cid  # claim id allocated (suffix shorthand is documented)


def test_bare_suffix_shorthand_is_resolved_not_invented(led):
    """`obs0001` is a documented tolerated shorthand, NOT fabrication.

    Suffix resolution applies only when exactly one id of THIS run ends with
    the cited token; it can never invent an id.
    """
    _obs(led, "pktdec_armC_rep0#obs0001")
    led.upsert_claim(run_id="pktdec_armC_rep0", target_id="pktdec",
                     claim_id=None, claim_text="c3", scope="s",
                     status="Supported", sup_evidence=["obs0001"],
                     con_evidence=[])
    stored = [c.sup_evidence for c in led.list_claims("pktdec_armC_rep0")]
    assert ["pktdec_armC_rep0#obs0001"] in stored


@pytest.mark.parametrize("fabricated", [
    "run#obs0000",          # the forensic failure mode: literal 'run' prefix
    "run#cex000#oracle",    # same class for counterexample ids
    "run#obs0004",
    "<run_id>#obs0000",     # placeholder copied literally
    "obs9999",              # no such observation (suffix resolution finds 0)
])
def test_fabricated_ids_still_rejected(led, fabricated):
    _obs(led, "pktdec_armC_rep0#obs0000")
    with pytest.raises(LedgerInvariantError) as exc:
        led.upsert_claim(run_id="pktdec_armC_rep0", target_id="pktdec",
                         claim_id=None, claim_text="c", scope="s",
                         status="Supported", sup_evidence=[fabricated],
                         con_evidence=[])
    assert "not traceable" in str(exc.value)


def test_ambiguous_token_would_have_been_accepted_before_fix(led):
    """Characterisation of the old defect, kept as a guard.

    The old prompt text licensed `run#obs0004`; the validator (correctly)
    never accepted it. This asserts the validator is still the strict party,
    i.e. the fix is prompt-side only.
    """
    _obs(led, "run#obs0000")  # only this exact stored id would ever resolve
    cid, _ = led.upsert_claim(run_id="pktdec_armC_rep0", target_id="pktdec",
                              claim_id=None, claim_text="c", scope="s",
                              status="Supported", sup_evidence=["run#obs0000"],
                              con_evidence=[])
    assert cid
    with pytest.raises(LedgerInvariantError):
        led.upsert_claim(run_id="pktdec_armC_rep0", target_id="pktdec",
                         claim_id=None, claim_text="c2", scope="s",
                         status="Supported", sup_evidence=["run#obs9999"],
                         con_evidence=[])
