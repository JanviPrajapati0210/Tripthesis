"""SQLAlchemy database configuration and Trip persistence model."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import uuid

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, String, create_engine, event, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(80), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                  default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                  default=lambda: datetime.now(timezone.utc),
                                                  onupdate=lambda: datetime.now(timezone.utc))
    trips: Mapped[list["Trip"]] = relationship(back_populates="user")


class Trip(Base):
    __tablename__ = "trips"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    request_key: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    # Nullable only for pre-Phase-8 legacy rows. Application writes require an owner.
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    user: Mapped[User | None] = relationship(back_populates="trips")
    destination: Mapped[str] = mapped_column(String(100), nullable=False)
    origin: Mapped[str] = mapped_column(String(100), nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)
    num_travelers: Mapped[int] = mapped_column(Integer, nullable=False)
    budget_level: Mapped[str] = mapped_column(String(32), nullable=False)
    travel_style: Mapped[str] = mapped_column(String(32), nullable=False)
    results: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                  default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                  default=lambda: datetime.now(timezone.utc),
                                                  onupdate=lambda: datetime.now(timezone.utc))


def default_database_url():
    configured = os.getenv("DATABASE_URL")
    if configured:
        if configured.startswith("postgres://"):
            return "postgresql+psycopg://" + configured[len("postgres://"):]
        if configured.startswith("postgresql://"):
            return "postgresql+psycopg://" + configured[len("postgresql://"):]
        return configured
    instance_dir = Path(__file__).resolve().parents[1] / "instance"
    instance_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{(instance_dir / 'tripthesis.sqlite3').as_posix()}"


class TripDatabase:
    """Small session factory; each repository operation owns its DB session."""

    def __init__(self, url=None):
        self._lock = threading.RLock()
        self._initialized = False
        self.configure(url or default_database_url())

    def configure(self, url):
        with self._lock:
            if getattr(self, "engine", None) is not None:
                self.engine.dispose()
            options = {"pool_pre_ping": True}
            if url.startswith("sqlite:"):
                options["connect_args"] = {"check_same_thread": False, "timeout": 10}
            else:
                # Keep the connection ceiling small for single-instance web
                # deployments. SQLAlchemy sessions are still per operation.
                options.update(pool_size=3, max_overflow=2, pool_timeout=10, pool_recycle=300)
            self.engine = create_engine(url, **options)
            if url.startswith("sqlite:"):
                event.listen(self.engine, "connect", self._enable_sqlite_foreign_keys)
            self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
            self.url = url
            self._initialized = False

    @staticmethod
    def _enable_sqlite_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    def initialize(self):
        with self._lock:
            if not self._initialized:
                tables = set(inspect(self.engine).get_table_names())
                if "trips" in tables and "user_id" not in {
                    column["name"] for column in inspect(self.engine).get_columns("trips")
                }:
                    raise RuntimeError(
                        "The trips table needs the ownership migration. Run 'alembic upgrade head' "
                        "before starting the application; existing trips will remain unowned."
                    )
                Base.metadata.create_all(self.engine)
                self._initialized = True

    def check_connection(self):
        """Return whether the configured database can execute a trivial query."""
        with self.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True

    def create_user(self, email, display_name, password_hash):
        self.initialize()
        with self.session_factory.begin() as db_session:
            user = User(email=email, display_name=display_name, password_hash=password_hash)
            db_session.add(user)
            db_session.flush()
            return self._serialize_user(user)

    def get_user_by_email_for_login(self, email):
        self.initialize()
        with self.session_factory() as db_session:
            user = db_session.scalar(select(User).where(User.email == email))
            if not user:
                return None
            item = self._serialize_user(user)
            item["password_hash"] = user.password_hash
            return item

    def get_user(self, user_id):
        self.initialize()
        with self.session_factory() as db_session:
            user = db_session.get(User, user_id)
            return self._serialize_user(user) if user else None

    def assign_legacy_trips(self, user_id):
        """Explicitly assign all unowned pre-auth trips to one chosen user."""
        self.initialize()
        with self.session_factory.begin() as db_session:
            user = db_session.get(User, user_id)
            if not user:
                raise ValueError("user not found")
            result = db_session.execute(update(Trip).where(Trip.user_id.is_(None)).values(user_id=user_id))
            return result.rowcount or 0

    @staticmethod
    def _scoped_request_key(user_id, request_key):
        if not request_key:
            return None
        return hashlib.sha256(f"{user_id}:{request_key}".encode("utf-8")).hexdigest()

    def create(self, user_id, user_input, results, request_key=None):
        self.initialize()
        if not user_id:
            raise ValueError("user ownership is required")
        scoped_request_key = self._scoped_request_key(user_id, request_key)
        safe_results = json.loads(json.dumps(results, allow_nan=False))
        meta = safe_results.get("meta", {}) if isinstance(safe_results, dict) else {}
        values = {
            "destination": str(user_input.get("destination") or meta.get("destination") or "Unknown")[:100],
            "origin": str(user_input.get("origin") or meta.get("origin") or "Unknown")[:100],
            "duration_days": int(user_input.get("duration_days") or meta.get("duration_days") or 1),
            "num_travelers": int(user_input.get("num_travelers") or meta.get("num_travelers") or 1),
            "budget_level": str(user_input.get("budget_level") or meta.get("budget_level") or "mid_range")[:32],
            "travel_style": str(user_input.get("travel_style") or meta.get("travel_style") or "solo")[:32],
            "results": safe_results,
            "request_key": scoped_request_key,
            "user_id": user_id,
        }
        try:
            with self.session_factory.begin() as db_session:
                if scoped_request_key:
                    existing = db_session.scalar(select(Trip).where(
                        Trip.request_key == scoped_request_key, Trip.user_id == user_id
                    ))
                    if existing:
                        return self._serialize(existing)
                trip = Trip(**values)
                db_session.add(trip)
                db_session.flush()
                serialized = self._serialize(trip)
            return serialized
        except IntegrityError:
            # A concurrent SSE reconnect can race on the idempotency key.
            if scoped_request_key:
                with self.session_factory() as db_session:
                    existing = db_session.scalar(select(Trip).where(
                        Trip.request_key == scoped_request_key, Trip.user_id == user_id
                    ))
                    if existing:
                        return self._serialize(existing)
            raise

    def get(self, trip_id, user_id):
        self.initialize()
        with self.session_factory() as db_session:
            trip = db_session.scalar(select(Trip).where(Trip.id == trip_id, Trip.user_id == user_id))
            return self._serialize(trip) if trip else None

    def get_by_request_key(self, request_key, user_id):
        if not request_key or not user_id:
            return None
        scoped_request_key = self._scoped_request_key(user_id, request_key)
        self.initialize()
        with self.session_factory() as db_session:
            trip = db_session.scalar(select(Trip).where(
                Trip.request_key == scoped_request_key, Trip.user_id == user_id
            ))
            return self._serialize(trip) if trip else None

    def list(self, user_id, limit=100):
        self.initialize()
        with self.session_factory() as db_session:
            trips = db_session.scalars(select(Trip).where(Trip.user_id == user_id)
                                       .order_by(Trip.created_at.desc()).limit(limit)).all()
            return [self._serialize(trip, include_results=False) for trip in trips]

    def update_results(self, trip_id, user_id, results):
        self.initialize()
        safe_results = json.loads(json.dumps(results, allow_nan=False))
        with self.session_factory.begin() as db_session:
            trip = db_session.scalar(select(Trip).where(Trip.id == trip_id, Trip.user_id == user_id))
            if not trip:
                return None
            meta = safe_results.get("meta", {})
            trip.results = safe_results
            trip.destination = str(meta.get("destination") or trip.destination)[:100]
            trip.origin = str(meta.get("origin") or trip.origin)[:100]
            trip.duration_days = int(meta.get("duration_days") or trip.duration_days)
            trip.num_travelers = int(meta.get("num_travelers") or trip.num_travelers)
            trip.budget_level = str(meta.get("budget_level") or trip.budget_level)[:32]
            trip.travel_style = str(meta.get("travel_style") or trip.travel_style)[:32]
            trip.updated_at = datetime.now(timezone.utc)
            db_session.flush()
            return self._serialize(trip)

    def delete(self, trip_id, user_id):
        self.initialize()
        with self.session_factory.begin() as db_session:
            trip = db_session.scalar(select(Trip).where(Trip.id == trip_id, Trip.user_id == user_id))
            if not trip:
                return False
            db_session.delete(trip)
            return True

    @staticmethod
    def _serialize_user(user):
        return {
            "id": user.id,
            "email": user.email,
            "display_name": user.display_name,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "updated_at": user.updated_at.isoformat() if user.updated_at else None,
        }

    @staticmethod
    def _serialize(trip, include_results=True):
        created = trip.created_at
        updated = trip.updated_at
        item = {
            "id": trip.id,
            "user_id": trip.user_id,
            "destination": trip.destination,
            "origin": trip.origin,
            "duration_days": trip.duration_days,
            "num_travelers": trip.num_travelers,
            "budget_level": trip.budget_level,
            "travel_style": trip.travel_style,
            "created_at": created.isoformat() if created else None,
            "updated_at": updated.isoformat() if updated else None,
        }
        if include_results:
            item["results"] = trip.results
        return item


database = TripDatabase()
