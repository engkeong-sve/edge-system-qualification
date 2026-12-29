# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""A fake Ubuntu machine for the ITAC install tests. No command is ever executed."""

import hashlib
import json
import tempfile
from pathlib import Path

from esq.utils.itac import common
from esq.utils.itac.common import CommandResult, Environment, HostInfo

VERSION = "2.0.0-1"
DEB_NAME = f"intel-rtai-configurator_{VERSION}_amd64_ubuntu26.04.deb"
GENERIC = "7.0.0-30-generic"
RT = "7.0.0-1010-realtime"
KERNEL_PACKAGES = sorted(
    [f"linux-image-{RT}", f"linux-modules-{RT}", f"linux-headers-{RT}", "linux-realtime", "ubuntu-realtime"]
)
ITAC_DEPS = ["linuxptp", "msr-tools", "tuna"]
BASE_PACKAGES = {"bash", "git", f"linux-image-{GENERIC}", "linux-generic"}
ORIGINAL_CMDLINE = "quiet-original"
TARGET_CMDLINE = "isolcpus=1,2 nohz_full=1,2"
BACKUP = "grub.20261228T010203000000Z"


class World:
    """State of the fake machine."""

    def __init__(self) -> None:
        self.packages = set(BASE_PACKAGES)
        self.files: set[str] = set()
        self.release = GENERIC
        self.rt_running = False
        self.boot_id = "boot-1"
        self.candidate = "26.04.1"
        self.grub_cmdline = ORIGINAL_CMDLINE
        self.reboot_pending = False
        self.rebooted = False
        self.fail: dict[str, int] = {}
        self.extra_removals: list[str] = []
        self.deb_fields = {"Package": common.ITAC_PACKAGE, "Version": VERSION, "Architecture": "amd64"}
        self.service_active = True

    def reboot_into(self, release: str) -> None:
        """Simulate a finished reboot."""
        self.release = release
        self.rt_running = release.endswith("-realtime")
        self.boot_id = self.boot_id + "+"
        self.reboot_pending = False


