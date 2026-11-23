import secrets
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserProfile
from app.models.sharing import ProjectInvitation, ProjectMember
from app.models.task import Project
from app.services import plan_limits, search_events
from app.services import sharing as sharing_service
from app.services.email import EmailError, send_email
from app.services.notifications import emit_notification, publish_notifications
from app.services.settings import get_email_settings

router = APIRouter(prefix="/app", tags=["app-sharing"])


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _invite_not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="邀请不存在或已处理")


def _normalise_email(value: str) -> str:
    return value.strip().lower()


class MemberOut(BaseModel):
    user_id: UUID
    display_name: str
    avatar_url: str | None
    role: str
    is_me: bool
    joined_at: datetime


class MemberListOut(BaseModel):
    my_role: str
    items: list[MemberOut]


class MemberRoleUpdate(BaseModel):
    role: str

    @field_validator("role")
    @classmethod
    def valid_role(cls, value: str) -> str:
        if value not in {"editor", "viewer"}:
            raise ValueError("角色只能是 editor 或 viewer")
        return value


class InvitationOut(BaseModel):
    id: UUID
    project_id: UUID
    email: str
    role: str
    message: str
    status: str
    sent_at: datetime | None
    created_at: datetime


class InvitationListOut(BaseModel):
    items: list[InvitationOut]


class InvitationCreate(BaseModel):
    email: EmailStr
    role: str = "editor"
    message: str = Field(default="", max_length=500)

    @field_validator("role")
    @classmethod
    def valid_role(cls, value: str) -> str:
        if value not in {"editor", "viewer"}:
            raise ValueError("角色只能是 editor 或 viewer")
        return value


class InvitationCreatedOut(InvitationOut):
    email_sent: bool


class MyInvitationOut(BaseModel):
    id: UUID
    project_id: UUID
    project_name: str
    project_color: str
    inviter_name: str
    role: str
    message: str
    sent_at: datetime | None
    created_at: datetime


class MyInvitationListOut(BaseModel):
    items: list[MyInvitationOut]


def _member_role(project: Project, member: ProjectMember | None) -> str:
    if member is not None:
        return member.role
    return "owner" if project.app_user_id is not None else "viewer"


def _invitation_out(invitation: ProjectInvitation) -> InvitationOut:
    return InvitationOut(
        id=invitation.id,
        project_id=invitation.project_id,
        email=invitation.email,
        role=invitation.role,
        message=invitation.message,
        status=invitation.status,
        sent_at=invitation.sent_at,
        created_at=invitation.created_at,
    )


async def _display_name(db: AsyncSession, user_id: UUID | None) -> str:
    if user_id is None:
        return "Anchor 用户"
    name = await db.scalar(select(AppUser.display_name).where(AppUser.id == user_id))
    return name or "Anchor 用户"


async def _send_invitation_email(
    db: AsyncSession,
    invitation: ProjectInvitation,
    project: Project,
    inviter_name: str,
) -> bool:
    try:
        config = await get_email_settings(db)
        await send_email(
            config,
            to=[invitation.email],
            subject=f"{inviter_name} 邀请你加入「{project.name}」",
            text_body=(
                f"{inviter_name} 邀请你加入 Anchor 项目「{project.name}」。\n\n"
                "登录 Anchor App 后，在「共享项目」里即可接受邀请。\n"
            ),
            html_body=(
                '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
                'max-width:560px;margin:0 auto;padding:24px;color:#15161B">'
                f'<h2 style="margin:0 0 12px;font-size:20px">加入「{project.name}」</h2>'
                f'<p style="margin:0 0 12px;color:#5E5E5E;line-height:1.6">'
                f"{inviter_name} 邀请你一起管理这个项目。</p>"
                '<p style="margin:0;color:#6F6F76;font-size:12px">'
                "打开 Anchor App 的「共享项目」页即可接受邀请。</p>"
                "</div>"
            ),
        )
        return True
    except EmailError:
        return False


