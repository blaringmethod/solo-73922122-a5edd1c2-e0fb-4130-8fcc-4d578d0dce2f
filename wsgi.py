"""gunicorn / flask 入口：python -m flask --app wsgi run 或 gunicorn wsgi:app"""
from app import create_app

app = create_app()
