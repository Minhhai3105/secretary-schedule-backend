from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.auth import AuthContext, get_current_auth_context, get_current_user
from app.core.rate_limit import limit_by_user
from app.core.security import hash_password, verify_password
from app.db.session import get_db
from app.models.auth_session import AuthSession
from app.models.password_reset import PasswordReset
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.schemas.auth import ChangePasswordRequest, UpdateProfileRequest, UserResponse

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.get("/me", response_model=UserResponse)
def me(user: User = Depends(get_current_user)) -> User:
    return user


@router.patch("/me", response_model=UserResponse)
def update_profile(
    payload: UpdateProfileRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    db_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if db_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    db_user.name = payload.name
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(db_user)
    return db_user


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(limit_by_user("auth_change_password", "RATE_LIMIT_AUTH_PER_MINUTE", 20))
    ],
)
def change_password(
    payload: ChangePasswordRequest,
    auth: AuthContext = Depends(get_current_auth_context),
    db: Session = Depends(get_db),
) -> None:
    db_user = db.scalar(select(User).where(User.id == auth.user.id).with_for_update())
    if db_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not verify_password(payload.current_password, db_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )
    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="New password must be different from current password",
        )

    now = datetime.now(timezone.utc)
    db_user.password_hash = hash_password(payload.new_password)
    db.execute(
        update(PasswordReset)
        .where(
            PasswordReset.user_id == db_user.id,
            PasswordReset.used_at_utc.is_(None),
        )
        .values(used_at_utc=now)
    )
    other_session_ids = select(AuthSession.id).where(
        AuthSession.user_id == db_user.id,
        AuthSession.id != auth.session.id,
    )
    db.execute(
        update(AuthSession)
        .where(
            AuthSession.user_id == db_user.id,
            AuthSession.id != auth.session.id,
            AuthSession.revoked_at_utc.is_(None),
        )
        .values(revoked_at_utc=now)
    )
    db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.session_id.in_(other_session_ids),
            RefreshToken.revoked_at_utc.is_(None),
        )
        .values(revoked_at_utc=now)
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
