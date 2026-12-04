import shutil
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlmodel import Session

from app.config import get_settings as get_app_settings
from app.db import get_session
from app.mcp_tools import McpListError
from app.models import (
    MCP_AGENTS,
    AgentKind,
    HubSettings,
    HubSettingsRead,
    McpToolList,
    default_access_level,
    load_hub_settings,
    load_mcp_tools,
    save_hub_settings,
)
from app.orchestrator import AgentUnavailable, Orchestrator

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


@router.post("/mcp-tools/{agent}/refresh", response_model=McpToolList)
async def refresh_mcp_tools(agent: AgentKind, request: Request) -> McpToolList:
    """Ask Claude or Codex for its MCP servers and tools with no model turn (a short-lived CLI process), store the list
    for Settings' allow list and return it. On a failure the previous list stays."""
    if agent not in MCP_AGENTS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"The {agent} agent has no MCP servers")
    orchestrator: Orchestrator = request.app.state.orchestrator
    # An empty folder of its own, outside any repository, so no project's CLAUDE.md or MCP config is loaded.
    cwd = Path(tempfile.mkdtemp(prefix="hub-mcp-tools-"))
    try:
        return await orchestrator.refresh_mcp_tools(agent, cwd, get_app_settings().mcp_refresh_timeout)
    except AgentUnavailable as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    except McpListError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def _read(db: Session) -> HubSettingsRead:
    return HubSettingsRead(
        **load_hub_settings(db).model_dump(),
        resolved_access_level=default_access_level(db),
        mcp_tools=load_mcp_tools(db),
    )
