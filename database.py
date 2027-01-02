
import os
import re
import shutil
import sqlite3 as _sqlite3
from pathlib import Path

try:
    import psycopg
    from psycopg import errors as _pg_errors
except ImportError:  # SQLite remains usable without the production driver.
    psycopg = None
    _pg_errors = None

# The database lives outside the project folder so updating the code
# never overwrites real guest, payment and ticket data.
DB_FOLDER = Path(
    os.getenv("DATA_DIR", str(Path.home() / "partypass-data"))
).expanduser()
DB_FOLDER.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.getenv("ELITEAURA_DB_PATH", str(DB_FOLDER / "partypass.db")))

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
IS_POSTGRES = bool(DATABASE_URL)
IS_PRODUCTION = os.getenv("APP_ENV", "").strip().lower() == "production"

# Keep legacy exception handlers working for both supported drivers.
class sqlite3:
    # These are aliases selected for the configured backend. SQLite and
    # PostgreSQL are never mixed in one application process.
    Error = psycopg.Error if IS_POSTGRES and psycopg else _sqlite3.Error
    IntegrityError = (
        _pg_errors.IntegrityError
        if IS_POSTGRES and _pg_errors
        else _sqlite3.IntegrityError
    )
    Row = _sqlite3.Row


class HybridRow:
    """A result row that supports both row['column'] and row[0]."""
    __slots__ = ("_names", "_values", "_map")

    def __init__(self, names, values):
        self._names = tuple(names)
        self._values = tuple(values)
        self._map = dict(zip(self._names, self._values))

    def __getitem__(self, key):
        return self._values[key] if isinstance(key, int) else self._map[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._names


def _postgres_sql(sql, params):
    sql = sql.strip()
    sql = re.sub(r"/\*\s*LOCK_ROW\s*\*/", "FOR UPDATE", sql, flags=re.I)
    if re.match(r"^BEGIN\s+IMMEDIATE\s*;?$", sql, re.I):
        sql = "BEGIN"
    ignore = bool(re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", sql, re.I))
    if ignore:
        sql = re.sub(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", sql, count=1, flags=re.I)
        sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    # SQLite's datetime('now', modifier) is expressed using PostgreSQL intervals.
    sql = re.sub(r"datetime\(\s*'now'\s*,\s*'([^']+)'\s*\)",
                 lambda m: "(CURRENT_TIMESTAMP + INTERVAL '" + m.group(1) + "')", sql, flags=re.I)
    sql = re.sub(r"datetime\(\s*'now'\s*,\s*\?\s*\)",
                 "(CURRENT_TIMESTAMP + %s::interval)", sql, flags=re.I)
    sql = re.sub(r"datetime\(\s*'now'\s*\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
    sql = sql.replace("?", "%s")
    has_returning = bool(re.search(r"\bRETURNING\b", sql, re.I))
    if not has_returning:
        match = re.match(r"INSERT\s+INTO\s+([a-z_]+)\b", sql, re.I)
        id_tables = {
            "users", "staff", "staff_sessions", "event", "payments",
            "registrations", "tickets", "check_ins", "notifications",
            "announcements", "ticket_scans", "activity_logs",
            "cancellation_requests", "refunds", "password_resets",
            "recovery_attempts", "refund_requests", "payment_disputes",
            "gallery_photos", "testimonials",
        }
        if match and match.group(1).lower() in id_tables:
            sql = sql.rstrip().rstrip(";") + " RETURNING id"
            has_returning = True
    return sql, has_returning


class _PostgresCursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self._prefetched = None
        self.lastrowid = None

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def execute(self, sql, params=()):
        adapted, returning = _postgres_sql(sql, params)
        self._cursor.execute(adapted, params or ())
        self.lastrowid = None
        self._prefetched = None
        if returning:
            row = self._cursor.fetchone()
            if row is not None:
                names = [column.name for column in self._cursor.description]
                self._prefetched = HybridRow(names, row)
                self.lastrowid = self._prefetched["id"]
        return self

    def _row(self, row):
        if row is None:
            return None
        names = [column.name for column in self._cursor.description]
        return HybridRow(names, row)

    def fetchone(self):
        if self._prefetched is not None:
            row, self._prefetched = self._prefetched, None
            return row
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        rows = []
        if self._prefetched is not None:
            rows.append(self._prefetched)
            self._prefetched = None
        rows.extend(self._row(row) for row in self._cursor.fetchall())
        return rows

    def __iter__(self):
        return iter(self.fetchall())


class _PostgresConnection:
    def __init__(self, connection):
        self._connection = connection

    def execute(self, sql, params=()):
        return _PostgresCursor(self._connection.cursor()).execute(sql, params)

    def commit(self):
        return self._connection.commit()

    def rollback(self):
        return self._connection.rollback()

    def close(self):
        return self._connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._connection.__exit__(exc_type, exc, tb)

# One-time carry-over of data from the earlier development database name.
_OLD_DB_PATH = DB_FOLDER / "partypass-admin-demo.db"

if (
    not IS_POSTGRES
    and not os.getenv("ELITEAURA_DB_PATH")
    and not DB_PATH.exists()
    and _OLD_DB_PATH.exists()
):
    shutil.copy2(_OLD_DB_PATH, DB_PATH)


def get_connection():
    if IS_PRODUCTION and not IS_POSTGRES:
        raise RuntimeError("DATABASE_URL must be configured in production.")
    if IS_POSTGRES:
        if psycopg is None:
            raise RuntimeError("PostgreSQL mode requires the psycopg 3 driver.")
        try:
            return _PostgresConnection(psycopg.connect(DATABASE_URL))
        except Exception:
            # Driver messages may include the full connection string.
            raise RuntimeError("Could not connect to the configured database.") from None
    connection = _sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def list_tables(connection):
    if IS_POSTGRES:
        return [row["name"] for row in connection.execute(
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        ).fetchall()]
    return [row["name"] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()]


def table_columns(connection, table):
    if IS_POSTGRES:
        return [row["name"] for row in connection.execute(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ? "
            "ORDER BY ordinal_position", (table,)
        ).fetchall()]
    return [row["name"] for row in connection.execute(
        f'PRAGMA table_info("{table}")'
    ).fetchall()]


def _initialize_sqlite_database():
    connection = get_connection()

    try:
        connection.executescript("""

        -- GUEST ACCOUNTS
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            phone TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            profile_photo TEXT
        );

        -- STAFF ROLES
        CREATE TABLE IF NOT EXISTS roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role_name TEXT NOT NULL UNIQUE
        );

        -- STAFF ACCOUNTS
        CREATE TABLE IF NOT EXISTS staff (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- STAFF ROLE ASSIGNMENTS
        CREATE TABLE IF NOT EXISTS staff_roles (
            staff_id INTEGER NOT NULL,
            role_id INTEGER NOT NULL,
            PRIMARY KEY (staff_id, role_id),
            FOREIGN KEY (staff_id) REFERENCES staff(id),
            FOREIGN KEY (role_id) REFERENCES roles(id)
        );

        -- STAFF SESSIONS
        CREATE TABLE IF NOT EXISTS staff_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER NOT NULL,
            session_token TEXT NOT NULL UNIQUE,
            login_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            logout_at TIMESTAMP,
            active INTEGER DEFAULT 1,
            FOREIGN KEY (staff_id) REFERENCES staff(id)
        );

        -- EVENT DETAILS
        CREATE TABLE IF NOT EXISTS event (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_name TEXT NOT NULL,
            description TEXT,
            venue TEXT,
            event_date TEXT,
            start_time TEXT,
            end_time TEXT,
            ticket_price REAL NOT NULL,
            capacity INTEGER NOT NULL,
            registration_open INTEGER DEFAULT 1,
            poster_image TEXT,
            archived_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- PAYMENTS
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            amount REAL NOT NULL,
            payment_method TEXT DEFAULT 'M-Pesa',
            transaction_reference TEXT UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'verified', 'failed',
                    'rejected', 'refunded'
                )),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            verified_at TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        -- REGISTRATIONS
        CREATE TABLE IF NOT EXISTS registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            event_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'confirmed', 'cancelled'
                )),
            terms_accepted INTEGER NOT NULL DEFAULT 0,
            policy_version TEXT,
            accepted_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (event_id) REFERENCES event(id)
        );

        -- TICKETS
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            payment_id INTEGER NOT NULL,
            event_id INTEGER,
            ticket_number TEXT NOT NULL UNIQUE,
            qr_token TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'cancelled')),
            issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            hidden_at TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (payment_id) REFERENCES payments(id)
        );

        -- EVENT CHECK-INS
        CREATE TABLE IF NOT EXISTS check_ins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL UNIQUE,
            checked_in_by INTEGER,
            checked_in_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (ticket_id) REFERENCES tickets(id),
            FOREIGN KEY (checked_in_by) REFERENCES staff(id)
        );

        -- GUEST NOTIFICATIONS
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            is_read INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        -- EVENT ANNOUNCEMENTS
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            is_published INTEGER DEFAULT 0,
            is_pinned INTEGER DEFAULT 0,
            created_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP,
            FOREIGN KEY (created_by) REFERENCES staff(id)
        );

        -- STAFF ACTIVITY LOGS
        CREATE TABLE IF NOT EXISTS ticket_scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER,
            scanned_code TEXT,
            staff_id INTEGER,
            result TEXT NOT NULL,
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (ticket_id) REFERENCES tickets(id),
            FOREIGN KEY (staff_id) REFERENCES staff(id)
        );
        CREATE INDEX IF NOT EXISTS idx_ticket_scans_created
            ON ticket_scans(created_at);
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER,
            action TEXT NOT NULL,
            description TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (staff_id) REFERENCES staff(id)
        );

        -- CANCELLATION REQUESTS
        CREATE TABLE IF NOT EXISTS cancellation_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'approved', 'rejected'
                )),
            admin_reason TEXT,
            requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TIMESTAMP,
            reviewed_by INTEGER,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (reviewed_by) REFERENCES staff(id)
        );

        -- REFUNDS
        CREATE TABLE IF NOT EXISTS refunds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            amount REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'processing', 'completed', 'failed'
                )),
            transaction_reference TEXT UNIQUE,
            processed_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            processed_at TIMESTAMP,
            FOREIGN KEY (payment_id) REFERENCES payments(id),
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (processed_by) REFERENCES staff(id)
        );

        CREATE TABLE IF NOT EXISTS gallery_photos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER REFERENCES event(id),
            category TEXT NOT NULL,
            caption TEXT,
            filename TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS testimonials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            event_id INTEGER NOT NULL REFERENCES event(id),
            display_name TEXT NOT NULL,
            rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected')),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (user_id, event_id)
        );

        """)

        # MIGRATION: older databases may lack the profile_photo column
        columns = [
            row["name"]
            for row in connection.execute("PRAGMA table_info(users)")
        ]

        if "profile_photo" not in columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN profile_photo TEXT"
            )

        # MIGRATION: add multi-event and archive fields to existing event tables.
        event_columns = {
            row["name"]: row
            for row in connection.execute("PRAGMA table_info(event)").fetchall()
        }

        if "archived_at" not in event_columns:
            connection.execute("ALTER TABLE event ADD COLUMN archived_at TIMESTAMP")
        if "created_at" not in event_columns:
            connection.execute("ALTER TABLE event ADD COLUMN created_at TIMESTAMP")

        # Existing event tables may contain the id=1-only constraint.
        event_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='event'"
        ).fetchone()
        if event_sql and "CHECK (id = 1)" in (event_sql["sql"] or ""):
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("ALTER TABLE event RENAME TO event_legacy")
            connection.execute("""
                CREATE TABLE event (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_name TEXT NOT NULL,
                    description TEXT,
                    venue TEXT,
                    event_date TEXT,
                    start_time TEXT,
                    ticket_price REAL NOT NULL,
                    capacity INTEGER NOT NULL,
                    registration_open INTEGER DEFAULT 1,
                    poster_image TEXT,
                    archived_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            connection.execute("""
                INSERT INTO event (
                    id, event_name, description, venue, event_date, start_time,
                    ticket_price, capacity, registration_open, poster_image,
                    archived_at, created_at
                )
                SELECT id, event_name, description, venue, event_date, start_time,
                       ticket_price, capacity, registration_open, poster_image,
                       NULL, COALESCE(created_at, CURRENT_TIMESTAMP)
                FROM event_legacy
            """)
            connection.execute("DROP TABLE event_legacy")
            connection.execute("PRAGMA foreign_keys = ON")

        # Recreate only the legacy registration table to allow one row per guest/event.
        registration_info = connection.execute("PRAGMA table_info(registrations)").fetchall()
        registration_unique = {
            row["name"]
            for row in connection.execute("PRAGMA index_list(registrations)").fetchall()
        }
        if registration_info:
            has_user_unique = any(
                index["unique"]
                and connection.execute(
                    "PRAGMA index_info(%s)" % index["name"].replace("'", "''")
                ).fetchall()[0]["name"] == "user_id"
                for index in connection.execute("PRAGMA index_list(registrations)").fetchall()
            )
            if has_user_unique:
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("ALTER TABLE registrations RENAME TO registrations_legacy")
                connection.execute("""
                    CREATE TABLE registrations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        event_id INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'confirmed', 'cancelled')),
                        terms_accepted INTEGER NOT NULL DEFAULT 0,
                        policy_version TEXT,
                        accepted_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id),
                        FOREIGN KEY (event_id) REFERENCES event(id)
                    )
                """)
                connection.execute("""
                    INSERT INTO registrations (
                        id, user_id, event_id, status, terms_accepted,
                        policy_version, accepted_at, created_at
                    )
                    SELECT id, user_id, event_id, status, terms_accepted,
                           policy_version, accepted_at, created_at
                    FROM registrations_legacy
                """)
                connection.execute("DROP TABLE registrations_legacy")
                connection.execute("PRAGMA foreign_keys = ON")

        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_registrations_user_event
            ON registrations(user_id, event_id)
        """)

        # Exactly one role assignment per staff account.
        connection.execute("""
            DELETE FROM staff_roles
            WHERE rowid NOT IN (
                SELECT MIN(rowid) FROM staff_roles GROUP BY staff_id
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_staff_roles_staff
            ON staff_roles(staff_id)
        """)
        # Several staff members may now share a role (assigned by Super Admin).
        connection.execute("DROP INDEX IF EXISTS idx_staff_roles_role")

        # MIGRATION: Daraja payment tracking columns
        payment_columns = [
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(payments)"
            )
        ]

        new_payment_columns = {
    "checkout_request_id": "TEXT",
    "merchant_request_id": "TEXT",
    "phone_number": "TEXT",
    "result_description": "TEXT",
    "callback_received_at": "TIMESTAMP",
    "callback_result_code": "INTEGER",
    "callback_amount": "REAL",
    "mpesa_receipt": "TEXT",
    "callback_phone": "TEXT",
    "event_id": "INTEGER"
}

        for column, data_type in new_payment_columns.items():
            if column not in payment_columns:
                connection.execute(
                    f"ALTER TABLE payments ADD COLUMN "
                    f"{column} {data_type}"
                )

        # Prevent duplicate Daraja request IDs
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_payments_checkout_request
            ON payments(checkout_request_id)
            WHERE checkout_request_id IS NOT NULL
        """)

        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_payments_merchant_request
            ON payments(merchant_request_id)
            WHERE merchant_request_id IS NOT NULL
        """)
        connection.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS
    idx_payments_mpesa_receipt
    ON payments(mpesa_receipt)
    WHERE mpesa_receipt IS NOT NULL
