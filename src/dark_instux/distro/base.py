"""The interface every distribution backend implements, and the shared steps.

A backend knows three things about its distribution:
- where its container root filesystem comes from (builder);
- how to resolve and index packages inside that container (builder);
- how to finish an installation inside a chroot (installer stages).
"""

from __future__ import annotations

import logging
import re
import shlex
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from dark_instux.config.host import HostConfig, Repository
from dark_instux.errors import DarkInstuxError
from dark_instux.runner import ChrootRunner
from dark_instux.util import Target

LOG = logging.getLogger("dark_instux.distro")

LOCAL_REPO_DIR = "/var/lib/dark-instux/repo"  # where the key's repository is bound in the target
ORIG_REPOS_DIR = "/var/lib/dark-instux/original-repos"
LOCKED_HASHES = {"!", "*"}


@dataclass(frozen=True)
class EspPartition:
    """One partition holding the ESP (two or more when the ESP is on RAID 1)."""

    disk: str
    number: int


@dataclass(frozen=True)
class BiosDisk:
    """A disk that gets GRUB for legacy BIOS (each member of a RAID 1, for example)."""

    path: str  # as seen by the installer, e.g. /dev/sda
    stable: str  # as the installed system will see it, e.g. /dev/disk/by-id/ata-...


@dataclass(frozen=True)
class BootInfo:
    """Facts about the mounted target that the boot setup needs."""

    root_uuid: str
    boot_uuid: str  # file system that holds /boot (the root one if /boot is not separate)
    boot_is_separate: bool
    esp: tuple[EspPartition, ...] = ()
    kernel_args: tuple[str, ...] = ("ro",)
    mode: str = "uefi"  # how the key was booted: "uefi" or "bios"; the installed system boots the same way
    bios_disks: tuple[BiosDisk, ...] = ()


@dataclass(frozen=True)
class DistroSpec:
    name: str
    pretty: str
    family: str
    default_release: str
    efi_id: str  # directory under /boot/efi/EFI/
    image_repo: str
    release_aliases: dict[str, str] = field(default_factory=dict)

    def normalize_release(self, release: str | None) -> str:
        rel = (release or self.default_release).strip().lower()
        return self.release_aliases.get(rel, rel)

    def image(self, release: str | None) -> str:
        return f"{self.image_repo}:{self.normalize_release(release)}"


