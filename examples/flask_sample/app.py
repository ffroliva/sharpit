"""Stub Flask example app for red-first test verification."""

from __future__ import annotations

from flask import Flask, Response, jsonify


def init_db(_app: Flask) -> None:
    """No-op stub so the test gate fails on its SQL assertion rather than ImportError."""


def create_app() -> Flask:
    """Return a minimal Flask app without SQLAlchemy queries so the gate assertion fails first."""
    app = Flask(__name__)

    @app.get("/owners")
    def owners() -> Response:
        return jsonify([])

    @app.get("/owners/n-plus-one")
    def owners_n_plus_one() -> Response:
        return jsonify([])

    return app
