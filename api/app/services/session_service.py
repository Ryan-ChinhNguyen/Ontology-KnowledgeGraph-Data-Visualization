"""Operations on an upload once it has been recorded."""

import logging
import uuid
from datetime import timedelta

from ontology_shared.models import Job, JobStatus, Session, SessionStatus
from ontology_shared.storage import FileStorage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.exceptions import SessionInUseError, SessionNotFoundError

log = logging.getLogger(__name__)

#: Statuses that say the Worker is finished with the session, whatever the
#: outcome. Anything else is decided by looking at the job itself.
DELETABLE_STATUSES = frozenset({SessionStatus.ready, SessionStatus.failed})


async def list_sessions(
    db: AsyncSession, *, limit: int, offset: int
) -> tuple[list[Session], int]:
    """Uploads, newest first, with the names of the files in each.

    The total is returned alongside so a caller knows how far it can page.
    """
    total = (await db.execute(select(func.count()).select_from(Session))).scalar_one()

    result = await db.execute(
        select(Session)
        .options(selectinload(Session.files))
        .order_by(Session.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars()), total


async def _worker_holds_a_job(db: AsyncSession, session_id: uuid.UUID) -> bool:
    """Whether a worker is currently holding one of this session's jobs.

    A session's status is not enough to answer this. The status only says what
    the last worker to touch it reported, so a worker that died mid-parse, or a
    job whose message never reached the queue, leaves a session reading as busy
    with nothing working on it — and refusing to delete on the status alone is
    what makes such a session permanent.

    The job's claim answers it instead. A worker holds a claim for the length
    of its lease and conditions every write on still holding it; past the lease
    the job is claimable by anyone, which is to say nobody holds it. ``now()``
    is the database's clock, the same one the Worker compares leases against,
    so the two cannot disagree.

    A job still ``queued`` is not held: it has been claimed by nobody. Its
    message may yet arrive, and that is the case this deliberately allows,
    because a message that never arrives is indistinguishable from one that is
    merely late — and the delivery that does arrive for a deleted job is parked,
    not retried.
    """
    lease = timedelta(seconds=settings.job_lease_seconds)
    held = (
        await db.execute(
            select(Job.job_id)
            .where(
                Job.session_id == session_id,
                Job.status == JobStatus.processing,
                Job.started_at > func.now() - lease,
            )
            .limit(1)
        )
    ).first()
    return held is not None


async def delete_session(session_id: uuid.UUID, db: AsyncSession, storage: FileStorage) -> None:
    """Remove a session, its records, and its stored files.

    Files go first and the database record last. The record is what makes the
    files findable, so keeping it until they are gone means an interrupted
    delete leaves something that can be retried, rather than files that
    nothing points to. Storage deletion tolerates already-missing files, so
    retrying is safe.

    The File and Job rows are removed by the foreign keys' cascade. A message
    still in the queue for a deleted job finds no job row, which the Worker
    reports as a failure no retry can fix, so it is parked rather than
    retried — that is what makes deleting an unfinished session safe.
    """
    session = await db.get(Session, session_id)
    if session is None:
        raise SessionNotFoundError(str(session_id))

    if session.status not in DELETABLE_STATUSES and await _worker_holds_a_job(db, session_id):
        raise SessionInUseError(str(session_id), session.status.value)

    storage.delete(session_id)
    await db.delete(session)
    await db.commit()

    log.info("Session deleted: session_id=%s", session_id)
