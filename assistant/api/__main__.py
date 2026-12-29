"""personal-api          serve on the socket systemd passes as fd 3
personal-api openapi  print the API description (docs/openapi.json)"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

import uvicorn

from .. import db
from .app import create_app
from .core import Settings, load_clients


def main() -> None:
    if sys.argv[1:] == ["openapi"]:
        app = create_app(Settings(Path(), Path(), None, None, ()))
        print(json.dumps(app.openapi(), indent=2, ensure_ascii=False))
        return
    ics, mail = os.environ.get("PERSONAL_API_WORK_ICS"), os.environ.get("PERSONAL_MAIL_DIR")
    settings = Settings(
        db_path=Path(os.environ["ASSISTANT_DB"]),
        files_dir=Path(os.environ["ASSISTANT_FILES"]),
        work_ics=Path(ics) if ics else None,
        mail_dir=Path(mail) if mail else None,
        clients=load_clients(Path(os.environ["PERSONAL_API_CLIENTS"])),
    )
    db.connect(settings.db_path, "api").close()  # create or migrate once
    config = uvicorn.Config(create_app(settings), access_log=False, log_level="warning", lifespan="off")
    uvicorn.Server(config).run(sockets=[socket.socket(fileno=3)])


if __name__ == "__main__":
    main()
