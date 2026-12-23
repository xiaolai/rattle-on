"""Run the Linux installer on a disposable extracted release with a fake manager."""
import fcntl
from itertools import product
import json
import time
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ENTRIES = ("scripts/install.sh", "deploy/install.sh")
_SHIM_SOURCE = r"""
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <unistd.h>

int main(int argc, char **argv) {
    const char *base = strrchr(argv[0], '/');
    base = base ? base + 1 : argv[0];
    int direct = strcmp(base, "shim") != 0;
    const char *mode = direct ? base : (argc > 1 ? argv[1] : "");
    int arg0 = direct ? 1 : 2;
    if (strcmp(mode, "flock") == 0) {
        if (argc <= arg0 + 1) return 2;
        return flock(atoi(argv[arg0 + 1]), LOCK_EX | LOCK_NB) == 0 ? 0 : 1;
    }
    if (strcmp(mode, "mv") == 0) {
        if (argc <= arg0 + 2) return 2;
        return rename(argv[arg0 + 1], argv[arg0 + 2]) == 0 ? 0 : 1;
    }
    if (strcmp(mode, "readlink") == 0) {
        if (argc > arg0 + 1 && strcmp(argv[arg0], "-f") == 0) {
            char buf[PATH_MAX];
            if (!realpath(argv[arg0 + 1], buf)) return 1;
            puts(buf);
            return 0;
        }
        argv[arg0 - 1] = "/usr/bin/readlink";
        execv("/usr/bin/readlink", &argv[arg0 - 1]);
        return 127;
    }
    if (strcmp(mode, "ln") == 0) {
        char **args = malloc((size_t)(argc + 1) * sizeof(char *));
        if (!args) return 127;
        int out = 0;
        args[out++] = "/bin/ln";
        if (argc > arg0 && strcmp(argv[arg0], "-sT") == 0) {
            args[out++] = "-s";
            for (int i = arg0 + 1; i < argc; i++) args[out++] = argv[i];
        } else {
            for (int i = arg0; i < argc; i++) args[out++] = argv[i];
        }
        args[out] = NULL;
        execv("/bin/ln", args);
        return 127;
    }
    if (strcmp(mode, "timeout") == 0) {
        int idx = arg0;
        if (idx < argc && strcmp(argv[idx], "-k") == 0) idx += 2;
        idx += 1;
        if (idx >= argc) return 2;
        execvp(argv[idx], &argv[idx]);
        return 127;
    }
    return 2;
}
"""

MANAGER = """set -eu
shift # --user
if [[ -f "$HOME/restoring" ]]; then
    case "$FAIL_QUERY:$1" in
        reload:daemon-reload) echo failed-reload >> "$HOME/actions"; exit 1 ;;
        restart:restart) echo active > "$HOME/activity"; echo failed-restart >> "$HOME/actions"; exit 1 ;;
    esac
fi
echo "$*" >> "$HOME/actions"
case "$1" in
    show)
        case "$*" in
            *Version*) echo 250 ;;
            *ActiveState*|*UnitFileState*)
                if [[ "$*" == *ActiveState* ]]; then cat "$HOME/activity"; else cat "$HOME/enablement"; fi
                if [[ "$*" == *"$FAIL_QUERY"* ]]; then exit 1; fi ;;
            *LoadState*) echo not-found; if [[ $FAIL_QUERY == LoadState ]]; then exit 1; fi ;;
            *MainPID*)
                n=$(grep -c 'MainPID' "$HOME/actions")
                if [[ -f "$HOME/restoring" ]]; then
                    if [[ $FAIL_QUERY == unstable ]]; then echo "$n"; else echo 42; fi
                    exit 0
                fi
                if [[ $FAIL_QUERY == changing || $FAIL_QUERY == rollback ]]; then echo "$n"; else echo 42; fi
                if [[ $FAIL_QUERY == MainPID ]] ||
                   [[ $FAIL_QUERY == confirm && $n -ge 3 && $((n % 2)) == 1 ]]; then
                    echo rejected-pid >> "$HOME/actions"
                    exit 1
                fi ;;
            *) exit 2 ;;
        esac ;;
    restart)
        if [[ -n ${PAUSE:-} ]]; then
            touch "$HOME/locked"
            for ((i=0; i<300; i++)); do
                [[ -f "$HOME/resume" ]] && break
                /bin/sleep .02
            done
            [[ -f "$HOME/resume" ]] || exit 3
        fi
        target=$(readlink "$HOME/.local/share/rattle-server/current")
        echo "restart $target" >> "$HOME/actions"
        if [[ "$target" == "$FAIL_RELEASE" || ( "$FAIL_QUERY" == rollback && "$target" == "$OLD" ) ]]; then echo failed > "$HOME/activity"; exit 1; fi
        if [[ $FAIL_QUERY == inactive && -f "$HOME/restoring" ]]; then
            echo inactive > "$HOME/activity"
        else
            echo active > "$HOME/activity"
        fi ;;
    stop) echo inactive > "$HOME/activity" ;;
    disable) echo disabled > "$HOME/enablement" ;;
    enable) echo enabled > "$HOME/enablement" ;;
    is-active) [[ $(cat "$HOME/activity") == active ]] ;;
    is-enabled) [[ $(cat "$HOME/enablement") == enabled ]] ;;
    reset-failed) touch "$HOME/restoring" ;;
    daemon-reload) ;;
    *) exit 2 ;;
esac
"""


