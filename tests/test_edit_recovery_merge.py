import asyncio
import hashlib

import pytest

from ruocun.session.contract import ToolRef
from ruocun.session.conversation import Conversation
from ruocun.tools.edit_file import editFileTool
from ruocun.tools.file_recovery import (
    prepareEditRecoveryMerge,
    verifyEditRecoveryMergeResult,
)
from ruocun.tools.types import ToolContext

_BASE = b"Heading old\r\n\r\nAppendix old\r\n"
_OTHER = b"Heading old\r\n\r\nAppendix yours\r\n"
_MERGED = b"Heading ours\r\n\r\nAppendix yours\r\n"


def _record(tmp_path, *, base=_BASE, old="Heading old", new="Heading ours", replace_all=False):
    target = tmp_path / "fixture.txt"
    target.write_bytes(base)
    evidence = {}

    async def persist(value):
        evidence.update(value)
        raise OSError("interrupted before publishing tool result")

    ctx = ToolContext(str(tmp_path), readFiles={str(target)}, persistFileRecoveryEvidence=persist)
    with pytest.raises(OSError, match="interrupted"):
        asyncio.run(editFileTool.handler({
            "path": target.name, "old_string": old, "new_string": new, "replace_all": replace_all,
        }, ctx))
    return target, evidence


@pytest.mark.parametrize("observed,needs_write", [(_OTHER, True), (_MERGED, False)])
def test_exact_edit_can_preserve_both_changes_or_confirm_already_present(tmp_path, observed, needs_write):
    target, evidence = _record(tmp_path)
    target.write_bytes(observed)

    assessed = prepareEditRecoveryMerge(evidence, tmp_path, lambda _: True)
    candidate = assessed.candidate
    assert candidate is not None, assessed.reason
    assert candidate.current == observed
    assert candidate.merged == _MERGED
    assert candidate.needs_write is needs_write
    assert candidate.current_sha256 == hashlib.sha256(observed).hexdigest()
    assert target.read_bytes() == observed
    assert verifyEditRecoveryMergeResult(evidence, tmp_path, candidate.merged_sha256, lambda _: True) is (not needs_write)
    assert not verifyEditRecoveryMergeResult(evidence, tmp_path, candidate.merged_sha256, lambda _: False)


@pytest.mark.parametrize("observed", [
    b"Heading yours\r\n\r\nAppendix old\r\n",
    b"Heading old\r\nHeading old\r\nAppendix yours\r\n",
    b"Heading ours\r\nHeading old\r\nAppendix yours\r\n",
])
def test_overlap_and_ambiguous_matches_only_report_candidate_evidence(tmp_path, observed):
    target, evidence = _record(tmp_path)
    target.write_bytes(observed)
    assessed = prepareEditRecoveryMerge(evidence, tmp_path, lambda _: True)
    assert assessed.candidate is None
    assert assessed.handoff is not None
    assert "Heading old" in assessed.handoff and "Heading ours" in assessed.handoff
    assert target.read_bytes() == observed


def test_overlap_evidence_redacts_before_clipping_a_known_credential(tmp_path):
    target, evidence = _record(tmp_path)
    secret = "synthetic-api-credential-at-cutoff"
    filler = "x" * 390
    target.write_bytes(f"{filler}{secret}\r\n\r\nAppendix old\r\n".encode())
    assessed = prepareEditRecoveryMerge(evidence, tmp_path, lambda _: True,
                                        lambda text: text.replace(secret, "[REDACTED]"))
    assert assessed.candidate is None and assessed.handoff is not None
    assert filler + "[REDACTED]" in assessed.handoff
    assert secret[:10] not in assessed.handoff


def test_missing_or_invalid_base_and_read_denial_do_not_publish_a_candidate(tmp_path):
    target, evidence = _record(tmp_path)
    target.write_bytes(_OTHER)
    stale = {**evidence, "edit_merge": {**evidence["edit_merge"], "base": "Heading old\r\n"}}
    legacy = {key: value for key, value in evidence.items() if key != "edit_merge"}
    for saved, allowed in ((evidence, False), (stale, True), (legacy, True)):
        assessed = prepareEditRecoveryMerge(saved, tmp_path, lambda _: allowed)
        assert assessed.candidate is None and assessed.handoff is None


@pytest.mark.parametrize("already_removed", [False, True])
def test_last_line_deletion_can_use_a_unique_unchanged_anchor(tmp_path, already_removed):
    target, evidence = _record(tmp_path, base=b"Top original\nanchor\nRemove me\n", old="Remove me\n", new="")
    expected = b"Top changed externally\nanchor\n"
    observed = expected if already_removed else expected + b"Remove me\n"
    target.write_bytes(observed)
    candidate = prepareEditRecoveryMerge(evidence, tmp_path, lambda _: True).candidate
    assert candidate is not None and candidate.merged == expected
    assert candidate.needs_write is (not already_removed)


@pytest.mark.parametrize("base,old,replace_all", [
    (b"repeat\nrepeat\n", "repeat", True),
    ("old，value\n".encode(), "old,value", False),
    (b"aaa\n", "aa", False),
])
def test_fuzzy_and_bulk_edits_keep_hash_evidence_without_a_merge_base(tmp_path, base, old, replace_all):
    _, evidence = _record(tmp_path, base=base, old=old, new="new", replace_all=replace_all)
    assert evidence["before_sha256"] == hashlib.sha256(base).hexdigest()
    assert "edit_merge" not in evidence


def test_material_with_account_secret_does_not_prevent_normal_edit(tmp_path):
    secret = "synthetic-api-credential"
    target = tmp_path / "fixture.txt"
    target.write_text(f"seen old\n{secret}\n", encoding="utf-8")
    recorded = {}

    class Worker:
        def enqueue_file_evidence(self, ref, evidence):
            assert ref == ToolRef("main", "one")
            recorded.update(evidence)
            return self

        async def wait(self):
            return None

    async def scenario():
        conversation = Conversation(Worker(), "one", secret)
        conversation._current_tool.set(ToolRef("main", "one"))

        async def persist(evidence):
            await conversation.file_evidence("one", evidence)

        context = ToolContext(str(tmp_path), readFiles={str(target)}, persistFileRecoveryEvidence=persist)
        await editFileTool.handler({"path": target.name, "old_string": "seen old", "new_string": "seen new"}, context)

    asyncio.run(scenario())
    assert target.read_text(encoding="utf-8").startswith("seen new")
    assert "edit_merge" not in recorded and "before_sha256" in recorded
