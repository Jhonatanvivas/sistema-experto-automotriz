# ══════════════════════════════════════════════════════════════════════════════
# database.py — Capa de acceso a datos
#
# MIGRACIÓN SQLite → Supabase (PostgreSQL)
#
# Por qué migramos:
#   SQLite guarda el archivo .db en el servidor de Streamlit Cloud.
#   Ese servidor es efímero: se reinicia por inactividad, mantenimiento
#   o caídas, y al reiniciar borra todo el filesystem. Con Supabase los
#   datos viven en un servidor PostgreSQL externo que nunca se borra.
#
# Cómo funciona:
#   Leemos la URL de conexión desde st.secrets (archivo secrets.toml en
#   Streamlit Cloud). Nunca ponemos credenciales en el código fuente.
#
# Cambios de la versión v3 (segunda revisión funcional, 14/11/2026: error de conexión):
#   - Antes cada consulta abría una conexión NUEVA y `with get_conn()` no la cerraba
#     (en psycopg2 el `with` solo confirma o revierte la transacción). Abrir una conexión
#     por consulta es lento y frágil frente a caídas o límites del servidor; es la causa
#     MÁS PROBABLE del error de conexión que vio el asesor, pero no está confirmada.
#   - Ahora hay un POOL de conexiones reutilizables: al salir del `with` la conexión
#     se devuelve al pool. Antes de reutilizar una conexión que lleva rato sin uso se
#     comprueba que siga viva, y si falla se descarta y se abre otra (hasta 3 intentos).
#   - Recomendado: en los secrets usar la cadena «Transaction pooler» de Supabase
#     (puerto 6543) en lugar de la conexión directa.
# ══════════════════════════════════════════════════════════════════════════════

import hashlib
import time
import streamlit as st
import psycopg2
from psycopg2 import pool as _pool, OperationalError, InterfaceError
from psycopg2.extras import RealDictCursor  # devuelve filas como dict, no como tuplas


def _secreto(clave: str, por_defecto: str) -> str:
    """Lee un valor opcional de st.secrets; si no existe devuelve el valor por defecto."""
    try:
        return str(st.secrets[clave])
    except Exception:
        return por_defecto


# ── Conexión ──────────────────────────────────────────────────────────────────

_REVISAR_SI_INACTIVA_S = 20    # segundos sin uso tras los que se comprueba que la conexión sigue viva
_INTENTOS = 3                  # intentos de obtener una conexión sana antes de fallar
_ultimo_uso: dict = {}         # id(conexión) -> instante de su último uso


@st.cache_resource(show_spinner=False)
def _pool_conexiones():
    """Pool compartido por todas las sesiones de la app (se crea una sola vez).

    La URL se lee de st.secrets["DATABASE_URL"], que en Streamlit Cloud
    se configura en el panel de la app → Settings → Secrets.
    Formato: postgresql://usuario:password@host:puerto/nombre_bd
    El máximo de conexiones simultáneas puede cambiarse con el secreto DB_POOL_MAX (por defecto 8).
    """
    maximo = int(_secreto("DB_POOL_MAX", "8"))
    return _pool.ThreadedConnectionPool(
        1, maximo, st.secrets["DATABASE_URL"],
        cursor_factory=RealDictCursor,   # filas como diccionarios
        connect_timeout=10,
        keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
    )


class _Conexion:
    """Conexión prestada por el pool. Se usa igual que una de psycopg2:

        with get_conn() as conn:
            cur = conn.cursor() ...

    Al salir del `with` confirma (o revierte si hubo un error) y DEVUELVE la conexión al pool.
    También funciona con `conn = get_conn() ... conn.close()`: close() la devuelve, no la cierra."""

    def __init__(self, pool_, conn):
        self._pool, self._conn, self._devuelta = pool_, conn, False

    def __getattr__(self, nombre):            # cursor(), commit(), rollback()...
        return getattr(self._conn, nombre)

    def __enter__(self):
        return self

    def __exit__(self, tipo, valor, tb):
        try:
            if not self._conn.closed:
                if tipo is None:
                    self._conn.commit()
                else:
                    self._conn.rollback()
        finally:
            self.close()
        return False

    def close(self):
        if self._devuelta:
            return
        self._devuelta = True
        cerrar = bool(self._conn.closed)
        if not cerrar:
            try:
                self._conn.rollback()         # no devolver al pool con una transacción abierta
            except Exception:
                cerrar = True
        _ultimo_uso[id(self._conn)] = time.monotonic()
        try:
            self._pool.putconn(self._conn, close=cerrar)
        except Exception:
            pass


