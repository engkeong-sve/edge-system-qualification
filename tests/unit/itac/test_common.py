# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import json
import tempfile
import unittest
from pathlib import Path

from esq.utils.itac import common
from esq.utils.itac.common import BootChange, CommandResult, HostInfo, InstallRecord, ItacError, Progress

SHA = "ab" * 32


class ChecksumTest(unittest.TestCase):
    def test_normalize_accepts_upper_case_and_spaces(self):
        self.assertEqual(common.normalize_sha256(f"  {SHA.upper()} \n"), SHA)

    def test_normalize_rejects_other_text(self):
        for value in ("", "abc", "g" * 64, SHA + "0"):
            with self.subTest(value=value), self.assertRaises(ItacError):
                common.normalize_sha256(value)

    def test_staged_copy_must_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "a.deb"
            package.write_bytes(b"data")
            stage = Path(tmp) / "stage"
            stage.mkdir()
            with self.assertRaises(ItacError) as caught:
                common.stage_verified_copy(package, SHA, stage)
            self.assertIn("Checksum mismatch", str(caught.exception))
            self.assertFalse((stage / "package.deb").exists())
            good = common.hash_file(package)
            staged = common.stage_verified_copy(package, good, stage)
            self.assertEqual(staged.read_bytes(), b"data")
            common.verify_staged(staged, good)
            staged.write_bytes(b"changed")
            with self.assertRaises(ItacError):
                common.verify_staged(staged, good)

    def test_staging_refuses_a_directory(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ItacError):
            common.stage_verified_copy(Path(tmp), SHA, Path(tmp))


class HostTest(unittest.TestCase):
    def test_only_ubuntu_26_04_x86_64(self):
        self.assertEqual(common.host_problems(HostInfo("ubuntu", "26.04", "x86_64")), [])
        self.assertEqual(len(common.host_problems(HostInfo("ubuntu", "24.04", "x86_64"))), 1)
        self.assertEqual(len(common.host_problems(HostInfo("debian", "13", "aarch64"))), 2)

    def test_privileged_uses_sudo_only_when_not_root(self):
        env = common.Environment(runner=None, host=HostInfo("ubuntu", "26.04", "x86_64"), is_root=True)
        self.assertEqual(env.privileged(["true"]), ["true"])
        env.is_root = False
        env.interactive = True
        self.assertEqual(env.privileged(["true"]), ["sudo", "--", "true"])
        env.interactive = False
        self.assertEqual(env.privileged(["true"]), ["sudo", "-n", "--", "true"])


class RecordTest(unittest.TestCase):
    def test_round_trip(self):
        record = InstallRecord(
            state=common.STATE_AWAITING_REBOOT,
            package_sha256=SHA,
            package_version="2.0.0-1",
            boot_id="b",
            itac_installed=True,
            itac_packages=["tuna", "intel-rtai-configurator", "tuna"],
            kernel_packages=["ubuntu-realtime"],
            testbench_dir=common.ITAC_TESTBENCH_DIR,
            testbench_parent_created=True,
            boot=BootChange("cfg", "a", "b c", "grub.1"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            common.write_record(Path(tmp), record)
            data = json.loads((Path(tmp) / common.RECORD_FILE).read_text())
            self.assertEqual(data["itac_packages"], ["intel-rtai-configurator", "tuna"])
            self.assertEqual(data["package"], common.ITAC_PACKAGE)
            back = common.read_record(Path(tmp))
        self.assertEqual(back.boot, record.boot)
        self.assertEqual(back.itac_packages, ["intel-rtai-configurator", "tuna"])
        self.assertTrue(back.testbench_parent_created)

    def test_missing_record_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(common.read_record(Path(tmp)))

    def test_invalid_records_are_refused(self):
        good = InstallRecord(state=common.STATE_INSTALLED, package_sha256=SHA).to_dict()
        bad = [
            {**good, "schema": 99},
            {**good, "state": "other"},
            {**good, "package_sha256": "x"},
            {**good, "kernel_packages": [""]},
            {**good, "testbench_dir": "/"},
            {**good, "boot": {"backup": "../../etc/passwd"}},
            {**good, "boot": "text"},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ItacError):
                InstallRecord.from_dict(data)

    def test_state_dir_follows_environment(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"ESQ_STATE_DIR": "/x"}):
            self.assertEqual(common.state_dir(), Path("/x") / "itac")
        with mock.patch.dict(os.environ, {"ESQ_STATE_DIR": "", "XDG_STATE_HOME": "/y"}):
            self.assertEqual(common.state_dir(), Path("/y") / "esq" / "itac")


class ParseTest(unittest.TestCase):
    def test_json_after_log_lines(self):
        self.assertEqual(common.parse_json_object('note\n{"a": 1}\n'), {"a": 1})
        with self.assertRaises(ItacError):
            common.parse_json_object("no json")
        with self.assertRaises(ItacError):
            common.parse_json_object("[1]")

    def test_apt_removals(self):
        text = "NOTE: simulation\nPurg a [1]\nRemv b [2]\nInst c\n"
        self.assertEqual(common.apt_removals(text), ["a", "b"])

    def test_apt_candidate(self):
        class Runner:
            def __init__(self, out):
                self.out = out

            def run(self, argv, timeout, interactive=False):
                return CommandResult(0, self.out)

        env = common.Environment(runner=Runner("x:\n  Installed: (none)\n  Candidate: 1.2\n"), host=None)
        self.assertEqual(common.apt_candidate(env, "x"), "1.2")
        env.runner = Runner("x:\n  Installed: (none)\n  Candidate: (none)\n")
        self.assertEqual(common.apt_candidate(env, "x"), "")
        env.runner = Runner("")
        self.assertEqual(common.apt_candidate(env, "x"), "")


class ProgressTest(unittest.TestCase):
    def test_numbered_steps_with_notes(self):
        lines = []
        times = iter([0.0, 75.0, 100.0, 100.0])
        progress = Progress(lines.append, 2, clock=lambda: next(times))
        with progress.phase("First") as phase:
            phase.note("+ a")
        with self.assertRaises(ItacError), progress.phase("Second"):
            raise ItacError("x")
        self.assertEqual(
            lines,
            ["[1/2] First ...", "[1/2] First: ok (1m15s)", "      + a", "[2/2] Second ...", "[2/2] Second: FAILED"],
        )


if __name__ == "__main__":
    unittest.main()
