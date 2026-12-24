import logging
import sys

import uvicorn
from pydantic import ValidationError

from .app import create_app
from .config import Settings


def main() -> None:
    try:
        settings = Settings()
    except ValidationError as error:
        for problem in error.errors():
            name = "PLACEHOLDER_NAME_" + "_".join(str(part) for part in problem["loc"]).upper()
            print(f"Wrong setting {name}: {problem['msg']}", file=sys.stderr)
        sys.exit(1)

    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # These log full URLs, and Subsonic URLs contain login details.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=settings.port,
        access_log=False,
        log_config=None,
        server_header=False,
        date_header=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
