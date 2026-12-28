# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import unittest

from esq.utils.itac import common
from esq.utils.itac.installer import InstallOptions, run_install
from esq.utils.itac.uninstaller import UninstallOptions, run_uninstall

from .fakes import BASE_PACKAGES, GENERIC, ITAC_DEPS, KERNEL_PACKAGES, ORIGINAL_CMDLINE, RT, Machine

APT = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
ROLLBACK = [common.ITAC_CLI, "boot", "rollback", "--backup"]


class UninstallTestCase(unittest.TestCase):
    def setUp(self):
        self.m = Machine()
        self.addCleanup(self.m.close)

    def installed(self, reboot_into=RT):
        m = self.m
        self.assertEqual(run_install(InstallOptions(m.package, m.sha, assume_yes=True), m.env), common.EXIT_OK)
        m.world.reboot_into(reboot_into)
        expected = common.EXIT_OK if reboot_into == RT else common.EXIT_ACTION_REQUIRED
        self.assertEqual(run_install(InstallOptions(m.package, m.sha, assume_yes=True), m.env), expected)
        m.lines.clear()
        m.runner.privileged.clear()

    def uninstall(self, yes=True):
        return run_uninstall(UninstallOptions(assume_yes=yes), self.m.env)


class NothingToDoTest(UninstallTestCase):
    def test_nothing_installed(self):
        self.assertEqual(self.uninstall(), common.EXIT_OK)
        self.assertIn("Nothing to uninstall", self.m.text)
        self.assertEqual(self.m.runner.privileged, [])

    def test_itac_installed_without_esq_is_not_touched(self):
        self.m.world.packages.add(common.ITAC_PACKAGE)
        self.assertEqual(self.uninstall(), common.EXIT_ERROR)
        self.assertIn("not by 'esq install itac'", self.m.text)
        self.assertEqual(self.m.runner.privileged, [])


