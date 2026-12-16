import asyncio
import logging
import subprocess
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from . import providers, sandbox
from .config import Create, Post, Submit
from .problem import Scheduling
from .publish import publish
from .store import Row, Store, event, rows
from .tools import Turn


class Runtime:
    def __init__(self, store: Store):
        self.store = store
        self.can_run = not store.demo and sandbox.available()
        self.tasks: dict[int, asyncio.Task[None]] = {}

    async def work(self, agent: Row) -> None:
        store = self.store
        actor, lease = agent["id"], agent["lease"]
        error = ""
        turn = None
        try:
            context = store.context(actor)
            if store.demo:
                store.record(
                    actor,
                    lease,
                    f"Read champion at {context['score']} points and {len(context['experiments'])} recent trials",
                )
                await asyncio.sleep(2 + lease % 5)
                problem = store.problem
                assert isinstance(problem, Scheduling)
                if lease % 5 == 1 or actor == "supervisor":
                    store.act(
                        actor,
                        Post(
                            text=f"Best load is {1000 - context['score']}. Testing a different job order next."
                        ),
                        lease,
                    )
                else:
                    hypothesis, candidate = problem.simulate(
                        lease, context["candidate"]
                    )
                    store.act(
                        actor,
                        Submit(
                            kind="submit", hypothesis=hypothesis, candidate=candidate
                        ),
                        lease,
                    )
            else:
                turn = Turn(store, agent, self.can_run)
                context["notifications"] = turn.inbox()
                model = store.config.models[agent["model"]]
                text = providers.prompt(
                    store.config, agent, store.problem.instruction, context
                )
                store.record(
                    actor, lease, f"Requested {model.harness} action using {model.id}"
                )
                action = await providers.invoke(
                    model,
                    text,
                    store.config.limits.timeout_seconds,
                    supervisor=actor == "supervisor",
                    turn=turn,
                )
                store.act(
                    actor, action.team if isinstance(action, Create) else action, lease
                )
        except Exception as exc:
            # Do not publish validation inputs, CLI stderr or authentication diagnostics.
            error = f"{type(exc).__name__} · turn failed"
            logging.warning("%s: %s", actor, error)
        finally:
            store.finish(actor, lease, error, turn.seen if turn else agent["seen"])

    async def dispatch(self) -> None:
        blocked = False
        while True:
            with self.store.transaction(False) as db:
                valid = {
                    a["lease"]
                    for a in rows(
                        db, "SELECT lease FROM agents WHERE lease IS NOT NULL"
                    )
                }
            for lease, task in list(self.tasks.items()):
                if task.done():
                    task.result()
                    del self.tasks[lease]
                elif lease not in valid:
                    task.cancel()
            try:
                await asyncio.to_thread(publish, self.store)
                blocked = False
            except (subprocess.SubprocessError, OSError):
                if not blocked:
                    with self.store.transaction() as db:
                        event(
                            db,
                            "system",
                            "error",
                            "Git publication pending. Check the solution ref and Git installation.",
                        )
                blocked = True
            while (
                not blocked
                and len(self.tasks) < self.store.config.limits.parallel
                and (agent := self.store.claim())
            ):
                self.tasks[agent["lease"]] = asyncio.create_task(self.work(agent))
            await asyncio.sleep(1 if blocked else 0.4)

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        dispatch = asyncio.create_task(self.dispatch())
        try:
            yield
        finally:
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)
            for task in self.tasks.values():
                task.cancel()
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