class Backend(ABC):
    spec: DistroSpec

    # ----- names that differ per family
    sudo_group: str = "sudo"
    ssh_service: str = "ssh"
    chrony_conf: str = "/etc/chrony/chrony.conf"
    chrony_service: str = "chrony"
    ca_anchor_dir: str = "/usr/local/share/ca-certificates"
    ca_update: tuple[str, ...] = ("update-ca-certificates",)
    mdadm_conf: str = "/etc/mdadm/mdadm.conf"

    # ----- builder side

    @abstractmethod
    def baseline_packages(self) -> list[str]:
        """Packages every installed system gets on top of the container rootfs."""

    @abstractmethod
    def boot_packages(self, mode: str) -> list[str]:
        """Boot loader packages for "uefi" or "bios"; the key carries both sets."""

    @abstractmethod
    def resolve_script(self) -> str:
        """Shell script run in the distro container; packages are its arguments.

        It must leave in /out: ``repo/`` (an indexed repository), ``codename``,
        ``available-packages.txt`` (installed + repository package names).
        """

    # ----- installer side, in order of use

    def prepare(self, t: Target, ch: ChrootRunner, boot: BootInfo) -> None:
        """Before any package is installed (machine-id, kernel command line...)."""
        t.write("/etc/machine-id", uuid.uuid4().hex + "\n", 0o444)
        for leftover in ("/.dockerenv", "/run/.containerenv"):
            t.remove(leftover)

    @abstractmethod
    def setup_local_repo(self, t: Target, ch: ChrootRunner) -> None:
        """Make the key's repository the only package source."""

    @abstractmethod
    def install_packages(self, t: Target, ch: ChrootRunner, packages: list[str], recommends: bool = False) -> None:
        """Offline full upgrade, then install the packages (with Recommends/weak deps if asked)."""

    def configure_identity(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Write the hostname and ``/etc/hosts``.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        name = host.identity.hostname
        t.write("/etc/hostname", name + "\n")
        aliases = f"{host.fqdn} {name}" if host.fqdn != name else name
        t.write(
            "/etc/hosts",
            "127.0.0.1\tlocalhost\n"
            f"127.0.1.1\t{aliases}\n"
            "::1\t\tlocalhost ip6-localhost ip6-loopback\n"
            "ff02::1\t\tip6-allnodes\nff02::2\t\tip6-allrouters\n",
        )

    def configure_timezone(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Point ``/etc/localtime`` at the configured timezone.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.

        Raises:
            DarkInstuxError: If the timezone does not exist in the target's zoneinfo.
        """
        tz = host.locale.timezone
        if not t.path(f"/usr/share/zoneinfo/{tz}").is_file():
            raise DarkInstuxError(f"unknown timezone {tz!r} (no /usr/share/zoneinfo/{tz})")
        t.symlink("/etc/localtime", f"../usr/share/zoneinfo/{tz}")

    @abstractmethod
    def configure_locale(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None: ...

    @abstractmethod
    def configure_keyboard(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None: ...

    def configure_ntp(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Configure chrony with the configured servers (the default pools are commented out) and enable it.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        if host.ntp:
            text = t.read(self.chrony_conf) if t.exists(self.chrony_conf) else ""
            text = re.sub(r"(?m)^(\s*(pool|server)\s)", r"# \1", text)
            text += "\n# Written by dark-instux\n" + "".join(f"server {s} iburst\n" for s in host.ntp)
            t.write(self.chrony_conf, text)
        ch.run(["systemctl", "enable", self.chrony_service])

    def configure_pki(self, t: Target, ch: ChrootRunner, host: HostConfig, config_root: Path) -> None:
        """Install the CA certificates of ``host.yml`` as trust anchors and refresh the trust store.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
            config_root: Root of the CONFIG partition, where the certificate files are.
        """
        if not host.ca_certs:
            return
        for cert in host.ca_certs:
            src = config_root / cert
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(cert).stem) + ".crt"
            t.write(f"{self.ca_anchor_dir}/dark-instux-{name}", src.read_text())
        ch.run(list(self.ca_update))

    @abstractmethod
    def configure_network(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None: ...

    def network_packages(self, host: HostConfig) -> list[str]:
        """Packages the chosen network stack needs beyond the baseline."""
        return []

    def enable_services(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Enable core system services in the target chroot.
        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        pass

    def configure_admin(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Create or update the administrator account and lock the root account.

        Sets the password hash, the sudo rights, and the SSH authorized keys, and enables the SSH server.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration; ``host.admin`` describes the account.
        """
        a = host.admin
        exists = ch.run(["getent", "passwd", a.name], check=False, capture=True).returncode == 0
        groups = [self.sudo_group] if a.sudo else []
        if exists:
            if groups:
                ch.run(["usermod", "-a", "-G", ",".join(groups), a.name])
        else:
            cmd = ["useradd", "--create-home", "--shell", "/bin/bash"]
            if groups:
                cmd += ["--groups", ",".join(groups)]
            ch.run([*cmd, a.name])
        ch.run(["chpasswd", "-e"], input=f"{a.name}:{a.password_hash}\n")
        if a.sudo and a.sudo_nopasswd:
            t.write(f"/etc/sudoers.d/90-dark-instux-{a.name}", f"{a.name} ALL=(ALL) NOPASSWD: ALL\n", 0o440)
        home = ch.output(["getent", "passwd", a.name]).split(":")[5]
        if a.ssh_authorized_keys:
            t.mkdir(f"{home}/.ssh", 0o700)
            t.write(
                f"{home}/.ssh/authorized_keys",
                "".join(k + "\n" for k in a.ssh_authorized_keys),
                0o600,
            )
            ch.run(["chown", "-R", f"{a.name}:", f"{home}/.ssh"])
        ch.run(["passwd", "--lock", "root"])
        ch.run(["systemctl", "enable", self.ssh_service])

    @abstractmethod
    def install_bootloader(self, t: Target, ch: ChrootRunner, boot: BootInfo) -> None:
        """Initramfs, signed shim + GRUB, fallback path. NVRAM entries are set by the installer."""

    @abstractmethod
    def finalize_repos(
        self,
        t: Target,
        ch: ChrootRunner,
        host: HostConfig,
        config_root: Path,
        codename: str,
        components: tuple[str, ...] = (),
    ) -> None:
        """Drop the local repository and write the repositories of the installed system."""

    def cleanup(self, t: Target, ch: ChrootRunner) -> None:  # noqa: B027 - optional hook
        """Remove what only the installation needed."""

    # ----- helpers

    def efi_loader(self) -> str:
        return f"\\EFI\\{self.spec.efi_id}\\shimx64.efi"

    @staticmethod
    def repo_key_name(repo: Repository) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", repo.name)


def shell_words(words: list[str]) -> str:
    return " ".join(shlex.quote(w) for w in words)


def finalize_security(self, t: Target, ch: ChrootRunner) -> None:
    """Label the target for the mandatory access control of the distribution, if it has one."""
    return None
