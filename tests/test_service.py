import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rattle_server import engine
from rattle_server.service import Spool, handle, bounded


class Admission(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Spool(Path(folder.name) / "jobs")
        self.req = dict(v=1, op="predesign", target="admission")
        self.job = handle(self.db, self.req)["id"]
        req = self.db.claim()["request"]
        src = engine.ROOT / "verification/design"
        self.design = dict(target="admission", design_hash=req["design_hash"], verdict="FROZEN",
                           vectors=json.loads((src/"vectors.json").read_text()),
                           proof=json.loads((src/"proof_receipt.json").read_text()))
        self.verify = dict(v=1, op="verify", target="admission", adapter="go", design=self.job)

    def test_worker_entrypoint_from_unrelated_directory(self):
        req = dict(self.verify, adapter="python")
        req.update(engine.identity(req))
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.check_output(
                [sys.executable, "-B", engine.__file__], cwd=cwd,
                input=json.dumps([req, self.design]).encode(), timeout=30)
        self.assertEqual(json.loads(result)["verdict"], "VERIFIED")

    def test_worker_rejects_stale_adapter_from_unrelated_directory(self):
        req = dict(self.verify, adapter="python")
        req.update(engine.identity(req))
        req["adapter_hash"] = "0" * 64
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run(
                [sys.executable, "-B", engine.__file__], cwd=cwd, capture_output=True,
                input=json.dumps([req, self.design]).encode(), timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"installed inputs changed", result.stderr)
        self.assertEqual(result.stdout, b"")

    def test_adapter_changes_before_and_during_replay(self):
        targets = engine.targets()
        adapters = targets["admission"]["adapters"]
        replay = engine.replay.run
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "targets", return_value=targets):
            root = Path(tmp)
            src = shutil.copytree(engine.ROOT / adapters["python"], root / "installed")
            adapters["python"] = str(src)
            req = dict(self.verify, adapter="python")
            req.update(engine.identity(req))
            marker = src / "drift"
            marker.touch()
            with self.assertRaisesRegex(ValueError, "^installed inputs changed$"):
                engine.execute(req, self.design, root / "before")
            marker.unlink()

            def changed(*args, **kwargs):
                marker.touch()
                return replay(*args, **kwargs)

            with patch.object(engine.replay, "run", side_effect=changed):
                with self.assertRaisesRegex(ValueError, "^inputs changed during execution$"):
                    engine.execute(req, self.design, root / "during")

    def test_malformed_inventory_rejected_before_replay(self):
        targets = engine.targets()
        for op in ("verify", "audit"):
            req = dict(self.verify, op=op, adapter="python")
            req.update(engine.identity(req))
            for ids in ("ab", {"a": 1, "b": 2}, [], ["a", "a"], [" "], [1], None):
                targets["admission"]["mutants"]["python"] = ids
                with self.subTest(op=op, ids=ids), tempfile.TemporaryDirectory() as tmp, patch.object(
                        engine, "targets", return_value=targets), patch.object(
                        engine.replay, "run", return_value=["a", "b"]) as replay:
                    with self.assertRaisesRegex(ValueError, "invalid mutant inventory"):
                        engine.execute(dict(req, required_mutants=ids), self.design, Path(tmp))
                    replay.assert_not_called()

    def test_only_temporary_copy_changes(self):
        copytree = shutil.copytree

        def corrupt_copy(src, dst, *args, **kwargs):
            copied = copytree(src, dst, *args, **kwargs)
            if isinstance(dst, Path):
                (copied / "changed").touch()
            return copied

        for source, reason in ((self.req, "design drift"), (self.verify, "adapter drift")):
            req = dict(source, **engine.identity(source))
            with self.subTest(op=req["op"]), tempfile.TemporaryDirectory() as tmp, patch.object(
                    engine.shutil, "copytree", side_effect=corrupt_copy), patch.object(
                    engine, "check_toolchain"), patch.object(engine.subprocess, "run") as prove, patch.object(
                    engine.replay, "run") as replay:
                with self.assertRaisesRegex(ValueError, "^" + reason + "$"):
                    engine.execute(req, self.design, Path(tmp))
                prove.assert_not_called()
                replay.assert_not_called()
                self.assertTrue(engine.identity(req).items() <= req.items())

    def test_incomplete_mutant_coverage(self):
        req = dict(self.verify, adapter="python", op="verify")
        req.update(engine.identity(req))
        expected = req["required_mutants"]
        self.assertEqual(len(expected), 3)
        for observed in (expected[:2], expected[:2] + ["unexpected"], expected[:2] + expected[:1]):
            with self.subTest(op="verify", observed=observed), tempfile.TemporaryDirectory() as tmp:
                with patch.object(engine.replay, "run", return_value=observed):
                    with self.assertRaisesRegex(ValueError, "^incomplete replay$"):
                        engine.execute(req, self.design, Path(tmp))
        audit_req = dict(self.verify, adapter="python", op="audit")
        audit_req.update(engine.identity(audit_req))
        for observed in (expected[:2], expected[:2] + ["unexpected"], expected[:2] + expected[:1]):
            fake = {
                "baseline_ran": True,
                "baseline_matched": True,
                "cases": len(self.design["vectors"]),
                "mismatch_count": 0,
                "counterexamples": [],
                "killed": observed,
                "survived": [],
                "mutation_witnesses": {k: {"case": 0, "expected": [0], "observed": [1], "total_differences": 1} for k in observed},
                "surviving_witnesses": {},
                "regression_lock": {"cases": [0], "count": 1, "regression_vectors_sha256": "0" * 64},
            }
            with self.subTest(op="audit", observed=observed), tempfile.TemporaryDirectory() as tmp:
                with patch.object(engine.replay, "audit", return_value=fake):
                    report = engine.execute(audit_req, self.design, Path(tmp))
                self.assertEqual(report["verdict"], "AUDIT_FAILED")
                self.assertEqual(report["audit_verdict"], "AUDIT_MUTANT_SURVIVED")
                self.assertFalse(report["can_certify_core"])

    def test_predesign_refuses_untrusted_compiler_before_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prover = root / "prover"
            (prover / "build").mkdir(parents=True)
            compiler = prover / "build/rattle"
            compiler.write_bytes(b"fixture")
            subprocess.run(["git", "init", "-q", str(prover)], check=True)
            (prover / "dirty").touch()
            pin = root / "pin"
            marker = root / "runner-invoked"
            package = root / "registry/pkg"
            design = package / "design"
            design.mkdir(parents=True)
            (design / "prove.py").write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()")
            cfg = dict(design="design", adapters={}, controls=["proof"])
            (package / "targets.json").write_text(json.dumps({"fixture": cfg}))
            env = dict(os.environ, RATTLE_COMPILER_PIN=str(pin), RATTLE_ROOT=str(prover),
                       RATTLE_REGISTRY=str(package.parent))
            req = dict(self.req, target="fixture")
            with patch.dict(os.environ, env):
                req.update(engine.identity(req))
            for value, reason in (("malformed", "invalid compiler pin"),
                                  ("0" * 64, "compiler drift"),
                                  (engine.sha(compiler.read_bytes()), "dirty prover checkout")):
                with self.subTest(reason=reason):
                    pin.write_text(value)
                    result = subprocess.run([sys.executable, "-B", engine.__file__], cwd=root,
                                            env=env, input=json.dumps([req, None]), text=True,
                                            capture_output=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(reason, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertFalse(marker.exists())

    def test_requires_valid_design(self):
        with self.assertRaises(ValueError):
            handle(self.db, self.verify)
        self.db.finish(self.job, 1, result=self.design)
        self.assertIn("id", handle(self.db, self.verify))

    def test_bad_evidence(self):
        req = self.db.get(self.job)["request"]
        for k, v in (("proof_escapes", 1), ("proof_escapes", False), ("oracle_passed", 1),
                     ("negative_controls", ["freeze", "freeze"]), ("result", "UNKNOWN"),
                     ("vectors_sha256", "bad")):
            with self.assertRaises(ValueError):
                engine.check_design(req, dict(self.design, proof=dict(self.design["proof"], **{k:v})))
        with self.assertRaises(ValueError):
            engine.check_design(req, dict(self.design, design_hash="old"))

    def test_tampered_vector_with_original_receipt(self):
        req = self.db.get(self.job)["request"]
        self.design["vectors"][0][-1] ^= 1
        with self.assertRaisesRegex(ValueError, "^vector mismatch$"):
            engine.check_design(req, self.design)

    def test_matching_receipts_still_require_valid_evidence(self):
        req = self.db.get(self.job)["request"]
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / "proof_receipt.json"
            for field, value in (("oracle_passed", False), ("oracle_passed", 1),
                                 ("proof_escapes", 1), ("proof_escapes", False),
                                 ("result", "UNKNOWN"), ("negative_controls", ["freeze"] * 2)):
                proof = dict(self.design["proof"], **{field: value})
                reference.write_text(json.dumps(proof))
                request = dict(req, controls=proof["negative_controls"])
                with self.subTest(field=field, value=value), patch.object(
                        engine, "targets", return_value={"admission": {"design": tmp}}):
                    with self.assertRaisesRegex(ValueError, "^incomplete proof evidence$"):
                        engine.check_design(request, dict(self.design, proof=proof))

    def test_malformed_vectors_and_controls_with_matching_receipt(self):
        req = self.db.get(self.job)["request"]
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                engine, "targets", return_value={"admission": {"design": tmp}}):
            for rows, controls in (([[1]], req["controls"]), ([[]], req["controls"]),
                                   (["ab"], req["controls"]), ([[1, 0]], "abc"),
                                   ([[1, 0]], {"a": 1}), ([[1, 0]], 1)):
                raw = (json.dumps(rows, separators=(",", ":")) + "\n").encode()
                proof = dict(self.design["proof"], cases=len(rows), vectors_sha256=engine.sha(raw),
                             negative_controls=controls)
                (Path(tmp) / "proof_receipt.json").write_text(json.dumps(proof))
                with self.subTest(rows=rows, controls=controls), self.assertRaises(ValueError):
                    engine.check_design(dict(req, controls=controls),
                                        dict(self.design, vectors=rows, proof=proof))

    def test_protocol(self):
        for req in ({"v":1}, dict(self.req, command="echo"), dict(self.req, v=True),
                    dict(self.verify, adapter="../other"), dict(self.req, target="unknown")):
            with self.assertRaises(ValueError):
                handle(self.db, req)

    def test_process_limits(self):
        cmd = [sys.executable, "-c", "import time;time.sleep(60)"]
        with self.assertRaises(TimeoutError):
            bounded(cmd, {}, lambda: False, .05)
        with self.assertRaisesRegex(ValueError, "cancelled"):
            bounded(cmd, {}, lambda: True, 10)



    def test_scopes(self):
        from rattle_server import auth
        a = auth.Principal("alpha", auth.SCOPES, {"admission"})
        b = auth.Principal("beta", auth.SCOPES, {"admission"})
        req = dict(self.req)
        key = handle(self.db, req, a)["id"]
        self.assertNotEqual(key, self.job)
        restricted = auth.Principal(a.owner, {"status"}, a.targets)
        before = self.db.get(key)
        status = handle(self.db, dict(v=1, op="status", id=key), restricted)
        self.assertEqual(status["state"], before["state"])
        for denied in (dict(v=1, op="cancel", id=key), dict(v=1, op="result", id=key),
                       dict(v=1, op="jobs"), req):
            with self.subTest(op=denied["op"]), self.assertRaisesRegex(ValueError, "denied"):
                handle(self.db, denied, restricted)
        self.assertEqual(self.db.get(key), before)
        for op in ("result", "status", "cancel"):
            with self.assertRaisesRegex(ValueError, "denied"):
                handle(self.db, dict(v=1, op=op, id=key), b)
        self.db.finish(self.job, 1, result=self.design)
        with self.assertRaisesRegex(ValueError, "denied"):
            handle(self.db, self.verify, a)
        with self.assertRaisesRegex(ValueError, "denied"):
            handle(self.db, dict(req, target="access"), a)
        self.assertEqual([], handle(self.db, dict(v=1, op="jobs"), b)["jobs"])

    def test_audit(self):
        self.db.finish(self.job, 1, result=self.design)
        handle(self.db, dict(self.verify, op="audit", adapter="python"))
        req = self.db.claim()["request"]
        with tempfile.TemporaryDirectory() as tmp:
            report = engine.execute(req, self.design, Path(tmp))
        self.assertEqual(report["verdict"], "AUDITED")
        self.assertEqual(report["audit_verdict"], "AUDIT_CLEAN")
        self.assertTrue(report["can_certify_core"])
        self.assertEqual(report["mismatch_count"], 0)
        self.assertEqual(report["counterexamples"], [])
        self.assertEqual(report["survived"], [])
        self.assertEqual(report["surviving_witnesses"], {})
        self.assertEqual(len(report["mutation_witnesses"]), 3)
        self.assertGreater(report["regression_lock"]["count"], 0)
        for item in report["mutation_witnesses"].values():
            self.assertNotEqual(item["expected"], item["observed"])

    def test_audit_diagnostic_failures(self):
        req = dict(self.verify, op="audit", adapter="python")
        req.update(engine.identity(req))
        lock = {"cases": [0], "count": 1, "regression_vectors_sha256": "0" * 64}
        witness = {"case": 0, "expected": [0, 0, 0], "observed": [0, 1, 0], "total_differences": 1}
        scenarios = [
            ("AUDIT_REGRESSION_MISMATCH", dict(
                baseline_ran=True, baseline_matched=False, cases=256, mismatch_count=2,
                counterexamples=[{"case": 0, "input": 0, "expected": [0, 0, 0], "observed": [0, 1, 0]}],
                killed=[], survived=req["required_mutants"], mutation_witnesses={},
                surviving_witnesses={m: witness for m in req["required_mutants"]}, regression_lock=lock,
            )),
            ("AUDIT_MUTANT_SURVIVED", dict(
                baseline_ran=True, baseline_matched=True, cases=256, mismatch_count=0,
                counterexamples=[], killed=req["required_mutants"][:2], survived=req["required_mutants"][2:],
                mutation_witnesses={m: witness for m in req["required_mutants"][:2]},
                surviving_witnesses={m: witness for m in req["required_mutants"][2:]}, regression_lock=lock,
            )),
            ("AUDIT_EXECUTION_ERROR", dict(
                baseline_ran=False, baseline_matched=False, cases=256, mismatch_count=0,
                counterexamples=[], killed=[], survived=[], mutation_witnesses={},
                surviving_witnesses={}, regression_lock=lock, error="baseline exited 1",
            )),
            ("AUDIT_INVALID_INPUT", dict(
                baseline_ran=True, baseline_matched=True, cases=256, mismatch_count=0,
                counterexamples=[], killed=req["required_mutants"], survived=[],
                mutation_witnesses={}, surviving_witnesses={}, regression_lock=lock,
            )),
        ]
        for expected_verdict, fake in scenarios:
            with self.subTest(expected_verdict=expected_verdict), tempfile.TemporaryDirectory() as tmp:
                with patch.object(engine.replay, "audit", return_value=fake):
                    report = engine.execute(req, self.design, Path(tmp))
                self.assertEqual(report["verdict"], "AUDIT_FAILED")
                self.assertNotEqual(report["verdict"], "VERIFIED")
                self.assertEqual(report["audit_verdict"], expected_verdict)
                self.assertFalse(report["can_certify_core"])

    def test_proof_delta(self):
        from rattle_server import auth
        self.db.finish(self.job, 1, result=self.design)
        same = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                    base_design=self.job, head_design=self.job))
        self.assertEqual(same["audit_impact"], "UNCHANGED_PROVED_CORE")
        self.assertFalse(same["design_changed"])
        self.assertFalse(same["vectors_changed"])
        self.assertEqual((same["added_count"], same["removed_count"], same["changed_count"]), (0, 0, 0))

        job2 = handle(self.db, self.req)["id"]
        self.db.claim()
        design_only = dict(self.design, design_hash="a" * 64)
        self.db.finish(job2, 1, result=design_only)
        only = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                    base_design=self.job, head_design=job2))
        self.assertEqual(only["audit_impact"], "DESIGN_ONLY_DELTA")
        self.assertTrue(only["design_changed"])
        self.assertFalse(only["vectors_changed"])

        job3 = handle(self.db, self.req)["id"]
        self.db.claim()
        mutated_vectors = [list(row) for row in self.design["vectors"][1:]]
        for i in range(40):
            mutated_vectors[i][-1] ^= 1
        mutated_vectors.append([999, 0, 0])
        raw = (json.dumps(mutated_vectors, separators=(",", ":")) + "\n").encode()
        vec_delta = dict(
            self.design,
            design_hash="b" * 64,
            vectors=mutated_vectors,
            proof=dict(self.design["proof"], vectors_sha256=engine.sha(raw)),
        )
        self.db.finish(job3, 1, result=vec_delta)
        delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                     base_design=self.job, head_design=job3))
        self.assertEqual(delta["audit_impact"], "VECTORS_DELTA")
        self.assertTrue(delta["design_changed"])
        self.assertTrue(delta["vectors_changed"])
        self.assertEqual(delta["added_count"], 1)
        self.assertEqual(delta["removed_count"], 1)
        self.assertEqual(delta["changed_count"], 40)
        self.assertEqual(len(delta["sample_diffs"]), 32)

        # Security: owner mismatch, scope missing, non-predesign job, wrong target
        alice = auth.Principal("alice", auth.SCOPES, {"admission"})
        with self.assertRaisesRegex(ValueError, "denied"):
            handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                 base_design=self.job, head_design=job2), alice)
        no_scope = auth.Principal("operator", {"status"}, {"admission"})
        with self.assertRaisesRegex(ValueError, "denied"):
            handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                 base_design=self.job, head_design=job2), no_scope)
        verify_job = handle(self.db, dict(self.verify, adapter="python"))["id"]
        self.db.claim()
        self.db.finish(verify_job, 1, result={"verdict": "VERIFIED"})
        with self.assertRaisesRegex(ValueError, "design not ready"):
            handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                 base_design=self.job, head_design=verify_job))
        with self.assertRaisesRegex(ValueError, "design mismatch"):
            handle(self.db, dict(v=1, op="proof_delta", target="access",
                                 base_design=self.job, head_design=job2))

        # G4: duplicate identical input rows must not collapse silently into 0/0/0.
        def submit_vectors(rows, design_hash):
            jid = handle(self.db, self.req)["id"]
            self.db.claim()
            raw_bytes = (json.dumps(rows, separators=(",", ":")) + "\n").encode()
            rec = dict(
                self.design,
                design_hash=design_hash,
                vectors=rows,
                proof=dict(self.design["proof"], cases=len(rows), vectors_sha256=engine.sha(raw_bytes)),
            )
            self.db.finish(jid, 1, result=rec)
            return jid

        dup_base = submit_vectors([[0, 0]], "c" * 64)
        dup_head = submit_vectors([[0, 0], [0, 0]], "d" * 64)
        dup_delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                         base_design=dup_base, head_design=dup_head))
        self.assertTrue(dup_delta["vectors_changed"])
        self.assertEqual((dup_delta["added_count"], dup_delta["removed_count"], dup_delta["changed_count"]), (0, 0, 0))
        self.assertEqual((dup_delta["base_row_count"], dup_delta["head_row_count"]), (1, 2))
        self.assertTrue(dup_delta["duplicates_detected"])
        self.assertFalse(dup_delta["duplicate_conflicts_detected"])
        self.assertEqual(dup_delta["base_duplicate_count"], 0)
        self.assertEqual(dup_delta["head_duplicate_count"], 1)
        self.assertEqual(dup_delta["duplicate_count_delta"], 1)
        self.assertEqual(dup_delta["duplicate_inputs"]["head"][0]["indices"], [0, 1])
        self.assertFalse(dup_delta["order_changed"])
        self.assertTrue(dup_delta["warnings"])

        # Duplicate input rows with conflicting expectations.
        conflict_head = submit_vectors([[0, 0], [0, 1]], "e" * 64)
        conflict_delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                              base_design=dup_base, head_design=conflict_head))
        self.assertTrue(conflict_delta["duplicates_detected"])
        self.assertTrue(conflict_delta["duplicate_conflicts_detected"])
        self.assertEqual(conflict_delta["head_conflict_count"], 1)
        self.assertEqual(conflict_delta["changed_count"], 1)
        self.assertTrue(conflict_delta["duplicate_inputs"]["head"][0]["conflicting"])
        self.assertTrue(any("conflicting" in w for w in conflict_delta["warnings"]))

        # Identical conflicting duplicates still surface the conflict warning.
        same_conflict = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                             base_design=conflict_head, head_design=conflict_head))
        self.assertFalse(same_conflict["vectors_changed"])
        self.assertTrue(same_conflict["duplicates_detected"])
        self.assertTrue(same_conflict["duplicate_conflicts_detected"])

        # Order-only change (and duplicate relative reorder).
        ord_base = submit_vectors([[0, 0], [1, 1]], "1" * 64)
        ord_head = submit_vectors([[1, 1], [0, 0]], "2" * 64)
        ord_delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                         base_design=ord_base, head_design=ord_head))
        self.assertTrue(ord_delta["vectors_changed"])
        self.assertEqual((ord_delta["added_count"], ord_delta["removed_count"], ord_delta["changed_count"]), (0, 0, 0))
        self.assertTrue(ord_delta["order_changed"])
        self.assertEqual(ord_delta["order_changed_count"], 2)
        self.assertFalse(ord_delta["duplicates_detected"])
        self.assertTrue(any("order" in w for w in ord_delta["warnings"]))

        dord_base = submit_vectors([[0, 0], [1, 1], [0, 0]], "3" * 64)
        dord_head = submit_vectors([[0, 0], [0, 0], [1, 1]], "4" * 64)
        dord_delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                          base_design=dord_base, head_design=dord_head))
        self.assertTrue(dord_delta["order_changed"])
        self.assertTrue(dord_delta["duplicates_detected"])

        # Object key order change (canonical content matches, serialized SHA differs).
        kord_base = submit_vectors([[{"a": 1, "b": 2}, {"x": 1, "y": 2}]], "5" * 64)
        kord_head = submit_vectors([[{"b": 2, "a": 1}, {"y": 2, "x": 1}]], "6" * 64)
        kord_delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                          base_design=kord_base, head_design=kord_head))
        self.assertTrue(kord_delta["vectors_changed"])
        self.assertEqual((kord_delta["added_count"], kord_delta["removed_count"], kord_delta["changed_count"]), (0, 0, 0))
        self.assertTrue(kord_delta["object_key_order_changed"])
        self.assertEqual(kord_delta["object_key_order_changed_count"], 1)
        self.assertFalse(kord_delta["order_changed"])
        self.assertTrue(any("object key order" in w for w in kord_delta["warnings"]))

        # Distinct JSON types (1 vs True, 1 vs 1.0) count as changed_count=1.
        t_base = submit_vectors([[0, 1]], "7" * 64)
        t_bool = submit_vectors([[0, True]], "8" * 64)
        t_float = submit_vectors([[0, 1.0]], "9" * 64)
        for other in (t_bool, t_float):
            t_delta = handle(self.db, dict(v=1, op="proof_delta", target="admission",
                                           base_design=t_base, head_design=other))
            self.assertEqual(t_delta["changed_count"], 1)

    def test_before_upgrade(self):
        from rattle_server import service
        self.db.finish(self.job, 1, result=self.design)
        legacy = dict(self.verify, **engine.identity(self.verify))
        self.assertEqual(service.design_for(self.db, legacy), self.design)

    def test_object_vector_bytes_survive_storage(self):
        import hashlib
        request = self.db.get(self.job)["request"]
        rows = [[{"z": 7, "a": 1}, {"y": 2, "b": 0}]]
        raw = (json.dumps(rows, separators=(",", ":")) + "\n").encode()
        proof = dict(self.design["proof"], cases=1, vectors_sha256=hashlib.sha256(raw).hexdigest())
        record = dict(self.design, vectors=rows, proof=proof)
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/"proof_receipt.json").write_text(json.dumps(proof))
            with patch.object(engine, "targets", return_value={"admission":{"design":folder}}):
                engine.check_design(request, record)
                self.db.finish(self.job, 1, result=record)
                engine.check_design(request, self.db.get(self.job)["result"])

    def test_database_failure_returns_json(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/"jobs.db").mkdir()
            p = subprocess.run([engine.ROOT / "rattlectl"], env=dict(os.environ, RATTLE_STATE=folder),
                               input=b'{"v":1,"op":"doctor"}', capture_output=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertFalse(json.loads(p.stdout)["ok"])

    def test_rust_verify_and_audit_and_build_failed_propagation(self):
        self.db.finish(self.job, 1, result=self.design)
        verify_req = dict(self.verify, adapter="rust")
        verify_req.update(engine.identity(verify_req))
        with tempfile.TemporaryDirectory() as tmp:
            v_res = engine.execute(verify_req, self.design, Path(tmp))
        self.assertEqual(v_res["verdict"], "VERIFIED")
        self.assertEqual(sorted(v_res["killed"]), ["skip-oracle", "skip-real", "skip-replay"])

        audit_req = dict(self.verify, op="audit", adapter="rust")
        audit_req.update(engine.identity(audit_req))
        with tempfile.TemporaryDirectory() as tmp:
            a_res = engine.execute(audit_req, self.design, Path(tmp))
        self.assertEqual(a_res["verdict"], "AUDITED")
        self.assertEqual(a_res["audit_verdict"], "AUDIT_CLEAN")
        self.assertTrue(a_res["can_certify_core"])
        self.assertEqual(a_res["build_failed"], [])
        self.assertEqual(a_res["build_failed_witnesses"], {})

        # build_failed mutants must fail closed (AUDIT_FAILED, can_certify_core=False).
        lock = {"cases": [11], "count": 1, "regression_vectors_sha256": "0" * 64}
        witness = {"case": 11, "expected": [11, 0, 0], "observed": None, "total_differences": 0, "error": "rustc failed"}
        fake = dict(
            baseline_ran=True, baseline_matched=True, cases=256, mismatch_count=0,
            counterexamples=[], killed=["skip-oracle", "skip-real"], survived=[],
            build_failed=["skip-replay"],
            mutation_witnesses={
                "skip-oracle": {"case": 11, "expected": [11, 0, 0], "observed": [11, 1, 0], "total_differences": 1},
                "skip-real": {"case": 223, "expected": [223, 1, 0], "observed": [223, 1, 1], "total_differences": 1},
            },
            surviving_witnesses={},
            build_failed_witnesses={"skip-replay": witness},
            regression_lock=lock,
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine.replay, "audit", return_value=fake):
            failed = engine.execute(audit_req, self.design, Path(tmp))
        self.assertEqual(failed["verdict"], "AUDIT_FAILED")
        self.assertFalse(failed["can_certify_core"])
        self.assertEqual(failed["build_failed"], ["skip-replay"])
        self.assertEqual(failed["survived"], [])
        self.assertIn("skip-replay", failed["build_failed_witnesses"])

        # Unexpected build_failed_witnesses entry when all mutants are killed triggers AUDIT_INVALID_INPUT.
        bad_fake = dict(
            fake,
            killed=["skip-oracle", "skip-real", "skip-replay"],
            build_failed=[],
            mutation_witnesses={
                **fake["mutation_witnesses"],
                "skip-replay": {"case": 191, "expected": [191, 1, 0], "observed": [191, 1, 1], "total_differences": 1},
            },
            build_failed_witnesses={"skip-replay": witness},
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine.replay, "audit", return_value=bad_fake):
            invalid = engine.execute(audit_req, self.design, Path(tmp))
        self.assertEqual(invalid["verdict"], "AUDIT_FAILED")
        self.assertEqual(invalid["audit_verdict"], "AUDIT_INVALID_INPUT")

        # Operator allow_build_rs config validation.
        self.assertEqual(engine._operator_adapter_options({}, "rust")[0], False)
        self.assertEqual(engine._operator_adapter_options({"allow_build_rs": True}, "rust")[0], True)
        self.assertEqual(engine._operator_adapter_options({"allow_build_rs": {"rust": True}}, "go")[0], False)
        self.assertEqual(engine._operator_adapter_options({"allow_build_rs": {"rust": True}}, "rust")[0], True)
        with self.assertRaisesRegex(ValueError, "invalid allow_build_rs"):
            engine._operator_adapter_options({"allow_build_rs": "yes"}, "rust")

    def test_audit_propagates_g1_g2_stage_reason_and_partition_guards(self):
        self.db.finish(self.job, 1, result=self.design)
        req = dict(self.verify, op="audit", adapter="python")
        req.update(engine.identity(req))
        expected = req["required_mutants"]
        lock = {"cases": [0], "count": 1, "regression_vectors_sha256": "0" * 64}

        # G1: real adapter execution with mismatched baseline stops scoring and propagates not_run + mismatch stage.
        targets = engine.targets()
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "targets", return_value=targets):
            root = Path(tmp)
            bad_adapter = root / "bad_adapter"
            bad_adapter.mkdir()
            src = (
                "import json, sys\n"
                "xs = json.load(sys.stdin)\n"
                "print(json.dumps([[m, 0, 1] for m in xs]))\n"
            )
            (bad_adapter / "policy.py").write_text(src)
            (bad_adapter / "adapter.json").write_text(json.dumps({
                "language": "python",
                "source": "policy.py",
                "output_bits": True,
                "mutants": [
                    {"id": expected[0], "old": "0, 1", "new": "0,  1", "case": 0},
                    {"id": expected[1], "old": "json.dumps([[m", "new": "json.dumps([ [m", "case": 1},
                    {"id": expected[2], "old": "xs = json.load(sys.stdin)", "new": "xs = json.load( sys.stdin )", "case": 2},
                ],
            }))
            targets["admission"]["adapters"]["python"] = str(bad_adapter)
            g1_req = dict(self.verify, op="audit", adapter="python")
            g1_req.update(engine.identity(g1_req))
            g1_res = engine.execute(g1_req, self.design, root / "work")
            self.assertEqual(g1_res["verdict"], "AUDIT_FAILED")
            self.assertEqual(g1_res["audit_verdict"], "AUDIT_REGRESSION_MISMATCH")
            self.assertEqual(g1_res["audit_reason"], "baseline_mismatch")
            self.assertFalse(g1_res["can_certify_core"])
            self.assertEqual(g1_res["baseline_stage"], "mismatch")
            self.assertEqual(g1_res["baseline_reason"], "mismatch")
            self.assertTrue(g1_res["scoring_stopped"])
            self.assertEqual(g1_res["killed"], [])
            self.assertEqual(g1_res["survived"], [])
            self.assertEqual(g1_res["inconclusive"], [])
            self.assertEqual(g1_res["not_run"], expected)
            self.assertIsNone(g1_res["kill_rate"])
            # Persists cleanly through Spool.
            job_id = handle(self.db, dict(self.verify, op="audit", adapter="python"))["id"]
            self.db.claim()
            self.db.finish(job_id, 1, result=g1_res)
            stored = handle(self.db, dict(v=1, op="result", id=job_id))["result"]
            self.assertEqual(stored["baseline_stage"], "mismatch")
            self.assertEqual(stored["not_run"], expected)

        # G2: invalid mutant output propagates inconclusive (not survived) and kill_rate=None.
        g2_fake = dict(
            baseline_ran=True,
            baseline_matched=True,
            baseline_build_failed=False,
            baseline_stage="passed",
            baseline_reason=None,
            scoring_stopped=False,
            cases=256,
            mismatch_count=0,
            counterexamples=[],
            registered_mutants=expected,
            registered_count=len(expected),
            kill_rate=None,
            killed=expected[:2],
            survived=[],
            build_failed=[],
            inconclusive=expected[2:],
            not_run=[],
            mutation_witnesses={
                m: {"case": 0, "expected": [0, 0, 0], "observed": [0, 1, 0], "total_differences": 1, "reason": "target_diverged"}
                for m in expected[:2]
            },
            surviving_witnesses={},
            build_failed_witnesses={},
            inconclusive_witnesses={
                expected[2]: {
                    "case": 0, "expected": [0, 0, 0], "observed": None, "total_differences": 0,
                    "reason": "invalid_output", "error": "wrong row count",
                }
            },
            not_run_witnesses={},
            regression_lock=lock,
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine.replay, "audit", return_value=g2_fake):
            g2_res = engine.execute(req, self.design, Path(tmp))
        self.assertEqual(g2_res["verdict"], "AUDIT_FAILED")
        self.assertEqual(g2_res["audit_verdict"], "AUDIT_MUTANT_SURVIVED")
        self.assertEqual(g2_res["audit_reason"], "mutant_inconclusive")
        self.assertFalse(g2_res["can_certify_core"])
        self.assertEqual(g2_res["survived"], [])
        self.assertEqual(g2_res["inconclusive"], expected[2:])
        self.assertIsNone(g2_res["kill_rate"])

        # Overlapping partition IDs (same mutant in killed and inconclusive) fail closed as invalid_witnesses.
        overlap_fake = dict(
            g2_fake,
            killed=expected,
            inconclusive=expected[2:],
            mutation_witnesses={
                m: {"case": 0, "expected": [0, 0, 0], "observed": [0, 1, 0], "total_differences": 1, "reason": "target_diverged"}
                for m in expected
            },
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine.replay, "audit", return_value=overlap_fake):
            overlap_res = engine.execute(req, self.design, Path(tmp))
        self.assertEqual(overlap_res["verdict"], "AUDIT_FAILED")
        self.assertEqual(overlap_res["audit_verdict"], "AUDIT_MUTANT_SURVIVED")
        self.assertEqual(overlap_res["audit_reason"], "invalid_witnesses")
        self.assertFalse(overlap_res["can_certify_core"])
        self.assertIsNone(overlap_res["kill_rate"])

        # build_failed entry missing from inconclusive fails closed as invalid_witnesses.
        bad_subset = dict(
            g2_fake,
            build_failed=expected[1:2],
            build_failed_witnesses={
                expected[1]: {
                    "case": 0, "expected": [0, 0, 0], "observed": None, "total_differences": 0,
                    "reason": "build_error", "error": "boom",
                }
            },
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine.replay, "audit", return_value=bad_subset):
            subset_res = engine.execute(req, self.design, Path(tmp))
        self.assertEqual(subset_res["verdict"], "AUDIT_FAILED")
        self.assertEqual(subset_res["audit_verdict"], "AUDIT_MUTANT_SURVIVED")
        self.assertEqual(subset_res["audit_reason"], "invalid_witnesses")
        self.assertFalse(subset_res["can_certify_core"])

        # Mismatched registered_mutants when all expected mutants claim killed fails closed as AUDIT_INVALID_INPUT.
        bad_reg = dict(
            g2_fake,
            registered_mutants=expected + ["ghost"],
            killed=expected,
            inconclusive=[],
            mutation_witnesses={
                m: {"case": 0, "expected": [0, 0, 0], "observed": [0, 1, 0], "total_differences": 1, "reason": "target_diverged"}
                for m in expected
            },
            inconclusive_witnesses={},
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine.replay, "audit", return_value=bad_reg):
            reg_res = engine.execute(req, self.design, Path(tmp))
        self.assertEqual(reg_res["verdict"], "AUDIT_FAILED")
        self.assertEqual(reg_res["audit_verdict"], "AUDIT_INVALID_INPUT")
        self.assertEqual(reg_res["audit_reason"], "invalid_witnesses")
        self.assertFalse(reg_res["can_certify_core"])
        self.assertIsNone(reg_res["kill_rate"])

    def test_worker_errors_are_actionable(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/"jobs.db").mkdir()
            for mode in ["--gateway", "--worker"]:
                p = subprocess.run([engine.ROOT / "rattlectl", mode],
                                   env=dict(os.environ, RATTLE_STATE=folder),
                                   input=b"{}", capture_output=True, timeout=5)
                self.assertNotEqual(p.returncode, 0)
                error = json.loads(p.stdout)["error"]
                self.assertTrue(error.strip())
                if mode == "--worker":
                    self.assertIn(b"worker", p.stderr)
                self.assertEqual(error == "request denied or invalid", mode == "--gateway")
