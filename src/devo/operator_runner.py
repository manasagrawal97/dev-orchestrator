"""Serve the existing React application and run a single local operator supervisor."""
import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
import json
import os
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from .api import create_app
from . import codex_pilot as pilot
from . import mvp_batch as mvp
from .operator_console import OperatorConsole, router
from .task_ledger import TaskLedger


@contextmanager
def local_lock(path: Path):
    with path.open("a+b") as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b"1")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("A local runner already owns this ledger") from exc
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def application(ledger: TaskLedger, *, assets: Path | None = None,
                binding: pilot.PilotBinding | None = None, enable_pilot: bool = False,
                test_hosts: tuple[str, ...] = ()):
    if enable_pilot and (binding is None or binding.containment is None):
        raise ValueError("Live execution requires an explicit, exact containment binding")
    if assets is not None and not (assets / "index.html").is_file():
        raise ValueError("Build the existing UI first with npm ci and npm run build in ui")
    console = OperatorConsole(ledger)

    @asynccontextmanager
    async def lifespan(_):
        with local_lock(ledger.database.with_suffix(".runner.lock")):
            worker, task = None, None
            try:
                if binding:
                    worker = await pilot.PilotWorker.connect(binding, ledger)
                    console.native = worker
                    if enable_pilot:
                        scope = worker.mvp_scope()
                        if scope is not None and not worker.mvp_approved(scope):
                            raise ValueError("Owner approval must match the exact prepared native batch")
                        if worker._release:
                            exact = worker.release_scope()
                            if not exact or not worker.release_approved(exact):
                                raise ValueError("Owner approval must match the exact enrolled native batch")
                        blockers = set((await worker.readiness()).execution_blockers)
                        if blockers != {pilot.ExecutionBlocker.MILESTONE_LOCK}:
                            raise ValueError("Live execution requires matching runtime, rule, repository, and containment evidence")
                        pilot.REAL_PILOT_EXECUTION_ENABLED = True
                task = asyncio.create_task(console.loop())
                yield
            finally:
                pilot.REAL_PILOT_EXECUTION_ENABLED = False
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                await (worker or console.fixture).close()

    app = create_app(ledger.managed.worktrees.root, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", *test_hosts])
    app.include_router(router(console))
    app.state.operator = console

    @app.middleware("http")
    async def protect_operator_interface(request: Request, call_next):
        if request.url.path.startswith("/api/automation/"):
            origin = request.headers.get("origin")
            if origin is not None and origin != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "Operator requests require the local console origin"}, status_code=403)
        elif request.method not in {"GET", "HEAD", "OPTIONS"}:
            return JSONResponse({"detail": "This runner only accepts scoped operator writes"}, status_code=403)
        return await call_next(request)
    if assets is not None:
        app.mount("/assets", StaticFiles(directory=assets / "assets"), name="operator-assets")

        @app.get("/", include_in_schema=False)
        def index():
            return RedirectResponse("/console")

        @app.get("/console", include_in_schema=False)
        def dashboard():
            return FileResponse(assets / "index.html")
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Dedicated local console data directory")
    parser.add_argument("--assets", type=Path, default=Path("ui/dist"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--pilot-settings", type=Path, help="Owner-side settings for an existing enrolled pilot ledger")
    parser.add_argument("--enable-pilot", action="store_true", help="Open only the verified and owner-approved native enrollment")
    args = parser.parse_args()
    data = args.data.resolve()
    data.mkdir(parents=True, exist_ok=True)
    if args.pilot_settings:
        raw = json.loads(args.pilot_settings.read_text(encoding="utf-8"))
        evidence = raw.get("containment")
        if evidence is not None:
            evidence["results"] = frozenset(evidence["results"])
            if "review_results" in evidence:
                evidence["review_results"] = frozenset(evidence["review_results"])
            evidence = pilot.ContainmentEvidence(**evidence)
        binding = pilot.PilotBinding(Path(raw["executable"]), Path(raw["profile_home"]),
                                     raw["repository_token"], raw["account_scope"], evidence,
                                     raw.get("project_id", pilot.PILOT_PROJECT), raw.get("approved_scope"))
        # The existing ledger and its canonical fixture root must travel together.
        if (data / "pilot.sqlite3").is_file():
            ledger = TaskLedger(data / "pilot.sqlite3", fixture_root=data)
        elif (data / "operator.sqlite3").is_file() and (data / "fixtures").is_dir():
            ledger = TaskLedger(data / "operator.sqlite3", fixture_root=data / "fixtures")
        else:
            parser.error("Native settings require the exact existing enrolled ledger and managed workspace root")
    else:
        binding = None
        fixtures = data / "fixtures"
        fixtures.mkdir(exist_ok=True)
        ledger = TaskLedger(data / "operator.sqlite3", fixture_root=fixtures)
    app = application(ledger, assets=args.assets.resolve(), binding=binding, enable_pilot=args.enable_pilot)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
