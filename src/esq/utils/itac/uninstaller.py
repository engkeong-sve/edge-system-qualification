# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""
``esq uninstall itac``: undo ``esq install itac``, using its install record.

Only what the record lists is removed, and only while it is still present:

1. ``intel_rtai_configurator boot rollback --backup <name>``: ITAC sets ``GRUB_CMDLINE_LINUX`` back to the line it
   saved before ESQ's ``boot apply``. When the line was changed after that apply, ESQ leaves it and names the ITAC
   backup instead,
2. the RTC-Testbench source that ``itac-install-testbench`` downloaded for ESQ (the ITAC package does not own it),
3. ``apt-get purge`` of ITAC and the packages its installation added. The ITAC ``prerm`` script restores the ITAC OS
   tuning. The package keeps its configuration, logs, results and boot backups on purpose,
4. ``apt-get purge`` of the real-time kernel packages that ESQ added. A running kernel is not removed: ESQ stops and
   asks the user to boot another kernel and run the command again (ESQ does not edit GRUB itself).

Before every purge, ``apt-get -s purge`` must show that apt would remove nothing that ESQ did not add; otherwise
the packages stay installed and ESQ names them. One question covers everything (``--yes`` answers it). A finished
uninstall deletes the install record and keeps the logs. Exit codes: 0 done, 1 error, 2 action required.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from esq.utils.itac.common import (
    EXIT_ACTION_REQUIRED,
    EXIT_ERROR,
    EXIT_OK,
    ITAC_CLI,
    ITAC_EXIT_REBOOT_REQUIRED,
    ITAC_PACKAGE,
    ITAC_RUNTIME_DIR,
    ITAC_TESTBENCH_PARENT,
    RECORD_FILE,
    STATE_UNINSTALL_KERNEL,
    TIMEOUT_APT,
    TIMEOUT_BOOT,
    Environment,
    InstallRecord,
    ItacError,
    Phase,
    Progress,
    apt_get,
    apt_removals,
    installed_packages,
    package_version,
    parse_json_object,
    read_record,
    run_step,
    write_record,
)

LOG_NAME = "uninstall.log"
ITAC_BOOT_BACKUP_DIR = "/var/lib/intel_rtai_configurator/boot/backups"


@dataclass
class UninstallOptions:
    """Options of ``esq uninstall itac``.

    :param assume_yes: Agree to the preview without a question (``--yes``).
    """

    assume_yes: bool = False


@dataclass(frozen=True)
class _Plan:
    """What is still present and will be removed."""

    rollback: bool
    rollback_impossible: bool
    testbench: bool
    itac_packages: tuple[str, ...]
    kernel_packages: tuple[str, ...]
    kernel_running: bool

    @property
    def has_work(self) -> bool:
        return bool(self.rollback or self.testbench or self.itac_packages or self.kernel_packages)


def run_uninstall(options: UninstallOptions, env: Environment) -> int:
    """Run ``esq uninstall itac``.

    :param options: Command options.
    :param env: The machine.
    :return: Exit code: 0 done, 1 error, 2 action required (declined, kernel still running, steps skipped).
    """
    try:
        return _run(options, env)
    except ItacError as exc:
        env.out(f"ERROR: {exc}")
        return EXIT_ERROR


def _run(options: UninstallOptions, env: Environment) -> int:
    record = read_record(env.directory)
    if record is None:
        version = package_version(env, ITAC_PACKAGE)
        if version:
            raise ItacError(
                f"ITAC ({ITAC_PACKAGE} {version}) is installed, but not by 'esq install itac', so ESQ does not remove "
                "it. Remove it with apt."
            )
        env.out("ITAC was not installed by ESQ on this machine. Nothing to uninstall.")
        return EXIT_OK

    plan = _plan(env, record)
    # After the first pass only the running real-time kernel is left; the second pass needs no new question.
    resuming = record.state == STATE_UNINSTALL_KERNEL and not (plan.rollback or plan.testbench or plan.itac_packages)
    if resuming and plan.kernel_running:
        env.out(
            "This machine still runs the real-time kernel that ESQ installed. Reboot, select another kernel in the "
            "boot menu (GRUB: Advanced options for Ubuntu), then run 'esq uninstall itac' again."
        )
        return EXIT_ACTION_REQUIRED
    _print_preview(env, record, plan)
    question = "Remove ITAC and undo the changes listed above? [y/N] "
    if plan.has_work and not resuming and not env.consent(options.assume_yes, question):
        env.out("Uninstall cancelled. Nothing was changed.")
        return EXIT_ACTION_REQUIRED
    if plan.has_work:
        env.prime_sudo()
    return _execute(env, record, plan)


