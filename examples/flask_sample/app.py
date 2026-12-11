"""A small Flask + Flask-SQLAlchemy app demonstrating sharpit's pytest test gates.

Run it from the repository root: ``uv run flask --app examples.flask_sample.app:create_app run`` or gate it
with ``pytest --sharpit``. Nothing here touches the network at import or in ``create_app()``.
"""

from __future__ import annotations

import threading

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import ForeignKey, String, func, select
from sqlalchemy.orm import Mapped, mapped_column, relationship, selectinload
from sqlalchemy.pool import StaticPool

from flask import Flask, Response, jsonify

db = SQLAlchemy()


class Owner(db.Model):
    __tablename__ = "owners"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    pets: Mapped[list[Pet]] = relationship(lazy="select", back_populates="owner")


class Pet(db.Model):
    __tablename__ = "pets"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    name: Mapped[str] = mapped_column(String(100))
    species: Mapped[str] = mapped_column(String(50))
    owner: Mapped[Owner] = relationship(back_populates="pets")


_SEED_OWNERS: tuple[tuple[str, str, str], ...] = (
    ("Alice", "Fido", "dog"),
    ("Bob", "Whiskers", "cat"),
    ("Charlie", "Goldie", "fish"),
    ("Dana", "Polly", "parrot"),
    ("Evan", "Rex", "dog"),
    ("Frank", "Milo", "cat"),
)


def init_db(app: Flask) -> None:
    """Create tables and seed sample rows if the database is empty."""
    with app.app_context():
        db.create_all()
        if db.session.scalar(select(func.count(Owner.id))) == 0:
            db.session.add_all(
                Owner(name=owner_name, pets=[Pet(name=pet_name, species=species)])
                for owner_name, pet_name, species in _SEED_OWNERS
            )
            db.session.commit()
    app.config["FLASK_SAMPLE_SEEDED"] = True


def create_app(database_url: str = "sqlite://") -> Flask:
    """Create the Flask sample app with a fixed route and a planted N+1 route."""
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["FLASK_SAMPLE_SEEDED"] = False
    if database_url in ("sqlite://", "sqlite:///:memory:"):
        # Keep the in-memory SQLite database visible across Werkzeug's request threads during `flask run`.
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "connect_args": {"check_same_thread": False},
            "poolclass": StaticPool,
        }
    db.init_app(app)
    seed_lock = threading.Lock()

    @app.before_request
    def _ensure_seeded() -> None:
        with seed_lock:  # `flask run` is threaded: two first requests must not both seed
            if not app.config["FLASK_SAMPLE_SEEDED"]:
                init_db(app)

    @app.get("/owners")
    def owners() -> Response:
        query = select(Owner).options(selectinload(Owner.pets)).order_by(Owner.id)
        rows = db.session.scalars(query).all()
        return jsonify([{"id": o.id, "name": o.name, "pets": [p.name for p in o.pets]} for o in rows])

    @app.get("/owners/n-plus-one")
    def owners_n_plus_one() -> Response:
        rows = db.session.scalars(select(Owner).order_by(Owner.id)).all()
        return jsonify([{"id": o.id, "name": o.name, "pets": [p.name for p in o.pets]} for o in rows])

    return app
