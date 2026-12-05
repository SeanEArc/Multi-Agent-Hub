import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from httpx2 import AsyncBaseTransport
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from app.api import (
    attachments as attachment_routes,
    folders,
    health,
    links,
    local,
    models,
    office as office_routes,
    outputs as output_routes,
    sessions,
    settings as hub_settings,
    skills as skill_routes,
    usage,
)
from app.api.attachments import FileOpener, default_open_file
from app.auth import HostOriginMiddleware, load_or_create_token, require_caller
from app.config import Settings, get_settings
from app.db import init_db, make_engine
from app.files.attachments import AttachmentStore
from app.files.documents import DocumentToolkit
from app.files.office import CHECK_TIMEOUT, OfficeDetector
from app.model_list import default_codex_home
from app.models import AgentSession
from app.orchestrator import AdapterFactory, Orchestrator, default_adapter_factory
from app.skills import SkillLibrary

log = logging.getLogger(__name__)


def create_app(
    engine: Engine | None = None,
    adapter_factory: AdapterFactory = default_adapter_factory,
    token: str | None = None,
    worktrees_dir: Path | None = None,
    chats_dir: Path | None = None,
    local_dir: Path | None = None,
    ollama_url: str | None = None,
    ollama_transport: AsyncBaseTransport | None = None,
    codex_home: Path | None = None,
    skills_dir: Path | None = None,
    claude_home: Path | None = None,
    discover_native: bool = True,
    attachments_dir: Path | None = None,
    open_file: FileOpener | None = None,
    office_command: list[str] | None = None,
    office_timeout: float = CHECK_TIMEOUT,
    tools_bin: Path | None = None,
) -> FastAPI:
    """Tests pass `token`, the folders and a fake Ollama transport; otherwise they come from the settings.

    `office_command` replaces the Office check's PowerShell script (tests pass a fake, so the suite never starts
    Word); `office_timeout` is the check's time limit. `tools_bin` is where hub-doc's launcher is copied for agents'
    PATH (tests pass a temp folder, never the real app-data one)."""
    settings = get_settings()
    engine = engine or make_engine(settings.database_url)
    # The skill library; tests pass their own folders so the user's real skills are never touched.
    codex_home = codex_home or default_codex_home()
    skills = SkillLibrary(skills_dir or settings.skills_dir, claude_home=claude_home, codex_home=codex_home)
    attachments = AttachmentStore(attachments_dir or settings.attachments_dir)
    # Microsoft Office (Word page images and Compare) and the hub-doc toolkit agents get on their PATH.
    office = OfficeDetector(office_command, office_timeout, enabled=office_command is not None or settings.office_check)
    toolkit = DocumentToolkit(tools_bin or settings.tools_bin, office=office)
    orchestrator = Orchestrator(
        engine,
        adapter_factory,
        simulate_limit=set(settings.simulate_limit),
        skills=skills,
        attachments=attachments,
        documents=toolkit,
    )

    lifespan = _lifespan(settings, token, engine, orchestrator, attachments, toolkit, office)
    app = FastAPI(title="Multi-Agent Hub", version="0.1.0", lifespan=lifespan)
    app.state.engine = engine
    app.state.orchestrator = orchestrator
    app.state.worktrees_dir = worktrees_dir or settings.worktrees_dir
    app.state.chats_dir = chats_dir or settings.chats_dir
    app.state.local_dir = local_dir or settings.local_dir
    app.state.ollama_url = ollama_url
    app.state.ollama_transport = ollama_transport
    # Where Codex keeps the account's model list (models_cache.json); never its auth.json.
    app.state.codex_home = codex_home
    app.state.skills = skills
    # False in tests: the `/` menu doesn't start the real Claude or Codex CLI to learn their skills.
    app.state.discover_native = discover_native
    # Opens an attachment with its own app on this PC; tests pass a recorder so nothing opens.
    app.state.open_file = open_file or default_open_file
    app.state.office = office
    app.state.documents = toolkit

    _add_middleware(app, settings)
    _add_routes(app)
    return app


def _lifespan(
    settings: Settings,
    token: str | None,
    engine: Engine,
    orchestrator: Orchestrator,
    attachments: AttachmentStore,
    toolkit: DocumentToolkit,
    office: OfficeDetector,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """What the app does when it starts and stops."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.token = (
            token
            or (settings.token.get_secret_value() if settings.token else None)
            or load_or_create_token(settings.token_file)
        )
        init_db(engine)
        orchestrator.recover_interrupted()
        # Uploads a message never used (the window closed between upload and send, or a crash), and empty folders of
        # deleted sessions. A cleanup must never stop the backend from starting.
        try:
            with Session(engine) as db:
                known = set(db.exec(select(AgentSession.id)).all())
            await asyncio.to_thread(attachments.sweep_unsent, known_sessions=known)
        except Exception:
            log.exception("Cleaning up old attachments failed; starting anyway")
        try:
            await asyncio.to_thread(toolkit.install)
        except Exception:
            log.exception("Setting up hub-doc for agents failed; starting anyway")
        # In the background: the first Word start can take a while, and the backend answers meanwhile.
        office.start()
        yield
        await office.shutdown()
        await orchestrator.shutdown()
        engine.dispose()

    return lifespan


def _add_middleware(app: FastAPI, settings: Settings) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Added last, so it runs first: bad Host/Origin is rejected before anything else.
    app.add_middleware(HostOriginMiddleware, allowed_origins=settings.cors_origins)


def _add_routes(app: FastAPI) -> None:
    """Every API router, under /api and behind the bearer token."""
    authenticated = [Depends(require_caller)]
    app.include_router(health.router, prefix="/api", dependencies=authenticated)
    app.include_router(sessions.router, prefix="/api", dependencies=authenticated)
    app.include_router(folders.router, prefix="/api", dependencies=authenticated)
    app.include_router(hub_settings.router, prefix="/api", dependencies=authenticated)
    app.include_router(usage.router, prefix="/api", dependencies=authenticated)
    app.include_router(local.router, prefix="/api", dependencies=authenticated)
    app.include_router(models.router, prefix="/api", dependencies=authenticated)
    app.include_router(skill_routes.router, prefix="/api", dependencies=authenticated)
    app.include_router(attachment_routes.router, prefix="/api", dependencies=authenticated)
    app.include_router(output_routes.router, prefix="/api", dependencies=authenticated)
    app.include_router(office_routes.router, prefix="/api", dependencies=authenticated)
    app.include_router(links.router, prefix="/api", dependencies=authenticated)


app = create_app()


if __name__ == "__main__":
    from app.server import run

    run()