def _plan(env: Environment, record: InstallRecord) -> _Plan:
    installed = installed_packages(env)
    if installed is None:
        raise ItacError("The installed packages cannot be listed (dpkg-query failed). Nothing was changed.")
    itac_present = ITAC_PACKAGE in installed
    boot_pending = record.boot is not None and bool(record.boot.backup) and not record.boot_rolled_back
    kernel = tuple(p for p in record.kernel_packages if p in installed)
    release = env.kernel_release()
    return _Plan(
        rollback=boot_pending and itac_present,
        rollback_impossible=boot_pending and not itac_present,
        testbench=bool(record.testbench_dir) and env.exists(record.testbench_dir),
        itac_packages=tuple(p for p in record.itac_packages if p in installed) if record.itac_installed else (),
        kernel_packages=kernel,
        kernel_running=bool(release) and any(p.endswith("-" + release) for p in kernel),
    )


def _print_preview(env: Environment, record: InstallRecord, plan: _Plan) -> None:
    lines = ["", "ITAC uninstall preview", "----------------------"]
    if plan.rollback and record.boot is not None:
        lines.append(
            f"Boot parameters  : {ITAC_CLI} boot rollback --backup {record.boot.backup}: ITAC sets GRUB_CMDLINE_LINUX "
            f"back to the line before 'esq install itac' ({record.boot.previous or 'empty'}), unless it was changed "
            "since"
        )
    elif plan.rollback_impossible and record.boot is not None:
        lines.append(
            "Boot parameters  : ITAC is no longer installed, so ESQ cannot roll them back. ITAC's backup is "
            f"{ITAC_BOOT_BACKUP_DIR}/{record.boot.backup}"
        )
    if plan.testbench:
        lines.append(f"RTC-Testbench    : delete {record.testbench_dir} (downloaded for ESQ)")
    if plan.itac_packages:
        lines.append("ITAC             : apt-get purge -y " + " ".join(plan.itac_packages))
        lines.append(
            "                   The ITAC package restores its OS tuning first, and keeps its configuration, logs, "
            "results and boot backups"
        )
    if plan.kernel_packages:
        text = "apt-get purge -y " + " ".join(plan.kernel_packages)
        if plan.kernel_running:
            text += (
                ". This kernel is running, so it is NOT removed now: afterwards reboot, select another kernel in the "
                "boot menu (GRUB: Advanced options for Ubuntu) and run 'esq uninstall itac' again"
            )
        lines.append("Real-time kernel : " + text)
    if not plan.has_work:
        lines.append("Nothing is left to remove except the ESQ install record.")
    lines.append("Kept             : packages that were installed before 'esq install itac'")
    lines.append("")
    env.out("\n".join(lines))


def _purge(
    env: Environment, log_path: Path, wanted: Sequence[str], allowed: set[str], label: str, phase: Phase
) -> bool:
    """Purge packages that ESQ added. False when apt would also remove other packages, which ESQ never does."""
    simulation = env.runner.run(["apt-get", "-s", "purge", *wanted], 120)
    if simulation.code != 0:
        env.out(f"WARNING: apt cannot simulate removing the {label}, so they stay installed.")
        return False
    extra = sorted(set(apt_removals(simulation.stdout)) - allowed)
    if extra:
        env.out(
            f"WARNING: removing the {label} would also remove packages that ESQ did not install ({', '.join(extra)}), "
            f"so the {label} stay installed. Remove them yourself if you do not need them."
        )
        return False
    run_step(env, apt_get("purge", "-y", *wanted), log_path, TIMEOUT_APT, privileged=True)
    for name in wanted:
        phase.note(f"- {name}")
    return True


