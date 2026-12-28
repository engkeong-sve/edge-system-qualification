# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import unittest

from esq.utils.itac import common
from esq.utils.itac.installer import InstallOptions, run_install

from .fakes import BACKUP, DEB_NAME, GENERIC, ITAC_DEPS, KERNEL_PACKAGES, RT, TARGET_CMDLINE, VERSION, Machine


class InstallTestCase(unittest.TestCase):
    def setUp(self):
        self.m = Machine()
        self.addCleanup(self.m.close)

    def install(self, machine=None, yes=True, sha=None, package=None):
        m = machine or self.m
        options = InstallOptions(package=package or m.package, sha256=sha or m.sha, assume_yes=yes)
        return run_install(options, m.env)

    def assert_nothing_changed(self, machine=None):
        m = machine or self.m
        self.assertEqual(m.runner.privileged, [])
        self.assertIsNone(m.record())


class RefusalTest(InstallTestCase):
    def test_invalid_checksum_text(self):
        self.assertEqual(self.install(sha="1234"), common.EXIT_ERROR)
        self.assertIn("--sha256", self.m.text)
        self.assertEqual(self.m.runner.calls, [])

    def test_unsupported_host(self):
        self.m.env.host = common.HostInfo("ubuntu", "24.04", "x86_64", "Ubuntu 24.04")
        self.assertEqual(self.install(), common.EXIT_ERROR)
        self.assertIn("supported: Ubuntu 26.04", self.m.text)
        self.assert_nothing_changed()

    def test_checksum_mismatch(self):
        self.assertEqual(self.install(sha="0" * 64), common.EXIT_ERROR)
        self.assertIn("Checksum mismatch", self.m.text)
        self.assert_nothing_changed()
        self.assertEqual([p.name for p in self.m.state.iterdir()], [], "the staged copy must be removed")

    def test_not_an_itac_package(self):
        self.m.world.deb_fields["Package"] = "something-else"
        self.assertEqual(self.install(), common.EXIT_ERROR)
        self.assertIn("not intel-rtai-configurator", self.m.text)
        self.assert_nothing_changed()

    def test_package_for_another_ubuntu_release(self):
        other = self.m.root / DEB_NAME.replace("ubuntu26.04", "ubuntu24.04")
        other.write_bytes(self.m.package.read_bytes())
        self.assertEqual(self.install(package=other), common.EXIT_ERROR)
        self.assertIn("built for Ubuntu 24.04", self.m.text)
        self.assert_nothing_changed()

    def test_itac_installed_without_esq_is_left_alone(self):
        self.m.world.packages.add(common.ITAC_PACKAGE)
        self.assertEqual(self.install(), common.EXIT_ERROR)
        self.assertIn("not by 'esq install itac'", self.m.text)
        self.assert_nothing_changed()

    def test_realtime_kernel_not_offered_by_apt(self):
        self.m.world.candidate = ""
        self.assertEqual(self.install(), common.EXIT_ERROR)
        self.assertIn("apt-cache policy ubuntu-realtime", self.m.text)
        self.assert_nothing_changed()

    def test_no_terminal_and_no_yes(self):
        self.assertEqual(self.install(yes=False), common.EXIT_ERROR)
        self.assertIn("Consent is required", self.m.text)
        self.assert_nothing_changed()

    def test_declined(self):
        m = Machine(interactive=True, answer="n")
        self.addCleanup(m.close)
        self.assertEqual(self.install(m, yes=False), common.EXIT_ACTION_REQUIRED)
        self.assertIn("reboot this machine at the end", m.questions[0])
        self.assertIn("Nothing was changed", m.text)
        self.assert_nothing_changed(m)


