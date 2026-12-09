import asyncio
import hashlib
import json

import pytest

from ruocun.tools.edit_file import editFileTool
from ruocun.tools.file_recovery import verifyFileRecoveryEvidence
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.tool_batch import UnknownToolOutcome, executeToolBatch
from ruocun.tools.types import ToolContext
from ruocun.tools.write_file import writeFileTool


def test_write_persists_evidence_before_publishing_and_recovers_lost_result(tmp_path):
    path = tmp_path / "new" / "nested" / "out.txt"
    evidence = {}
    sequence = []

    class Journal:
        async def intent(self, call_id, name, args, effect):
            assert (call_id, name, effect) == ("write-1", "Write", True)
            sequence.append("intent")

        async def file_evidence(self, call_id, material):
            assert call_id == "write-1"
            assert not path.parent.exists()
            assert verifyFileRecoveryEvidence(material, tmp_path).status == "precondition_matches"
            evidence.update(json.loads(json.dumps(material)))
            sequence.append("evidence")

        async def result(self, call_id, text, image_data=None):
            assert call_id == "write-1"
            assert path.read_bytes() == b"synthetic result"
            sequence.append("result")
            raise OSError("synthetic result persistence interrupted")

    async def allow(_tool, _args):
        return True

    registry = ToolRegistry()
    registry.register(writeFileTool)
    request = json.dumps({"path": "new/nested/out.txt", "content": "synthetic result"})
    with pytest.raises(UnknownToolOutcome):
        asyncio.run(executeToolBatch(
            [("write-1", "Write", request)], registry, ToolContext(str(tmp_path)),
            approve=allow, journal=Journal(), authorize=None, authorize_batch=None,
            call_scope=None, permission_mode=None,
        ))

    assert sequence == ["intent", "evidence", "result"]
    assert evidence["relative_path"] == "new/nested/out.txt"
    assert evidence["before_sha256"] is None
    assert evidence["after_sha256"] == hashlib.sha256(b"synthetic result").hexdigest()
    assert "synthetic result" not in json.dumps(evidence)
    assert str(tmp_path) not in json.dumps(evidence)
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "target_satisfied"
    path.write_bytes(b"edited after interruption")
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "conflict"


def test_edit_binds_exact_source_bytes_and_checks_concurrent_change(tmp_path):
    path = tmp_path / "fixture.txt"
    original = "句，下一行\r\nfixture".encode()
    external = b"local edits during durable save"
    evidence = {}
    path.write_bytes(original)

    async def persist(material):
        assert material["before_sha256"] == hashlib.sha256(original).hexdigest()
        assert path.read_bytes() == original
        evidence.update(material)
        path.write_bytes(external)

    ctx = ToolContext(str(tmp_path), readFiles={str(path)}, persistFileRecoveryEvidence=persist)
    args = {"path": "fixture.txt", "old_string": "句,下一行", "new_string": "替换"}
    with pytest.raises(ValueError, match="等待写入期间目标已改变"):
        asyncio.run(editFileTool.handler(args, ctx))
    assert path.read_bytes() == external
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "conflict"

    path.write_bytes("替换\r\nfixture".encode())
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "target_satisfied"


def test_evidence_failure_prevents_target_write(tmp_path):
    path = tmp_path / "out.txt"

    async def persist(_material):
        raise OSError("synthetic journal failure")

    ctx = ToolContext(str(tmp_path), persistFileRecoveryEvidence=persist)
    with pytest.raises(OSError, match="synthetic journal failure"):
        asyncio.run(writeFileTool.handler({"path": "out.txt", "content": "placeholder"}, ctx))
    assert not path.exists()


def test_verify_preserves_unknown_when_target_only_matches_original(tmp_path):
    path = tmp_path / "out.txt"
    path.write_bytes(b"original")
    evidence = {}

    async def persist(material):
        evidence.update(material)
        raise OSError("synthetic interruption before publish")

    ctx = ToolContext(str(tmp_path), readFiles={str(path)}, persistFileRecoveryEvidence=persist)
    with pytest.raises(OSError):
        asyncio.run(writeFileTool.handler({"path": "out.txt", "content": "replacement"}, ctx))
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "precondition_matches"
    assert path.read_bytes() == b"original"


def test_verify_refuses_replaced_parent_and_traversal(tmp_path):
    directory = tmp_path / "target"
    directory.mkdir()
    path = directory / "out.txt"
    evidence = {}

    async def persist(material):
        evidence.update(material)

    ctx = ToolContext(str(tmp_path), persistFileRecoveryEvidence=persist)
    asyncio.run(writeFileTool.handler({"path": "target/out.txt", "content": "replacement"}, ctx))
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "target_satisfied"
    directory.rename(tmp_path / "renamed")
    directory.mkdir()
    path.write_bytes(b"replacement")
    assert verifyFileRecoveryEvidence(evidence, tmp_path).status == "conflict"
    assert verifyFileRecoveryEvidence({**evidence, "relative_path": "../out.txt"}, tmp_path).status == "unverifiable"
