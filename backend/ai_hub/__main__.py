import logging
import os

from aiohttp import web

from .app import make_app
from .config import Config


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Config.from_env()
    app = make_app(config)
    web.run_app(app, host="127.0.0.1", port=config.port, access_log=None, shutdown_timeout=2)


if __name__ == "__main__":
    main()