class FakeRunner:
    """Answers the commands of the installer and the uninstaller from :class:`World`."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.calls: list[list[str]] = []
        self.privileged: list[list[str]] = []

    def run(self, argv, timeout, interactive=False) -> CommandResult:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "sudo":
            if argv[1:] in (["-v"], ["-n", "true"]):
                return CommandResult(0)
            argv = argv[argv.index("--") + 1 :]
            self.privileged.append(argv)
        key = " ".join(argv)
        for prefix, code in self.world.fail.items():
            if key.startswith(prefix):
                return CommandResult(code, "", f"{prefix} failed")
        return self._answer(argv)

    def _answer(self, argv: list[str]) -> CommandResult:
        world = self.world
        if argv[:3] == ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]:
            return self._apt(argv[3:])
        if argv[0] == "dpkg-query":
            if argv[2] == "-f=${db:Status-Abbrev}\\t${Package}\\n":
                return CommandResult(0, "".join(f"ii \t{name}\n" for name in sorted(world.packages)))
            if argv[-1] in world.packages:
                version = VERSION if argv[-1] == common.ITAC_PACKAGE else "1.0"
                return CommandResult(0, f"installed {version}")
            return CommandResult(1, "", "no packages found")
        if argv[:2] == ["apt-cache", "policy"]:
            candidate = world.candidate or "(none)"
            return CommandResult(0, f"{argv[2]}:\n  Installed: (none)\n  Candidate: {candidate}\n")
        if argv[:2] == ["dpkg-deb", "--field"]:
            return CommandResult(0, "".join(f"{k}: {v}\n" for k, v in world.deb_fields.items()))
        if argv[:3] == ["apt-get", "-s", "purge"]:
            names = [n for n in argv[3:] if n in world.packages] + world.extra_removals
            return CommandResult(0, "NOTE: This is only a simulation!\n" + "".join(f"Purg {n} [1.0]\n" for n in names))
        if argv[0] == common.ITAC_TESTBENCH_INSTALLER:
            world.files |= {common.ITAC_TESTBENCH_PARENT, common.ITAC_TESTBENCH_DIR}
            return CommandResult(0, "RTC-Testbench installed")
        if argv[0] == common.ITAC_CLI:
            return self._itac(argv[1:])
        if argv[:2] == ["systemctl", "is-active"]:
            return CommandResult(0 if world.service_active else 3, "active\n" if world.service_active else "inactive\n")
        if argv[:2] == ["systemctl", "reboot"]:
            world.rebooted = True
            return CommandResult(0)
        if argv[:3] == ["rm", "-rf", "--"]:
            world.files = {f for f in world.files if not (f == argv[3] or f.startswith(argv[3] + "/"))}
            return CommandResult(0)
        if argv[0] == "rmdir":
            world.files.discard(argv[-1])
            return CommandResult(0)
        raise AssertionError(f"unexpected command: {argv}")

    def _apt(self, args: list[str]) -> CommandResult:
        world = self.world
        if args == ["update"]:
            return CommandResult(0)
        if args[:2] == ["install", "-y"] and args[2] == common.RT_KERNEL_PACKAGE:
            world.packages |= set(KERNEL_PACKAGES)
            return CommandResult(0)
        if args[:2] == ["install", "-y"] and args[2].endswith(".deb"):
            assert Path(args[2]).is_file(), "the staged package must exist while apt installs it"
            world.packages |= {common.ITAC_PACKAGE, *ITAC_DEPS}
            world.files |= {common.ITAC_RUNTIME_DIR, common.ITAC_BOOT_CONFIG}
            return CommandResult(0)
        if args[:2] == ["purge", "-y"]:
            world.packages -= set(args[2:])
            if common.ITAC_PACKAGE in args[2:]:
                world.files.discard(common.ITAC_BOOT_CONFIG)
                if not any(f.startswith(common.ITAC_RUNTIME_DIR + "/") for f in world.files):
                    world.files.discard(common.ITAC_RUNTIME_DIR)
            return CommandResult(0)
        raise AssertionError(f"unexpected apt-get: {args}")

    def _itac(self, args: list[str]) -> CommandResult:
        world = self.world
        if args == ["--version"]:
            return CommandResult(0, "intel_rtai_configurator, version 2.0.0\n")
        if args[:2] == ["boot", "apply"]:
            changed = world.grub_cmdline != TARGET_CMDLINE
            result = {
                "outcome": "applied" if changed else "unchanged",
                "config_id": "single_dut",
                "previous": world.grub_cmdline,
                "target": TARGET_CMDLINE,
                "backup": BACKUP if changed else None,
                "warnings": [],
            }
            if changed:
                world.grub_cmdline = TARGET_CMDLINE
                world.reboot_pending = True
            return CommandResult(4 if changed else 0, json.dumps(result), "log line on stderr\n")
        if args[:2] == ["boot", "status"]:
            status = {"configured": world.grub_cmdline, "reboot_pending": world.reboot_pending}
            return CommandResult(0, json.dumps(status))
        if args[:2] == ["boot", "rollback"]:
            assert args[2:4] == ["--backup", BACKUP]
            world.grub_cmdline = ORIGINAL_CMDLINE
            world.reboot_pending = True
            return CommandResult(4, json.dumps({"outcome": "applied"}))
        raise AssertionError(f"unexpected ITAC command: {args}")


class Machine:
    """A fake machine, a package file and the environment that the commands use."""

    def __init__(self, interactive: bool = False, answer: str = "y") -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = World()
        self.runner = FakeRunner(self.world)
        self.lines: list[str] = []
        self.questions: list[str] = []
        self.answer = answer
        self.package = self.root / DEB_NAME
        self.package.write_bytes(b"!<arch>\nfake ITAC package\n")
        self.sha = hashlib.sha256(self.package.read_bytes()).hexdigest()
        self.state = self.root / "state"
        self.env = Environment(
            runner=self.runner,
            host=HostInfo("ubuntu", "26.04", "x86_64", "Ubuntu 26.04 LTS"),
            is_root=False,
            interactive=interactive,
            prompt=self._prompt,
            out=self.lines.append,
            boot_id=lambda: self.world.boot_id,
            rt_kernel_running=lambda: self.world.rt_running,
            kernel_release=lambda: self.world.release,
            exists=lambda path: path in self.world.files,
            directory=self.state,
            clock=lambda: 0.0,
        )

    def _prompt(self, question: str) -> str:
        self.questions.append(question)
        return self.answer

    @property
    def text(self) -> str:
        """Everything the command printed."""
        return "\n".join(self.lines)

    def record(self) -> common.InstallRecord | None:
        """The install record on disk."""
        return common.read_record(self.state)

    def close(self) -> None:
        """Delete the temporary files."""
        self._tmp.cleanup()