async def _pending_invitation(
    db: AsyncSession, project_id: UUID, invitation_id: UUID
) -> ProjectInvitation:
    invitation = await db.scalar(
        select(ProjectInvitation).where(
            ProjectInvitation.id == invitation_id,
            ProjectInvitation.project_id == project_id,
        )
    )
    if invitation is None:
        raise _invite_not_found()
    return invitation


async def _activity_enabled(db: AsyncSession, user_id: UUID) -> bool:
    value = await db.scalar(
        select(AppUserProfile.project_activity_enabled).where(
            AppUserProfile.app_user_id == user_id
        )
    )
    return value is not False


async def _notify_activity(
    db: AsyncSession,
    *,
    user_id: UUID,
    kind: str,
    title: str,
    body: str,
    dedupe_key: str,
    data: dict,
) -> None:
    if not await _activity_enabled(db, user_id):
        return
    item = await emit_notification(
        db,
        app_user_id=user_id,
        kind=kind,
        title=title,
        body=body,
        dedupe_key=dedupe_key,
        data=data,
    )
    await db.commit()
    if item is not None:
        await publish_notifications(db, [item])


async def _notify_invitee(
    db: AsyncSession, invitation: ProjectInvitation, project: Project, inviter_name: str
) -> None:
    invitee_id = await db.scalar(
        select(AppUser.id).where(func.lower(AppUser.email) == invitation.email)
    )
    if invitee_id is None:
        return
    await _notify_activity(
        db,
        user_id=invitee_id,
        kind="project_invitation",
        title="项目邀请",
        body=f"{inviter_name} 邀请你加入「{project.name}」",
        dedupe_key=f"invite:{invitation.id}:{invitation.sent_at.isoformat()}",
        data={
            "project_id": str(project.id),
            "invitation_id": str(invitation.id),
        },
    )


