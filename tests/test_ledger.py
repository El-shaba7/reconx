"""Evidence Ledger invariants."""

from __future__ import annotations

import pytest

from reconx.ledger import Ledger, LedgerInvariantError
from reconx.observe import Observation


@pytest.fixture()
def led(tmp_path):
    l = Ledger(str(tmp_path / "ledger.sqlite"))
    l.start_run("r1", "pktdec", "C", 0, "model-x", 1, "recon-prompts-v1",
                {"k": "v"}, experimental=False)
    yield l
    l.close()


def _obs_row(led, oid, inp=b"in"):
    return led.add_observation(run_id="r1", target_id="pktdec", input_bytes=inp,
                               obs=Observation(b"out", b"", 0), source="oracle",
                               test_set="initial", round_no=0, seq=0, obs_id=oid)


def test_status_vocabulary_rejects_proved(led):
    _obs_row(led, "o1")
    with pytest.raises(LedgerInvariantError):
        led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                         claim_text="x", scope="s", status="Proved",
                         sup_evidence=["o1"], con_evidence=[])


def test_supported_requires_traceable_support(led):
    with pytest.raises(LedgerInvariantError):
        led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                         claim_text="x", scope="s", status="Supported",
                         sup_evidence=[], con_evidence=[])
    with pytest.raises(LedgerInvariantError):  # untraceable evidence id
        led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                         claim_text="x", scope="s", status="Supported",
                         sup_evidence=["does-not-exist"], con_evidence=[])


def test_unknown_allowed_without_evidence(led):
    cid, rev = led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                                claim_text="x", scope="s", status="Unknown",
                                sup_evidence=[], con_evidence=[])
    assert rev == 1
    assert led.list_claims("r1")[0].status == "Unknown"


def test_refuted_requires_contradiction(led):
    _obs_row(led, "o1")
    with pytest.raises(LedgerInvariantError):
        led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                         claim_text="x", scope="s", status="Refuted",
                         sup_evidence=[], con_evidence=[])
    cid, _ = led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                              claim_text="x", scope="s", status="Refuted",
                              sup_evidence=[], con_evidence=["o1"])
    assert led.list_claims("r1")[0].status == "Refuted"


def test_claim_revision_history_preserved(led):
    _obs_row(led, "o1")
    cid, rev1 = led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                                 claim_text="x", scope="s", status="Unknown",
                                 sup_evidence=[], con_evidence=[])
    _, rev2 = led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=cid,
                               claim_text="x", scope="s", status="Supported",
                               sup_evidence=["o1"], con_evidence=[])
    assert (rev1, rev2) == (1, 2)
    hist = led.claim_history(cid)
    assert [h["status"] for h in hist] == ["Unknown", "Supported"]
    # history is append-only: original row text not mutated away
    assert hist[0]["claim_text"] == "x"


def test_counterexample_append_only(led):
    cid = led.add_counterexample(
        run_id="r1", target_id="pktdec", round_no=1, input_bytes=b"i",
        oracle_obs=Observation(b"a", b"", 0), cand_obs=Observation(b"b", b"", 0),
        fields=("stdout",))
    with pytest.raises(LedgerInvariantError):
        led.delete_counterexample(cid)
    rows = led.counterexamples("r1")
    assert rows[0]["oracle_stdout_hex"] == b"a".hex()
    assert rows[0]["cand_stdout_hex"] == b"b".hex()
    assert rows[0]["status"] == "open"
    led.disclose_counterexample(cid, 1)
    rows = led.counterexamples("r1")
    assert rows[0]["disclosed"] == 1 and rows[0]["disclosed_round"] == 1
    led.bump_recurrence(cid)
    assert led.counterexamples("r1")[0]["recurrence"] == 1
    led.resolve_counterexample(cid, "resolved")
    assert led.counterexamples("r1")[0]["status"] == "resolved"


def test_claims_view_shape(led):
    _obs_row(led, "o1")
    led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                     claim_text="exits 0", scope="cited", status="Supported",
                     sup_evidence=["o1"], con_evidence=[])
    view = led.claims_view("r1")
    assert view[0]["status"] == "Supported"
    assert view[0]["supporting_evidence"] == ["o1"]
    assert "claim_id" in view[0] and "scope" in view[0]


def test_label_prefix_normalized_not_rewritten(led):
    """Models sometimes copy 'obs_id: <id>'; only the label is stripped."""
    _obs_row(led, "r1#obs0001")
    cid, _ = led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                              claim_text="x", scope="s", status="Supported",
                              sup_evidence=["obs_id: r1#obs0001"], con_evidence=[])
    view = led.claims_view("r1")
    assert view[0]["supporting_evidence"] == ["r1#obs0001"]
    # unknown ids still rejected even with a label prefix
    with pytest.raises(LedgerInvariantError):
        led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                         claim_text="y", scope="s", status="Supported",
                         sup_evidence=["obs_id: nope#obs9999"], con_evidence=[])


def test_run_scoped_suffix_resolution(led):
    """Bare 'obs0003' resolves only when it uniquely matches a THIS-run id."""
    _obs_row(led, "r1#obs0003", inp=b"x")
    led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                     claim_text="x", scope="s", status="Supported",
                     sup_evidence=["obs0003"], con_evidence=[])
    assert led.claims_view("r1")[-1]["supporting_evidence"] == ["r1#obs0003"]
    # run-scoped: in r2 the bare token resolves to r2's own row, never to
    # another run's id (cross-run exact ids remain traceable but are never
    # produced by suffix guessing)
    led.start_run("r2", "pktdec", "B", 0, "m", 2, "v", {})
    led.add_observation(run_id="r2", target_id="pktdec", input_bytes=b"y",
                        obs=Observation(b"", b"", 0), source="oracle",
                        test_set="initial", round_no=0, seq=3,
                        obs_id="r2#obs0003")
    led.upsert_claim(run_id="r2", target_id="pktdec", claim_id=None,
                     claim_text="scoped", scope="s", status="Supported",
                     sup_evidence=["obs0003"], con_evidence=[])
    r2_view = led.claims_view("r2")
    assert r2_view[-1]["supporting_evidence"] == ["r2#obs0003"]
    # tokens that match nothing remain rejected
    with pytest.raises(LedgerInvariantError):
        led.upsert_claim(run_id="r2", target_id="pktdec", claim_id=None,
                         claim_text="ghost", scope="s", status="Supported",
                         sup_evidence=["obs7777"], con_evidence=[])


def test_counterexample_ids_are_traceable_evidence(led):
    cid = led.add_counterexample(
        run_id="r1", target_id="pktdec", round_no=1, input_bytes=b"i",
        oracle_obs=Observation(b"a", b"", 0), cand_obs=Observation(b"b", b"", 0),
        fields=("stdout",), cex_id="r1#cex000")
    # citing the counterexample row itself is traceable evidence
    led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                     claim_text="mismatch on input i", scope="cited",
                     status="Supported", sup_evidence=["r1#cex000"],
                     con_evidence=[])
    # the materialised oracle observation form also works
    _obs_row(led, "r1#cex000#oracle")
    led.upsert_claim(run_id="r1", target_id="pktdec", claim_id=None,
                     claim_text="oracle side of cex000", scope="cited",
                     status="Supported", sup_evidence=["r1#cex000#oracle"],
                     con_evidence=[])
    assert len(led.list_claims("r1")) == 2
