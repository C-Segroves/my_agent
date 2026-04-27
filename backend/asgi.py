"""ASGI entrypoint for uvicorn (wraps the Flask WSGI app). Run from the backend/ directory."""
from asgiref.wsgi import WsgiToAsgi

from app import app as flask_app
from app import init_db

init_db()
application = WsgiToAsgi(flask_app)
