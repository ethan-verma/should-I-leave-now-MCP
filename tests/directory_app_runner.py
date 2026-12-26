"""Runs the Directory App for test_directory_app.py: real server, fake sign-in and fake Google."""

import os

import jwt
import uvicorn

from leavenow import server
from leavenow.auth import User

from .test_tools import NOW, TRANSIT_ROUTE, FakeGoogle, make, tools

USERS = {
    "good-token": User("user_1", "someone@example.com"),
    "tester-token": User("user_2", "tester@example.com"),
}


async def verify(token):
    if token not in USERS:
        raise jwt.InvalidTokenError("bad")
    return USERS[token]


tools.now_utc = lambda: NOW
server._client = make(FakeGoogle(routes={"TRANSIT": TRANSIT_ROUTE}))
server.AUTH.verify = verify

if __name__ == "__main__":
    uvicorn.run(server.build_app("127.0.0.1"), host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
