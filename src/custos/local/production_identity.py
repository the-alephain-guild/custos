"""Host-owned production identity and trust inputs for local preflight."""

from __future__ import annotations

import grp
import os
import pwd
import stat
import sys
from pathlib import Path
from typing import Annotated

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from custos_toolkit.contracts.strategy_execution import Sha256Hex
from pydantic import Field, StrictInt, StrictStr, StringConstraints

from custos.core.execution_events import ExecutionEventStore
from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.runtime_authority import RuntimeStorageUnavailable
from custos.local.authorization import (
    LocalOperatorAuthority,
    LocalPermitAuthenticator,
    local_operator_key_id,
)
from custos.local.manifest import (
    LocalDocumentModel,
    LocalVersionedDocument,
    Uuid4,
    parse_canonical_document,
)

PRODUCTION_POLICY = Path("/private/etc/custos/plan43/runtime.json")
PRODUCTION_STATE_ROOT = Path("/private/var/db/custos/plan43")
_NO_LOGIN = {"/usr/bin/false", "/bin/false", "/usr/sbin/nologin", "/sbin/nologin"}


class InstalledWheel(LocalDocumentModel):
    path: Path
    sha256: Sha256Hex
    version: Annotated[StrictStr, StringConstraints(min_length=1, max_length=80)]


class ProductionIdentity(LocalVersionedDocument):
    service_uid: Annotated[StrictInt, Field(gt=0)]
    operator_uid: Annotated[StrictInt, Field(gt=0)]
    operator_id: StrictStr
    operator_public_key: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    management_private_key: Path
    vault_directory: Path
    age_identity: Path
    sops_executable: Path
    control_registry_id: Uuid4
    toolkit_identity: Path
    nautilus: InstalledWheel
    toolkit_base: InstalledWheel
    toolkit_nautilus: InstalledWheel
    runner: InstalledWheel

    def authenticator(self) -> LocalPermitAuthenticator:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.operator_public_key))
        return LocalPermitAuthenticator(
            {local_operator_key_id(key): LocalOperatorAuthority(self.operator_id, key)}
        )


def require_separate_uids(service_uid: int, operator_uid: int) -> None:
    if (
        service_uid <= 0
        or operator_uid <= 0
        or service_uid == operator_uid
        or service_uid != os.getuid()
        or service_uid != os.geteuid()
    ):
        raise ValueError("production requires the actual distinct unprivileged service UID")


def require_inaccessible_signer(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("management signing path is not absolute")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except PermissionError:
        return
    except OSError:
        raise ValueError("management material did not provide a permission denial") from None
    os.close(fd)
    raise ValueError("service can open management signing material")


def system_path(path: Path, *, directory: bool = False) -> Path:
    """Require a root-owned path the actual service identity cannot replace."""
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("production path must be canonical")
    for item in (*path.parents, path):
        info = item.lstat()
        predicate = stat.S_ISDIR if item != path or directory else stat.S_ISREG
        if (
            not predicate(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
            or os.access(item, os.W_OK)
        ):
            raise ValueError("production trust path must be protected from the service")
    return path


def read_system_file(path: Path, *, maximum: int = 128 * 1024) -> bytes:
    system_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_mode & 0o022:
            raise ValueError("opened production trust file is not protected")
        payload = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
    if (
        len(payload) > maximum
        or len(payload) != before.st_size
        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    ):
        raise ValueError("production input is oversized or changed during read")
    return payload


def require_simulation_state_path(path: Path) -> None:
    """Keep simulation initialization and execution out of production storage."""
    # Reserve case aliases even before the directory exists on macOS.
    candidate = Path(str(path).casefold())
    production = Path(str(PRODUCTION_STATE_ROOT).casefold())
    if candidate.is_relative_to(production):
        raise ValueError("simulation cannot use the production state directory")


def open_production_registry(
    profile: ProductionIdentity, *, read_only: bool = False
) -> RuntimeAuthorityRegistry:
    """Open the one provisioned registry without initializing replacement storage."""
    root = PRODUCTION_STATE_ROOT
    system_path(root.parent, directory=True)
    control = root / "control"
    for path in (root, control):
        try:
            info = path.lstat()
        except FileNotFoundError:
            raise RuntimeStorageUnavailable("production control directory is missing") from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != profile.service_uid
            or info.st_mode & 0o077
        ):
            raise RuntimeStorageUnavailable("production control directory is not private")
    registry = RuntimeAuthorityRegistry.open(
        control,
        identity_probe=lambda path: ExecutionEventStore.open(path).identity(),
        read_only=read_only,
    )
    if registry.registry_id != profile.control_registry_id:
        raise RuntimeStorageUnavailable("production control registry identity differs")
    return registry


def load_production_service_identity() -> ProductionIdentity:
    """Use the fixed administrator-owned trust root; never select it from run inputs."""
    if os.getuid() == 0 or not sys.flags.isolated or not sys.dont_write_bytecode:
        raise ValueError("production requires an isolated unprivileged service interpreter")
    profile = parse_canonical_document(read_system_file(PRODUCTION_POLICY), ProductionIdentity)
    require_separate_uids(profile.service_uid, profile.operator_uid)
    daemon = pwd.getpwuid(profile.service_uid)
    operator = pwd.getpwuid(profile.operator_uid)
    if daemon.pw_shell not in _NO_LOGIN or operator.pw_name == daemon.pw_name:
        raise ValueError("production service must use a dedicated non-login identity")
    groups = set(os.getgroups()) | {os.getgid(), os.getegid(), daemon.pw_gid}
    for privileged in ("admin", "wheel", "sudo"):
        try:
            group = grp.getgrnam(privileged)
        except KeyError:
            continue
        if group.gr_gid in groups or daemon.pw_name in group.gr_mem:
            raise ValueError("production service has administrator group membership")
    system_path(Path(sys.prefix).resolve(strict=True), directory=True)
    system_path(Path(sys.executable).resolve(strict=True))
    return profile


def load_production_identity() -> ProductionIdentity:
    profile = load_production_service_identity()
    system_path(profile.sops_executable)
    if not os.access(profile.sops_executable, os.X_OK):
        raise ValueError("provisioned SOPS executable is unavailable")
    require_inaccessible_signer(profile.management_private_key)
    return profile