@router.get("/projects/{project_id}/members", response_model=MemberListOut)
async def list_members(
    project_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> MemberListOut:
    access = await sharing_service.project_access(db, auth.user.id, project_id)
    rows = await sharing_service.member_users(db, access.project.id)
    return MemberListOut(
        my_role=access.role,
        items=[
            MemberOut(
                user_id=user.id,
                display_name=user.display_name,
                avatar_url=user.avatar_url,
                role=_member_role(access.project, member),
                is_me=user.id == auth.user.id,
                joined_at=member.joined_at,
            )
            for member, user in rows
        ],
    )


@router.patch(
    "/projects/{project_id}/members/{user_id}",
    response_model=MemberOut,
)
async def update_member_role(
    project_id: UUID,
    user_id: UUID,
    payload: MemberRoleUpdate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> MemberOut:
    access = await sharing_service.project_access(
        db, auth.user.id, project_id, minimum="owner"
    )
    member = await db.scalar(
        select(ProjectMember).where(
            ProjectMember.project_id == access.project.id,
            ProjectMember.app_user_id == user_id,
        )
    )
    if member is None:
        raise sharing_service.project_not_found()
    if member.role == "owner":
        raise _bad_request("不能修改项目创建者的角色")
    member.role = payload.role
    await db.commit()
    user = await db.get(AppUser, user_id)
    assert user is not None
    return MemberOut(
        user_id=user.id,
        display_name=user.display_name,
        avatar_url=user.avatar_url,
        role=member.role,
        is_me=user.id == auth.user.id,
        joined_at=member.joined_at,
    )


@router.delete(
    "/projects/{project_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_member(
    project_id: UUID,
    user_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    access = await sharing_service.project_access(db, auth.user.id, project_id)
    member = await db.scalar(
        select(ProjectMember).where(
            ProjectMember.project_id == access.project.id,
            ProjectMember.app_user_id == user_id,
        )
    )
    if member is None:
        raise sharing_service.project_not_found()
    if member.role == "owner":
        raise _bad_request("项目创建者不能退出项目")
    if user_id != auth.user.id and access.role != "owner":
        raise sharing_service.forbidden("只有项目创建者可以移除成员")
    project_name = access.project.name
    project_id = access.project.id
    await db.delete(member)
    await db.commit()
    await search_events.project_changed(project_id)
    if user_id != auth.user.id:
        await _notify_activity(
            db,
            user_id=user_id,
            kind="member_removed",
            title="项目成员变更",
            body=f"你已被移出项目「{project_name}」",
            dedupe_key=(
                f"member_removed:{project_id}:{user_id}:"
                f"{int(datetime.now(UTC).timestamp())}"
            ),
            data={"project_id": str(project_id)},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/projects/{project_id}/invitations", response_model=InvitationListOut)
async def list_invitations(
    project_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> InvitationListOut:
    access = await sharing_service.project_access(
        db, auth.user.id, project_id, minimum="owner"
    )
    result = await db.execute(
        select(ProjectInvitation)
        .where(
            ProjectInvitation.project_id == access.project.id,
            ProjectInvitation.status == "pending",
        )
        .order_by(ProjectInvitation.created_at.desc())
    )
    return InvitationListOut(items=[_invitation_out(item) for item in result.scalars()])


@router.post(
    "/projects/{project_id}/invitations",
    response_model=InvitationCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_invitation(
    project_id: UUID,
    payload: InvitationCreate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> InvitationCreatedOut:
    await plan_limits.ensure_pro(db, auth.user.id, "collaboration")
    access = await sharing_service.project_access(
        db, auth.user.id, project_id, minimum="owner"
    )
    email = _normalise_email(str(payload.email))
    member_exists = await db.scalar(
        select(ProjectMember.app_user_id)
        .join(AppUser, AppUser.id == ProjectMember.app_user_id)
        .where(
            ProjectMember.project_id == access.project.id,
            func.lower(AppUser.email) == email,
        )
    )
    if member_exists is not None:
        raise _bad_request("该邮箱已经是项目成员")
    pending = await db.scalar(
        select(ProjectInvitation.id).where(
            ProjectInvitation.project_id == access.project.id,
            ProjectInvitation.email == email,
            ProjectInvitation.status == "pending",
        )
    )
    if pending is not None:
        raise _bad_request("已经邀请过该邮箱，可直接重新发送")

    now = datetime.now(UTC)
    invitation = ProjectInvitation(
        project_id=access.project.id,
        invited_by_id=auth.user.id,
        email=email,
        role=payload.role,
        message=payload.message.strip(),
        token=secrets.token_hex(24),
        sent_at=now,
    )
    db.add(invitation)
    await db.commit()
    await db.refresh(invitation)
    await _notify_invitee(db, invitation, access.project, auth.user.display_name)
    sent = await _send_invitation_email(db, invitation, access.project, auth.user.display_name)
    return InvitationCreatedOut(
        **_invitation_out(invitation).model_dump(), email_sent=sent
    )


@router.post(
    "/projects/{project_id}/invitations/{invitation_id}/resend",
    response_model=InvitationCreatedOut,
)
async def resend_invitation(
    project_id: UUID,
    invitation_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> InvitationCreatedOut:
    access = await sharing_service.project_access(
        db, auth.user.id, project_id, minimum="owner"
    )
    invitation = await _pending_invitation(db, access.project.id, invitation_id)
    if invitation.status != "pending":
        raise _invite_not_found()
    invitation.sent_at = datetime.now(UTC)
    await db.commit()
    await _notify_invitee(db, invitation, access.project, auth.user.display_name)
    sent = await _send_invitation_email(db, invitation, access.project, auth.user.display_name)
    return InvitationCreatedOut(
        **_invitation_out(invitation).model_dump(), email_sent=sent
    )


@router.delete(
    "/projects/{project_id}/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_invitation(
    project_id: UUID,
    invitation_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    access = await sharing_service.project_access(
        db, auth.user.id, project_id, minimum="owner"
    )
    invitation = await _pending_invitation(db, access.project.id, invitation_id)
    if invitation.status != "pending":
        raise _invite_not_found()
    invitation.status = "revoked"
    invitation.responded_at = datetime.now(UTC)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/invitations", response_model=MyInvitationListOut)
async def list_my_invitations(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> MyInvitationListOut:
    if not auth.user.email:
        return MyInvitationListOut(items=[])
    result = await db.execute(
        select(ProjectInvitation, Project)
        .join(Project, Project.id == ProjectInvitation.project_id)
        .where(
            ProjectInvitation.email == _normalise_email(auth.user.email),
            ProjectInvitation.status == "pending",
            Project.deleted_at.is_(None),
        )
        .order_by(ProjectInvitation.created_at.desc())
    )
    rows = result.all()
    inviter_names: dict[UUID, str] = {}
    items: list[MyInvitationOut] = []
    for invitation, project in rows:
        if invitation.invited_by_id is not None:
            if invitation.invited_by_id not in inviter_names:
                inviter_names[invitation.invited_by_id] = await _display_name(
                    db, invitation.invited_by_id
                )
            inviter_name = inviter_names[invitation.invited_by_id]
        else:
            inviter_name = "Anchor 用户"
        items.append(
            MyInvitationOut(
                id=invitation.id,
                project_id=project.id,
                project_name=project.name,
                project_color=project.color,
                inviter_name=inviter_name,
                role=invitation.role,
                message=invitation.message,
                sent_at=invitation.sent_at,
                created_at=invitation.created_at,
            )
        )
    return MyInvitationListOut(items=items)


async def _respond(
    db: AsyncSession,
    auth: AppAuth,
    invitation_id: UUID,
    *,
    accept: bool,
) -> None:
    if not auth.user.email:
        raise sharing_service.forbidden("当前账号未绑定邮箱，无法处理邀请")
    invitation = await db.scalar(
        select(ProjectInvitation)
        .where(
            ProjectInvitation.id == invitation_id,
            ProjectInvitation.status == "pending",
            ProjectInvitation.email == _normalise_email(auth.user.email),
        )
        .with_for_update()
    )
    if invitation is None:
        raise _invite_not_found()
    project = await db.scalar(
        select(Project).where(
            Project.id == invitation.project_id, Project.deleted_at.is_(None)
        )
    )
    if project is None:
        raise _invite_not_found()

    now = datetime.now(UTC)
    if accept:
        existing = await db.scalar(
            select(ProjectMember).where(
                ProjectMember.project_id == invitation.project_id,
                ProjectMember.app_user_id == auth.user.id,
            )
        )
        if existing is None:
            db.add(
                ProjectMember(
                    project_id=invitation.project_id,
                    app_user_id=auth.user.id,
                    role=invitation.role,
                    invited_by_id=invitation.invited_by_id,
                )
            )
        invitation.status = "accepted"
    else:
        invitation.status = "declined"
    invitation.responded_at = now
    await db.commit()
    if accept:
        await search_events.project_changed(project.id)

    owner_id = invitation.invited_by_id
    if owner_id is not None and owner_id != auth.user.id:
        accepted = invitation.status == "accepted"
        await _notify_activity(
            db,
            user_id=owner_id,
            kind="invitation_accepted" if accepted else "invitation_declined",
            title="邀请已接受" if accepted else "邀请被拒绝",
            body=(
                f"{auth.user.display_name} 已加入「{project.name}」"
                if accepted
                else f"{auth.user.display_name} 拒绝了「{project.name}」的邀请"
            ),
            dedupe_key=f"invitation:{invitation.id}:{invitation.status}",
            data={"project_id": str(project.id), "invitation_id": str(invitation.id)},
        )


@router.post("/invitations/{invitation_id}/accept", status_code=status.HTTP_204_NO_CONTENT)
async def accept_invitation(
    invitation_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await _respond(db, auth, invitation_id, accept=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/invitations/{invitation_id}/decline", status_code=status.HTTP_204_NO_CONTENT)
async def decline_invitation(
    invitation_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await _respond(db, auth, invitation_id, accept=False)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
