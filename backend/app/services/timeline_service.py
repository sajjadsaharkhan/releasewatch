"""TimelineService — append-only event log for issues.

All events (system-generated or user-authored) are written through this service
so that the audit trail is consistent and pagination is predictable.
"""

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_context import current_agent_token_id
from app.core.text_guard import check_comment_body
from app.db.models.issue_timeline import IssueTimeline, TimelineEventType
from app.db.models.user import User
from app.tasks import search_index


class TimelineService:
    """Manages reading and writing ``IssueTimeline`` events."""

    # ── Creation ──────────────────────────────────────────────────────────────

    async def create_event(
        self,
        db: AsyncSession,
        issue_id: int,
        actor_id: int | None,
        event_type: TimelineEventType,
        body: str | None,
        meta: dict[str, Any] | None,
        is_internal: bool = False,
        mentioned_user_ids: list[int] | None = None,
    ) -> IssueTimeline:
        """Append a timeline event to an issue's log.

        Parameters
        ----------
        db:
            Active async session (event is flushed, not committed).
        issue_id:
            UUID of the parent issue.
        actor_id:
            UUID of the user performing the action; ``None`` for system events.
        event_type:
            The ``TimelineEventType`` enum value.
        body:
            Free-text body (comment text, MR URL, etc.).
        meta:
            Structured diff payload (e.g. ``{from: 'new', to: 'triaged'}``).
        is_internal:
            If ``True``, the event is hidden from non-team-member viewers.

        Returns
        -------
        IssueTimeline
            The newly created, flushed event row — stamped with the agent
            context's token when the request came through MCP (slice 17).
        """
        if event_type == TimelineEventType.comment:
            # every comment writer (REST, MCP, triage, returns) comes through here
            check_comment_body(body)
        if mentioned_user_ids:
            meta = {**(meta or {}), "mentioned_user_ids": [str(u) for u in mentioned_user_ids]}

        event = IssueTimeline(
            issue_id=issue_id,
            actor_id=actor_id,
            event_type=event_type,
            body=body,
            meta=meta,
            is_internal=is_internal,
            via_mcp_token_id=current_agent_token_id(),
        )
        db.add(event)
        await db.flush()
        if getattr(event_type, "value", event_type) in search_index.TALK_EVENTS:
            search_index.enqueue(db, issue_id)
        return event

    async def add_comment(
        self,
        db: AsyncSession,
        issue,
        actor: User,
        body: str,
        *,
        is_internal: bool,
        mentioned_user_ids: list[int] | None = None,
    ) -> IssueTimeline:
        """A comment or internal note with its side effects, in ``db``'s
        transaction: the Needs-info auto-return (FR-19), then the ``comment``
        and ``mention`` notices. ``POST /issues/{id}/timeline`` and the MCP tool
        ``rw_add_note`` both come through here. The caller authorizes."""
        from app.db.models.inbox_item import InboxEventType
        from app.services.inbox_service import inbox_service
        from app.services.triage_service import triage_service

        event = await self.create_event(
            db=db,
            issue_id=issue.id,
            actor_id=actor.id,
            event_type=TimelineEventType.comment,
            body=body,
            meta=None,
            is_internal=is_internal,
            mentioned_user_ids=mentioned_user_ids or [],
        )
        await triage_service.on_comment(db, issue, actor, body=body, is_internal=is_internal)

        mentioned_ids = [str(u) for u in (mentioned_user_ids or [])]
        body = body or ""
        extra = {"body": body, "mentioned_user_ids": mentioned_ids}
        body_snippet = (body[:200] + "…") if body and len(body) > 200 else (body or None)
        snippet_meta = {"body_snippet": body_snippet} if body_snippet else None

        await inbox_service.fan_out(
            db=db, trigger=InboxEventType.comment, issue=issue, actor=actor,
            timeline_event=event, extra_meta=extra, meta=snippet_meta,
        )
        if mentioned_ids or "@" in body:
            await inbox_service.fan_out(
                db=db, trigger=InboxEventType.mention, issue=issue, actor=actor,
                timeline_event=event, extra_meta=extra, meta=snippet_meta,
            )
        return event

    # ── Listing ───────────────────────────────────────────────────────────────

    async def list_timeline(
        self,
        db: AsyncSession,
        issue_id: int,
        page: int = 1,
        size: int = 50,
        include_internal: bool = True,
    ) -> tuple[list[IssueTimeline], int]:
        """Return a paginated, chronological list of timeline events.

        Parameters
        ----------
        db:
            Active async session.
        issue_id:
            UUID of the issue whose timeline to fetch.
        page:
            1-based page number.
        size:
            Page size (max events per page).
        include_internal:
            If ``False``, internal events are filtered out of both the page and
            the total — Support viewers (BR-31, AC-07).

        Returns
        -------
        tuple[list[IssueTimeline], int]
            ``(events, total_count)`` — total_count is the count before pagination.
        """
        base_query = select(IssueTimeline).where(IssueTimeline.issue_id == issue_id)
        if not include_internal:
            base_query = base_query.where(IssueTimeline.is_internal.is_(False))

        count_result = await db.execute(
            select(func.count()).select_from(base_query.subquery())
        )
        total = count_result.scalar_one()

        from sqlalchemy.orm import selectinload

        events_result = await db.execute(
            base_query.options(selectinload(IssueTimeline.actor))
            .order_by(IssueTimeline.created_at.asc())
            .offset((page - 1) * size)
            .limit(size)
        )
        events = list(events_result.scalars().all())
        return events, total

    # ── Edit comment ──────────────────────────────────────────────────────────

    async def edit_comment(
        self,
        db: AsyncSession,
        event_id: int,
        body: str,
        current_user: User,
        mentioned_user_ids: list[int] | None = None,
    ) -> IssueTimeline:
        """Edit the body of a ``comment`` timeline event.

        Only the original author (or an admin) may edit a comment.

        Parameters
        ----------
        db:
            Active async session.
        event_id:
            UUID of the ``IssueTimeline`` row to edit.
        body:
            New comment body text.
        current_user:
            The authenticated user making the edit.
        mentioned_user_ids:
            Replaces the stored mentions when given; ``None`` keeps them.

        Returns
        -------
        IssueTimeline
            The updated event row.

        Raises
        ------
        HTTPException(404)
            If the event is not found.
        HTTPException(403)
            If the user is not allowed to edit this event.
        HTTPException(400)
            If the event type is not ``comment``.
        """
        result = await db.execute(
            select(IssueTimeline).where(IssueTimeline.id == event_id)
        )
        event = result.scalar_one_or_none()
        if event is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Timeline event not found")

        if event.event_type != TimelineEventType.comment:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only comment events can be edited.",
            )

        from app.db.models.user import UserRole

        is_admin = current_user.role == UserRole.admin
        is_author = event.actor_id == current_user.id
        if not (is_author or is_admin):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the comment author or an admin can edit this comment.",
            )

        check_comment_body(body)
        event.body = body
        event.meta = {
            **(event.meta or {}),
            "edited_by": str(current_user.id),
            "edited_at": datetime.now(tz=timezone.utc).isoformat(),
            # The last writer (slice 18, A.5): a UI edit writes null and takes
            # the note away from the agent.
            "edited_via_mcp_token_id": current_agent_token_id(),
        }
        if mentioned_user_ids is not None:
            event.meta = {**event.meta, "mentioned_user_ids": [str(u) for u in mentioned_user_ids]}
        db.add(event)
        await db.flush()
        search_index.enqueue(db, event.issue_id)
        return event

    # ── Delete comment ────────────────────────────────────────────────────────

    async def delete_comment(
        self, db: AsyncSession, event: IssueTimeline, current_user: User,
    ) -> None:
        """Delete a comment (flushed, not committed). Only the author or an admin
        may. ``DELETE /issues/{id}/timeline/{event_id}`` and ``rw_delete_own``
        come through here."""
        from app.db.models.user import UserRole

        if event.event_type != TimelineEventType.comment:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Only comments can be deleted",
            )

        is_admin = current_user.role == UserRole.admin
        is_author = event.actor_id == current_user.id
        if not (is_author or is_admin):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the author or admin can delete this comment",
            )

        issue_id = event.issue_id
        await db.delete(event)
        await db.flush()
        search_index.enqueue(db, issue_id)


# Module-level singleton
timeline_service = TimelineService()