def _execute(env: Environment, record: InstallRecord, plan: _Plan) -> int:
    directory = env.directory
    log_path = directory / LOG_NAME
    removes_kernel = bool(plan.kernel_packages) and not plan.kernel_running
    total = int(plan.rollback) + int(plan.testbench) + int(bool(plan.itac_packages)) + int(removes_kernel)
    progress = Progress(env.out, total, env.clock)
    # When ITAC was removed outside ESQ, the rollback is impossible; the preview names ITAC's backup instead.
    incomplete = False

    if plan.rollback:
        with progress.phase("Rolling back the boot parameters (ITAC boot rollback)") as phase:
            _rollback(env, record, log_path, phase)
    if plan.testbench:
        with progress.phase("Removing the RTC-Testbench source"):
            run_step(env, ["rm", "-rf", "--", record.testbench_dir], log_path, TIMEOUT_APT, privileged=True)
            if record.testbench_parent_created:
                argv = ["rmdir", "--ignore-fail-on-non-empty", "--", ITAC_TESTBENCH_PARENT]
                run_step(env, argv, log_path, TIMEOUT_APT, privileged=True)
            record.testbench_dir = ""
            write_record(directory, record)
    if plan.itac_packages:
        with progress.phase("Removing ITAC (apt-get purge)") as phase:
            if _purge(env, log_path, plan.itac_packages, set(record.itac_packages), "ITAC packages", phase):
                record.itac_packages = []
                record.itac_installed = False
                write_record(directory, record)
            else:
                phase.result = "skipped"
                incomplete = True
    if removes_kernel:
        with progress.phase("Removing the real-time kernel (apt-get purge)") as phase:
            if _purge(env, log_path, plan.kernel_packages, set(record.kernel_packages), "kernel packages", phase):
                record.kernel_packages = []
                write_record(directory, record)
            else:
                phase.result = "skipped"
                incomplete = True

    env.out("")
    if env.exists(ITAC_RUNTIME_DIR) and not record.itac_installed:
        env.out(
            f"Note             : {ITAC_RUNTIME_DIR} still exists. It holds files that ITAC created while it ran; ESQ "
            "did not install them and leaves them. A new ITAC installation refuses to start while it exists."
        )
    if plan.kernel_running:
        record.state = STATE_UNINSTALL_KERNEL
        write_record(directory, record)
        env.out("The real-time kernel that ESQ installed is running, so it was not removed. To finish:")
        env.out("  1. reboot this machine,")
        env.out("  2. select a kernel without '-realtime' in the boot menu (GRUB: Advanced options for Ubuntu),")
        env.out("  3. run 'esq uninstall itac' again.")
        env.out(f"Log              : {log_path}")
        return EXIT_ACTION_REQUIRED
    if incomplete:
        env.out("Some steps were not completed (see the warnings above). The ESQ install record is kept, so you can")
        env.out("run 'esq uninstall itac' again after fixing them.")
        env.out(f"Log              : {log_path}")
        return EXIT_ACTION_REQUIRED
    (directory / RECORD_FILE).unlink(missing_ok=True)
    env.out("Uninstalled      : ITAC and the changes that 'esq install itac' made.")
    env.out(f"Log              : {log_path}")
    return EXIT_OK


def _rollback(env: Environment, record: InstallRecord, log_path: Path, phase: Phase) -> None:
    """Roll back ESQ's ``boot apply`` with ITAC, unless the line was changed after it."""
    if record.boot is None:
        return
    status = run_step(env, [ITAC_CLI, "boot", "status", "--json"], log_path, TIMEOUT_BOOT, privileged=True)
    configured = str(parse_json_object(status.stdout).get("configured", ""))
    if configured.split() != record.boot.target.split():
        phase.result = "skipped"
        phase.note("GRUB_CMDLINE_LINUX was changed after 'esq install itac', so ESQ leaves it as it is.")
        phase.note(f"ITAC's backup from before 'esq install itac': {ITAC_BOOT_BACKUP_DIR}/{record.boot.backup}")
    else:
        argv = [ITAC_CLI, "boot", "rollback", "--backup", record.boot.backup, "--json"]
        run_step(env, argv, log_path, TIMEOUT_BOOT, privileged=True, ok=(0, ITAC_EXIT_REBOOT_REQUIRED))
        phase.note(
            f"GRUB_CMDLINE_LINUX is back to: {record.boot.previous or '(empty)'} (takes effect at the next boot)"
        )
    record.boot_rolled_back = True
    write_record(env.directory, record)