def get_conn():
    """Devuelve una conexión sana del pool (ver la clase _Conexion)."""
    ultimo_error = None
    for intento in range(_INTENTOS):
        pool_ = conn = None
        try:
            pool_ = _pool_conexiones()
            conn = pool_.getconn()
            if conn.closed:
                raise InterfaceError("conexión cerrada")
            if time.monotonic() - _ultimo_uso.get(id(conn), 0) > _REVISAR_SI_INACTIVA_S:
                with conn.cursor() as c:      # el servidor pudo cerrar la sesión por inactividad
                    c.execute("SELECT 1")
                conn.rollback()
            return _Conexion(pool_, conn)
        except (OperationalError, InterfaceError, _pool.PoolError) as e:
            ultimo_error = e
            if pool_ is not None and conn is not None:
                try:
                    pool_.putconn(conn, close=True)   # descartar la conexión dañada
                except Exception:
                    pass
            if intento == _INTENTOS - 2:
                _pool_conexiones.clear()              # último recurso: recrear el pool
            time.sleep(0.3 * (intento + 1))
    raise ultimo_error


def hash_pw(pw: str) -> str:
    """SHA-256 de la contraseña. Nunca guardamos texto plano en la BD."""
    return hashlib.sha256(pw.encode()).hexdigest()


# ── Inicialización de tablas ──────────────────────────────────────────────────

def inicializar_bd():
    """Crea las tablas si no existen y carga los usuarios por defecto.

    Se llama una sola vez al arrancar la app. Como usamos
    CREATE TABLE IF NOT EXISTS, es seguro llamarla en cada reinicio:
    no borra ni sobreescribe datos existentes.
    """
    conn = get_conn()
    cur  = conn.cursor()

    # ── USUARIOS ──────────────────────────────────────────────────────────────
    cur.execute('''
        CREATE TABLE IF NOT EXISTS usuarios (
            id       SERIAL PRIMARY KEY,
            usuario  TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            rol      TEXT NOT NULL
        )
    ''')

    # ── REGLAS DE DIAGNÓSTICO ─────────────────────────────────────────────────
    cur.execute('''
        CREATE TABLE IF NOT EXISTS reglas_diagnostico (
            id                   SERIAL PRIMARY KEY,
            dtc                  TEXT,
            tipo_vehiculo        TEXT NOT NULL,
            sintoma              TEXT,
            causa_principal      TEXT,
            solucion_principal   TEXT,
            causa_secundaria     TEXT,
            solucion_secundaria  TEXT,
            protocolo_seguridad  TEXT,
            origen               TEXT DEFAULT 'manual',
            veces_exitosa        INTEGER DEFAULT 0
        )
    ''')

    # ── CASOS PENDIENTES ──────────────────────────────────────────────────────
    cur.execute('''
        CREATE TABLE IF NOT EXISTS casos_pendientes (
            id                  SERIAL PRIMARY KEY,
            dtc_o_sintoma       TEXT,
            tecnologia          TEXT,
            comentario_mecanico TEXT,
            tipo_diagnostico    TEXT DEFAULT 'DTC',
            resuelto            INTEGER DEFAULT 0,
            causa_real          TEXT,
            solucion_real       TEXT,
            fecha               TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # ── ESTADÍSTICAS ──────────────────────────────────────────────────────────
    cur.execute('''
        CREATE TABLE IF NOT EXISTS estadisticas (
            id               SERIAL PRIMARY KEY,
            identificador    TEXT,
            tipo_diagnostico TEXT,
            tecnologia       TEXT,
            resultado        TEXT,
            usuario          TEXT,
            duracion_seg     INTEGER DEFAULT 0,
            fecha            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # ── HISTORIAL DE DIAGNÓSTICOS ─────────────────────────────────────────────
    cur.execute('''
        CREATE TABLE IF NOT EXISTS historial_diagnosticos (
            id                SERIAL PRIMARY KEY,
            usuario           TEXT,
            tipo_entrada      TEXT,
            entrada           TEXT,
            tecnologia        TEXT,
            causa_mostrada    TEXT,
            solucion_mostrada TEXT,
            resultado         TEXT,
            fecha             TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # ── USUARIOS POR DEFECTO ──────────────────────────────────────────────────
    # Solo se crean si la tabla está COMPLETAMENTE vacía (primer despliegue).
    # Antes se reinsertaban en cada reinicio, de modo que borrar 'admin' o
    # 'taller1' desde el panel no servía: reaparecían con la clave por defecto.
    # Las contraseñas iniciales pueden definirse en los secrets de Streamlit
    # (ADMIN_PASSWORD y TALLER1_PASSWORD); si no existen, se usan las de demo.
    cur.execute("SELECT COUNT(*) AS n FROM usuarios")
    if cur.fetchone()['n'] == 0:
        cur.execute(
            "INSERT INTO usuarios (usuario, password, rol) VALUES (%s, %s, %s)",
            ('admin', hash_pw(_secreto('ADMIN_PASSWORD', 'admin123')), 'Administrador')
        )
        cur.execute(
            "INSERT INTO usuarios (usuario, password, rol) VALUES (%s, %s, %s)",
            ('taller1', hash_pw(_secreto('TALLER1_PASSWORD', 'taller123')), 'Mecanico')
        )

    conn.commit()
    cur.close()
    conn.close()
    print("✅ Base de datos Supabase inicializada correctamente.")


if __name__ == '__main__':
    inicializar_bd()