class InstallerTests(unittest.TestCase):
    shim_bin = None

    @classmethod
    def setUpClass(cls):
        cls._shim_dir = tempfile.TemporaryDirectory()
        cc = shutil.which("cc")
        if sys.platform == "darwin" and cc:
            src = Path(cls._shim_dir.name) / "shim.c"
            out = Path(cls._shim_dir.name) / "shim"
            src.write_text(_SHIM_SOURCE)
            res = subprocess.run([cc, "-O2", "-o", str(out), str(src)], capture_output=True)
            if res.returncode == 0:
                cls.shim_bin = str(out)

    @classmethod
    def tearDownClass(cls):
        cls._shim_dir.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / ".local/share/rattle-server"
        self.old, self.new = [self.root / "releases" / (x * 40) for x in "ab"]
        self.old.mkdir(parents=True)
        self.new.mkdir()
        archive = self.home / "release.tar"
        with tarfile.open(archive, "w") as out:
            for path in (*ENTRIES, "scripts/auth.py", "rattlectl", "deploy/rattled.service", "rattle_server",
                         "targets.json", "adapters", "verification/design", "verification/access"):
                out.add(ROOT / path, arcname=path)
        with tarfile.open(archive) as source:
            if hasattr(tarfile, "data_filter"):
                source.extractall(self.new, filter="data")
            else:  # Python 3.10 without extraction filters, local fixture only
                source.extractall(self.new)
        self.assertTrue((self.new / ENTRIES[1]).is_symlink())
        (self.old / "deploy").mkdir()
        (self.old / "deploy/rattled.service").write_text("old unit")
        (self.old / "rattlectl").touch(mode=0o700)
        self.current = self.root / "current"
        self.current.symlink_to(self.old)
        self.cli = self.home / ".local/bin/rattlectl"
        self.cli.parent.mkdir()
        self.cli.symlink_to(self.current / "rattlectl")
        self.unit = self.home / ".config/systemd/user/rattled.service"
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("old unit")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        # Advance bash's own deadline clock instead of waiting 20 seconds per failure.
        self.clock = self.home / "clock"
        self.clock.write_text("sleep() { SECONDS=$((SECONDS + 4)); }\n")
        # Adapt the Linux-only utilities for macOS test runners.
        if self.shim_bin:
            for name in ("timeout", "ln", "mv", "readlink"):
                (self.bin / name).symlink_to(self.shim_bin)
            # Keep flock as a bash script so test_second_inspection can inject a hook.
            wrappers = {
                "systemctl": MANAGER,
                "flock": f'exec "{self.shim_bin}" flock "$@"',
            }
        else:
            wrappers = {
                "systemctl": MANAGER,
                "timeout": 'if [[ $1 == -k ]]; then shift 2; fi; shift; exec "$@"',
                "flock": """exec python3 -S - "$2" <<'PYTHON'
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
PYTHON""",
                "ln": 'if [[ $1 == -sT ]]; then shift; exec /bin/ln -s "$@"; fi; exec /bin/ln "$@"',
                "mv": 'exec python3 -S -c \'import os,sys; os.replace(*sys.argv[1:])\' "$2" "$3"',
                "readlink": 'if [[ $1 == -f ]]; then exec python3 -S -c \'import os,sys; print(os.path.realpath(sys.argv[1]))\' "$2"; fi; exec /usr/bin/readlink "$@"',
            }
        for name, body in wrappers.items():
            exe = self.bin / name
            exe.write_text("#!/bin/bash\n" + body + "\n")
            exe.chmod(0o700)

    def invoke(self, entry, query="none", fail=True, activity="active", enablement="enabled"):
        (self.home / "restoring").unlink(missing_ok=True)
        self.log = self.home / "actions"
        self.log.write_text("")
        self.activity = self.home / "activity"
        self.enablement = self.home / "enablement"
        self.activity.write_text(activity + "\n")
        self.enablement.write_text(enablement + "\n")
        return subprocess.run(["/bin/bash", self.new / entry], cwd=self.home, timeout=10,
                              capture_output=True, text=True, env=dict(
                                  PATH=f"{self.bin}:{os.environ['PATH']}", HOME=str(self.home),
                                  OLD=str(self.old), BASH_ENV=str(self.clock), FAIL_QUERY=query, FAIL_RELEASE=str(self.new) if fail else ""))

    def unchanged(self):
        self.assertEqual(self.current.readlink(), self.old)
        self.assertEqual(self.unit.read_text(), "old unit")
        self.assertEqual(self.cli.readlink(), self.current / "rattlectl")

    def test_upgrade_rollback(self):
        for entry, activity, enablement in product(
                ENTRIES, ("active", "inactive", "failed"), ("enabled", "disabled")):
            with self.subTest(entry=entry, activity=activity, enablement=enablement):
                result = self.invoke(entry, activity=activity, enablement=enablement)
                self.assertNotEqual(result.returncode, 0)
                self.unchanged()
                actions = self.log.read_text().splitlines()
                expected = [f"restart {self.new}"]
                if activity == "active":
                    expected.append(f"restart {self.old}")
                self.assertEqual([a for a in actions if a.startswith("restart /")], expected)
                self.assertEqual("stop rattled.service" in actions, activity != "active")
                self.assertEqual("disable rattled.service" in actions, enablement == "disabled")
                self.assertEqual(self.enablement.read_text().strip(), enablement)
                self.assertEqual(self.activity.read_text().strip(),
                                 "active" if activity == "active" else "inactive")

    def test_unstable_worker_restores_previous_installation(self):
        for entry, fault in product(ENTRIES, ("changing", "MainPID", "confirm")):
            with self.subTest(entry=entry, fault=fault):
                result = self.invoke(entry, query=fault, fail=False, enablement="disabled")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Worker did not stabilize", result.stderr)
                self.assertNotIn("Rollback incomplete", result.stderr)
                self.unchanged()
                actions = self.log.read_text().splitlines()
                self.assertEqual([a for a in actions if a.startswith("restart /")],
                                 [f"restart {self.new}", f"restart {self.old}"])
                self.assertGreaterEqual(sum("MainPID" in a for a in actions), 3)
                if fault == "confirm":
                    self.assertGreaterEqual(actions.count("rejected-pid"), 2)
                self.assertEqual(self.activity.read_text().strip(), "active")
                self.assertEqual(self.enablement.read_text().strip(), "disabled")

    def test_failed_load_lookup_rejects_not_found_output(self):
        paths = (self.current, self.cli, self.unit)
        for path in paths:
            path.unlink()
        self.cli.parent.rmdir()
        self.unit.parent.rmdir()
        self.unit.parent.parent.rmdir()
        (self.home / ".config").rmdir()
        lock = self.root / "install.lock"
        for entry, existing_lock in product(ENTRIES, (False, True)):
            with self.subTest(entry=entry, existing_lock=existing_lock):
                if existing_lock:
                    lock.write_text("keep")
                result = self.invoke(entry, query="LoadState", fail=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Cannot query service load state", result.stderr)
                self.assertTrue(all(a.startswith("show ") for a in self.log.read_text().splitlines()))
                for path in (*paths, self.cli.parent, self.home / ".config"):
                    self.assertFalse(os.path.lexists(path))
                if existing_lock:
                    self.assertEqual(lock.read_text(), "keep")
                    lock.unlink()
                else:
                    self.assertFalse(os.path.lexists(lock))

    def test_first_install_failure_removes_selection(self):
        for path in (self.current, self.cli, self.unit):
            path.unlink()
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                result = self.invoke(entry, activity="inactive", enablement="disabled")
                self.assertNotEqual(result.returncode, 0)
                actions = self.log.read_text().splitlines()
                self.assertIn(f"restart {self.new}", actions)
                self.assertIn("stop rattled.service", actions)
                self.assertIn("disable rattled.service", actions)
                self.assertEqual(self.activity.read_text().strip(), "inactive")
                self.assertEqual(self.enablement.read_text().strip(), "disabled")
                for path in (self.current, self.cli, self.unit):
                    self.assertFalse(os.path.lexists(path))

    def test_indeterminate_success_aborts_before_switch(self):
        cases = [("activity", v) for v in ("", "activating", "deactivating", "unknown")]
        cases += [("enablement", v) for v in ("", "enabled-runtime", "masked", "unknown")]
        stale = self.root / ".next.9999999"
        stale.symlink_to(self.old)
        for entry, (field, value) in product(ENTRIES, cases):
            with self.subTest(entry=entry, field=field, value=value):
                result = self.invoke(entry, **{field: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"Indeterminate service {field}", result.stderr)
                self.unchanged()
                self.assertEqual(stale.readlink(), self.old)
                self.assertTrue(all(a.startswith("show ") for a in self.log.read_text().splitlines()))

    def test_query_failure_aborts_before_switch(self):
        for query in ("ActiveState", "UnitFileState"):
            result = self.invoke(ENTRIES[0], query, enablement="disabled")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Cannot query", result.stderr)
            self.unchanged()
            self.assertTrue(all(a.startswith("show ") for a in
                                (self.home / "actions").read_text().splitlines()))

    def test_cleanup_preserves_unrelated_links(self):
        external = self.root / ".next.9999998"
        external.symlink_to(self.home / self.old.name)
        unrelated = self.root / ".next.backup.123"
        stale = self.root / ".next.9999999"
        for path in (unrelated, stale):
            path.symlink_to(self.old)
        result = self.invoke(ENTRIES[1], fail=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.current.readlink(), self.new)
        response = subprocess.check_output(
            [self.cli], input='{"v":1,"op":"targets"}', text=True, cwd=self.home,
            env=dict(HOME=str(self.home), PATH=os.environ["PATH"]), timeout=5)
        self.assertIn("admission", response)
        response = subprocess.check_output(
            [self.cli], input='{"v":1,"op":"predesign","target":"admission"}', text=True,
            cwd=self.home, env=dict(HOME=str(self.home), PATH=os.environ["PATH"]), timeout=5)
        self.assertTrue(json.loads(response)["data"]["id"])
        self.assertEqual(external.readlink(), self.home / self.old.name)
        self.assertEqual(unrelated.readlink(), self.old)
        self.assertFalse(stale.is_symlink())

    def test_incomplete_package_rejected_before_selection(self):
        dependencies = ["scripts/auth.py", "targets.json", "adapters/access/policy.py", "adapters/python/policy.py",
                        "adapters/go/main.go", "adapters/go/adapter.json", "adapters/rust/main.rs",
                        "adapters/rust/adapter.json", "adapters/access/adapter.json",
                        "adapters/python/adapter.json", "verification/design/prove.py",
                        "verification/access/proof_receipt.json", "verification/design/rattle/src/main.rt"]
        dependencies.extend(f"rattle_server/{module}.py" for module in
                            ("__init__", "auth", "engine", "replay", "service", "spool", "upstream"))
        for entry, missing in product(ENTRIES, dependencies):
            with self.subTest(entry=entry, missing=missing):
                path = self.new / missing
                backup = path.rename(self.home / "omitted")
                try:
                    result = self.invoke(entry, fail=False)
                finally:
                    backup.rename(path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Incomplete worker package", result.stderr)
                self.unchanged()
                self.assertTrue(all(a.startswith("show ") for a in self.log.read_text().splitlines()))

    def test_dangling_legacy_link(self):
        (self.new / ENTRIES[0]).unlink()
        self.assertNotEqual(self.invoke(ENTRIES[1], fail=False).returncode, 0)
        self.unchanged()
        self.assertEqual(self.log.read_text(), "")
        self.assertFalse((self.root / "install.lock").exists())

    def test_symlinked_dependencies_rejected(self):
        for entry, relative in product(ENTRIES, ("adapters/go/main.go", "verification/design/oracle.py",
                                                "targets.json", "rattle_server/service.py")):
            with self.subTest(entry=entry, dependency=relative):
                path = self.new / relative
                original = path.rename(self.home / "real-file")
                path.symlink_to(original)
                try:
                    result = self.invoke(entry, fail=False)
                finally:
                    original.replace(path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Incomplete worker package", result.stderr)
                self.unchanged()
                self.assertFalse((self.root / "install.lock").exists())
                self.assertTrue(all(a.startswith("show ") for a in self.log.read_text().splitlines()))

    def test_rollback_cleanup_failure_names_remaining_artifacts(self):
        paths = (self.current, self.cli, self.unit)
        for path in paths:
            path.unlink()
        unlink = self.bin / "unlink"
        unlink.write_text('#!/bin/bash\n[[ "$1" != "$(cat "$HOME/keep")" ]] || exit 1\nexec /bin/rm "$1"\n')
        unlink.chmod(0o700)
        for entry, remaining in product(ENTRIES, paths):
            with self.subTest(entry=entry, remaining=remaining):
                (self.home / "keep").write_text(str(remaining))
                result = self.invoke(entry, activity="inactive", enablement="disabled")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"Rollback incomplete: could not remove {remaining}", result.stderr)
                self.assertEqual([p for p in paths if os.path.lexists(p)], [remaining])
                remaining.unlink()

    def test_second_inspection_captures_intervening_upgrade(self):
        other = self.root / "releases" / ("c" * 40)
        (other / "deploy").mkdir(parents=True)
        (other / "deploy/rattled.service").write_text("intervening unit")
        (other / "rattlectl").touch(mode=0o700)
        # Simulate a legacy install completing immediately before acquisition of fd 9.
        flock = self.bin / "flock"
        hook = f"""if [[ $2 == 9 ]]; then
    root="$HOME/.local/share/rattle-server"
    other="$root/releases/{other.name}"
    unlink "$root/current"
    ln -s "$other" "$root/current"
    cp "$other/deploy/rattled.service" "$HOME/.config/systemd/user/rattled.service"
    echo inactive > "$HOME/activity"
    echo disabled > "$HOME/enablement"
fi
"""
        flock.write_text(flock.read_text().replace("#!/bin/bash\n", "#!/bin/bash\n" + hook))
        result = self.invoke(ENTRIES[0])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Restoring previous selection", result.stderr)
        self.assertEqual(self.current.readlink(), other)
        self.assertEqual(self.unit.read_text(), "intervening unit")
        self.assertEqual(self.activity.read_text().strip(), "inactive")
        self.assertEqual(self.enablement.read_text().strip(), "disabled")
        self.assertNotIn("Rollback incomplete", result.stderr)

    def test_truncated_package(self):
        (self.new / "rattle_server/engine.py").write_bytes(b"")
        for entry in ENTRIES:
            result = self.invoke(entry, fail=False)
            self.assertIn("Incomplete worker package", result.stderr)
            self.assertNotEqual(result.returncode, 0)
            self.unchanged()

    def test_unmanaged_paths(self):
        for entry, path in product(ENTRIES, (self.current, self.cli, self.unit)):
            with self.subTest(entry=entry, path=path.name):
                original = path.rename(self.home / "original")
                try:
                    if path == self.unit:
                        path.write_text("custom")
                    else:
                        path.symlink_to(self.home)
                    result = self.invoke(entry, fail=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertTrue(all(a.startswith("show ") for a in self.log.read_text().splitlines()))
                    if path == self.unit:
                        self.assertEqual(path.read_text(), "custom")
                    else:
                        self.assertEqual(path.readlink(), self.home)
                finally:
                    original.replace(path)
                self.unchanged()

    def test_failed_recovery_is_reported(self):
        for fault in ("reload", "restart", "inactive", "unstable", "rollback"):
            with self.subTest(fault=fault):
                result = self.invoke(ENTRIES[0], query=fault, fail=fault != "rollback")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Rollback incomplete", result.stderr)
                self.unchanged()
                state = {"rollback": "failed", "inactive": "inactive"}.get(fault, "active")
                self.assertEqual(self.activity.read_text().strip(), state)
                actions = self.log.read_text().splitlines()
                if fault in ("reload", "restart"):
                    self.assertIn(f"failed-{fault}", actions)
                self.assertGreaterEqual(sum("MainPID" in a for a in actions), 3)

    def test_directory_lock_contention(self):
        fd = os.open(self.root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            for entry in ENTRIES:
                result = self.invoke(entry, fail=False)
                self.assertIn("Install in progress", result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "install.lock").exists())
                self.unchanged()
        finally:
            os.close(fd)

    def test_legacy_lock_contention(self):
        pending = self.root / ".next.9999999"
        pending.symlink_to(self.old)
        with (self.root / "install.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for entry in ENTRIES:
                result = self.invoke(entry, fail=False)
                self.assertIn("Install in progress", result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.unchanged()
                self.assertEqual(pending.readlink(), self.old)
                self.assertTrue(all(a.startswith("show ") for a in self.log.read_text().splitlines()))

    def historical_release(self, fixture, revision):
        path = self.root / "releases" / revision
        # Preserve the original installer and runnable worker in each lock layout.
        with tarfile.open(ROOT / "tests" / "fixtures" / f"{fixture}.tar.gz") as source:
            if hasattr(tarfile, "data_filter"):
                source.extractall(path, filter="data")
            else:
                source.extractall(path)
        return path

    def test_mixed_version_contention_and_rollback(self):
        releases = [self.historical_release("file-lock", "c" * 40),
                    self.historical_release("directory-lock", "d" * 40)]
        for release, reverse in product(releases, (False, True)):
            with self.subTest(release=release.name, reverse=reverse):
                self.exercise_competitors(release, reverse)

    def exercise_competitors(self, release, reverse):
        first, second = (release, self.new) if reverse else (self.new, release)
        for path in (self.current, self.unit, self.cli, self.root / "install.lock",
                     self.home / "locked", self.home / "resume", self.home / "actions"):
            path.unlink(missing_ok=True)
        for name, value in (("activity", "inactive"), ("enablement", "disabled")):
            (self.home / name).write_text(value)
        env = dict(HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}", OLD=str(self.old),
                   BASH_ENV=str(self.clock), FAIL_QUERY="none", FAIL_RELEASE="")
        cmd = ["/bin/bash", "deploy/install.sh"]
        with subprocess.Popen(cmd, cwd=first, env=dict(env, PAUSE="1"), stdout=subprocess.PIPE) as proc:
            try:
                for _ in range(200):
                    if (self.home / "locked").exists():
                        break
                    time.sleep(.02)
                self.assertTrue((self.home / "locked").exists())
                self.assertEqual(self.current.readlink(), first)
                log = self.home / "actions"
                before = log.read_text()
                self.assertIn("restart rattled.service", before)
                pending = self.root / ".next.9999999"
                pending.symlink_to(first)
                blocked = subprocess.run(cmd, cwd=second, env=env, timeout=5, capture_output=True)
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn(b"Install in progress", blocked.stderr)
                self.assertEqual(self.current.readlink(), first)
                self.assertEqual(pending.readlink(), first)
                pending.unlink()
                self.assertTrue(all(a.startswith("show ") for a in log.read_text()[len(before):].splitlines()))
            finally:
                (self.home / "resume").touch()
                proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0)
        subprocess.run(cmd, cwd=second, env=env, check=True, timeout=10, capture_output=True)
        self.assertEqual(self.current.readlink(), second)
        self.assertEqual(self.unit.read_bytes(), (second / "deploy/rattled.service").read_bytes())
        self.assertEqual(self.cli.resolve(), second / "rattlectl")
        response = subprocess.check_output([self.cli], input='{"v":1,"op":"targets"}',
                                           text=True, cwd=self.home, env=env, timeout=5)
        self.assertIn("admission", json.loads(response)["data"])
