"""A plain Python implementation of the same contract as the LangChain agent."""

from contextlib import asynccontextmanager


@asynccontextmanager
async def open_review():
    async def review(payload, *, subject):
        delta = payload["target"] - payload["fixed"]
        return {
            "delta": delta,
            "eligible": 0 < delta <= payload["pool"] and 1 <= payload["days"] <= 90,
            "requires_reviewer": True,
        }

    yield review
