"""Gunicorn entry point for Azure App Service."""
from .main import create_app

app = create_app()