class FullUninstallTest(UninstallTestCase):
    def test_running_realtime_kernel_is_removed_after_the_next_boot(self):
        m = self.m
        self.installed()
        self.assertEqual(self.uninstall(), common.EXIT_ACTION_REQUIRED)
        self.assertIn("ITAC uninstall preview", m.text)
        self.assertIn("This kernel is running, so it is NOT removed now", m.text)
        steps = m.runner.privileged
        self.assertEqual(steps[0], [common.ITAC_CLI, "boot", "status", "--json"])
        self.assertEqual(steps[1][:4], ROLLBACK)
        self.assertEqual(steps[2], ["rm", "-rf", "--", common.ITAC_TESTBENCH_DIR])
        self.assertEqual(steps[3], ["rmdir", "--ignore-fail-on-non-empty", "--", common.ITAC_TESTBENCH_PARENT])
        self.assertEqual(steps[4], APT + ["purge", "-y", *sorted([common.ITAC_PACKAGE, *ITAC_DEPS])])
        self.assertEqual(len(steps), 5, "the running kernel is not purged")
        self.assertEqual(m.world.grub_cmdline, ORIGINAL_CMDLINE)
        self.assertNotIn(common.ITAC_PACKAGE, m.world.packages)
        record = m.record()
        self.assertEqual(record.state, common.STATE_UNINSTALL_KERNEL)
        self.assertTrue(record.boot_rolled_back)
        self.assertEqual(record.itac_packages, [])
        self.assertEqual(record.kernel_packages, KERNEL_PACKAGES)

        # Still in the real-time kernel: nothing happens.
        m.lines.clear()
        self.assertEqual(self.uninstall(), common.EXIT_ACTION_REQUIRED)
        self.assertIn("still runs the real-time kernel", m.text)
        self.assertEqual(len(m.runner.privileged), 5)

        # Booted into the normal kernel: finishes without a second question, even without --yes.
        m.world.reboot_into(GENERIC)
        m.lines.clear()
        self.assertEqual(self.uninstall(yes=False), common.EXIT_OK)
        self.assertEqual(m.runner.privileged[5:], [APT + ["purge", "-y", *KERNEL_PACKAGES]])
        self.assertEqual(m.world.packages, BASE_PACKAGES)
        self.assertIsNone(m.record())
        self.assertIn("Uninstalled", m.text)
        self.assertTrue((m.state / "uninstall.log").is_file())
        self.assertTrue((m.state / "install.log").is_file())

        # Again: nothing to do.
        m.lines.clear()
        self.assertEqual(self.uninstall(), common.EXIT_OK)
        self.assertIn("Nothing to uninstall", m.text)

    def test_before_the_reboot_everything_goes_at_once(self):
        m = self.m
        self.assertEqual(run_install(InstallOptions(m.package, m.sha, assume_yes=True), m.env), common.EXIT_OK)
        m.runner.privileged.clear()
        self.assertEqual(self.uninstall(), common.EXIT_OK)
        purges = [s for s in m.runner.privileged if s[:4] == APT + ["purge"]]
        self.assertEqual(len(purges), 2)
        self.assertEqual(m.world.packages, BASE_PACKAGES)
        self.assertEqual(m.world.grub_cmdline, ORIGINAL_CMDLINE)
        self.assertEqual(m.world.files, set())
        self.assertIsNone(m.record())

    def test_grub_changed_after_install_is_left_alone(self):
        m = self.m
        self.installed(reboot_into=RT)
        m.world.grub_cmdline = "changed by the user"
        self.uninstall()
        self.assertFalse(any(s[:4] == ROLLBACK for s in m.runner.privileged))
        self.assertEqual(m.world.grub_cmdline, "changed by the user")
        self.assertIn("ESQ leaves it as it is", m.text)
        self.assertIn("/var/lib/intel_rtai_configurator/boot/backups/", m.text)

    def test_purge_that_would_remove_other_packages_is_skipped(self):
        m = self.m
        self.installed(reboot_into=GENERIC)
        m.world.extra_removals = ["bash"]
        self.assertEqual(self.uninstall(), common.EXIT_ACTION_REQUIRED)
        self.assertIn("would also remove packages that ESQ did not install (bash)", m.text)
        self.assertFalse(any(s[:4] == APT + ["purge"] for s in m.runner.privileged))
        self.assertIn(common.ITAC_PACKAGE, m.world.packages)
        record = m.record()
        self.assertTrue(record.boot_rolled_back)
        self.assertEqual(record.testbench_dir, "")
        self.assertTrue(record.itac_packages)

        # Once apt would remove only what ESQ added, the same command finishes.
        m.world.extra_removals = []
        m.runner.privileged.clear()
        self.assertEqual(self.uninstall(), common.EXIT_OK)
        self.assertFalse(any(s[:4] == ROLLBACK for s in m.runner.privileged), "no second rollback")
        self.assertEqual(m.world.packages, BASE_PACKAGES)

    def test_itac_removed_outside_esq_names_the_boot_backup(self):
        m = self.m
        self.assertEqual(run_install(InstallOptions(m.package, m.sha, assume_yes=True), m.env), common.EXIT_OK)
        m.world.packages -= {common.ITAC_PACKAGE, *ITAC_DEPS}
        m.runner.privileged.clear()
        self.assertEqual(self.uninstall(), common.EXIT_OK)
        self.assertIn("ITAC is no longer installed, so ESQ cannot roll them back", m.text)
        self.assertIn("/var/lib/intel_rtai_configurator/boot/backups/grub.", m.text)
        self.assertFalse(any(s[0] == common.ITAC_CLI for s in m.runner.privileged))
        self.assertEqual(m.world.packages, BASE_PACKAGES)
        self.assertIsNone(m.record())

    def test_declined(self):
        m = Machine(interactive=True, answer="n")
        self.addCleanup(m.close)
        self.assertEqual(run_install(InstallOptions(m.package, m.sha, assume_yes=True), m.env), common.EXIT_OK)
        m.runner.privileged.clear()
        self.assertEqual(run_uninstall(UninstallOptions(), m.env), common.EXIT_ACTION_REQUIRED)
        self.assertIn("Nothing was changed", m.text)
        self.assertEqual(m.runner.privileged, [])
        self.assertEqual(m.record().state, common.STATE_AWAITING_REBOOT)

    def test_existing_testbench_is_not_removed(self):
        m = self.m
        m.world.files |= {common.ITAC_TESTBENCH_PARENT, common.ITAC_TESTBENCH_DIR}
        self.assertEqual(run_install(InstallOptions(m.package, m.sha, assume_yes=True), m.env), common.EXIT_OK)
        self.assertIn("already existed; ESQ leaves it", m.text)
        self.assertEqual(m.record().testbench_dir, "")
        m.runner.privileged.clear()
        self.assertEqual(self.uninstall(), common.EXIT_OK)
        self.assertFalse(any(s[0] in ("rm", "rmdir") for s in m.runner.privileged))
        self.assertIn(common.ITAC_TESTBENCH_DIR, m.world.files)
        self.assertIn(f"{common.ITAC_RUNTIME_DIR} still exists", m.text)


if __name__ == "__main__":
    unittest.main()
