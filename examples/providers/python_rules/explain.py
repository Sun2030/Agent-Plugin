from contextlib import asynccontextmanager


@asynccontextmanager
async def open_explain():
    async def explain(payload, *, subject):
        return {"status": "PENDING_REVIEWER_APPROVAL"}

    yield explain
