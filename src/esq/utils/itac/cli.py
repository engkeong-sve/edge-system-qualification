# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Argument parsers and entry points of ``esq install itac`` and ``esq uninstall itac``."""

import argparse
from pathlib import Path

from esq.utils.itac.common import EXIT_ERROR, Environment, ProcessRunner

SUPPORTED_TARGETS = ("itac",)


def add_install_parsers(subparsers: argparse._SubParsersAction) -> None:
    """Add the ``install`` and ``uninstall`` commands to the ``esq`` command line.

    :param subparsers: The sub-command action of the ``esq`` parser.
    """
    install = subparsers.add_parser(
        "install",
        help="Install an optional backend from a package that you obtained separately",
        description="Install an optional ESQ backend from a local package. Nothing is downloaded from ESQ.",
    )
    install_targets = install.add_subparsers(dest="install_target", metavar="TARGET", required=True)
    itac = install_targets.add_parser(
        "itac",
        help="Install ITAC (Intel Real Time & AI Performance Configurator) from its Debian package",
        description=(
            "Install ITAC from its Debian package (Ubuntu 26.04, x86_64, one machine). The package is checked against "
            "--sha256 first. A preview shows every step, and one question covers all of them: the real-time kernel "
            "(ubuntu-realtime), the package, the RTC-Testbench source (itac-install-testbench), the ITAC boot "
            "parameters (boot apply) and one reboot at the end. After the reboot, run the same command again to check "
            "the installation."
        ),
    )
    itac.add_argument("--package", required=True, metavar="DEB", help="Path to the ITAC Debian package (.deb)")
    itac.add_argument(
        "--sha256",
        required=True,
        metavar="CHECKSUM",
        help="SHA-256 of the package, from the package provider (not computed from the file you downloaded)",
    )
    itac.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Agree to the preview without a question (includes the reboot at the end)",
    )
    _add_output_flags(itac)

    uninstall = subparsers.add_parser(
        "uninstall",
        help="Uninstall an optional backend that 'install' installed",
        description="Undo what 'esq install' installed, using the record it kept.",
    )
    uninstall_targets = uninstall.add_subparsers(dest="uninstall_target", metavar="TARGET", required=True)
    itac_uninstall = uninstall_targets.add_parser(
        "itac",
        help="Uninstall ITAC and undo the changes of 'esq install itac'",
        description=(
            "Roll back the ITAC boot parameters (boot rollback), delete the RTC-Testbench source, purge ITAC and the "
            "real-time kernel that 'esq install itac' installed. Nothing else is removed. A running real-time kernel "
            "is removed after you boot another kernel and run the command again."
        ),
    )
    itac_uninstall.add_argument("--yes", "-y", action="store_true", help="Agree to the preview without a question")
    _add_output_flags(itac_uninstall)


def _add_output_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Show the output of apt and the ITAC commands while they run"
    )
    parser.add_argument("--debug", "-d", action="store_true", help="Display debug output")


def install_package(target: str, package: str, sha256: str, assume_yes: bool = False, verbose: bool = False) -> int:
    """Entry point of ``esq install <target>``.

    :param target: The backend; only ``itac``.
    :param package: Path of the package.
    :param sha256: Trusted SHA-256 of the package.
    :param assume_yes: Agree to the preview without a question.
    :param verbose: Show the command output while it runs.
    :return: Exit code: 0 done, 1 error, 2 action required.
    """
    if target not in SUPPORTED_TARGETS:
        print(f"ERROR: unsupported install target '{target}'. Supported: {', '.join(SUPPORTED_TARGETS)}")
        return EXIT_ERROR
    from esq.utils.itac.installer import InstallOptions, run_install

    options = InstallOptions(package=Path(package), sha256=sha256, assume_yes=assume_yes)
    return run_install(options, Environment(runner=ProcessRunner(stream=verbose)))


def uninstall_package(target: str, assume_yes: bool = False, verbose: bool = False) -> int:
    """Entry point of ``esq uninstall <target>``.

    :param target: The backend; only ``itac``.
    :param assume_yes: Agree to the preview without a question.
    :param verbose: Show the command output while it runs.
    :return: Exit code: 0 done, 1 error, 2 action required.
    """
    if target not in SUPPORTED_TARGETS:
        print(f"ERROR: unsupported uninstall target '{target}'. Supported: {', '.join(SUPPORTED_TARGETS)}")
        return EXIT_ERROR
    from esq.utils.itac.uninstaller import UninstallOptions, run_uninstall

    options = UninstallOptions(assume_yes=assume_yes)
    return run_uninstall(options, Environment(runner=ProcessRunner(stream=verbose)))