""")



        # MIGRATION: soft-delete markers, quantity, registration window
        def _add_column(table, column, definition):
            existing = [
                row["name"]
                for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )

        _add_column("users", "deleted_at", "TIMESTAMP")
        _add_column("staff", "deleted_at", "TIMESTAMP")
        _add_column("staff", "phone", "TEXT")
        _add_column("event", "registration_closes_on", "TEXT")
        _add_column("event", "end_time", "TEXT")
        _add_column("tickets", "hidden_at", "TIMESTAMP")
        _add_column("payments", "quantity", "INTEGER NOT NULL DEFAULT 1")
        _add_column("payments", "unit_price", "REAL")
        _add_column("payments", "disputed", "INTEGER NOT NULL DEFAULT 0")

        connection.execute(
            "UPDATE payments SET unit_price = amount / quantity "
            "WHERE unit_price IS NULL AND quantity > 0"
        )

        # MIGRATION: allow many tickets per guest and per payment
        ticket_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tickets'"
        ).fetchone()

        if ticket_sql and (
            "user_id INTEGER NOT NULL UNIQUE" in (ticket_sql["sql"] or "")
            or "payment_id INTEGER NOT NULL UNIQUE" in (ticket_sql["sql"] or "")
            or "event_id" not in (ticket_sql["sql"] or "")
        ):
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("""
                CREATE TABLE tickets_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    payment_id INTEGER NOT NULL,
                    event_id INTEGER,
                    ticket_number TEXT NOT NULL UNIQUE,
                    qr_token TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'cancelled')),
                    issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id),
                    FOREIGN KEY (payment_id) REFERENCES payments(id)
                )
            """)
            connection.execute("""
                INSERT INTO tickets_new (
                    id, user_id, payment_id, event_id, ticket_number,
                    qr_token, status, issued_at
                )
                SELECT
                    tickets.id, tickets.user_id, tickets.payment_id,
                    COALESCE(
                        payments.event_id,
                        (SELECT event_id FROM registrations
                         WHERE registrations.user_id = tickets.user_id
                         ORDER BY id DESC LIMIT 1)
                    ),
                    tickets.ticket_number, tickets.qr_token,
                    tickets.status, tickets.issued_at
                FROM tickets
                LEFT JOIN payments ON payments.id = tickets.payment_id
            """)
            connection.execute("DROP TABLE tickets")
            connection.execute("ALTER TABLE tickets_new RENAME TO tickets")
            connection.execute("PRAGMA foreign_keys = ON")

        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets(user_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_payment ON tickets(payment_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_event ON tickets(event_id)"
        )
        _add_column("tickets", "hidden_at", "TIMESTAMP")

        # PASSWORD RESET + REFUNDS + DISPUTES
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS password_resets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_type TEXT NOT NULL CHECK (account_type IN ('guest', 'staff')),
                account_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TIMESTAMP NOT NULL,
                used_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS recovery_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_key TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_recovery_attempts_key
                ON recovery_attempts(attempt_key, created_at);

            CREATE TABLE IF NOT EXISTS refund_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                event_id INTEGER,
                request_type TEXT NOT NULL
                    CHECK (request_type IN ('cancellation', 'missed_event')),
                ticket_count INTEGER NOT NULL,
                amount REAL NOT NULL,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN (
                        'pending', 'reviewed', 'approved',
                        'rejected', 'processed'
                    )),
                requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reviewed_by INTEGER,
                reviewed_at TIMESTAMP,
                review_note TEXT,
                decided_by INTEGER,
                decided_at TIMESTAMP,
                decision_note TEXT,
                processed_by INTEGER,
                processed_at TIMESTAMP,
                payout_reference TEXT,
                FOREIGN KEY (payment_id) REFERENCES payments(id),
                FOREIGN KEY (user_id) REFERENCES users(id)
            );
            CREATE INDEX IF NOT EXISTS idx_refund_requests_status
                ON refund_requests(status);
            CREATE INDEX IF NOT EXISTS idx_refund_requests_payment
                ON refund_requests(payment_id);

            CREATE TABLE IF NOT EXISTS refund_tickets (
                refund_request_id INTEGER NOT NULL,
                ticket_id INTEGER NOT NULL,
                PRIMARY KEY (refund_request_id, ticket_id)
            );

            CREATE TABLE IF NOT EXISTS site_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS payment_disputes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id INTEGER NOT NULL,
                raised_by INTEGER,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'resolved')),
                resolution TEXT,
                resolved_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                resolved_at TIMESTAMP,
                FOREIGN KEY (payment_id) REFERENCES payments(id)
            );
        """)

        # INITIAL STAFF ROLES
        roles = [
            "Super Admin",
            "Finance Officer",
            "Entry Officer",
            "Registration Officer"
        ]

        for role in roles:
            connection.execute(
                "INSERT OR IGNORE INTO roles (role_name) VALUES (?)",
                (role,)
            )

        # INITIAL EVENT
        connection.execute("""
            INSERT OR IGNORE INTO event (
                id,
                event_name,
                description,
                venue,
                event_date,
                start_time,
                ticket_price,
                capacity,
                registration_open
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            1,
            "My First Event",
            "Get ready for an unforgettable experience.",
            "Golf Club",
            "2026-12-15",
            "10:00",
            300,
            500,
            1
        ))

        connection.commit()

        print("Elite Aura database initialized successfully!")

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


_POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 full_name TEXT NOT NULL, email TEXT NOT NULL UNIQUE, phone TEXT NOT NULL UNIQUE,
 password_hash TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 profile_photo TEXT, deleted_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS roles (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, role_name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS staff (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 full_name TEXT NOT NULL, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 deleted_at TIMESTAMPTZ, phone TEXT
);
CREATE TABLE IF NOT EXISTS staff_roles (
 staff_id BIGINT NOT NULL REFERENCES staff(id), role_id BIGINT NOT NULL REFERENCES roles(id),
 PRIMARY KEY (staff_id, role_id), CONSTRAINT uq_staff_roles_staff UNIQUE (staff_id)
);
CREATE TABLE IF NOT EXISTS staff_sessions (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, staff_id BIGINT NOT NULL REFERENCES staff(id),
 session_token TEXT NOT NULL UNIQUE, login_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 last_seen TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, logout_at TIMESTAMPTZ,
 active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS event (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, event_name TEXT NOT NULL,
 description TEXT, venue TEXT, event_date DATE, start_time TEXT, end_time TEXT,
 ticket_price NUMERIC(12,2) NOT NULL, capacity INTEGER NOT NULL,
 registration_open INTEGER NOT NULL DEFAULT 1, poster_image TEXT, archived_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, registration_closes_on DATE
);
CREATE TABLE IF NOT EXISTS payments (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
 amount NUMERIC(12,2) NOT NULL, payment_method TEXT DEFAULT 'M-Pesa',
 transaction_reference TEXT UNIQUE,
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','verified','failed','rejected','refunded')),
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, verified_at TIMESTAMPTZ,
 checkout_request_id TEXT UNIQUE, merchant_request_id TEXT UNIQUE, phone_number TEXT,
 result_description TEXT, callback_received_at TIMESTAMPTZ, callback_result_code INTEGER,
 callback_amount NUMERIC(12,2), mpesa_receipt TEXT UNIQUE, callback_phone TEXT,
 event_id BIGINT REFERENCES event(id), quantity INTEGER NOT NULL DEFAULT 1,
 unit_price NUMERIC(12,2), disputed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS registrations (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
 event_id BIGINT NOT NULL REFERENCES event(id),
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed','cancelled')),
 terms_accepted INTEGER NOT NULL DEFAULT 0, policy_version TEXT, accepted_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id,event_id)
);
CREATE TABLE IF NOT EXISTS tickets (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
 payment_id BIGINT NOT NULL REFERENCES payments(id), event_id BIGINT REFERENCES event(id),
 ticket_number TEXT NOT NULL UNIQUE, qr_token TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','cancelled')),
 issued_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, hidden_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS check_ins (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ticket_id BIGINT NOT NULL UNIQUE REFERENCES tickets(id),
 checked_in_by BIGINT REFERENCES staff(id), checked_in_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS notifications (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
 title TEXT NOT NULL, message TEXT NOT NULL, is_read INTEGER NOT NULL DEFAULT 0,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS announcements (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL,
 is_published INTEGER NOT NULL DEFAULT 0, is_pinned INTEGER NOT NULL DEFAULT 0,
 created_by BIGINT REFERENCES staff(id), created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS ticket_scans (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ticket_id BIGINT REFERENCES tickets(id),
 scanned_code TEXT, staff_id BIGINT REFERENCES staff(id), result TEXT NOT NULL, note TEXT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS activity_logs (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, staff_id BIGINT REFERENCES staff(id),
 action TEXT NOT NULL, description TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS cancellation_requests (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
 reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
 admin_reason TEXT, requested_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 reviewed_at TIMESTAMPTZ, reviewed_by BIGINT REFERENCES staff(id)
);
CREATE TABLE IF NOT EXISTS refunds (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, payment_id BIGINT NOT NULL REFERENCES payments(id),
 user_id BIGINT NOT NULL REFERENCES users(id), amount NUMERIC(12,2) NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','completed','failed')),
 transaction_reference TEXT UNIQUE, processed_by BIGINT REFERENCES staff(id),
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, processed_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS password_resets (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 account_type TEXT NOT NULL CHECK (account_type IN ('guest','staff')), account_id BIGINT NOT NULL,
 token_hash TEXT NOT NULL UNIQUE, expires_at TIMESTAMPTZ NOT NULL, used_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS recovery_attempts (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, attempt_key TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS refund_requests (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, payment_id BIGINT NOT NULL REFERENCES payments(id),
 user_id BIGINT NOT NULL REFERENCES users(id), event_id BIGINT REFERENCES event(id),
 request_type TEXT NOT NULL CHECK (request_type IN ('cancellation','missed_event')),
 ticket_count INTEGER NOT NULL, amount NUMERIC(12,2) NOT NULL, reason TEXT,
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','reviewed','approved','rejected','processed')),
 requested_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, reviewed_by BIGINT REFERENCES staff(id),
 reviewed_at TIMESTAMPTZ, review_note TEXT, decided_by BIGINT REFERENCES staff(id),
 decided_at TIMESTAMPTZ, decision_note TEXT, processed_by BIGINT REFERENCES staff(id),
 processed_at TIMESTAMPTZ, payout_reference TEXT
);
CREATE TABLE IF NOT EXISTS refund_tickets (
 refund_request_id BIGINT NOT NULL REFERENCES refund_requests(id),
 ticket_id BIGINT NOT NULL REFERENCES tickets(id), PRIMARY KEY(refund_request_id,ticket_id)
);
CREATE TABLE IF NOT EXISTS site_settings (
 key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS payment_disputes (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 payment_id BIGINT NOT NULL REFERENCES payments(id), raised_by BIGINT REFERENCES users(id),
 reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved')),
 resolution TEXT, resolved_by BIGINT REFERENCES staff(id),
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, resolved_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS gallery_photos (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, event_id BIGINT REFERENCES event(id),
 category TEXT NOT NULL, caption TEXT, filename TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS testimonials (
 id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
 event_id BIGINT NOT NULL REFERENCES event(id), display_name TEXT NOT NULL,
 rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5), message TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id,event_id)
);
CREATE INDEX IF NOT EXISTS idx_ticket_scans_created ON ticket_scans(created_at);
CREATE INDEX IF NOT EXISTS idx_recovery_attempts_key ON recovery_attempts(attempt_key,created_at);
CREATE INDEX IF NOT EXISTS idx_refund_requests_status ON refund_requests(status);
CREATE INDEX IF NOT EXISTS idx_refund_requests_payment ON refund_requests(payment_id);
CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets(user_id);
CREATE INDEX IF NOT EXISTS idx_tickets_payment ON tickets(payment_id);
CREATE INDEX IF NOT EXISTS idx_tickets_event ON tickets(event_id);
"""


def _initialize_postgres_database():
    connection = get_connection()
    try:
        for statement in _POSTGRES_SCHEMA.split(";"):
            if statement.strip():
                connection.execute(statement)
        # Only static role definitions are seeded. No users, events, payments or media.
        for role in ("Super Admin", "Finance Officer", "Entry Officer", "Registration Officer"):
            connection.execute(
                "INSERT INTO roles (role_name) VALUES (?) ON CONFLICT (role_name) DO NOTHING",
                (role,),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database():
    if IS_POSTGRES:
        _initialize_postgres_database()
    else:
        _initialize_sqlite_database()


if __name__ == "__main__":
    initialize_database()
