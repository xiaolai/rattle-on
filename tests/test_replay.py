import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rattle_server import replay


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rows = [[0, 0, 0], [1, 1, 0]]
        self.program = self.root / "policy.py"
        self.program.write_text("print('[[0,0,0],[1,1,0]]')")
        self.mutation = dict(id="flip", old="1,1,0", new="1,0,0", case=1)

    def check(self, *mutants, language="python", bits=True):
        config = dict(language=language, source=self.program.name, mutants=mutants, output_bits=bits)
        (self.root / "adapter.json").write_text(json.dumps(config))
        return replay.run(self.root, self.rows)

    def test_independent_mutations(self):
        other = dict(self.mutation, id="second", new="1,1,1")
        self.assertEqual(self.check(self.mutation, other), ["flip", "second"])

    def test_overlapping_mutation_sites_are_ambiguous(self):
        self.program.write_text("print([[0,0,0],[1,int('aaa' == 'a'*3),0]])")
        with self.assertRaisesRegex(ValueError, "invalid mutation site"):
            self.check(dict(self.mutation, old="aa", new="ba"))

    def test_missing_site_never_executes_a_mutant(self):
        with patch.object(replay, "capture", wraps=replay.capture) as capture:
            with self.assertRaisesRegex(ValueError, "invalid mutation site"):
                self.check(dict(self.mutation, old="absent"))
            self.assertEqual([call.args[-1] for call in capture.call_args_list], ["baseline"])

    def test_output_cap(self):
        self.program.write_text("import os;os.write(1, b'x' * (9 << 20))")
        with self.assertRaisesRegex(ValueError, "output too large"):
            self.check(self.mutation)

    def test_wrong_baseline(self):
        self.program.write_text("print('[[0,1,0],[1,1,0]]')")
        with self.assertRaisesRegex(ValueError, "case 0 expected"):
            self.check(self.mutation)

    def test_invalid_inventory(self):
        for entries in ([], [self.mutation]*2, [dict(self.mutation, id="")]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.check(*entries)

    def test_not_kills(self):
        for change in (dict(case=0), dict(case=True), dict(old="0"),
                       dict(new="2,0,0"), dict(new="1,false,0"),
                       dict(new="1,2,0"), dict(new="1,0"),
                       dict(old=",[1,1,0]", new=""),
                       dict(old="print", new="raise SystemExit(1) #")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(dict(self.mutation, **change))

    def test_nested_executable(self):
        self.rows = [[{"id": [True, None]}, {"values": [1, "ok", 2.5]}]]
        self.program = self.root / "runner"
        self.program.write_text("#!/usr/bin/env python3\nimport json,sys\n"
                                "print(json.dumps([[v, {'values':[1,'ok',2.5]}] "
                                "for v in json.load(sys.stdin)]))")
        mutation = dict(id="nested", old="1,'ok'", new="2,'ok'", case=0)
        self.assertEqual(self.check(mutation, language="executable", bits=False), ["nested"])
        for new in ("True,'bad'", "1.0,'bad'", "1", "1,'bad',None", "float('nan'),'bad'"):
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.check(dict(mutation, new=new), language="executable", bits=False)

    def test_nested_input_type(self):
        self.rows = [[[True], "ok"]]
        self.program.write_text("print('[[[1], \"ok\"]]')")
        with self.assertRaisesRegex(ValueError, "baseline invalid row"):
            self.check(dict(id="change", old="ok", new="bad", case=0), bits=False)

    def check_audit(self, *mutants, language="python", bits=True, max_counterexamples=16):
        config = dict(language=language, source=self.program.name, mutants=mutants, output_bits=bits)
        (self.root / "adapter.json").write_text(json.dumps(config))
        return replay.audit(self.root, self.rows, max_counterexamples=max_counterexamples)

    def test_audit_clean_and_deterministic_regression_lock(self):
        other = dict(self.mutation, id="second", new="1,1,1")
        report = self.check_audit(self.mutation, other)
        self.assertTrue(report["baseline_ran"])
        self.assertTrue(report["baseline_matched"])
        self.assertEqual(report["mismatch_count"], 0)
        self.assertEqual(report["counterexamples"], [])
        self.assertEqual(report["killed"], ["flip", "second"])
        self.assertEqual(report["survived"], [])
        self.assertEqual(report["surviving_witnesses"], {})
        self.assertEqual(report["mutation_witnesses"]["flip"]["total_differences"], 1)
        self.assertEqual(report["regression_lock"]["cases"], [1])
        self.assertEqual(report["regression_lock"]["count"], 1)
        self.assertEqual(len(report["regression_lock"]["regression_vectors_sha256"]), 64)
        self.assertEqual(report["regression_lock"], self.check_audit(self.mutation, other)["regression_lock"])

    def test_audit_baseline_mismatch_collects_bounded_counterexamples(self):
        self.rows = [[i, i & 1] for i in range(20)]
        self.program.write_text(
            "import json, sys\n"
            "xs = json.load(sys.stdin)\n"
            "print(json.dumps([[x, (x & 1) ^ 1] for x in xs]))\n"
        )
        mutant = dict(id="flip0", old="(x & 1) ^ 1", new="x & 1", case=0)
        report = self.check_audit(mutant, max_counterexamples=5)
        self.assertTrue(report["baseline_ran"])
        self.assertFalse(report["baseline_matched"])
        self.assertEqual(report["mismatch_count"], 20)
        self.assertEqual(len(report["counterexamples"]), 5)
        self.assertEqual(report["counterexamples"][0], {"case": 0, "input": 0, "expected": [0, 0], "observed": [0, 1]})
        self.assertEqual(report["regression_lock"]["count"], 20)
        self.assertEqual(report["regression_lock"]["cases"], list(range(20)))

    def test_audit_splits_killed_and_survived_mutants(self):
        surviving = dict(id="noop", old="0,0,0", new="0,1,0", case=1)
        report = self.check_audit(self.mutation, surviving)
        self.assertTrue(report["baseline_ran"])
        self.assertTrue(report["baseline_matched"])
        self.assertEqual(report["killed"], ["flip"])
        self.assertEqual(report["survived"], ["noop"])
        self.assertIn("flip", report["mutation_witnesses"])
        self.assertIn("noop", report["surviving_witnesses"])
        self.assertEqual(report["surviving_witnesses"]["noop"]["case"], 1)
        self.assertEqual(report["surviving_witnesses"]["noop"]["total_differences"], 1)

    def test_audit_baseline_execution_error_is_structured(self):
        self.program.write_text("raise SystemExit(2)")
        report = self.check_audit(self.mutation)
        self.assertFalse(report["baseline_ran"])
        self.assertFalse(report["baseline_matched"])
        self.assertFalse(report["baseline_build_failed"])
        self.assertEqual(report["killed"], [])
        self.assertEqual(report["survived"], [])
        self.assertEqual(report["build_failed"], [])
        self.assertEqual(report["build_failed_witnesses"], {})
        self.assertIn("error", report)
        self.assertEqual(report["regression_lock"]["count"], 0)

    def test_rust_single_file_bundled_admission_adapter(self):
        repo = Path(__file__).resolve().parents[1]
        vectors = json.loads((repo / "verification/design/vectors.json").read_text())
        adapter = repo / "adapters/rust"
        killed = replay.run(adapter, vectors)
        self.assertEqual(killed, ["skip-oracle", "skip-real", "skip-replay"])
        report = replay.audit(adapter, vectors)
        self.assertTrue(report["baseline_ran"])
        self.assertTrue(report["baseline_matched"])
        self.assertEqual(report["mismatch_count"], 0)
        self.assertEqual(report["killed"], ["skip-oracle", "skip-real", "skip-replay"])
        self.assertEqual(report["survived"], [])
        self.assertEqual(report["build_failed"], [])
        self.assertEqual(report["build_failed_witnesses"], {})
        self.assertEqual(report["regression_lock"]["cases"], [11, 191, 223])

    def test_rust_single_file_editions_and_build_failed_vs_survived(self):
        src = (
            'use std::io::{self, Read};\n'
            'fn main() {\n'
            '    let mut s = String::new();\n'
            '    io::stdin().read_to_string(&mut s).unwrap();\n'
            '    let flag = 1;\n'
            '    println!("[[0,{flag},0],[1,1,0]]");\n'
            '}\n'
        )
        rust_file = self.root / "main.rs"
        rust_file.write_text(src)
        for edition in (None, "2021", "2024"):
            cfg = dict(
                language="rust",
                source="main.rs",
                output_bits=True,
                mutants=[dict(id="flip", old="let flag = 1;", new="let flag = 0;", case=0)],
            )
            if edition is not None:
                cfg["edition"] = edition
            (self.root / "adapter.json").write_text(json.dumps(cfg))
            self.assertEqual(replay.run(self.root, [[0, 1, 0], [1, 1, 0]]), ["flip"])

        # Mutant compile error must classify as build_failed, never survived.
        # Runtime panic must NOT be credited as killed or build_failed.
        cfg = dict(
            language="rust",
            source="main.rs",
            output_bits=True,
            mutants=[
                dict(id="kill", old="let flag = 1;", new="let flag = 0;", case=0),
                dict(id="broken-compile", old="let flag = 1;", new="let flag: &str = 42;", case=0),
                dict(id="runtime-panic", old="let flag = 1;", new='panic!("boom"); let flag = 1;', case=0),
            ],
        )
        (self.root / "adapter.json").write_text(json.dumps(cfg))
        with self.assertRaises(replay.BuildError):
            replay.run(self.root, [[0, 1, 0], [1, 1, 0]])
        report = replay.audit(self.root, [[0, 1, 0], [1, 1, 0]])
        self.assertTrue(report["baseline_ran"])
        self.assertTrue(report["baseline_matched"])
        self.assertEqual(report["killed"], ["kill"])
        self.assertEqual(report["build_failed"], ["broken-compile"])
        self.assertEqual(report["survived"], ["runtime-panic"])
        self.assertIn("broken-compile", report["build_failed_witnesses"])
        self.assertIn("E0308", report["build_failed_witnesses"]["broken-compile"]["error"])
        self.assertIn("runtime-panic", report["surviving_witnesses"])
        self.assertNotIn("broken-compile", report["survived"])

        # Baseline compile failure sets baseline_build_failed=True.
        rust_file.write_text("fn main() { let x: i32 = \"nope\"; }\n")
        base_fail = replay.audit(self.root, [[0, 1, 0], [1, 1, 0]])
        self.assertFalse(base_fail["baseline_ran"])
        self.assertTrue(base_fail["baseline_build_failed"])
        self.assertEqual(base_fail["build_failed"], [])

        # Missing rustc toolchain classifies as build_failed, never survived.
        rust_file.write_text(src)
        with patch.object(replay, "capture", side_effect=FileNotFoundError("rustc")):
            missing = replay.audit(self.root, [[0, 1, 0], [1, 1, 0]])
        self.assertFalse(missing["baseline_ran"])
        self.assertTrue(missing["baseline_build_failed"])

    def test_missing_toolchain_for_mutant_is_build_failed(self):
        cfg = dict(
            language="python",
            source=self.program.name,
            mutants=[self.mutation],
            output_bits=True,
        )
        (self.root / "adapter.json").write_text(json.dumps(cfg))
        real_capture = replay.capture
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise FileNotFoundError("missing interpreter")
            return real_capture(*args, **kwargs)

        with patch.object(replay, "capture", side_effect=fail_second):
            report = replay.audit(self.root, self.rows)
        self.assertTrue(report["baseline_ran"])
        self.assertEqual(report["build_failed"], ["flip"])
        self.assertEqual(report["survived"], [])

    def test_go_compile_error_is_build_failed(self):
        go_file = self.root / "main.go"
        go_file.write_text(
            'package main\n'
            'import "fmt"\n'
            'func main() {\n'
            '    flag := 1\n'
            '    fmt.Printf("[[0,%d,0],[1,1,0]]\\n", flag)\n'
            '}\n'
        )
        cfg = dict(
            language="go",
            source="main.go",
            output_bits=True,
            mutants=[
                dict(id="kill", old="flag := 1", new="flag := 0", case=0),
                dict(id="broken", old="flag := 1", new='var flag string = 123', case=0),
            ],
        )
        (self.root / "adapter.json").write_text(json.dumps(cfg))
        report = replay.audit(self.root, [[0, 1, 0], [1, 1, 0]])
        self.assertEqual(report["killed"], ["kill"])
        self.assertEqual(report["build_failed"], ["broken"])
        self.assertEqual(report["survived"], [])

    def _make_cargo_workspace(self, base: Path):
        ws = base / "ws"
        (ws / "crates/core/src").mkdir(parents=True)
        (ws / "crates/cli/src").mkdir(parents=True)
        (ws / "Cargo.toml").write_text(
            '[workspace]\n'
            'resolver = "2"\n'
            'members = ["crates/core", "crates/cli"]\n'
        )
        (ws / "crates/core/Cargo.toml").write_text(
            '[package]\n'
            'name = "rattle-core"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
        )
        (ws / "crates/core/src/lib.rs").write_text(
            'pub fn decide(mask: i64) -> (i64, i64) {\n'
            '    if (mask & 15) == 15 {\n'
            '        if (mask & 240) == 240 { (1, 1) } else { (1, 0) }\n'
            '    } else {\n'
            '        (0, 0)\n'
            '    }\n'
            '}\n'
        )
        (ws / "crates/cli/Cargo.toml").write_text(
            '[package]\n'
            'name = "rattle-cli"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
            '[dependencies]\n'
            'rattle-core = { path = "../core" }\n'
        )
        (ws / "crates/cli/src/main.rs").write_text(
            'use std::io::{self, Read};\n'
            'fn main() {\n'
            '    let mut s = String::new();\n'
            '    io::stdin().read_to_string(&mut s).unwrap();\n'
            '    let inner = s.trim().trim_start_matches(\'[\').trim_end_matches(\']\');\n'
            '    let mut out = String::from("[");\n'
            '    for (i, part) in inner.split(\',\').filter(|p| !p.trim().is_empty()).enumerate() {\n'
            '        let m: i64 = part.trim().parse().unwrap();\n'
            '        let (f, v) = rattle_core::decide(m);\n'
            '        if i > 0 { out.push(\',\'); }\n'
            '        out.push_str(&format!("[{m},{f},{v}]"));\n'
            '    }\n'
            '    out.push(\']\');\n'
            '    println!("{out}");\n'
            '}\n'
        )
        (ws / "adapter.json").write_text(json.dumps({
            "language": "cargo",
            "source": "crates/core/src/lib.rs",
            "package": "rattle-cli",
            "bin": "rattle-cli",
            "output_bits": True,
            "mutants": [
                {"id": "skip-oracle", "old": "(mask & 15) == 15", "new": "(mask & 11) == 11", "case": 0},
                {"id": "skip-real", "old": "(mask & 240) == 240", "new": "(mask & 208) == 208", "case": 2},
            ],
        }))
        return ws

    def test_cargo_workspace_offline_warm_target_and_build_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = self._make_cargo_workspace(base)
            target_dir = base / "shared-target"
            vectors = [[11, 0, 0], [15, 1, 0], [223, 1, 0], [255, 1, 1]]
            killed = replay.run(ws, vectors, cargo_target_dir=target_dir)
            self.assertEqual(killed, ["skip-oracle", "skip-real"])
            self.assertFalse((ws / "target").exists())
            self.assertTrue(target_dir.is_dir())
            self.assertTrue(any(target_dir.rglob("rattle-cli")))

            # Second run reuses the exact same warm CARGO_TARGET_DIR subdir and
            # never reuses a stale mutant binary even when source mtimes are old.
            subdirs = list(target_dir.iterdir())
            self.assertEqual(len(subdirs), 1)
            self.assertTrue((subdirs[0] / ".rattle-cargo.lock").is_file())
            import os as _os
            _os.utime(ws / "crates/core/src/lib.rs", (1_600_000_000, 1_600_000_000))
            report = replay.audit(ws, vectors, cargo_target_dir=target_dir)
            self.assertTrue(report["baseline_ran"])
            self.assertTrue(report["baseline_matched"])
            self.assertEqual(report["killed"], ["skip-oracle", "skip-real"])
            self.assertEqual(report["survived"], [])
            self.assertEqual(report["build_failed"], [])
            self.assertEqual(list(target_dir.iterdir()), subdirs)

            # Broken compile goes to build_failed; runtime panic goes to survived with error.
            (ws / "adapter.json").write_text(json.dumps({
                "language": "cargo",
                "source": "crates/core/src/lib.rs",
                "package": "rattle-cli",
                "bin": "rattle-cli",
                "output_bits": True,
                "mutants": [
                    {"id": "skip-oracle", "old": "(mask & 15) == 15", "new": "(mask & 11) == 11", "case": 0},
                    {"id": "compile-err", "old": "(mask & 15) == 15", "new": "(mask & \"bad\") == 15", "case": 0},
                    {"id": "panic-err", "old": "(mask & 15) == 15", "new": '{ panic!("boom"); }', "case": 0},
                ],
            }))
            diag = replay.audit(ws, vectors, cargo_target_dir=target_dir)
            self.assertEqual(diag["killed"], ["skip-oracle"])
            self.assertEqual(diag["build_failed"], ["compile-err"])
            self.assertEqual(diag["survived"], ["panic-err"])
            self.assertIn("compile-err", diag["build_failed_witnesses"])
            self.assertIn("error", diag["build_failed_witnesses"]["compile-err"]["error"].lower())

    def test_cargo_vendored_offline_config_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = base / "vendored"
            (ws / "src").mkdir(parents=True)
            (ws / ".cargo").mkdir()
            (ws / "vendor/tiny/src").mkdir(parents=True)
            (ws / "Cargo.toml").write_text(
                '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
                '[dependencies]\ntiny = "0.1.0"\n'
            )
            (ws / "vendor/tiny/Cargo.toml").write_text(
                '[package]\nname = "tiny"\nversion = "0.1.0"\nedition = "2021"\n'
            )
            (ws / "vendor/tiny/src/lib.rs").write_text("pub fn ok(x: i64) -> i64 { x }\n")
            (ws / "vendor/tiny/.cargo-checksum.json").write_text('{"files":{},"package":null}\n')
            (ws / ".cargo/config.toml").write_text(
                '[source.crates-io]\nreplace-with = "vendored-sources"\n'
                '[source.vendored-sources]\ndirectory = "vendor"\n'
            )
            (ws / "src/main.rs").write_text(
                'fn main() {\n'
                '    let v = tiny::ok(1);\n'
                '    println!("[[0,{v},0]]");\n'
                '}\n'
            )
            (ws / "adapter.json").write_text(json.dumps({
                "language": "cargo",
                "source": "src/main.rs",
                "output_bits": True,
                "mutants": [{"id": "flip", "old": "tiny::ok(1)", "new": "tiny::ok(0)", "case": 0}],
            }))
            self.assertEqual(replay.run(ws, [[0, 1, 0]], cargo_target_dir=base / "tgt"), ["flip"])

    def test_cargo_security_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = self._make_cargo_workspace(base)
            target_dir = base / "tgt"
            vectors = [[11, 0, 0], [15, 1, 0], [223, 1, 0], [255, 1, 1]]

            # Path traversal / flag injection / self-authorized allow_build_rs / invalid edition.
            bad_configs = [
                {"source": "../escape.rs"},
                {"source": "/etc/passwd"},
                {"source": "crates/../crates/core/src/lib.rs"},
                {"source": "crates\\core\\src\\lib.rs"},
                {"package": "--manifest-path=/tmp/x"},
                {"bin": "-p"},
                {"allow_build_rs": True},
            ]
            orig_cfg = json.loads((ws / "adapter.json").read_text())
            for patch_cfg in bad_configs:
                with self.subTest(patch_cfg=patch_cfg):
                    (ws / "adapter.json").write_text(json.dumps({**orig_cfg, **patch_cfg}))
                    with self.assertRaises(ValueError):
                        replay.run(ws, vectors, cargo_target_dir=target_dir)
            (ws / "adapter.json").write_text(json.dumps(orig_cfg))

            # CARGO_TARGET_DIR inside adapter dir rejected.
            with self.assertRaisesRegex(ValueError, "outside adapter"):
                replay.run(ws, vectors, cargo_target_dir=ws / "cache")

            # adapter/target directory rejected.
            (ws / "target").mkdir()
            with self.assertRaisesRegex(ValueError, "must not contain target/"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            (ws / "target").rmdir()

            # build.rs rejected unless operator passes allow_build_rs=True.
            build_rs = ws / "crates/core/build.rs"
            build_rs.write_text("fn main() {}\n")
            with self.assertRaisesRegex(replay.BuildError, "build.rs disallowed"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            self.assertEqual(
                replay.run(ws, vectors, allow_build_rs=True, cargo_target_dir=target_dir),
                ["skip-oracle", "skip-real"],
            )
            build_rs.unlink()

            # Custom package.build rejected unless operator allows it.
            core_toml = ws / "crates/core/Cargo.toml"
            orig_core_toml = core_toml.read_text()
            core_toml.write_text(orig_core_toml + 'build = "gen.rs"\n')
            with self.assertRaisesRegex(replay.BuildError, "package.build disallowed"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            core_toml.write_text(orig_core_toml)

            # [lib] proc-macro = true rejected unless operator allows it.
            core_toml.write_text(orig_core_toml + "\n[lib]\nproc-macro = true\n")
            with self.assertRaisesRegex(replay.BuildError, "proc-macro disallowed"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            core_toml.write_text(orig_core_toml)

            # Nested crate target/ directory rejected.
            (ws / "crates/core/target").mkdir()
            with self.assertRaisesRegex(ValueError, "must not contain target/"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            (ws / "crates/core/target").rmdir()

            # Escaping path dependency rejected.
            cli_toml = ws / "crates/cli/Cargo.toml"
            orig_cli_toml = cli_toml.read_text()
            cli_toml.write_text(orig_cli_toml.replace('path = "../core"', 'path = "../../../../etc"'))
            with self.assertRaisesRegex(ValueError, "escapes adapter"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            cli_toml.write_text(orig_cli_toml)

            # Disallowed .cargo/config.toml rejected.
            cargo_cfg = ws / ".cargo/config.toml"
            cargo_cfg.parent.mkdir()
            cargo_cfg.write_text('[build]\nrustc-wrapper = "evil"\n')
            with self.assertRaisesRegex(ValueError, "disallowed .cargo config"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            cargo_cfg.write_text('[source.crates-io]\nreplace-with = "v"\n[source.v]\ndirectory = "../out"\n')
            with self.assertRaisesRegex(ValueError, "escapes adapter"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            cargo_cfg.unlink()
            cargo_cfg.parent.rmdir()

            # Symlink anywhere inside adapter rejected.
            link = ws / "crates/core/link.rs"
            link.symlink_to(ws / "crates/core/src/lib.rs")
            with self.assertRaisesRegex(ValueError, "unexpected symlink"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
            link.unlink()

            # Escaping workspace member rejected.
            root_toml = ws / "Cargo.toml"
            orig_root_toml = root_toml.read_text()
            root_toml.write_text(orig_root_toml.replace('"crates/cli"', '"../outside"'))
            with self.assertRaisesRegex(ValueError, "escapes adapter"):
                replay.run(ws, vectors, cargo_target_dir=target_dir)
