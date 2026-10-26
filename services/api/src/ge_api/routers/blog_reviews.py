"""Blog draft reviews: authors run rounds and read every comment; reviewers comment."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Response
from fastapi.responses import StreamingResponse

from ge_api.deps import ApiConfig, BlogReviewerToken, DbSession, DraftAuthor
from ge_api.services import blog_reviews as reviews
from ge_api.services.blog_reviews import (
    CommentIn,
    MemberIn,
    OwnCommentOut,
    PostReviewOut,
    ResolveIn,
    ReviewedPostOut,
    ReviewerSessionOut,
    RoundDetailOut,
    RoundIn,
)

router = APIRouter(prefix="/blog", tags=["blog"])
NO_STORE = {"Cache-Control": "no-store"}


@router.get("/reviews/posts")
async def reviewed_posts(
    _: DraftAuthor, session: DbSession, response: Response
) -> list[ReviewedPostOut]:
    """Every post that has review rounds, most recently sent first."""
    response.headers.update(NO_STORE)
    return await reviews.reviewed_posts(session)


@router.get("/reviews")
async def post_review(
    post_path: str,
    _: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """One draft's rounds, reviewers with their link tokens, and every comment."""
    response.headers.update(NO_STORE)
    return await reviews.post_review(session, post_path, settings)


@router.post("/reviews/rounds")
async def start_round(
    body: RoundIn,
    principal: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """Close the draft's open round and start the next, pinned to the posted text."""
    response.headers.update(NO_STORE)
    return await reviews.start_round(session, principal, body, settings)


@router.get("/reviews/rounds/{round_id}")
async def round_detail(
    round_id: UUID,
    _: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> RoundDetailOut:
    """One round by id: its pinned text, reviewers and comments."""
    response.headers.update(NO_STORE)
    return await reviews.round_detail(session, round_id, settings)


@router.post("/reviews/rounds/{round_id}/members")
async def add_member(
    round_id: UUID,
    body: MemberIn,
    principal: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """Add a reviewer by address to the open round."""
    response.headers.update(NO_STORE)
    return await reviews.add_member(session, principal, round_id, body, settings)


@router.post("/reviews/reviewers/{reviewer_id}/revoke")
async def revoke(
    reviewer_id: UUID,
    _: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """Turn a reviewer's link off; their comments stay."""
    response.headers.update(NO_STORE)
    return await reviews.revoke(session, reviewer_id, settings)


@router.delete("/reviews/reviewers/{reviewer_id}")
async def delete_reviewer(
    reviewer_id: UUID,
    _: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """Delete a reviewer and their comments in every round."""
    response.headers.update(NO_STORE)
    return await reviews.delete_reviewer(session, reviewer_id, settings)


@router.post("/reviews/comments/{comment_id}/resolve")
async def resolve_comment(
    comment_id: UUID,
    body: ResolveIn,
    principal: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """Mark a reviewer's comment resolved, with an optional note they will see."""
    response.headers.update(NO_STORE)
    return await reviews.resolve_comment(session, principal, comment_id, body, settings)


@router.post("/reviews/comments/{comment_id}/reopen")
async def reopen_comment(
    comment_id: UUID,
    _: DraftAuthor,
    session: DbSession,
    settings: ApiConfig,
    response: Response,
) -> PostReviewOut:
    """Clear a comment's resolution."""
    response.headers.update(NO_STORE)
    return await reviews.reopen_comment(session, comment_id, settings)


@router.get("/reviews/comments", response_model=None)
async def export_comments(
    _: DraftAuthor,
    session: DbSession,
    response: Response,
    post_path: str | None = None,
    round_id: UUID | None = None,
    reviewer_id: UUID | None = None,
    format: Literal["json", "csv"] = "json",
) -> StreamingResponse | list[dict[str, object]]:
    """Every comment matching the filters, as JSON or a CSV download."""
    rows = await reviews.export_rows(session, post_path, round_id, reviewer_id)
    if format == "json":
        response.headers.update(NO_STORE)
        return rows
    # Review finding (session held while streaming): the rows are already loaded, so the
    # stream only writes one post's review comments out from memory; the connection is
    # held for that write alone, not for any query.
    return StreamingResponse(
        reviews.csv_lines(rows),
        media_type="text/csv; charset=utf-8",
        headers={
            **NO_STORE,
            "Content-Disposition": 'attachment; filename="review-comments.csv"',
        },
    )


@router.get("/review/session")
async def reviewer_session(
    reviewer: BlogReviewerToken, session: DbSession, response: Response
) -> ReviewerSessionOut:
    """Who the link belongs to, and whether they may comment in the open round."""
    response.headers.update(NO_STORE)
    return await reviews.reviewer_session(session, reviewer)


@router.get("/review/comments")
async def own_comments(
    reviewer: BlogReviewerToken, session: DbSession, response: Response
) -> list[OwnCommentOut]:
    """The reviewer's own comments from every round of their draft."""
    response.headers.update(NO_STORE)
    return await reviews.own_comments(session, reviewer)


@router.post("/review/comments")
async def add_review_comment(
    body: CommentIn,
    reviewer: BlogReviewerToken,
    session: DbSession,
    response: Response,
) -> OwnCommentOut:
    """Leave a comment in the open round, if the reviewer belongs to it."""
    response.headers.update(NO_STORE)
    return await reviews.add_comment(session, reviewer, body)