class FullInstallTest(InstallTestCase):
    def test_install_then_reboot_then_check(self):
        m = self.m
        self.assertEqual(self.install(), common.EXIT_OK)

        # Preview before anything ran as root, then the steps in order, then the reboot.
        self.assertIn("ITAC installation preview", m.text)
        self.assertIn(f"intel-rtai-configurator {VERSION} (amd64)", m.text)
        self.assertIn("apt-get install -y ubuntu-realtime", m.text)
        self.assertLess(m.text.index("ITAC installation preview"), m.text.index("[1/5]"))
        apt = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
        steps = m.runner.privileged
        self.assertEqual(steps[0], apt + ["update"])
        self.assertEqual(steps[1], apt + ["install", "-y", "ubuntu-realtime"])
        self.assertEqual(steps[2][:5], apt + ["install", "-y"])
        self.assertTrue(steps[2][5].endswith("package.deb"), "apt installs the verified copy, not the original")
        self.assertEqual(steps[3], [common.ITAC_TESTBENCH_INSTALLER])
        self.assertEqual(steps[4], [common.ITAC_CLI, "boot", "apply", common.ITAC_BOOT_CONFIG, "--json"])
        self.assertEqual(steps[5], ["systemctl", "reboot"])
        self.assertTrue(m.world.rebooted)
        sudo_calls = [c for c in m.runner.calls if c[0] == "sudo" and c != ["sudo", "-n", "true"]]
        self.assertTrue(sudo_calls and all(c[:3] == ["sudo", "-n", "--"] for c in sudo_calls))
        self.assertEqual([p.name for p in m.state.iterdir() if p.name.startswith("stage-")], [])

        record = m.record()
        self.assertEqual(record.state, common.STATE_AWAITING_REBOOT)
        self.assertEqual(record.boot_id, "boot-1")
        self.assertEqual(record.package_version, VERSION)
        self.assertTrue(record.itac_installed)
        self.assertEqual(record.kernel_packages, KERNEL_PACKAGES)
        self.assertEqual(record.itac_packages, sorted([common.ITAC_PACKAGE, *ITAC_DEPS]))
        self.assertEqual(record.testbench_dir, common.ITAC_TESTBENCH_DIR)
        self.assertTrue(record.testbench_parent_created)
        self.assertEqual(record.boot.backup, BACKUP)
        self.assertEqual(record.boot.target, TARGET_CMDLINE)
        self.assertIn("+ ubuntu-realtime", m.text)

        # Same boot: still waiting.
        m.lines.clear()
        self.assertEqual(self.install(), common.EXIT_ACTION_REQUIRED)
        self.assertIn("waiting for a reboot", m.text)

        # After the reboot into the real-time kernel the same command checks the result.
        m.world.reboot_into(RT)
        m.lines.clear()
        before = len(m.runner.privileged)
        self.assertEqual(self.install(), common.EXIT_OK)
        self.assertIn("Ready            : yes", m.text)
        self.assertEqual(m.runner.privileged[before:], [[common.ITAC_CLI, "boot", "status", "--json"]])
        self.assertEqual(m.record().state, common.STATE_INSTALLED)

        # Running it again only checks again.
        m.lines.clear()
        self.assertEqual(self.install(), common.EXIT_OK)
        self.assertIn("already installed this package", m.text)

    def test_reboot_into_a_normal_kernel_is_reported(self):
        self.assertEqual(self.install(), common.EXIT_OK)
        self.m.world.reboot_into(GENERIC)
        self.m.lines.clear()
        self.assertEqual(self.install(), common.EXIT_ACTION_REQUIRED)
        self.assertIn("does not run a real-time kernel", self.m.text)
        self.assertEqual(self.m.record().state, common.STATE_AWAITING_REBOOT)

    def test_grub_changed_after_install_is_reported(self):
        self.assertEqual(self.install(), common.EXIT_OK)
        self.m.world.reboot_into(RT)
        self.m.world.grub_cmdline = "something else"
        self.m.lines.clear()
        self.assertEqual(self.install(), common.EXIT_ACTION_REQUIRED)
        self.assertIn("not the line that ESQ applied", self.m.text)

    def test_ready_host_needs_no_kernel_and_no_reboot(self):
        m = self.m
        m.world.reboot_into(RT)
        m.world.packages |= set(KERNEL_PACKAGES)
        m.world.grub_cmdline = TARGET_CMDLINE
        self.assertEqual(self.install(), common.EXIT_OK)
        self.assertIn("Real-time kernel: already installed or running", m.text)
        self.assertNotIn(["systemctl", "reboot"], m.runner.privileged)
        self.assertFalse(any("ubuntu-realtime" in c for c in m.runner.privileged))
        record = m.record()
        self.assertEqual(record.state, common.STATE_INSTALLED)
        self.assertEqual(record.kernel_packages, [])
        self.assertIsNone(record.boot, "boot apply changed nothing, so there is nothing to roll back")
        self.assertIn("[1/4]", m.text)

    def test_failed_step_can_be_retried(self):
        m = self.m
        m.world.fail[common.ITAC_TESTBENCH_INSTALLER] = 1
        self.assertEqual(self.install(), common.EXIT_ERROR)
        self.assertIn("Run the same command again to retry", m.text)
        record = m.record()
        self.assertEqual(record.state, common.STATE_FAILED)
        self.assertEqual(record.kernel_packages, KERNEL_PACKAGES)
        self.assertTrue(record.itac_installed)
        self.assertFalse(m.world.rebooted)

        del m.world.fail[common.ITAC_TESTBENCH_INSTALLER]
        m.lines.clear()
        self.assertEqual(self.install(), common.EXIT_OK)
        self.assertIn("did not finish", m.text)
        record = m.record()
        self.assertEqual(record.state, common.STATE_AWAITING_REBOOT)
        self.assertEqual(record.kernel_packages, KERNEL_PACKAGES, "the first attempt's packages stay recorded")
        self.assertTrue(m.world.rebooted)

    def test_service_not_active_stops_before_reboot(self):
        self.m.world.service_active = False
        self.assertEqual(self.install(), common.EXIT_ERROR)
        self.assertIn("intel_rtai_configurator.service is not active", self.m.text)
        self.assertFalse(self.m.world.rebooted)

    def test_another_package_needs_uninstall_first(self):
        self.assertEqual(self.install(), common.EXIT_OK)
        other = self.m.root / "other.deb"
        other.write_bytes(b"other")
        self.m.lines.clear()
        self.assertEqual(self.install(package=other, sha="1" * 64), common.EXIT_ERROR)
        self.assertIn("Run 'esq uninstall itac' first", self.m.text)

    def test_interactive_asks_once_for_sudo(self):
        m = Machine(interactive=True, answer="y")
        self.addCleanup(m.close)
        self.assertEqual(self.install(m, yes=False), common.EXIT_OK)
        self.assertEqual(len(m.questions), 1)
        self.assertEqual(m.runner.calls.count(["sudo", "-v"]), 1)
        self.assertTrue(all(c[:2] == ["sudo", "--"] for c in m.runner.calls if c[0] == "sudo" and c[1] != "-v"))

    def test_root_runs_without_sudo(self):
        self.m.env.is_root = True
        self.assertEqual(self.install(), common.EXIT_OK)
        self.assertFalse(any(c[0] == "sudo" for c in self.m.runner.calls))


if __name__ == "__main__":
    unittest.main()
