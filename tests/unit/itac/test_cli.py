# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import argparse
import contextlib
import io
import unittest
from unittest import mock

from esq.utils.itac import cli, common


def parser():
    root = argparse.ArgumentParser(prog="esq")
    sub = root.add_subparsers(dest="command")
    cli.add_install_parsers(sub)
    return root


class ParserTest(unittest.TestCase):
    def test_install_itac(self):
        args = parser().parse_args(["install", "itac", "--package", "a.deb", "--sha256", "f" * 64, "-y", "-v"])
        self.assertEqual((args.command, args.install_target, args.package), ("install", "itac", "a.deb"))
        self.assertTrue(args.yes and args.verbose)
        self.assertFalse(args.debug)

    def test_install_needs_package_and_checksum(self):
        for argv in (["install", "itac", "--package", "a.deb"], ["install", "itac", "--sha256", "f"], ["install"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser().parse_args(argv)

    def test_uninstall_itac(self):
        args = parser().parse_args(["uninstall", "itac", "--yes"])
        self.assertEqual((args.command, args.uninstall_target, args.yes), ("uninstall", "itac", True))

    def test_unknown_target(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser().parse_args(["install", "proe", "--package", "a", "--sha256", "b"])


class EntryPointTest(unittest.TestCase):
    def test_unsupported_target(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.install_package("other", "a.deb", "b"), common.EXIT_ERROR)
            self.assertEqual(cli.uninstall_package("other"), common.EXIT_ERROR)

    def test_entry_points_build_the_options(self):
        with mock.patch("esq.utils.itac.installer.run_install", return_value=0) as run:
            self.assertEqual(cli.install_package("itac", "a.deb", "f" * 64, assume_yes=True, verbose=True), 0)
        options, env = run.call_args.args
        self.assertEqual((str(options.package), options.sha256, options.assume_yes), ("a.deb", "f" * 64, True))
        self.assertTrue(env.runner.stream)
        with mock.patch("esq.utils.itac.uninstaller.run_uninstall", return_value=2) as run:
            self.assertEqual(cli.uninstall_package("itac", assume_yes=False), 2)
        self.assertFalse(run.call_args.args[0].assume_yes)


if __name__ == "__main__":
    unittest.main()
