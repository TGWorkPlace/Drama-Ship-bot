from aiohttp import web
from .route import routes
from webapp.api import routes as webapp_routes
import logging

logging.basicConfig(level=logging.INFO)

async def web_server():
    web_app = web.Application(client_max_size=30000000)
    web_app.add_routes(routes)
    web_app.add_routes(webapp_routes)
    return web_app
