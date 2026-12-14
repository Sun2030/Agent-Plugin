"""Independent LangChain worker for the loopback test. No plugin host or AgentScope import."""

import os
import socket
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from review import open_review


@asynccontextmanager
async def lifespan(app):
    async with open_review() as handler:
        app.state.handler = handler
        yield


app = FastAPI(lifespan=lifespan)


@app.post("/review")
async def review(request: dict):
    return await app.state.handler(request["payload"], subject=request["subject"])


@app.get("/ready")
async def ready():
    return {"pid": os.getpid()}


if __name__ == "__main__":
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        print(sock.getsockname()[1], flush=True)
        uvicorn.run(app, fd=sock.fileno(), access_log=False, log_level="error")
