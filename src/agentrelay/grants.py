"""Operator-issued inspection grants. Only the local CLI accepts a filesystem path."""

import os
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from pydantic import Field, ValidationError

from .config import Name, StrictModel, Workspace
from .domain import JobId, RelayError
from .workspace import Snapshot, current_commit


class GrantInfo(StrictModel):
    workspace: Name
    grant_id: JobId
    commit: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    expires_at: float = Field(allow_inf_nan=False)
    file_count: int = Field(gt=0)


class Grant(GrantInfo):
    root: str
    fingerprint: str

    def public(self) -> GrantInfo:
        return GrantInfo.model_validate(self.model_dump(exclude={"root", "fingerprint"}))


def template(relay, workspace: str) -> Workspace:
    policy = relay.settings.workspaces.get(workspace)
    if not policy or not policy.temporary or relay.store.distributed:
        raise RelayError("choose a temporary repository workspace on a local worker")
    return policy


def location(relay, workspace: str) -> Path:
    template(relay, workspace)
    return relay.store.directory / f"grant-{workspace}.json"


def read(relay, workspace: str, grant_id: str | None = None) -> Grant:
    try:
        record = Grant.model_validate_json(location(relay, workspace).read_bytes())
        if (
            record.workspace == workspace
            and record.fingerprint == relay.fingerprint
            and record.expires_at > time.time()
            and (grant_id is None or record.grant_id == grant_id)
        ):
            return record
    except (OSError, ValidationError):
        pass
    raise RelayError("repository grant is unavailable, expired or replaced")


async def issue(relay, workspace: str, root: Path, minutes: int) -> GrantInfo:
    if not 1 <= minutes <= 1440:
        raise RelayError("grant duration must be from 1 to 1440 minutes")
    policy = template(relay, workspace)
    path = str(root.resolve(strict=True))
    config = policy.model_copy(update={"path": path, "temporary": False})
    commit = await current_commit(config)
    snapshot = await Snapshot.open(config, commit, False)
    if not snapshot.visible:
        raise RelayError("no committed files match the workspace policy")
    grant = Grant(
        workspace=workspace,
        grant_id=uuid4().hex,
        root=path,
        commit=commit,
        file_count=len(snapshot.visible),
        expires_at=time.time() + 60 * minutes,
        fingerprint=relay.fingerprint,
    )
    target = location(relay, workspace)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        stream.write(grant.model_dump_json().encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, target)
    return grant.public()


def revoke(relay, workspace: str) -> None:
    location(relay, workspace).unlink(missing_ok=True)
