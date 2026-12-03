from typing import Annotated

from fastapi import APIRouter, Depends
from sqlmodel import Session

from app.db import get_session
from app.models import HubSettings, HubSettingsRead, default_access_level, load_hub_settings, save_hub_settings

router = APIRouter(prefix="/settings", tags=["settings"])

DbSession = Annotated[Session, Depends(get_session)]


@router.get("", response_model=HubSettingsRead)
def get_settings(db: DbSession) -> HubSettingsRead:
    """The default handoff chain and limit policy (for sessions that don't set their own), and UI preferences."""
    return _read(db)


@router.put("", response_model=HubSettingsRead)
def put_settings(body: HubSettings, db: DbSession) -> HubSettingsRead:
    save_hub_settings(db, body)
    return _read(db)


def _read(db: Session) -> HubSettingsRead:
    return HubSettingsRead(**load_hub_settings(db).model_dump(), resolved_access_level=default_access_level(db))
