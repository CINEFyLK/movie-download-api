import os

import uvicorn

from moviebox.app import app
from moviebox.config import BIND_HOST, PORT


if __name__ == "__main__":
    reload_flag = os.environ.get("RELOAD", "0") == "1"
    uvicorn.run("main:app", host=BIND_HOST, port=PORT, reload=reload_flag)
