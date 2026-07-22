from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, send_file
import json
import os
import re
import urllib.request
import urllib.error

# ── Conexión a BD ──────────────────────────────
def get_db_connection(conn_info):
    motor = conn_info.get('motor', '')
    host  = conn_info.get('host', 'localhost')
    port  = conn_info.get('puerto', '')
    db    = conn_info.get('base_datos', '')
    user  = conn_info.get('usuario', '')
    pwd   = conn_info.get('password', '')

    if motor in ('MySQL', 'MariaDB'):
        import pymysql
        return pymysql.connect(host=host, port=int(port or 3306),
                               user=user, password=pwd, database=db,
                               cursorclass=pymysql.cursors.DictCursor)
    elif motor == 'PostgreSQL':
        import psycopg2, psycopg2.extras
        return psycopg2.connect(host=host, port=int(port or 5432),
                                dbname=db, user=user, password=pwd)
    elif motor == 'SQL Server':
        import pyodbc
        if port and '\\' not in host:
            server_str = f"{host},{port}"
        else:
            server_str = host
        cs = (f"DRIVER={{ODBC Driver 17 for SQL Server}};"
              f"SERVER={server_str};DATABASE={db};"
              f"UID={user};PWD={pwd};TrustServerCertificate=yes;")
        return pyodbc.connect(cs)
    else:
        raise ValueError(f"Motor '{motor}' no soportado.")


def llamar_claude(mensajes, api_key, max_tokens=2000, _intentos=3):
    """Llama a la API de Claude y retorna el texto de respuesta.
    Reintenta automaticamente (con backoff) ante errores transitorios: la API
    sobrecargada (529), errores 502/503, o timeouts de red. No reintenta ante
    errores que no se van a resolver solos (401 autenticacion, 400 solicitud
    invalida, etc.)."""
    import time as _time_retry

    if not api_key:
        raise RuntimeError(
            'ANTHROPIC_API_KEY no esta configurada o no se pudo leer desde el archivo .env. '
            'Verifica que exista un archivo llamado exactamente ".env" (sin .txt) en la misma '
            'carpeta que app.py, con la linea ANTHROPIC_API_KEY=tu-key-real, y reinicia la aplicacion.'
        )
    payload = json.dumps({
        "model": "claude-sonnet-4-5",
        "max_tokens": max_tokens,
        "messages": mensajes
    }, ensure_ascii=True).encode('utf-8')

    req = urllib.request.Request(
        'https://api.anthropic.com/v1/messages',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'x-api-key': api_key,
            'anthropic-version': '2023-06-01'
        },
        method='POST'
    )

    ultimo_error = None
    for intento in range(1, _intentos + 1):
        try:
            # Timeout defensivo: evita que la peticion se quede colgada
            # indefinidamente si la red o la API no responden.
            with urllib.request.urlopen(req, timeout=90) as resp:
                result = json.loads(resp.read().decode('utf-8'))
                return result['content'][0]['text'].strip()
        except urllib.error.HTTPError as e:
            # 529 = API sobrecargada, 502/503 = error temporal del servidor -> reintentar
            if e.code in (529, 502, 503) and intento < _intentos:
                ultimo_error = e
                _time_retry.sleep(2 ** intento)  # 2s, 4s, 8s...
                continue
            raise  # error definitivo (401, 400, etc.) o se agotaron los intentos
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            # Problema de red/timeout -> reintentar
            if intento < _intentos:
                ultimo_error = e
                _time_retry.sleep(2 ** intento)
                continue
            raise RuntimeError(
                f'No se pudo conectar con la API de Claude tras {_intentos} intentos: {e}'
            )

    raise RuntimeError(f'Fallo la llamada a la API de Claude: {ultimo_error}')


def limpiar_y_parsear_json(raw_text):
    """Limpia y parsea JSON de la respuesta de Claude."""
    raw_text = raw_text.replace('```json', '').replace('```', '').strip()
    for old, new in [('\u2018',"'"),('\u2019',"'"),('\u201c','"'),('\u201d','"')]:
        raw_text = raw_text.replace(old, new)
    m = re.search(r'\{.*\}', raw_text, re.DOTALL)
    if m:
        raw_text = m.group(0)
    # Intento 1: directo
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        pass
    # Intento 2: limpiar caracter por caracter
    chars = []
    in_str = False
    esc = False
    for ch in raw_text:
        if esc:
            chars.append(ch)
            esc = False
        elif ch == '\\':
            chars.append(ch)
            esc = True
        elif ch == '"':
            in_str = not in_str
            chars.append(ch)
        elif in_str and ord(ch) < 32:
            chars.append(' ')
        elif in_str and ch == '<':
            chars.append(' ')
        elif in_str and ch == '>':
            chars.append(' ')
        else:
            chars.append(ch)
    try:
        return json.loads(''.join(chars))
    except json.JSONDecodeError as e:
        raise e


def limpiar_codigo_sql(codigo):
    """Elimina comentarios SQL para el análisis."""
    codigo = re.sub(r'/\*.*?\*/', '', codigo, flags=re.DOTALL)
    codigo = re.sub(r'--[^\n]*', '', codigo)
    return codigo.strip()


# Los modelos Claude soportan contextos enormes (cientos de miles de tokens); este limite
# es solo una salvaguarda para SPs extremadamente largos (varios miles de lineas), no para
# el codigo tipico de un stored procedure de negocio (que puede superar sin problema las
# 100-150 lineas). Un limite bajo aqui corta sentencias a la mitad y hace que la IA reporte
# "codigo incompleto/truncado" como si fuera un bug real del SP, cuando en realidad lo
# truncamos nosotros.
LIMITE_CODIGO_CARACTERES = 12000


def preparar_codigo_para_ia(codigo_limpio, limite=LIMITE_CODIGO_CARACTERES):
    """Recorta el codigo SOLO si excede el limite. Si lo recorta, dejamos una nota
    explicita dentro del propio texto avisando que el corte es nuestro (por longitud),
    no un defecto del procedimiento real, para que el modelo no lo reporte como anomalia."""
    if len(codigo_limpio) <= limite:
        return codigo_limpio
    return (
        codigo_limpio[:limite] +
        "\n\n-- [AVISO DEL SISTEMA: el codigo se corto aqui solo por limite de longitud "
        "de este analisis, NO porque el procedimiento real este incompleto. "
        "No reportes esto como anomalia de codigo truncado/incompleto.]"
    )


# ── Flask App ──────────────────────────────────
from dotenv import load_dotenv
from pathlib import Path

_ENV_PATH = Path(__file__).resolve().parent / '.env'
_env_cargado = load_dotenv(dotenv_path=_ENV_PATH)
if not _env_cargado:
    print(f'ADVERTENCIA: no se encontro el archivo .env en: {_ENV_PATH}')
    print('Verifica que el archivo se llame exactamente ".env" (Windows suele guardarlo '
          'oculto como ".env.txt" si no desactivas "Ocultar extensiones de archivo").')

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'dbsystem_secret_key_2024')

CONNECTIONS_FILE   = 'connections.json'
HISTORIAL_FILE     = 'historial.json'
EVAL_DATASET_FILE  = 'evaluacion_dataset.json'
EVAL_RUNS_FILE     = 'evaluaciones.json'
USUARIOS_FILE      = 'usuarios.json'

ANTHROPIC_API_KEY = os.environ.get('ANTHROPIC_API_KEY', '')
if not ANTHROPIC_API_KEY:
    print('ADVERTENCIA: No se encontro ANTHROPIC_API_KEY en el entorno (.env). '
          'Los modulos de Anomalias, Optimizacion y Evaluacion no podran llamar a la IA hasta configurarla.')

# ── Autenticacion (usuario administrador unico) ─────────────────
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps

# Endpoints accesibles SIN haber iniciado sesion (login, logout, y archivos estaticos)
ENDPOINTS_PUBLICOS = {'login', 'logout', 'static'}


def load_usuario():
    if os.path.exists(USUARIOS_FILE):
        with open(USUARIOS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return None


def save_usuario(usuario, password_hash):
    with open(USUARIOS_FILE, 'w', encoding='utf-8') as f:
        json.dump({'usuario': usuario, 'password_hash': password_hash}, f, indent=2)


@app.before_request
def exigir_login():
    """Guardian global: bloquea el acceso a cualquier ruta si no hay sesion iniciada,
    salvo login/logout/estaticos. Se ejecuta antes de CADA request, asi que protege
    automaticamente todas las rutas existentes y las que se agreguen en el futuro,
    sin necesidad de decorar cada una individualmente."""
    if request.endpoint in ENDPOINTS_PUBLICOS or request.endpoint is None:
        return
    if not session.get('autenticado'):
        return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if session.get('autenticado'):
        return redirect(url_for('dashboard'))

    admin = load_usuario()
    if request.method == 'POST':
        usuario = request.form.get('usuario', '').strip()
        password = request.form.get('password', '')

        if admin is None:
            flash('No hay ningun usuario configurado. Ejecuta "crear_admin.py" desde la consola primero.', 'danger')
            return render_template('login.html')

        if usuario == admin.get('usuario') and check_password_hash(admin.get('password_hash', ''), password):
            session['autenticado'] = True
            session['usuario'] = usuario
            return redirect(url_for('dashboard'))
        else:
            flash('Usuario o contraseña incorrectos.', 'danger')

    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/cambiar_password', methods=['GET', 'POST'])
def cambiar_password():
    admin = load_usuario()
    if request.method == 'POST':
        actual = request.form.get('password_actual', '')
        nueva = request.form.get('password_nueva', '')
        confirmar = request.form.get('password_confirmar', '')

        if not admin or not check_password_hash(admin.get('password_hash', ''), actual):
            flash('La contraseña actual es incorrecta.', 'danger')
        elif len(nueva) < 6:
            flash('La nueva contraseña debe tener al menos 6 caracteres.', 'warning')
        elif nueva != confirmar:
            flash('La confirmación no coincide con la nueva contraseña.', 'warning')
        else:
            save_usuario(admin['usuario'], generate_password_hash(nueva))
            flash('Contraseña actualizada correctamente.', 'success')
            return redirect(url_for('dashboard'))

    return render_template('cambiar_password.html', page='cambiar_password')


def load_connections():
    if os.path.exists(CONNECTIONS_FILE):
        with open(CONNECTIONS_FILE, 'r') as f:
            return json.load(f)
    return []

def save_connections(connections):
    with open(CONNECTIONS_FILE, 'w') as f:
        json.dump(connections, f, indent=2)

# ── Historial ─────────────────────────────────
def load_historial():
    if os.path.exists(HISTORIAL_FILE):
        with open(HISTORIAL_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []

def save_historial(items):
    with open(HISTORIAL_FILE, 'w', encoding='utf-8') as f:
        json.dump(items, f, indent=2, ensure_ascii=False)

# ── Evaluacion (dataset de referencia + corridas) ─────────────
def load_eval_dataset():
    if os.path.exists(EVAL_DATASET_FILE):
        with open(EVAL_DATASET_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []

def save_eval_dataset(items):
    with open(EVAL_DATASET_FILE, 'w', encoding='utf-8') as f:
        json.dump(items, f, indent=2, ensure_ascii=False)

def load_eval_runs():
    if os.path.exists(EVAL_RUNS_FILE):
        with open(EVAL_RUNS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []

def save_eval_runs(items):
    with open(EVAL_RUNS_FILE, 'w', encoding='utf-8') as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


def agregar_al_historial(tipo, sp_name, datos, conn_info):
    from datetime import datetime
    import time as _t
    historial = load_historial()
    historial.insert(0, {
        'id':      int(_t.time() * 1000),
        'tipo':    tipo,
        'sp_name': sp_name,
        'fecha':   datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
        'bd':      conn_info.get('base_datos', ''),
        'motor':   conn_info.get('motor', ''),
        'host':    conn_info.get('host', ''),
        'datos':   datos
    })
    save_historial(historial)


@app.route('/')
def index():
    return redirect(url_for('dashboard'))

@app.route('/dashboard')
def dashboard():
    from datetime import datetime
    connections  = load_connections()
    active_conn  = session.get('active_connection', None)
    historial    = load_historial()

    # Stats generales
    total_analisis  = len(historial)
    total_anomalias = sum(1 for i in historial if i['tipo'] == 'anomalias')
    total_optim     = sum(1 for i in historial if i['tipo'] == 'optimizacion')
    total_anom_det  = sum(len(i['datos'].get('anomalias', [])) for i in historial if i['tipo'] == 'anomalias')

    # Ultimos 5 analisis
    recientes = historial[:5]

    # Distribucion de nivel de riesgo
    riesgos = {'ALTO': 0, 'MEDIO': 0, 'BAJO': 0, 'SIN RIESGO': 0}
    for i in historial:
        if i['tipo'] == 'anomalias':
            nivel = i['datos'].get('nivel_riesgo', '')
            if nivel in riesgos:
                riesgos[nivel] += 1

    # Tipos de anomalias mas frecuentes
    tipos_count = {}
    for i in historial:
        if i['tipo'] == 'anomalias':
            for a in i['datos'].get('anomalias', []):
                t = a.get('tipo', '')
                tipos_count[t] = tipos_count.get(t, 0) + 1

    # Top 5 SPs con mas anomalias
    sp_anomalias = {}
    for i in historial:
        if i['tipo'] == 'anomalias':
            sp = i['sp_name']
            cant = len(i['datos'].get('anomalias', []))
            if sp not in sp_anomalias or cant > sp_anomalias[sp]:
                sp_anomalias[sp] = cant
    top_sps = sorted(sp_anomalias.items(), key=lambda x: x[1], reverse=True)[:5]

    # Benchmark promedio (si hay datos)
    benchmarks = []
    for i in historial:
        if i['tipo'] == 'optimizacion' and i['datos'].get('benchmark'):
            b = i['datos']['benchmark']
            benchmarks.append({
                'sp': i['sp_name'],
                'orig': b.get('promedio_original', 0),
                'opt':  b.get('promedio_optimizado', 0),
                'diff': b.get('diferencia_pct', 0),
                'ganancia': b.get('ganancia', False)
            })

    return render_template('dashboard.html',
                           connections=connections,
                           active_connection=active_conn,
                           page='dashboard',
                           total_analisis=total_analisis,
                           total_anomalias=total_anomalias,
                           total_optim=total_optim,
                           total_anom_det=total_anom_det,
                           recientes=recientes,
                           riesgos=riesgos,
                           tipos_count=tipos_count,
                           top_sps=top_sps,
                           benchmarks=benchmarks[:5])

# ──────────────────────────────────────────────
# CONFIGURACIÓN DE CONEXIÓN
# ──────────────────────────────────────────────
@app.route('/configuracion')
def configuracion():
    connections = load_connections()
    active_conn = session.get('active_connection', None)
    return render_template('configuracion.html',
                           connections=connections,
                           active_connection=active_conn,
                           page='configuracion')

@app.route('/configuracion/agregar', methods=['POST'])
def agregar_conexion():
    data = {
        'id': int(__import__('time').time()),
        'nombre':     request.form.get('nombre'),
        'motor':      request.form.get('motor'),
        'host':       request.form.get('host'),
        'puerto':     request.form.get('puerto'),
        'base_datos': request.form.get('base_datos'),
        'usuario':    request.form.get('usuario'),
        'password':   request.form.get('password'),
    }
    connections = load_connections()
    connections.append(data)
    save_connections(connections)
    flash(f'Conexión "{data["nombre"]}" agregada correctamente.', 'success')
    return redirect(url_for('configuracion'))

@app.route('/configuracion/eliminar/<int:conn_id>', methods=['POST'])
def eliminar_conexion(conn_id):
    connections = load_connections()
    connections = [c for c in connections if c['id'] != conn_id]
    save_connections(connections)
    if session.get('active_connection', {}).get('id') == conn_id:
        session.pop('active_connection', None)
    flash('Conexión eliminada.', 'warning')
    return redirect(url_for('configuracion'))

@app.route('/configuracion/activar/<int:conn_id>', methods=['POST'])
def activar_conexion(conn_id):
    connections = load_connections()
    conn = next((c for c in connections if c['id'] == conn_id), None)
    if conn:
        session['active_connection'] = conn
        flash(f'Conexión activa: {conn["nombre"]} ({conn["motor"]} — {conn["base_datos"]})', 'success')
    return redirect(url_for('configuracion'))

# ──────────────────────────────────────────────
# DETECCIÓN DE ANOMALÍAS
# ──────────────────────────────────────────────
def get_stored_procedures(active_conn):
    conn  = get_db_connection(active_conn)
    motor = active_conn.get('motor', '')
    db    = active_conn.get('base_datos', '')
    sps   = []

    if motor in ('MySQL', 'MariaDB'):
        with conn.cursor() as cur:
            cur.execute("""
                SELECT ROUTINE_NAME as nombre,
                       CREATED      as fecha_creacion,
                       LAST_ALTERED as ultima_modificacion
                FROM   information_schema.ROUTINES
                WHERE  ROUTINE_SCHEMA = %s AND ROUTINE_TYPE = 'PROCEDURE'
                ORDER  BY ROUTINE_NAME
            """, (db,))
            sps = cur.fetchall()
    elif motor == 'PostgreSQL':
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT routine_name AS nombre, NULL AS fecha_creacion, NULL AS ultima_modificacion
                FROM   information_schema.routines
                WHERE  routine_type = 'PROCEDURE' AND routine_schema = 'public'
                ORDER  BY routine_name
            """)
            sps = cur.fetchall()
    elif motor == 'SQL Server':
        cur = conn.cursor()
        cur.execute("SELECT name AS nombre, create_date AS fecha_creacion, modify_date AS ultima_modificacion FROM sys.procedures ORDER BY name")
        cols = [c[0] for c in cur.description]
        sps  = [dict(zip(cols, r)) for r in cur.fetchall()]

    conn.close()
    return sps


@app.route('/anomalias')
def anomalias():
    active_conn = session.get('active_connection', None)
    stored_procedures = []
    error_msg = None
    if active_conn:
        try:
            stored_procedures = get_stored_procedures(active_conn)
        except Exception as e:
            error_msg = str(e)
    return render_template('anomalias.html',
                           active_connection=active_conn,
                           stored_procedures=stored_procedures,
                           error_msg=error_msg,
                           page='anomalias')


def obtener_codigo_sp(active_conn, sp_name):
    """Obtiene el codigo fuente de un stored procedure. Reutilizado por
    Anomalias y por el importador de casos del modulo de Evaluacion."""
    motor = active_conn.get('motor', '')
    db    = active_conn.get('base_datos', '')
    conn  = get_db_connection(active_conn)
    code  = ''
    if motor in ('MySQL', 'MariaDB'):
        with conn.cursor() as cur:
            cur.execute(f"SHOW CREATE PROCEDURE `{db}`.`{sp_name}`")
            row  = cur.fetchone()
            code = row.get('Create Procedure', '') if row else ''
    elif motor == 'PostgreSQL':
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT pg_get_functiondef(p.oid) AS def
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE p.proname = %s AND n.nspname = 'public'
            """, (sp_name,))
            row  = cur.fetchone()
            code = row['def'] if row else ''
    elif motor == 'SQL Server':
        cur = conn.cursor()
        cur.execute(f"EXEC sp_helptext '{sp_name}'")
        code = ''.join(r[0] for r in cur.fetchall())
    conn.close()
    return code


@app.route('/anomalias/get_sp', methods=['POST'])
def get_sp_code():
    active_conn = session.get('active_connection')
    if not active_conn:
        return jsonify({'error': 'Sin conexión activa'}), 400

    sp_name = request.json.get('nombre', '')
    motor   = active_conn.get('motor', '')
    db      = active_conn.get('base_datos', '')

    try:
        conn = get_db_connection(active_conn)
        code = ''
        if motor in ('MySQL', 'MariaDB'):
            with conn.cursor() as cur:
                cur.execute(f"SHOW CREATE PROCEDURE `{db}`.`{sp_name}`")
                row  = cur.fetchone()
                code = row.get('Create Procedure', '') if row else ''
        elif motor == 'PostgreSQL':
            import psycopg2.extras
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT pg_get_functiondef(p.oid) AS def
                    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE p.proname = %s AND n.nspname = 'public'
                """, (sp_name,))
                row  = cur.fetchone()
                code = row['def'] if row else ''
        elif motor == 'SQL Server':
            cur = conn.cursor()
            cur.execute(f"EXEC sp_helptext '{sp_name}'")
            code = ''.join(r[0] for r in cur.fetchall())
        conn.close()
        return jsonify({'nombre': sp_name, 'codigo': code})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def ejecutar_deteccion_anomalias(sp_name, codigo, motor):
    """Logica central de deteccion de anomalias via IA (Claude).
    Reutilizada por la ruta /anomalias/analizar y por el modulo de Evaluacion,
    para garantizar que ambos midan exactamente el mismo comportamiento del modelo.
    Retorna (analysis_dict, metodo) donde metodo indica que tan degradada fue la respuesta:
    'directo', 'reintento_json', 'prompt_minimo' o 'fallback'.
    """
    codigo_limpio = limpiar_codigo_sql(codigo)
    codigo_limpio = preparar_codigo_para_ia(codigo_limpio)

    instruccion = (
        "Eres un experto en bases de datos SQL. "
        "Analiza el stored procedure de " + motor + " llamado " + sp_name + " "
        "del siguiente mensaje y detecta ANOMALIAS de seguridad rendimiento logica y buenas practicas. "
        "Responde SOLO con JSON sin markdown con esta estructura, "
        "todos los valores de texto sin comillas internas ni caracteres especiales: "
        "{resumen: texto, nivel_riesgo: ALTO o MEDIO o BAJO o SIN RIESGO, "
        "anomalias: [{tipo: SEGURIDAD o RENDIMIENTO o LOGICA o BUENAS_PRACTICAS, "
        "severidad: ALTA o MEDIA o BAJA, titulo: texto, descripcion: texto, "
        "linea_aproximada: texto, recomendacion: texto}], "
        "puntuacion_calidad: numero 0-100, conclusiones: texto}"
    )

    raw = llamar_claude([
        {"role": "user",      "content": instruccion},
        {"role": "assistant", "content": "Entendido. Enviame el codigo del stored procedure."},
        {"role": "user",      "content": codigo_limpio}
    ], ANTHROPIC_API_KEY, max_tokens=4000)

    try:
        return limpiar_y_parsear_json(raw), 'directo'
    except json.JSONDecodeError:
        # Reintento 1: pedir correccion del JSON
        try:
            raw2 = llamar_claude([
                {"role": "user",      "content": "Tu respuesta no es JSON valido. Devuelve SOLO el JSON corregido sin explicaciones ni markdown."},
                {"role": "assistant", "content": raw},
                {"role": "user",      "content": "Corrige el JSON y devuelve solo el JSON valido."}
            ], ANTHROPIC_API_KEY)
            return limpiar_y_parsear_json(raw2), 'reintento_json'
        except Exception:
            # Reintento 2: prompt minimo con codigo recortado
            try:
                instruccion_min = (
                    "Analiza el SP " + sp_name + " de " + motor + ". "
                    "JSON sin markdown: {resumen: texto, nivel_riesgo: MEDIO, "
                    "anomalias: [{tipo: RENDIMIENTO, severidad: MEDIA, titulo: texto, "
                    "descripcion: texto, linea_aproximada: texto, recomendacion: texto}], "
                    "puntuacion_calidad: 60, conclusiones: texto}"
                )
                raw3 = llamar_claude([
                    {"role": "user",      "content": instruccion_min},
                    {"role": "assistant", "content": "JSON:"},
                    {"role": "user",      "content": preparar_codigo_para_ia(codigo_limpio, limite=6000)}
                ], ANTHROPIC_API_KEY)
                return limpiar_y_parsear_json(raw3), 'prompt_minimo'
            except Exception:
                return {
                    'resumen': 'SP analizado con limitaciones por su complejidad.',
                    'nivel_riesgo': 'MEDIO', 'anomalias': [], 'puntuacion_calidad': 50,
                    'conclusiones': 'El SP es muy complejo para procesar. Intenta nuevamente.'
                }, 'fallback'


@app.route('/anomalias/analizar', methods=['POST'])
def analizar_sp():
    data    = request.json
    sp_name = data.get('nombre', 'desconocido')
    codigo  = data.get('codigo', '')
    motor   = session.get('active_connection', {}).get('motor', 'SQL')

    if not codigo:
        return jsonify({'error': 'No hay código para analizar'}), 400

    try:
        analysis, _metodo = ejecutar_deteccion_anomalias(sp_name, codigo, motor)
        agregar_al_historial('anomalias', sp_name, analysis, session.get('active_connection', {}))
        return jsonify(analysis)
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8')
        return jsonify({'error': f'Error API: {e.code} — {body}'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    
    
# ──────────────────────────────────────────────
# OPTIMIZACIÓN DE CONSULTAS SQL
# ──────────────────────────────────────────────
@app.route('/optimizacion')
def optimizacion():
    active_conn = session.get('active_connection', None)
    stored_procedures = []
    error_msg = None
    if active_conn:
        try:
            stored_procedures = get_stored_procedures(active_conn)
        except Exception as e:
            error_msg = str(e)
    return render_template('optimizacion.html',
                           active_connection=active_conn,
                           stored_procedures=stored_procedures,
                           error_msg=error_msg,
                           page='optimizacion')


@app.route('/optimizacion/get_sp', methods=['POST'])
def opt_get_sp_code():
    """Reutiliza la misma lógica de obtener código SP."""
    return get_sp_code()


@app.route('/optimizacion/analizar', methods=['POST'])
def optimizar_consulta():
    data    = request.json
    sp_name = data.get('nombre', 'desconocido')
    codigo  = data.get('codigo', '')
    motor   = session.get('active_connection', {}).get('motor', 'SQL')

    if not codigo:
        return jsonify({'error': 'No hay código para optimizar'}), 400

    codigo_limpio = limpiar_codigo_sql(codigo)

    # ── Llamada 1: análisis sin version_optimizada ──
    instruccion = (
        "Eres un experto en optimizacion de bases de datos SQL. "
        "Analiza el stored procedure de " + motor + " llamado " + sp_name + " "
        "del siguiente mensaje. "
        "Responde SOLO con JSON sin markdown con esta estructura, "
        "todos los valores de texto deben ser simples sin comillas internas ni caracteres especiales: "
        "{\"resumen\": \"\", "
        "\"puntuacion_actual\": 0, "
        "\"puntuacion_optimizada\": 0, "
        "\"mejora_estimada\": \"\", "
        "\"optimizaciones\": [{\"categoria\": \"INDICES|REESCRITURA|ESTRUCTURA|RENDIMIENTO|MEMORIA\", "
        "\"impacto\": \"ALTO|MEDIO|BAJO\", "
        "\"titulo\": \"\", "
        "\"descripcion\": \"\", "
        "\"codigo_original\": \"\", "
        "\"codigo_mejorado\": \"\", "
        "\"beneficio\": \"\"}], "
        "\"indices_sugeridos\": [{\"tabla\": \"\", \"columnas\": \"\", \"tipo\": \"\", \"razon\": \"\"}], "
        "\"conclusiones\": \"\"}"
    )

    # ── Llamada 2: solo la versión optimizada como texto plano ──
    instruccion_version = (
        "Eres un experto en SQL Server. Reescribe el siguiente stored procedure "
        "de " + motor + " aplicando todas las optimizaciones posibles. "
        "Responde UNICAMENTE con el codigo SQL optimizado, sin explicaciones, sin markdown, sin comentarios."
    )

    try:
        # Primera llamada: análisis estructurado
        raw = llamar_claude([
            {"role": "user",      "content": instruccion},
            {"role": "assistant", "content": "Entendido. Enviame el codigo."},
            {"role": "user",      "content": codigo_limpio}
        ], ANTHROPIC_API_KEY, max_tokens=4000)

        try:
            resultado = limpiar_y_parsear_json(raw)
        except json.JSONDecodeError:
            try:
                raw2 = llamar_claude([
                    {"role": "user",      "content": "Tu respuesta no es JSON valido. Devuelve SOLO el JSON corregido sin explicaciones ni markdown."},
                    {"role": "assistant", "content": raw},
                    {"role": "user",      "content": "Corrige el JSON y devuelve solo el JSON valido."}
                ], ANTHROPIC_API_KEY, max_tokens=4000)
                resultado = limpiar_y_parsear_json(raw2)
            except Exception:
                return jsonify({'error': 'No se pudo procesar la respuesta. Intenta nuevamente.'}), 500

        # Segunda llamada: versión optimizada como texto plano (no JSON)
        try:
            version_opt = llamar_claude([
                {"role": "user",      "content": instruccion_version},
                {"role": "assistant", "content": "Aqui esta el stored procedure optimizado:"},
                {"role": "user",      "content": codigo_limpio}
            ], ANTHROPIC_API_KEY, max_tokens=8000)
            # Limpiar posibles backticks
            version_opt = version_opt.replace('```sql', '').replace('```', '').strip()
        except Exception:
            version_opt = '-- No se pudo generar la version optimizada'

        resultado['version_optimizada'] = version_opt
        agregar_al_historial('optimizacion', sp_name, resultado, session.get('active_connection', {}))
        return jsonify(resultado)

    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8')
        return jsonify({'error': f'Error API: {e.code} — {body}'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ──────────────────────────────────────────────
# EJECUCIÓN Y BENCHMARK DE SP
# ──────────────────────────────────────────────

@app.route('/optimizacion/parametros', methods=['POST'])
def obtener_parametros_sp():
    """Obtiene los parámetros de un SP desde information_schema."""
    active_conn = session.get('active_connection')
    if not active_conn:
        return jsonify({'error': 'Sin conexión activa'}), 400

    sp_name = request.json.get('nombre', '')
    motor   = active_conn.get('motor', '')
    db      = active_conn.get('base_datos', '')

    try:
        conn   = get_db_connection(active_conn)
        params = []

        if motor in ('MySQL', 'MariaDB'):
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT PARAMETER_NAME, DATA_TYPE, PARAMETER_MODE, ORDINAL_POSITION
                    FROM   information_schema.PARAMETERS
                    WHERE  SPECIFIC_SCHEMA = %s AND SPECIFIC_NAME = %s
                      AND  PARAMETER_MODE = 'IN'
                    ORDER  BY ORDINAL_POSITION
                """, (db, sp_name))
                rows = cur.fetchall()
                params = [{'nombre': r['PARAMETER_NAME'], 'tipo': r['DATA_TYPE']} for r in rows]

        elif motor == 'PostgreSQL':
            import psycopg2.extras
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT parameter_name, data_type
                    FROM   information_schema.parameters
                    WHERE  specific_schema = 'public' AND specific_name = %s
                      AND  parameter_mode = 'IN'
                    ORDER  BY ordinal_position
                """, (sp_name,))
                rows = cur.fetchall()
                params = [{'nombre': r['parameter_name'], 'tipo': r['data_type']} for r in rows]

        elif motor == 'SQL Server':
            cur = conn.cursor()
            cur.execute("""
                SELECT p.name AS nombre,
                       t.name AS tipo
                FROM   sys.parameters p
                JOIN   sys.types      t ON t.user_type_id = p.user_type_id
                JOIN   sys.procedures s ON s.object_id   = p.object_id
                WHERE  s.name = ? AND p.parameter_id > 0
                ORDER  BY p.parameter_id
            """, (sp_name,))
            params = [{'nombre': r[0], 'tipo': r[1]} for r in cur.fetchall()]

        conn.close()
        return jsonify({'parametros': params})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/optimizacion/ejecutar', methods=['POST'])
def ejecutar_sp():
    """Ejecuta un SP con parámetros y mide el tiempo."""
    import time as time_mod

    active_conn = session.get('active_connection')
    if not active_conn:
        return jsonify({'error': 'Sin conexión activa'}), 400

    data      = request.json
    sp_name   = data.get('nombre', '')
    parametros = data.get('parametros', {})   # {nombre: valor}
    motor     = active_conn.get('motor', '')

    try:
        conn = get_db_connection(active_conn)

        # Construir llamada al SP
        param_values = list(parametros.values())

        if motor in ('MySQL', 'MariaDB'):
            placeholders = ', '.join(['%s'] * len(param_values))
            sql = f"CALL `{sp_name}`({placeholders})"
        elif motor == 'PostgreSQL':
            placeholders = ', '.join(['%s'] * len(param_values))
            sql = f"CALL {sp_name}({placeholders})"
        elif motor == 'SQL Server':
            placeholders = ', '.join(['?'] * len(param_values))
            sql = f"EXEC {sp_name} {placeholders}"

        inicio = time_mod.perf_counter()

        if motor in ('MySQL', 'MariaDB'):
            with conn.cursor() as cur:
                cur.execute(sql, param_values)
                filas = cur.rowcount
        elif motor == 'PostgreSQL':
            with conn.cursor() as cur:
                cur.execute(sql, param_values)
                filas = cur.rowcount
        elif motor == 'SQL Server':
            cur = conn.cursor()
            cur.execute(sql, param_values)
            filas = cur.rowcount

        fin = time_mod.perf_counter()
        conn.commit()
        conn.close()

        tiempo_ms = round((fin - inicio) * 1000, 3)
        return jsonify({'tiempo_ms': tiempo_ms, 'filas_afectadas': filas, 'sql': sql})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/optimizacion/benchmark', methods=['POST'])
def benchmark_sp():
    """Crea el SP optimizado temporalmente, ejecuta ambos y compara tiempos."""
    import time as time_mod

    active_conn = session.get('active_connection')
    if not active_conn:
        return jsonify({'error': 'Sin conexión activa'}), 400

    data           = request.json
    sp_name        = data.get('nombre', '')
    parametros     = data.get('parametros', {})
    version_opt    = data.get('version_optimizada', '')
    motor          = active_conn.get('motor', '')
    iteraciones    = int(data.get('iteraciones', 3))

    if not version_opt:
        return jsonify({'error': 'No hay versión optimizada para comparar'}), 400

    sp_temp = f"{sp_name}_OPT_TEMP"
    param_values = list(parametros.values())

    def construir_exec(nombre):
        if motor in ('MySQL', 'MariaDB'):
            ph = ', '.join(['%s'] * len(param_values))
            return f"CALL `{nombre}`({ph})"
        elif motor == 'PostgreSQL':
            ph = ', '.join(['%s'] * len(param_values))
            return f"CALL {nombre}({ph})"
        elif motor == 'SQL Server':
            ph = ', '.join(['?'] * len(param_values))
            return f"EXEC {nombre} {ph}"

    try:
        conn = get_db_connection(active_conn)

        # ── Crear SP temporal con el código optimizado ──
        # Reemplazar nombre original por nombre temporal
        import re as _re
        codigo_temp = _re.sub(
            r'(CREATE\s+(?:OR\s+REPLACE\s+)?PROCEDURE\s+)(\[?dbo\]?\.\[?' + _re.escape(sp_name) + r'\]?|' + _re.escape(sp_name) + r')',
            r'\g<1>' + ('[dbo].[' + sp_temp + ']' if motor == 'SQL Server' else sp_temp),
            version_opt, count=1, flags=_re.IGNORECASE
        )

        if motor == 'SQL Server':
            cur = conn.cursor()
            # Eliminar si existe
            cur.execute(f"IF OBJECT_ID('{sp_temp}', 'P') IS NOT NULL DROP PROCEDURE [{sp_temp}]")
            conn.commit()
            cur.execute(codigo_temp)
            conn.commit()
        elif motor in ('MySQL', 'MariaDB'):
            with conn.cursor() as cur:
                cur.execute(f"DROP PROCEDURE IF EXISTS `{sp_temp}`")
                cur.execute(codigo_temp)
            conn.commit()
        elif motor == 'PostgreSQL':
            with conn.cursor() as cur:
                cur.execute(f"DROP PROCEDURE IF EXISTS {sp_temp}")
                cur.execute(codigo_temp)
            conn.commit()

        def leer_memoria_grant(cur, db, sp_nombre):
            """Lee memoria otorgada (KB) via sys.dm_exec_query_stats. Disponible desde
            SQL Server 2016 SP1 (backport a 2014 SP2 / 2012 SP3). Si el motor es mas
            antiguo o no tiene el permiso VIEW SERVER STATE, retorna None sin romper
            el resto del benchmark."""
            try:
                cur.execute("""
                    SELECT ISNULL(SUM(qs.execution_count), 0),
                           ISNULL(SUM(qs.total_grant_kb), 0),
                           ISNULL(MAX(qs.max_used_grant_kb), 0)
                    FROM sys.dm_exec_query_stats qs
                    CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
                    WHERE st.dbid = DB_ID(?) AND st.objectid = OBJECT_ID(?)
                """, (db, sp_nombre))
                row = cur.fetchone()
                return row[0], row[1], row[2]
            except Exception:
                return None, None, None

        def medir_sp_sqlserver(conn, sql, params, n, sp_nombre):
            """Mide tiempo, CPU, lecturas y memoria (KB) usando DMVs por SP."""
            tiempos = []
            cpu_list = []
            lecturas_list = []
            fisicas_list = []
            memoria_list = []       # KB de memoria otorgada, atribuible a esta ejecucion
            memoria_pico_list = []  # KB pico observado hasta el momento (no aislable por ejecucion)
            memoria_soportada = True
            db = active_conn.get('base_datos', '')

            for _ in range(n):
                cur = conn.cursor()

                # Leer stats ANTES para este SP especifico
                cur.execute("""
                    SELECT ISNULL(SUM(total_worker_time), 0),
                           ISNULL(SUM(total_logical_reads), 0),
                           ISNULL(SUM(total_physical_reads), 0),
                           ISNULL(SUM(execution_count), 0)
                    FROM sys.dm_exec_procedure_stats
                    WHERE database_id = DB_ID(?) AND object_id = OBJECT_ID(?)
                """, (db, sp_nombre))
                row = cur.fetchone()
                cpu_antes, lect_antes, fis_antes, exec_antes = row[0], row[1], row[2], row[3]

                mem_exec_antes, mem_grant_antes, mem_pico_antes = (None, None, None)
                if memoria_soportada:
                    mem_exec_antes, mem_grant_antes, mem_pico_antes = leer_memoria_grant(cur, db, sp_nombre)
                    if mem_exec_antes is None:
                        memoria_soportada = False  # el motor no soporta estas columnas; no reintentar

                # Ejecutar SP
                t0 = time_mod.perf_counter()
                cur.execute(sql, params)
                elapsed = round((time_mod.perf_counter() - t0) * 1000, 3)

                # Leer stats DESPUES
                cur.execute("""
                    SELECT ISNULL(SUM(total_worker_time), 0),
                           ISNULL(SUM(total_logical_reads), 0),
                           ISNULL(SUM(total_physical_reads), 0),
                           ISNULL(SUM(execution_count), 0)
                    FROM sys.dm_exec_procedure_stats
                    WHERE database_id = DB_ID(?) AND object_id = OBJECT_ID(?)
                """, (db, sp_nombre))
                row2 = cur.fetchone()
                cpu_desp, lect_desp, fis_desp, exec_desp = row2[0], row2[1], row2[2], row2[3]

                tiempos.append(elapsed)
                # Si el SP no estaba en cache antes, toda la diferencia es de esta ejecucion
                if exec_desp > exec_antes:
                    cpu_list.append(round((cpu_desp - cpu_antes) / 1000, 2))  # microseg a ms
                    lecturas_list.append(lect_desp - lect_antes)
                    fisicas_list.append(fis_desp - fis_antes)
                else:
                    cpu_list.append(0)
                    lecturas_list.append(0)
                    fisicas_list.append(0)

                if memoria_soportada:
                    mem_exec_desp, mem_grant_desp, mem_pico_desp = leer_memoria_grant(cur, db, sp_nombre)
                    if mem_exec_desp is not None and mem_exec_antes is not None and mem_exec_desp > mem_exec_antes:
                        memoria_list.append(max(0, mem_grant_desp - mem_grant_antes))
                    else:
                        memoria_list.append(0)
                    memoria_pico_list.append(mem_pico_desp or 0)

            if not memoria_soportada:
                memoria_list, memoria_pico_list = None, None  # el motor no expone esta informacion

            return tiempos, cpu_list, lecturas_list, fisicas_list, memoria_list, memoria_pico_list


        # ── Medir SP original ──
        sql_orig = construir_exec(sp_name)
        tiempos_orig = []
        cpu_orig = []
        lecturas_orig = []
        fisicas_orig = []
        memoria_orig = []
        memoria_pico_orig = []

        if motor == 'SQL Server':
            tiempos_orig, cpu_orig, lecturas_orig, fisicas_orig, memoria_orig, memoria_pico_orig = medir_sp_sqlserver(
                conn, sql_orig, param_values, iteraciones, sp_name)
        else:
            for _ in range(iteraciones):
                t0 = time_mod.perf_counter()
                with conn.cursor() as cur:
                    cur.execute(sql_orig, param_values)
                tiempos_orig.append(round((time_mod.perf_counter() - t0) * 1000, 3))

        # ── Medir SP optimizado ──
        sql_opt = construir_exec(sp_temp)
        tiempos_opt = []
        cpu_opt = []
        lecturas_opt = []
        fisicas_opt = []
        memoria_opt = []
        memoria_pico_opt = []

        if motor == 'SQL Server':
            tiempos_opt, cpu_opt, lecturas_opt, fisicas_opt, memoria_opt, memoria_pico_opt = medir_sp_sqlserver(
                conn, sql_opt, param_values, iteraciones, sp_temp)
        else:
            for _ in range(iteraciones):
                t0 = time_mod.perf_counter()
                with conn.cursor() as cur:
                    cur.execute(sql_opt, param_values)
                tiempos_opt.append(round((time_mod.perf_counter() - t0) * 1000, 3))

        # ── Eliminar SP temporal ──
        if motor == 'SQL Server':
            cur = conn.cursor()
            cur.execute(f"IF OBJECT_ID('{sp_temp}', 'P') IS NOT NULL DROP PROCEDURE [{sp_temp}]")
            conn.commit()
        elif motor in ('MySQL', 'MariaDB'):
            with conn.cursor() as cur:
                cur.execute(f"DROP PROCEDURE IF EXISTS `{sp_temp}`")
            conn.commit()
        elif motor == 'PostgreSQL':
            with conn.cursor() as cur:
                cur.execute(f"DROP PROCEDURE IF EXISTS {sp_temp}")
            conn.commit()

        conn.close()

        avg_orig = round(sum(tiempos_orig) / len(tiempos_orig), 3)
        avg_opt  = round(sum(tiempos_opt)  / len(tiempos_opt),  3)
        diff_pct = round(((avg_orig - avg_opt) / avg_orig) * 100, 1) if avg_orig > 0 else 0

        # Metricas SQL Server
        avg_cpu_orig     = round(sum(cpu_orig)      / len(cpu_orig),      3) if cpu_orig      else 0
        avg_cpu_opt      = round(sum(cpu_opt)       / len(cpu_opt),       3) if cpu_opt       else 0
        avg_lect_orig    = round(sum(lecturas_orig)  / len(lecturas_orig), 1) if lecturas_orig  else 0
        avg_lect_opt     = round(sum(lecturas_opt)   / len(lecturas_opt),  1) if lecturas_opt   else 0
        avg_fis_orig     = round(sum(fisicas_orig)   / len(fisicas_orig),  1) if fisicas_orig   else 0
        avg_fis_opt      = round(sum(fisicas_opt)    / len(fisicas_opt),   1) if fisicas_opt    else 0
        diff_cpu_pct     = round(((avg_cpu_orig  - avg_cpu_opt)  / avg_cpu_orig)  * 100, 1) if avg_cpu_orig  > 0 else 0
        diff_lect_pct    = round(((avg_lect_orig - avg_lect_opt) / avg_lect_orig) * 100, 1) if avg_lect_orig > 0 else 0

        # Memoria (KB) - None si el motor no soporta las columnas de memoria de la DMV
        memoria_soportada = memoria_orig is not None and memoria_opt is not None
        if memoria_soportada:
            avg_mem_orig      = round(sum(memoria_orig) / len(memoria_orig), 1) if memoria_orig else 0
            avg_mem_opt       = round(sum(memoria_opt)  / len(memoria_opt),  1) if memoria_opt  else 0
            pico_mem_orig     = max(memoria_pico_orig) if memoria_pico_orig else 0
            pico_mem_opt      = max(memoria_pico_opt)  if memoria_pico_opt  else 0
            diff_mem_pct      = round(((avg_mem_orig - avg_mem_opt) / avg_mem_orig) * 100, 1) if avg_mem_orig > 0 else 0
        else:
            avg_mem_orig = avg_mem_opt = pico_mem_orig = pico_mem_opt = diff_mem_pct = None

        # Guardar benchmark en historial
        historial = load_historial()
        for item in historial:
            if item['sp_name'] == sp_name and item['tipo'] == 'optimizacion':
                item['datos']['benchmark'] = {
                    'promedio_original':   avg_orig,
                    'promedio_optimizado': avg_opt,
                    'diferencia_pct':      diff_pct,
                    'ganancia':            avg_orig > avg_opt,
                    'iteraciones':         iteraciones,
                    'tiempos_original':    tiempos_orig,
                    'tiempos_optimizado':  tiempos_opt,
                    'cpu_original':        avg_cpu_orig,
                    'cpu_optimizado':      avg_cpu_opt,
                    'lecturas_original':   avg_lect_orig,
                    'lecturas_optimizado': avg_lect_opt,
                    'memoria_original':    avg_mem_orig,
                    'memoria_optimizado':  avg_mem_opt,
                    'memoria_pico_original':   pico_mem_orig,
                    'memoria_pico_optimizado': pico_mem_opt,
                    'memoria_soportada':   memoria_soportada,
                }
                break
        save_historial(historial)

        return jsonify({
            'sp_original':        sp_name,
            'sp_optimizado':      sp_temp,
            'iteraciones':        iteraciones,
            'tiempos_original':   tiempos_orig,
            'tiempos_optimizado': tiempos_opt,
            'promedio_original':  avg_orig,
            'promedio_optimizado': avg_opt,
            'diferencia_pct':     diff_pct,
            'ganancia':           avg_orig > avg_opt,
            'cpu_original':       avg_cpu_orig,
            'cpu_optimizado':     avg_cpu_opt,
            'diff_cpu_pct':       diff_cpu_pct,
            'lecturas_original':  avg_lect_orig,
            'lecturas_optimizado': avg_lect_opt,
            'diff_lect_pct':      diff_lect_pct,
            'fisicas_original':   avg_fis_orig,
            'fisicas_optimizado': avg_fis_opt,
            'memoria_original':   avg_mem_orig,
            'memoria_optimizado': avg_mem_opt,
            'diff_mem_pct':       diff_mem_pct,
            'memoria_pico_original':   pico_mem_orig,
            'memoria_pico_optimizado': pico_mem_opt,
            'memoria_soportada':  memoria_soportada
        })

    except Exception as e:
        # Intentar limpiar SP temporal si algo falló
        try:
            conn2 = get_db_connection(active_conn)
            if motor == 'SQL Server':
                cur2 = conn2.cursor()
                cur2.execute(f"IF OBJECT_ID('{sp_temp}', 'P') IS NOT NULL DROP PROCEDURE [{sp_temp}]")
                conn2.commit()
            conn2.close()
        except:
            pass
        return jsonify({'error': str(e)}), 500


# ──────────────────────────────────────────────
# EXPORTAR A PDF
# ──────────────────────────────────────────────
@app.route('/exportar/anomalias', methods=['POST'])
def exportar_anomalias_pdf():
    data        = request.json
    sp_name     = data.get('sp_name', 'SP')
    analisis    = data.get('analisis', {})
    active_conn = session.get('active_connection', {})
    from datetime import datetime
    fecha = datetime.now().strftime('%d/%m/%Y %H:%M')
    html = generar_html_anomalias(sp_name, analisis, active_conn, fecha)
    return jsonify({'html': html})


@app.route('/exportar/optimizacion', methods=['POST'])
def exportar_optimizacion_pdf():
    data        = request.json
    sp_name     = data.get('sp_name', 'SP')
    resultado   = data.get('resultado', {})
    benchmark   = data.get('benchmark', None)
    active_conn = session.get('active_connection', {})
    from datetime import datetime
    fecha = datetime.now().strftime('%d/%m/%Y %H:%M')
    html = generar_html_optimizacion(sp_name, resultado, benchmark, active_conn, fecha)
    return jsonify({'html': html})


def generar_html_anomalias(sp_name, analisis, conn_info, fecha):
    nivel = analisis.get('nivel_riesgo', 'N/A')
    score = analisis.get('puntuacion_calidad', 0)
    resumen = analisis.get('resumen', '')
    conclusiones = analisis.get('conclusiones', '')
    anomalias = analisis.get('anomalias', [])
    color_riesgo = {'ALTO':'#f85149','MEDIO':'#ffa735','BAJO':'#ffd700','SIN RIESGO':'#00c6a7'}.get(nivel,'#888')
    color_score  = '#00c6a7' if score >= 75 else '#ffa735' if score >= 50 else '#f85149'
    tipo_colors  = {'SEGURIDAD':'#f85149','RENDIMIENTO':'#ffa735','LOGICA':'#a78bfa','BUENAS_PRACTICAS':'#58a6ff'}
    sev_colors   = {'ALTA':'#f85149','MEDIA':'#ffa735','BAJA':'#ffd700'}

    rows = ''
    for i, a in enumerate(anomalias, 1):
        tc = tipo_colors.get(a.get('tipo',''), '#888')
        sc = sev_colors.get(a.get('severidad',''), '#888')
        linea = a.get('linea_aproximada','')
        linea_html = f"<div style='background:#1a1a2e;color:#e6edf3;padding:6px 10px;border-radius:4px;font-family:monospace;font-size:11px;margin-bottom:8px'>{linea}</div>" if linea else ''
        rows += f"""<div style="margin-bottom:16px;border-left:4px solid {tc};padding:12px 16px;background:#f8f9fa;border-radius:0 8px 8px 0">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
<strong style="color:#1a1a2e;font-size:13px">{i}. {a.get('titulo','')}</strong>
<div><span style="background:{tc}22;color:{tc};border:1px solid {tc};padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700;margin-right:4px">{a.get('tipo','')}</span>
<span style="background:{sc}22;color:{sc};border:1px solid {sc};padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700">{a.get('severidad','')}</span></div></div>
<p style="color:#444;font-size:12px;margin:0 0 8px">{a.get('descripcion','')}</p>
{linea_html}<div style="color:#00875a;font-size:12px"><strong>Recomendacion:</strong> {a.get('recomendacion','')}</div></div>"""

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<style>*{{margin:0;padding:0;box-sizing:border-box}}body{{font-family:'Segoe UI',Arial,sans-serif;color:#1a1a2e;background:#fff;padding:32px}}
.hdr{{background:linear-gradient(135deg,#1a1a2e,#16213e);color:#fff;padding:24px 28px;border-radius:12px;margin-bottom:24px}}
.hdr h1{{font-size:20px;margin-bottom:4px}}.hdr p{{font-size:12px;opacity:.7}}
.grid{{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-bottom:20px}}
.box{{background:#f8f9fa;border-radius:8px;padding:14px;text-align:center;border:1px solid #e9ecef}}
.val{{font-size:28px;font-weight:700;line-height:1}}.lbl{{font-size:10px;color:#666;text-transform:uppercase;letter-spacing:.08em;margin-top:4px}}
.sec{{margin-bottom:20px}}.sec-t{{font-size:14px;font-weight:700;color:#1a1a2e;border-bottom:2px solid #00c6a7;padding-bottom:6px;margin-bottom:12px}}
.footer{{margin-top:32px;padding-top:16px;border-top:1px solid #e9ecef;font-size:11px;color:#888;text-align:center}}</style>
</head><body>
<div class="hdr"><h1>Informe de Deteccion de Anomalias</h1>
<p>SP: <strong>{sp_name}</strong> | BD: <strong>{conn_info.get('base_datos','')}</strong> | Motor: <strong>{conn_info.get('motor','')}</strong></p>
<p style="margin-top:4px">Fecha: {fecha} | Servidor: {conn_info.get('host','')}</p></div>
<div class="grid">
<div class="box"><div class="val" style="color:{color_score}">{score}</div><div class="lbl">Puntuacion Calidad</div></div>
<div class="box"><div class="val" style="color:{color_riesgo};font-size:18px">{nivel}</div><div class="lbl">Nivel de Riesgo</div></div>
<div class="box"><div class="val" style="color:#a78bfa">{len(anomalias)}</div><div class="lbl">Anomalias Detectadas</div></div>
</div>
<div class="sec"><div class="sec-t">Resumen</div><p style="font-size:13px;color:#444;line-height:1.6">{resumen}</p></div>
<div class="sec"><div class="sec-t">Anomalias Detectadas ({len(anomalias)})</div>
{rows if rows else '<p style="color:#888;font-size:13px">No se detectaron anomalias.</p>'}</div>
<div class="sec"><div class="sec-t">Conclusiones</div><p style="font-size:13px;color:#444;line-height:1.6">{conclusiones}</p></div>
<div class="footer">Generado por DB System | Analisis con IA (Claude - Anthropic) | {fecha}</div>
</body></html>"""


def generar_html_optimizacion(sp_name, resultado, benchmark, conn_info, fecha):
    score_act = resultado.get('puntuacion_actual', 0)
    score_opt = resultado.get('puntuacion_optimizada', 0)
    mejora    = resultado.get('mejora_estimada', '')
    resumen   = resultado.get('resumen', '')
    conclusiones = resultado.get('conclusiones', '')
    opts      = resultado.get('optimizaciones', [])
    indices   = resultado.get('indices_sugeridos', [])
    version   = resultado.get('version_optimizada', '')
    cat_colors = {'INDICES':'#00c6a7','REESCRITURA':'#a78bfa','ESTRUCTURA':'#58a6ff','RENDIMIENTO':'#ffa735','MEMORIA':'#f85149'}
    imp_colors = {'ALTO':'#f85149','MEDIO':'#ffa735','BAJO':'#ffd700'}

    rows_opts = ''
    for i, o in enumerate(opts, 1):
        cc = cat_colors.get(o.get('categoria',''), '#888')
        ic = imp_colors.get(o.get('impacto',''), '#888')
        orig = o.get('codigo_original','')
        mej  = o.get('codigo_mejorado','')
        comp = f"<div style='display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:8px'><div><div style='font-size:10px;color:#f85149;font-weight:700;margin-bottom:3px'>ORIGINAL</div><div style='background:#1a1a2e;color:#f85149;padding:6px 8px;border-radius:4px;font-family:monospace;font-size:10px'>{orig}</div></div><div><div style='font-size:10px;color:#00c6a7;font-weight:700;margin-bottom:3px'>MEJORADO</div><div style='background:#1a1a2e;color:#00c6a7;padding:6px 8px;border-radius:4px;font-family:monospace;font-size:10px'>{mej}</div></div></div>" if (orig or mej) else ''
        rows_opts += f"""<div style="margin-bottom:16px;border-left:4px solid {cc};padding:12px 16px;background:#f8f9fa;border-radius:0 8px 8px 0">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
<strong style="color:#1a1a2e;font-size:13px">{i}. {o.get('titulo','')}</strong>
<div><span style="background:{cc}22;color:{cc};border:1px solid {cc};padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700;margin-right:4px">{o.get('categoria','')}</span>
<span style="background:{ic}22;color:{ic};border:1px solid {ic};padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700">{o.get('impacto','')}</span></div></div>
<p style="color:#444;font-size:12px;margin:0 0 8px">{o.get('descripcion','')}</p>
{comp}<div style="color:#00875a;font-size:12px"><strong>Beneficio:</strong> {o.get('beneficio','')}</div></div>"""

    rows_idx = ''.join(f"<tr><td style='padding:8px 10px;font-family:monospace;font-size:12px'>{x.get('tabla','')}</td><td style='padding:8px 10px;color:#a78bfa;font-family:monospace;font-size:12px'>{x.get('columnas','')}</td><td style='padding:8px 10px'><span style='background:#a78bfa22;color:#a78bfa;padding:2px 8px;border-radius:8px;font-size:11px'>{x.get('tipo','')}</span></td><td style='padding:8px 10px;font-size:12px;color:#444'>{x.get('razon','')}</td></tr>" for x in indices)

    bench_html = ''
    if benchmark:
        orig_ms  = benchmark.get('promedio_original', 0)
        opt_ms   = benchmark.get('promedio_optimizado', 0)
        diff     = benchmark.get('diferencia_pct', 0)
        ganancia = benchmark.get('ganancia', False)
        col_diff = '#00c6a7' if ganancia else '#f85149'
        filas_b  = ''.join(f"<tr><td style='padding:6px 10px;text-align:center'>{i+1}</td><td style='padding:6px 10px;color:#f85149;font-family:monospace;text-align:center'>{to} ms</td><td style='padding:6px 10px;color:#00c6a7;font-family:monospace;text-align:center'>{top} ms</td><td style='padding:6px 10px;color:{'#00c6a7' if (to-top)>0 else '#f85149'};font-family:monospace;text-align:center'>{round(to-top,3)} ms</td></tr>" for i,(to,top) in enumerate(zip(benchmark.get('tiempos_original',[]),benchmark.get('tiempos_optimizado',[]))))
        cpu_orig_b   = benchmark.get('cpu_original', 0)
        cpu_opt_b    = benchmark.get('cpu_optimizado', 0)
        diff_cpu_b   = benchmark.get('diff_cpu_pct', 0)
        lect_orig_b  = benchmark.get('lecturas_original', 0)
        lect_opt_b   = benchmark.get('lecturas_optimizado', 0)
        diff_lect_b  = benchmark.get('diff_lect_pct', 0)
        fis_orig_b   = benchmark.get('fisicas_original', 0)
        fis_opt_b    = benchmark.get('fisicas_optimizado', 0)

        metricas_html = ""
        if cpu_orig_b or lect_orig_b:
            metricas_html = f"""
<div style="margin-top:16px">
  <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.08em;color:#666;margin-bottom:10px;font-weight:600">
    Metricas del Motor SQL Server
  </div>
  <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px">
    <div style="background:#f8f9fa;border:1px solid rgba(139,92,246,0.2);border-radius:8px;padding:10px;text-align:center">
      <div style="font-size:10px;color:#a78bfa;font-weight:600;margin-bottom:6px">CPU (Worker Time)</div>
      <div style="display:flex;justify-content:space-around;align-items:center">
        <div><div style="font-size:16px;font-weight:700;color:#f85149">{cpu_orig_b} ms</div><div style="font-size:9px;color:#666">Original</div></div>
        <div style="color:#999">→</div>
        <div><div style="font-size:16px;font-weight:700;color:#00a67e">{cpu_opt_b} ms</div><div style="font-size:9px;color:#666">Optimizado</div></div>
      </div>
      <div style="font-size:11px;font-weight:700;color:{'#00a67e' if diff_cpu_b>=0 else '#f85149'};margin-top:4px">{'+' if diff_cpu_b>0 else ''}{diff_cpu_b}%</div>
    </div>
    <div style="background:#f8f9fa;border:1px solid rgba(56,139,253,0.2);border-radius:8px;padding:10px;text-align:center">
      <div style="font-size:10px;color:#3a7bd5;font-weight:600;margin-bottom:6px">Lecturas Logicas</div>
      <div style="display:flex;justify-content:space-around;align-items:center">
        <div><div style="font-size:16px;font-weight:700;color:#f85149">{lect_orig_b}</div><div style="font-size:9px;color:#666">Original</div></div>
        <div style="color:#999">→</div>
        <div><div style="font-size:16px;font-weight:700;color:#00a67e">{lect_opt_b}</div><div style="font-size:9px;color:#666">Optimizado</div></div>
      </div>
      <div style="font-size:11px;font-weight:700;color:{'#00a67e' if diff_lect_b>=0 else '#f85149'};margin-top:4px">{'+' if diff_lect_b>0 else ''}{diff_lect_b}%</div>
    </div>
    <div style="background:#f8f9fa;border:1px solid rgba(255,167,53,0.2);border-radius:8px;padding:10px;text-align:center">
      <div style="font-size:10px;color:#ffa735;font-weight:600;margin-bottom:6px">Lecturas Fisicas</div>
      <div style="display:flex;justify-content:space-around;align-items:center">
        <div><div style="font-size:16px;font-weight:700;color:#f85149">{fis_orig_b}</div><div style="font-size:9px;color:#666">Original</div></div>
        <div style="color:#999">→</div>
        <div><div style="font-size:16px;font-weight:700;color:#00a67e">{fis_opt_b}</div><div style="font-size:9px;color:#666">Optimizado</div></div>
      </div>
      <div style="font-size:9px;color:#666;margin-top:4px">accesos a disco</div>
    </div>
  </div>
</div>"""

        bench_html = f"""<div class="sec"><div class="sec-t">Resultado de Benchmark Real</div>
<div class="grid" style="margin-bottom:16px">
<div class="box" style="border-color:#f8514933"><div class="val" style="color:#f85149">{orig_ms}</div><div class="lbl">ms Original</div></div>
<div class="box" style="border-color:#00c6a733"><div class="val" style="color:#00c6a7">{opt_ms}</div><div class="lbl">ms Optimizado</div></div>
<div class="box" style="border-color:#a78bfa33"><div class="val" style="color:{col_diff}">{'+' if diff>0 else ''}{diff}%</div><div class="lbl">Diferencia Real</div></div>
</div>{metricas_html}
<table style="width:100%;border-collapse:collapse;font-size:12px">
<thead><tr style="background:#f8f9fa"><th style="padding:8px 10px;border-bottom:2px solid #e9ecef;text-align:center">Iter.</th><th style="padding:8px 10px;color:#f85149;border-bottom:2px solid #e9ecef">Original</th><th style="padding:8px 10px;color:#00c6a7;border-bottom:2px solid #e9ecef">Optimizado</th><th style="padding:8px 10px;color:#a78bfa;border-bottom:2px solid #e9ecef">Diferencia</th></tr></thead>
<tbody>{filas_b}</tbody>
<tfoot><tr style="background:#f8f9fa;font-weight:700"><td style="padding:8px 10px;text-align:center">Prom.</td><td style="padding:8px 10px;color:#f85149;font-family:monospace">{orig_ms} ms</td><td style="padding:8px 10px;color:#00c6a7;font-family:monospace">{opt_ms} ms</td><td style="padding:8px 10px;color:{col_diff};font-family:monospace">{'+' if diff>0 else ''}{diff}%</td></tr></tfoot>
</table></div>"""

    idx_html = f"""<div class="sec"><div class="sec-t">Indices Sugeridos ({len(indices)})</div>
<table style="width:100%;border-collapse:collapse"><thead><tr><th style="background:#f8f9fa;padding:8px 10px;border-bottom:2px solid #e9ecef;font-size:12px">Tabla</th><th style="background:#f8f9fa;padding:8px 10px;border-bottom:2px solid #e9ecef;font-size:12px">Columnas</th><th style="background:#f8f9fa;padding:8px 10px;border-bottom:2px solid #e9ecef;font-size:12px">Tipo</th><th style="background:#f8f9fa;padding:8px 10px;border-bottom:2px solid #e9ecef;font-size:12px">Razon</th></tr></thead><tbody>{rows_idx}</tbody></table></div>""" if indices else ''

    ver_html = f"""<div class="sec"><div class="sec-t">Version Optimizada del SP</div>
<pre style="background:#1a1a2e;color:#e6edf3;padding:12px;border-radius:6px;font-size:11px;overflow-x:auto;white-space:pre-wrap;word-break:break-word">{version}</pre></div>""" if version else ''

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<style>*{{margin:0;padding:0;box-sizing:border-box}}body{{font-family:'Segoe UI',Arial,sans-serif;color:#1a1a2e;background:#fff;padding:32px}}
.hdr{{background:linear-gradient(135deg,#1a1a2e,#16213e);color:#fff;padding:24px 28px;border-radius:12px;margin-bottom:24px}}
.hdr h1{{font-size:20px;margin-bottom:4px}}.hdr p{{font-size:12px;opacity:.7}}
.grid{{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-bottom:20px}}
.box{{background:#f8f9fa;border-radius:8px;padding:14px;text-align:center;border:1px solid #e9ecef}}
.val{{font-size:28px;font-weight:700;line-height:1}}.lbl{{font-size:10px;color:#666;text-transform:uppercase;letter-spacing:.08em;margin-top:4px}}
.sec{{margin-bottom:20px}}.sec-t{{font-size:14px;font-weight:700;color:#1a1a2e;border-bottom:2px solid #a78bfa;padding-bottom:6px;margin-bottom:12px}}
.footer{{margin-top:32px;padding-top:16px;border-top:1px solid #e9ecef;font-size:11px;color:#888;text-align:center}}</style>
</head><body>
<div class="hdr"><h1>Informe de Optimizacion SQL</h1>
<p>SP: <strong>{sp_name}</strong> | BD: <strong>{conn_info.get('base_datos','')}</strong> | Motor: <strong>{conn_info.get('motor','')}</strong></p>
<p style="margin-top:4px">Fecha: {fecha} | Servidor: {conn_info.get('host','')}</p></div>
<div class="grid">
<div class="box"><div class="val" style="color:#f85149">{score_act}</div><div class="lbl">Rendimiento Actual</div></div>
<div class="box"><div class="val" style="color:#00c6a7">{score_opt}</div><div class="lbl">Rendimiento Optimizado</div></div>
<div class="box"><div class="val" style="color:#a78bfa">{len(opts)}</div><div class="lbl">Optimizaciones</div></div>
</div>
<div class="sec"><div class="sec-t">Resumen</div><p style="font-size:13px;color:#444;line-height:1.6">{resumen}</p>
<div style="margin-top:8px;display:inline-block;background:#a78bfa22;color:#a78bfa;border:1px solid #a78bfa;padding:4px 14px;border-radius:20px;font-size:12px;font-weight:700">Mejora estimada: {mejora}</div></div>
<div class="sec"><div class="sec-t">Optimizaciones Sugeridas ({len(opts)})</div>
{rows_opts if rows_opts else '<p style="color:#888;font-size:13px">No se sugirieron optimizaciones.</p>'}</div>
{idx_html}{bench_html}{ver_html}
<div class="sec"><div class="sec-t">Conclusiones</div><p style="font-size:13px;color:#444;line-height:1.6">{conclusiones}</p></div>
<div class="footer">Generado por DB System | Analisis con IA (Claude - Anthropic) | {fecha}</div>
</body></html>"""


# ──────────────────────────────────────────────
# HISTORIAL DE ANALISIS
# ──────────────────────────────────────────────
@app.route('/historial')
def historial():
    active_conn = session.get('active_connection', None)
    items       = load_historial()
    total       = len(items)
    anomalias_c = sum(1 for i in items if i['tipo'] == 'anomalias')
    optim_c     = sum(1 for i in items if i['tipo'] == 'optimizacion')
    return render_template('historial.html',
                           active_connection=active_conn,
                           items=items, total=total,
                           anomalias_c=anomalias_c, optim_c=optim_c,
                           page='historial')


@app.route('/historial/detalle/<int:item_id>')
def historial_detalle(item_id):
    active_conn = session.get('active_connection', None)
    items = load_historial()
    item  = next((i for i in items if i['id'] == item_id), None)
    if not item:
        flash('Registro no encontrado.', 'warning')
        return redirect(url_for('historial'))
    return render_template('historial_detalle.html',
                           active_connection=active_conn,
                           item=item, page='historial')


@app.route('/historial/eliminar/<int:item_id>', methods=['POST', 'GET'])
def historial_eliminar(item_id):
    items = [i for i in load_historial() if i['id'] != item_id]
    save_historial(items)
    flash('Registro eliminado.', 'warning')
    return redirect(url_for('historial'))

@app.route('/historial/limpiar', methods=['POST', 'GET'])
def historial_limpiar():
    save_historial([])
    flash('Historial limpiado correctamente.', 'success')
    return redirect(url_for('historial'))


@app.route('/historial/exportar/<int:item_id>', methods=['GET'])
def historial_exportar(item_id):
    items = load_historial()
    item  = next((i for i in items if i['id'] == item_id), None)
    if not item:
        return jsonify({'error': 'No encontrado'}), 404
    conn_info = {'base_datos': item['bd'], 'motor': item['motor'], 'host': item['host']}
    if item['tipo'] == 'anomalias':
        html = generar_html_anomalias(item['sp_name'], item['datos'], conn_info, item['fecha'])
    else:
        benchmark = item['datos'].get('benchmark', None)
        html = generar_html_optimizacion(item['sp_name'], item['datos'], benchmark, conn_info, item['fecha'])
    return jsonify({'html': html})


@app.route('/historial/exportar_excel', methods=['GET'])
def historial_exportar_excel():
    from datetime import datetime
    import io
    items = load_historial()
    if not items:
        flash('No hay datos en el historial para exportar.', 'warning')
        return redirect(url_for('historial'))

    bds    = sorted(set(i.get('bd', '') for i in items if i.get('bd')))
    motores = sorted(set(i.get('motor', '') for i in items if i.get('motor')))
    meta = {
        'fecha_generacion': datetime.now().strftime('%d/%m/%Y %H:%M'),
        'bd':    bds[0] if len(bds) == 1 else (', '.join(bds) if bds else 'N/D'),
        'motor': motores[0] if len(motores) == 1 else (', '.join(motores) if motores else 'N/D'),
    }

    wb = construir_excel_historial(items, meta)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"DBSystem_Reporte_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(buf, as_attachment=True, download_name=filename,
                      mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ──────────────────────────────────────────────
# GENERADOR DE REPORTE EXCEL (tablas, formulas y graficos nativos
# a partir del historial, pensado para uso academico / tesis)
# ──────────────────────────────────────────────
def construir_excel_historial(historial, meta):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.chart import BarChart, PieChart, ScatterChart, Reference, Series
    from openpyxl.chart.label import DataLabelList
    from openpyxl.utils import get_column_letter

    NAVY  = '1A1A2E'
    LIGHT = 'F2F2F2'
    FONT_TITLE  = Font(name='Arial', size=14, bold=True, color='FFFFFF')
    FONT_HEADER = Font(name='Arial', size=10, bold=True, color='FFFFFF')
    FONT_LABEL  = Font(name='Arial', size=10, bold=True, color=NAVY)
    FONT_NORMAL = Font(name='Arial', size=10, color='000000')
    FILL_TITLE  = PatternFill('solid', fgColor=NAVY)
    FILL_HEADER = PatternFill('solid', fgColor='4A4A68')
    FILL_ALT    = PatternFill('solid', fgColor=LIGHT)
    THIN   = Side(style='thin', color='CCCCCC')
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

    def _sheet_title(ws, text, span, row=1):
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=span)
        c = ws.cell(row=row, column=1, value=text)
        c.font = FONT_TITLE
        c.fill = FILL_TITLE
        c.alignment = Alignment(horizontal='left', vertical='center', indent=1)
        ws.row_dimensions[row].height = 26

    def _headers(ws, row, headers):
        for i, h in enumerate(headers, start=1):
            c = ws.cell(row=row, column=i, value=h)
            c.font = FONT_HEADER
            c.fill = FILL_HEADER
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            c.border = BORDER

    def _autofit(ws, widths):
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

    wb = Workbook()
    anom_items = [h for h in historial if h.get('tipo') == 'anomalias']
    opt_items  = [h for h in historial if h.get('tipo') == 'optimizacion']

    # ── Anomalias_Detalle (una fila por anomalia individual, base de pivotes) ──
    wsD = wb.active
    wsD.title = 'Anomalias_Detalle'
    _headers(wsD, 1, ['Fecha', 'SP', 'Motor', 'Categoria', 'Severidad', 'Titulo'])
    r = 2
    for it in anom_items:
        datos = it.get('datos', {})
        for a in (datos.get('anomalias') or []):
            wsD.cell(row=r, column=1, value=it.get('fecha', ''))
            wsD.cell(row=r, column=2, value=it.get('sp_name', ''))
            wsD.cell(row=r, column=3, value=it.get('motor', ''))
            wsD.cell(row=r, column=4, value=a.get('tipo', ''))
            wsD.cell(row=r, column=5, value=a.get('severidad', ''))
            wsD.cell(row=r, column=6, value=a.get('titulo', ''))
            r += 1
    n_detalle = r - 1
    _autofit(wsD, [18, 26, 12, 16, 12, 40])
    wsD.freeze_panes = 'A2'

    # ── Anomalias (una fila por analisis) ──
    wsA = wb.create_sheet('Anomalias')
    _sheet_title(wsA, 'Detalle de Detecciones de Anomalias', 8)
    _headers(wsA, 3, ['Fecha', 'Stored Procedure', 'Motor', 'Base de Datos', 'Nivel de Riesgo',
                       'N Anomalias', 'Puntuacion Calidad (0-100)', 'Categorias Detectadas'])
    r = 4
    for it in anom_items:
        datos = it.get('datos', {})
        anomalias = datos.get('anomalias') or []
        cats = sorted(set(a.get('tipo', '') for a in anomalias if a.get('tipo')))
        wsA.cell(row=r, column=1, value=it.get('fecha', ''))
        wsA.cell(row=r, column=2, value=it.get('sp_name', ''))
        wsA.cell(row=r, column=3, value=it.get('motor', ''))
        wsA.cell(row=r, column=4, value=it.get('bd', ''))
        wsA.cell(row=r, column=5, value=datos.get('nivel_riesgo', ''))
        wsA.cell(row=r, column=6, value=len(anomalias))
        wsA.cell(row=r, column=7, value=datos.get('puntuacion_calidad', None))
        wsA.cell(row=r, column=8, value=', '.join(cats) if cats else '-')
        r += 1
    n_anom_rows = r - 1
    for rr in range(4, r):
        if rr % 2 == 0:
            for cc in range(1, 9):
                wsA.cell(row=rr, column=cc).fill = FILL_ALT
        for cc in range(1, 9):
            wsA.cell(row=rr, column=cc).border = BORDER
            wsA.cell(row=rr, column=cc).font = FONT_NORMAL
    _autofit(wsA, [18, 26, 12, 14, 15, 12, 20, 30])

    piv_row = r + 2
    wsA.cell(row=piv_row, column=1, value='Distribucion por Nivel de Riesgo').font = FONT_LABEL
    piv_row += 1
    _headers(wsA, piv_row, ['Nivel', 'Cantidad'])
    piv_data_start = piv_row + 1
    niveles = ['ALTO', 'MEDIO', 'BAJO', 'SIN RIESGO']
    for i, niv in enumerate(niveles):
        rr = piv_data_start + i
        wsA.cell(row=rr, column=1, value=niv).font = FONT_NORMAL
        wsA.cell(row=rr, column=2,
                 value=(f'=COUNTIF(E4:E{n_anom_rows},A{rr})' if n_anom_rows >= 4 else 0)).font = FONT_NORMAL
        wsA.cell(row=rr, column=1).border = BORDER
        wsA.cell(row=rr, column=2).border = BORDER
    piv_riesgo_end = piv_data_start + len(niveles) - 1

    piv2_row = piv_riesgo_end + 3
    wsA.cell(row=piv2_row, column=1, value='Distribucion por Categoria y Severidad').font = FONT_LABEL
    piv2_row += 1
    _headers(wsA, piv2_row, ['Categoria', 'ALTA', 'MEDIA', 'BAJA'])
    cats_all = ['SEGURIDAD', 'RENDIMIENTO', 'LOGICA', 'BUENAS_PRACTICAS']
    sevs_all = ['ALTA', 'MEDIA', 'BAJA']
    cat_data_start = piv2_row + 1
    for i, cat in enumerate(cats_all):
        rr = cat_data_start + i
        wsA.cell(row=rr, column=1, value=cat).font = FONT_NORMAL
        wsA.cell(row=rr, column=1).border = BORDER
        for j, sev in enumerate(sevs_all):
            col = 2 + j
            if n_detalle >= 2:
                f = (f'=COUNTIFS(Anomalias_Detalle!$D$2:$D${n_detalle},$A{rr},'
                     f'Anomalias_Detalle!$E$2:$E${n_detalle},{get_column_letter(col)}${piv2_row})')
            else:
                f = 0
            wsA.cell(row=rr, column=col, value=f).font = FONT_NORMAL
            wsA.cell(row=rr, column=col).border = BORDER
    cat_data_end = cat_data_start + len(cats_all) - 1

    stat_row = cat_data_end + 3
    wsA.cell(row=stat_row, column=1, value='Puntuacion de Calidad promedio').font = FONT_LABEL
    wsA.cell(row=stat_row, column=2,
             value=(f'=ROUND(AVERAGE(G4:G{n_anom_rows}),1)' if n_anom_rows >= 4 else 'N/A'))

    bar1 = BarChart()
    bar1.title = 'Distribucion por Nivel de Riesgo'
    bar1.y_axis.title = 'Cantidad de analisis'
    bar1.style = 10
    bar1.add_data(Reference(wsA, min_col=2, min_row=piv_data_start - 1, max_row=piv_riesgo_end), titles_from_data=True)
    bar1.set_categories(Reference(wsA, min_col=1, min_row=piv_data_start, max_row=piv_riesgo_end))
    bar1.width, bar1.height = 14, 8
    wsA.add_chart(bar1, 'J3')

    bar2 = BarChart()
    bar2.type = 'col'; bar2.grouping = 'stacked'; bar2.overlap = 100
    bar2.title = 'Anomalias por Categoria y Severidad'
    bar2.y_axis.title = 'Cantidad'
    bar2.style = 10
    bar2.add_data(Reference(wsA, min_col=2, max_col=4, min_row=piv2_row, max_row=cat_data_end), titles_from_data=True)
    bar2.set_categories(Reference(wsA, min_col=1, min_row=cat_data_start, max_row=cat_data_end))
    bar2.width, bar2.height = 14, 8
    wsA.add_chart(bar2, 'J20')

    # ── Optimizacion ──
    wsO = wb.create_sheet('Optimizacion')
    _sheet_title(wsO, 'Detalle de Optimizaciones y Benchmark', 15)
    headers_o = ['Fecha', 'Stored Procedure', 'Motor', 'Puntuacion Actual', 'Puntuacion Optimizada',
                 'Mejora (pts)', 'Con Benchmark', 'Tiempo Original (ms)', 'Tiempo Optimizado (ms)',
                 'Mejora Tiempo (%)', 'CPU Original (ms)', 'CPU Optimizado (ms)', 'Mejora CPU (%)',
                 'Lecturas Logicas Original', 'Lecturas Logicas Optimizado',
                 'Memoria Original (KB)', 'Memoria Optimizado (KB)']
    _headers(wsO, 3, headers_o)
    r = 4
    for it in opt_items:
        datos = it.get('datos', {})
        bench = datos.get('benchmark')
        p_act = datos.get('puntuacion_actual', None)
        p_opt = datos.get('puntuacion_optimizada', None)
        wsO.cell(row=r, column=1, value=it.get('fecha', ''))
        wsO.cell(row=r, column=2, value=it.get('sp_name', ''))
        wsO.cell(row=r, column=3, value=it.get('motor', ''))
        wsO.cell(row=r, column=4, value=p_act)
        wsO.cell(row=r, column=5, value=p_opt)
        if p_act is not None and p_opt is not None:
            wsO.cell(row=r, column=6, value=f'=E{r}-D{r}')
        wsO.cell(row=r, column=7, value='SI' if bench else 'NO')
        if bench:
            t_o, t_p = bench.get('promedio_original'), bench.get('promedio_optimizado')
            c_o, c_p = bench.get('cpu_original'), bench.get('cpu_optimizado')
            l_o, l_p = bench.get('lecturas_original'), bench.get('lecturas_optimizado')
            m_o, m_p = bench.get('memoria_original'), bench.get('memoria_optimizado')
            wsO.cell(row=r, column=8, value=t_o)
            wsO.cell(row=r, column=9, value=t_p)
            if t_o:
                wsO.cell(row=r, column=10, value=f'=ROUND((H{r}-I{r})/H{r}*100,1)')
            wsO.cell(row=r, column=11, value=c_o)
            wsO.cell(row=r, column=12, value=c_p)
            if c_o:
                wsO.cell(row=r, column=13, value=f'=ROUND((K{r}-L{r})/K{r}*100,1)')
            wsO.cell(row=r, column=14, value=l_o)
            wsO.cell(row=r, column=15, value=l_p)
            if m_o is not None:  # None = motor sin soporte para columnas de memoria
                wsO.cell(row=r, column=16, value=m_o)
                wsO.cell(row=r, column=17, value=m_p)
        r += 1
    n_opt_rows = r - 1
    for rr in range(4, r):
        if rr % 2 == 0:
            for cc in range(1, 18):
                wsO.cell(row=rr, column=cc).fill = FILL_ALT
        for cc in range(1, 18):
            wsO.cell(row=rr, column=cc).border = BORDER
            wsO.cell(row=rr, column=cc).font = FONT_NORMAL
    _autofit(wsO, [18, 26, 12, 14, 15, 12, 12, 16, 16, 14, 14, 14, 12, 18, 18, 16, 16])
    wsO.freeze_panes = 'A4'

    prom_row = r + 2
    wsO.cell(row=prom_row, column=1, value='Promedios (solo SP con benchmark)').font = FONT_LABEL
    prom_row += 1
    _headers(wsO, prom_row, ['Metrica', 'Original', 'Optimizado'])
    metricas = [('Tiempo (ms)', 'H', 'I'), ('CPU (ms)', 'K', 'L'), ('Lecturas logicas', 'N', 'O'),
                ('Memoria (KB)', 'P', 'Q')]
    prom_data_start = prom_row + 1
    for i, (nombre, col_o, col_p) in enumerate(metricas):
        rr = prom_data_start + i
        wsO.cell(row=rr, column=1, value=nombre).font = FONT_NORMAL
        if n_opt_rows >= 4:
            wsO.cell(row=rr, column=2, value=f'=IFERROR(ROUND(AVERAGE({col_o}4:{col_o}{n_opt_rows}),2),"N/A")')
            wsO.cell(row=rr, column=3, value=f'=IFERROR(ROUND(AVERAGE({col_p}4:{col_p}{n_opt_rows}),2),"N/A")')
        for cc in range(1, 4):
            wsO.cell(row=rr, column=cc).border = BORDER
    prom_data_end = prom_data_start + len(metricas) - 1

    bar3 = BarChart()
    bar3.type = 'col'; bar3.grouping = 'clustered'
    bar3.title = 'Promedio Original vs Optimizado'
    bar3.style = 10
    bar3.add_data(Reference(wsO, min_col=2, max_col=3, min_row=prom_row, max_row=prom_data_end), titles_from_data=True)
    bar3.set_categories(Reference(wsO, min_col=1, min_row=prom_data_start, max_row=prom_data_end))
    bar3.width, bar3.height = 14, 8
    wsO.add_chart(bar3, 'S3')

    if n_opt_rows >= 4:
        scatter = ScatterChart()
        scatter.title = 'Puntuacion de Calidad: Actual vs Optimizada'
        scatter.x_axis.title = 'Puntuacion Actual'
        scatter.y_axis.title = 'Puntuacion Optimizada'
        xvalues = Reference(wsO, min_col=4, min_row=4, max_row=n_opt_rows)
        yvalues = Reference(wsO, min_col=5, min_row=4, max_row=n_opt_rows)
        serie = Series(yvalues, xvalues, title='SP analizados')
        serie.marker.symbol = 'circle'
        serie.graphicalProperties.line.noFill = True
        scatter.series.append(serie)
        scatter.width, scatter.height = 14, 8
        wsO.add_chart(scatter, 'S20')

    # ── Estadisticos ──
    wsE = wb.create_sheet('Estadisticos')
    _sheet_title(wsE, 'Estadisticos Descriptivos', 6)
    _headers(wsE, 3, ['Variable', 'N', 'Promedio', 'Mediana', 'Desv. Estandar', 'Min', 'Max'])
    variables = []
    if n_anom_rows >= 4:
        variables.append(('Puntuacion Calidad (Anomalias)', f'Anomalias!G4:G{n_anom_rows}'))
    if n_opt_rows >= 4:
        variables += [
            ('Puntuacion Actual (Optimizacion)', f'Optimizacion!D4:D{n_opt_rows}'),
            ('Puntuacion Optimizada', f'Optimizacion!E4:E{n_opt_rows}'),
            ('Tiempo Original (ms)', f'Optimizacion!H4:H{n_opt_rows}'),
            ('Tiempo Optimizado (ms)', f'Optimizacion!I4:I{n_opt_rows}'),
            ('Mejora Tiempo (%)', f'Optimizacion!J4:J{n_opt_rows}'),
            ('CPU Original (ms)', f'Optimizacion!K4:K{n_opt_rows}'),
            ('CPU Optimizado (ms)', f'Optimizacion!L4:L{n_opt_rows}'),
            ('Lecturas Original', f'Optimizacion!N4:N{n_opt_rows}'),
            ('Lecturas Optimizado', f'Optimizacion!O4:O{n_opt_rows}'),
            ('Memoria Original (KB)', f'Optimizacion!P4:P{n_opt_rows}'),
            ('Memoria Optimizado (KB)', f'Optimizacion!Q4:Q{n_opt_rows}'),
        ]
    rr = 4
    for nombre, rango in variables:
        wsE.cell(row=rr, column=1, value=nombre).font = FONT_NORMAL
        wsE.cell(row=rr, column=2, value=f'=COUNT({rango})')
        wsE.cell(row=rr, column=3, value=f'=IFERROR(ROUND(AVERAGE({rango}),2),"N/A")')
        wsE.cell(row=rr, column=4, value=f'=IFERROR(ROUND(MEDIAN({rango}),2),"N/A")')
        wsE.cell(row=rr, column=5, value=f'=IFERROR(ROUND(STDEV({rango}),2),"N/A")')
        wsE.cell(row=rr, column=6, value=f'=IFERROR(ROUND(MIN({rango}),2),"N/A")')
        wsE.cell(row=rr, column=7, value=f'=IFERROR(ROUND(MAX({rango}),2),"N/A")')
        for cc in range(1, 8):
            wsE.cell(row=rr, column=cc).border = BORDER
            wsE.cell(row=rr, column=cc).font = FONT_NORMAL
        if rr % 2 == 0:
            for cc in range(1, 8):
                wsE.cell(row=rr, column=cc).fill = FILL_ALT
        rr += 1
    _autofit(wsE, [30, 8, 12, 12, 15, 10, 10])

    ttest_row = rr + 2
    wsE.cell(row=ttest_row, column=1, value='Prueba de Significancia Estadistica (t pareada)').font = FONT_LABEL
    ttest_row += 1
    if n_opt_rows >= 4:
        wsE.cell(row=ttest_row, column=1, value='Tiempo original vs optimizado (p-valor, T.TEST pareada 2 colas)')
        wsE.cell(row=ttest_row, column=2, value=(
            f'=IFERROR(ROUND(TTEST(Optimizacion!H4:H{n_opt_rows},Optimizacion!I4:I{n_opt_rows},2,1),4),"N/A")'
        ))
        ttest_row += 1
        wsE.cell(row=ttest_row, column=1, value='Memoria original vs optimizada (p-valor, T.TEST pareada 2 colas)')
        wsE.cell(row=ttest_row, column=2, value=(
            f'=IFERROR(ROUND(TTEST(Optimizacion!P4:P{n_opt_rows},Optimizacion!Q4:Q{n_opt_rows},2,1),4),"N/A")'
        ))
        ttest_row += 1
        wsE.cell(row=ttest_row, column=1, value=(
            'Interpretacion: si p < 0.05, la diferencia entre el valor original y el '
            'optimizado es estadisticamente significativa (no atribuible al azar). '
            'La prueba de memoria sale "N/A" si tu version de SQL Server no expone las '
            'columnas de memoria de la DMV.'
        )).font = Font(name='Arial', size=9, italic=True, color='555555')
    else:
        wsE.cell(row=ttest_row, column=1,
                 value='Se requieren al menos 3 SP con benchmark para calcular significancia estadistica.')

    # ── Resumen (primera hoja) ──
    wsR = wb.create_sheet('Resumen', 0)
    _sheet_title(wsR, 'DB System - Resumen Ejecutivo de Analisis con IA', 6)
    wsR.cell(row=3, column=1, value='Generado el:').font = FONT_LABEL
    wsR.cell(row=3, column=2, value=meta.get('fecha_generacion', ''))
    wsR.cell(row=4, column=1, value='Base de datos:').font = FONT_LABEL
    wsR.cell(row=4, column=2, value=meta.get('bd', 'Varias'))
    wsR.cell(row=5, column=1, value='Motor:').font = FONT_LABEL
    wsR.cell(row=5, column=2, value=meta.get('motor', 'Varios'))

    kpi_row = 7
    _headers(wsR, kpi_row, ['Indicador', 'Valor'])
    kpis = [
        ('Total de analisis registrados', len(historial)),
        ('Detecciones de anomalias', len(anom_items)),
        ('Optimizaciones realizadas', len(opt_items)),
        ('Optimizaciones con benchmark real', sum(1 for h in opt_items if h.get('datos', {}).get('benchmark'))),
    ]
    for i, (k, v) in enumerate(kpis):
        rr = kpi_row + 1 + i
        wsR.cell(row=rr, column=1, value=k).font = FONT_NORMAL
        wsR.cell(row=rr, column=2, value=v).font = FONT_NORMAL
        wsR.cell(row=rr, column=1).border = BORDER
        wsR.cell(row=rr, column=2).border = BORDER
    kpi_end = kpi_row + len(kpis)

    tipo_row = kpi_end + 3
    wsR.cell(row=tipo_row, column=1, value='Distribucion por Tipo de Analisis').font = FONT_LABEL
    tipo_row += 1
    _headers(wsR, tipo_row, ['Tipo', 'Cantidad'])
    wsR.cell(row=tipo_row + 1, column=1, value='Anomalias')
    wsR.cell(row=tipo_row + 1, column=2, value=len(anom_items))
    wsR.cell(row=tipo_row + 2, column=1, value='Optimizacion')
    wsR.cell(row=tipo_row + 2, column=2, value=len(opt_items))
    for rr in (tipo_row + 1, tipo_row + 2):
        wsR.cell(row=rr, column=1).border = BORDER
        wsR.cell(row=rr, column=2).border = BORDER

    pie = PieChart()
    pie.title = 'Analisis por Tipo de Modulo'
    pie.add_data(Reference(wsR, min_col=2, min_row=tipo_row, max_row=tipo_row + 2), titles_from_data=True)
    pie.set_categories(Reference(wsR, min_col=1, min_row=tipo_row + 1, max_row=tipo_row + 2))
    pie.dataLabels = DataLabelList()
    pie.dataLabels.showPercent = True
    pie.width, pie.height = 12, 8
    wsR.add_chart(pie, 'D7')

    _autofit(wsR, [38, 16])
    return wb



# ──────────────────────────────────────────────
# VISTAS Y FUNCIONES
# ──────────────────────────────────────────────
def get_vistas_funciones(active_conn):
    """Obtiene vistas y funciones de la BD."""
    conn  = get_db_connection(active_conn)
    motor = active_conn.get('motor', '')
    db    = active_conn.get('base_datos', '')
    resultado = {'vistas': [], 'funciones': []}

    if motor in ('MySQL', 'MariaDB'):
        with conn.cursor() as cur:
            cur.execute("""
                SELECT TABLE_NAME as nombre, CREATE_TIME as fecha_creacion
                FROM information_schema.VIEWS
                WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME
            """, (db,))
            resultado['vistas'] = cur.fetchall()
            cur.execute("""
                SELECT ROUTINE_NAME as nombre, CREATED as fecha_creacion,
                       ROUTINE_TYPE as tipo
                FROM information_schema.ROUTINES
                WHERE ROUTINE_SCHEMA = %s AND ROUTINE_TYPE = 'FUNCTION'
                ORDER BY ROUTINE_NAME
            """, (db,))
            resultado['funciones'] = cur.fetchall()

    elif motor == 'PostgreSQL':
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT table_name AS nombre, NULL AS fecha_creacion
                FROM information_schema.views
                WHERE table_schema = 'public' ORDER BY table_name
            """)
            resultado['vistas'] = cur.fetchall()
            cur.execute("""
                SELECT routine_name AS nombre, NULL AS fecha_creacion,
                       routine_type AS tipo
                FROM information_schema.routines
                WHERE routine_type = 'FUNCTION' AND routine_schema = 'public'
                ORDER BY routine_name
            """)
            resultado['funciones'] = cur.fetchall()

    elif motor == 'SQL Server':
        cur = conn.cursor()
        cur.execute("""
            SELECT name AS nombre, create_date AS fecha_creacion
            FROM sys.views ORDER BY name
        """)
        cols = [c[0] for c in cur.description]
        resultado['vistas'] = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.execute("""
            SELECT name AS nombre, create_date AS fecha_creacion,
                   type_desc AS tipo
            FROM sys.objects
            WHERE type IN ('FN','IF','TF')
            ORDER BY name
        """)
        cols = [c[0] for c in cur.description]
        resultado['funciones'] = [dict(zip(cols, r)) for r in cur.fetchall()]

    conn.close()
    return resultado


def get_objeto_codigo(active_conn, nombre, objeto_tipo):
    """Obtiene el código fuente de una vista o función."""
    conn  = get_db_connection(active_conn)
    motor = active_conn.get('motor', '')
    db    = active_conn.get('base_datos', '')
    code  = ''

    if motor in ('MySQL', 'MariaDB'):
        with conn.cursor() as cur:
            if objeto_tipo == 'vista':
                cur.execute(f"SHOW CREATE VIEW `{db}`.`{nombre}`")
                row  = cur.fetchone()
                code = row.get('Create View', '') if row else ''
            else:
                cur.execute(f"SHOW CREATE FUNCTION `{db}`.`{nombre}`")
                row  = cur.fetchone()
                code = row.get('Create Function', '') if row else ''

    elif motor == 'PostgreSQL':
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if objeto_tipo == 'vista':
                cur.execute("""
                    SELECT definition FROM pg_views
                    WHERE schemaname = 'public' AND viewname = %s
                """, (nombre,))
                row  = cur.fetchone()
                code = 'CREATE OR REPLACE VIEW ' + nombre + ' AS\n' + (row['definition'] if row else '')
            else:
                cur.execute("""
                    SELECT pg_get_functiondef(p.oid) AS def
                    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE p.proname = %s AND n.nspname = 'public'
                """, (nombre,))
                row  = cur.fetchone()
                code = row['def'] if row else ''

    elif motor == 'SQL Server':
        cur = conn.cursor()
        cur.execute(f"EXEC sp_helptext '{nombre}'")
        code = ''.join(r[0] for r in cur.fetchall())

    conn.close()
    return code


@app.route('/vistas-funciones')
def vistas_funciones():
    active_conn = session.get('active_connection', None)
    vistas      = []
    funciones   = []
    error_msg   = None
    if active_conn:
        try:
            res = get_vistas_funciones(active_conn)
            vistas    = res['vistas']
            funciones = res['funciones']
        except Exception as e:
            error_msg = str(e)
    return render_template('vistas_funciones.html',
                           active_connection=active_conn,
                           vistas=vistas,
                           funciones=funciones,
                           error_msg=error_msg,
                           page='vistas_funciones')


@app.route('/vistas-funciones/get_codigo', methods=['POST'])
def get_codigo_objeto():
    active_conn = session.get('active_connection')
    if not active_conn:
        return jsonify({'error': 'Sin conexion activa'}), 400
    data   = request.json
    nombre = data.get('nombre', '')
    tipo   = data.get('tipo', 'vista')
    try:
        code = get_objeto_codigo(active_conn, nombre, tipo)
        return jsonify({'nombre': nombre, 'tipo': tipo, 'codigo': code})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/vistas-funciones/analizar', methods=['POST'])
def analizar_objeto():
    """Analiza una vista o funcion con IA."""
    data        = request.json
    nombre      = data.get('nombre', '')
    tipo        = data.get('tipo', 'vista')
    codigo      = data.get('codigo', '')
    motor       = session.get('active_connection', {}).get('motor', 'SQL')
    tipo_label  = 'Vista' if tipo == 'vista' else 'Funcion'

    if not codigo:
        return jsonify({'error': 'No hay codigo para analizar'}), 400

    codigo_limpio = limpiar_codigo_sql(codigo)
    codigo_limpio = preparar_codigo_para_ia(codigo_limpio)

    instruccion = (
        "Eres DBA experto. Analiza la " + tipo_label + " " + nombre + " de " + motor + ". "
        "Encuentra anomalias. JSON sin markdown, sin saltos de linea dentro de strings: "
        "{\"resumen\":\"texto\",\"nivel_riesgo\":\"ALTO\","
        "\"tipo_objeto\":\"" + tipo_label + "\","
        "\"anomalias\":[{\"tipo\":\"SEGURIDAD\",\"severidad\":\"ALTA\","
        "\"titulo\":\"texto\",\"descripcion\":\"texto\","
        "\"linea_aproximada\":\"texto\",\"recomendacion\":\"texto\"}],"
        "\"puntuacion_calidad\":75,\"conclusiones\":\"texto\"}"
    )

    try:
        raw = llamar_claude([
            {"role": "user",      "content": instruccion},
            {"role": "assistant", "content": "Entendido. Enviame el codigo."},
            {"role": "user",      "content": codigo_limpio}
        ], ANTHROPIC_API_KEY, max_tokens=4000)

        try:
            analysis = limpiar_y_parsear_json(raw)
            active_conn = session.get('active_connection', {})
            agregar_al_historial('anomalias', nombre, analysis, active_conn)
            return jsonify(analysis)
        except json.JSONDecodeError:
            try:
                raw2 = llamar_claude([
                    {"role": "user",      "content": "Tu respuesta no es JSON valido. Devuelve SOLO el JSON corregido sin explicaciones ni markdown."},
                    {"role": "assistant", "content": raw},
                    {"role": "user",      "content": "Corrige el JSON y devuelve solo el JSON valido."}
                ], ANTHROPIC_API_KEY)
                analysis = limpiar_y_parsear_json(raw2)
                active_conn = session.get('active_connection', {})
                agregar_al_historial('anomalias', nombre, analysis, active_conn)
                return jsonify(analysis)
            except Exception:
                # Tercer intento con codigo recortado
                try:
                    raw3 = llamar_claude([
                        {"role": "user",      "content": instruccion},
                        {"role": "assistant", "content": "Entendido. Enviame el codigo."},
                        {"role": "user",      "content": preparar_codigo_para_ia(codigo_limpio, limite=6000)}
                    ], ANTHROPIC_API_KEY)
                    analysis3 = limpiar_y_parsear_json(raw3)
                    active_conn = session.get('active_connection', {})
                    agregar_al_historial('anomalias', nombre, analysis3, active_conn)
                    return jsonify(analysis3)
                except Exception:
                    return jsonify({
                        'resumen': 'Objeto analizado. Reintenta para ver detalles.',
                        'nivel_riesgo': 'MEDIO', 'tipo_objeto': tipo_label,
                        'anomalias': [], 'puntuacion_calidad': 50,
                        'conclusiones': 'Error al procesar respuesta. Intenta nuevamente.'
                    })
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8')
        return jsonify({'error': f'Error API: {e.code} - {body}'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500



@app.route('/vistas-funciones/optimizar', methods=['POST'])
def optimizar_objeto():
    """Optimiza una vista o funcion con IA (dos llamadas separadas)."""
    data       = request.json
    nombre     = data.get('nombre', '')
    tipo       = data.get('tipo', 'vista')
    codigo     = data.get('codigo', '')
    motor      = session.get('active_connection', {}).get('motor', 'SQL')
    tipo_label = 'Vista' if tipo == 'vista' else 'Funcion'

    if not codigo:
        return jsonify({'error': 'No hay codigo para optimizar'}), 400

    codigo_limpio = limpiar_codigo_sql(codigo)
    codigo_limpio = preparar_codigo_para_ia(codigo_limpio)

    # Llamada 1: analisis estructurado sin version optimizada
    instruccion = (
        "Eres DBA experto. Optimiza la " + tipo_label + " " + nombre + " de " + motor + ". "
        "JSON sin markdown, sin saltos de linea dentro de strings: "
        "{\"resumen\":\"texto\",\"puntuacion_actual\":40,\"puntuacion_optimizada\":80,"
        "\"mejora_estimada\":\"texto\","
        "\"optimizaciones\":[{\"categoria\":\"RENDIMIENTO\",\"impacto\":\"ALTO\","
        "\"titulo\":\"texto\",\"descripcion\":\"texto\","
        "\"codigo_original\":\"texto\",\"codigo_mejorado\":\"texto\","
        "\"beneficio\":\"texto\"}],"
        "\"indices_sugeridos\":[{\"tabla\":\"texto\",\"columnas\":\"texto\","
        "\"tipo\":\"texto\",\"razon\":\"texto\"}],"
        "\"conclusiones\":\"texto\"}"
    )

    # Llamada 2: version optimizada como texto plano
    instruccion_version = (
        "Eres un experto en SQL Server. Reescribe la siguiente " + tipo_label + " de " + motor +
        " llamada " + nombre + " aplicando todas las optimizaciones posibles. "
        "Responde UNICAMENTE con el codigo SQL optimizado, sin explicaciones, sin markdown, sin comentarios."
    )

    try:
        raw = llamar_claude([
            {"role": "user",      "content": instruccion},
            {"role": "assistant", "content": "Entendido. Enviame el codigo."},
            {"role": "user",      "content": codigo_limpio}
        ], ANTHROPIC_API_KEY, max_tokens=4000)

        try:
            resultado = limpiar_y_parsear_json(raw)
        except json.JSONDecodeError:
            try:
                raw2 = llamar_claude([
                    {"role": "user",      "content": "Tu respuesta no es JSON valido. Devuelve SOLO el JSON corregido."},
                    {"role": "assistant", "content": raw},
                    {"role": "user",      "content": "Corrige el JSON."}
                ], ANTHROPIC_API_KEY, max_tokens=4000)
                resultado = limpiar_y_parsear_json(raw2)
            except Exception:
                return jsonify({'error': 'No se pudo procesar la respuesta. Intenta nuevamente.'}), 500

        # Version optimizada como texto plano
        try:
            version_opt = llamar_claude([
                {"role": "user",      "content": instruccion_version},
                {"role": "assistant", "content": "Aqui esta el codigo optimizado:"},
                {"role": "user",      "content": codigo_limpio}
            ], ANTHROPIC_API_KEY, max_tokens=8000)
            version_opt = version_opt.replace('```sql','').replace('```','').strip()
        except Exception:
            version_opt = '-- No se pudo generar la version optimizada'

        resultado['version_optimizada'] = version_opt

        # Guardar en historial
        active_conn = session.get('active_connection', {})
        agregar_al_historial('optimizacion', nombre, resultado, active_conn)

        return jsonify(resultado)

    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8')
        return jsonify({'error': f'Error API: {e.code} - {body}'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ──────────────────────────────────────────────
# EVALUACION CIENTIFICA DEL MODELO
# (Accuracy, Precision, Recall, F1 sobre deteccion de anomalias)
# ──────────────────────────────────────────────
def calcular_metricas_clasificacion(tp, fp, tn, fn):
    total = tp + fp + tn + fn
    accuracy  = (tp + tn) / total if total else None
    precision = tp / (tp + fp) if (tp + fp) else None   # None = indefinido (0/0), no es 0%
    recall    = tp / (tp + fn) if (tp + fn) else None   # None = no habia positivos reales en el dataset
    if precision is not None and recall is not None and (precision + recall) > 0:
        f1 = 2 * precision * recall / (precision + recall)
    elif precision == 0 or recall == 0:
        f1 = 0.0
    else:
        f1 = None
    return {
        'accuracy':  round(accuracy, 4)  if accuracy  is not None else None,
        'precision': round(precision, 4) if precision is not None else None,
        'recall':    round(recall, 4)    if recall    is not None else None,
        'f1':        round(f1, 4)        if f1        is not None else None
    }


@app.route('/evaluacion')
def evaluacion():
    active_conn = session.get('active_connection', None)
    dataset = load_eval_dataset()
    runs    = load_eval_runs()
    error_msg = None

    # Solo se pueden importar como caso de evaluacion los SP a los que ya se les
    # ejecuto Deteccion de Anomalias (para que el codigo y el analisis previo sean
    # consistentes con lo que se va a validar). Se toman del historial, no de todos
    # los SP de la base de datos.
    historial = load_historial()
    anom_hist = [h for h in historial if h.get('tipo') == 'anomalias']
    if active_conn:
        anom_hist = [h for h in anom_hist
                     if h.get('motor') == active_conn.get('motor')
                     and h.get('bd') == active_conn.get('base_datos')]

    vistos = set()
    sps_analizados = []
    for h in anom_hist:  # el historial ya viene ordenado del mas reciente al mas antiguo
        clave = (h.get('sp_name'), h.get('motor'), h.get('bd'))
        if clave in vistos:
            continue
        vistos.add(clave)
        datos = h.get('datos', {})
        sps_analizados.append({
            'nombre':      h.get('sp_name'),
            'motor':       h.get('motor'),
            'nivel_riesgo': datos.get('nivel_riesgo', ''),
            'num_anomalias': len(datos.get('anomalias') or []),
            'fecha':       h.get('fecha', '')
        })

    positivos = sum(1 for c in dataset if c.get('tiene_anomalia_real'))
    negativos = len(dataset) - positivos
    return render_template('evaluacion.html',
                           active_connection=active_conn,
                           dataset=dataset,
                           runs=runs,
                           ultima_run=(runs[0] if runs else None),
                           stored_procedures=sps_analizados,
                           error_msg=error_msg,
                           positivos=positivos,
                           negativos=negativos,
                           page='evaluacion')


@app.route('/evaluacion/dataset/get_sp', methods=['POST'])
def eval_get_sp_code():
    active_conn = session.get('active_connection')
    if not active_conn:
        return jsonify({'error': 'Sin conexión activa'}), 400
    sp_name = request.json.get('nombre', '')
    try:
        code = obtener_codigo_sp(active_conn, sp_name)
        return jsonify({'nombre': sp_name, 'codigo': code, 'motor': active_conn.get('motor', '')})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/evaluacion/dataset/agregar', methods=['POST'])
def eval_agregar_caso():
    import time as _t
    from datetime import datetime
    data   = request.json or {}
    nombre = (data.get('nombre') or '').strip()
    codigo = (data.get('codigo') or '').strip()
    motor  = data.get('motor') or session.get('active_connection', {}).get('motor', 'SQL')
    categoria_real       = data.get('categoria_real', '')
    notas                = data.get('notas', '')

    if not nombre or not codigo:
        return jsonify({'error': 'El nombre del caso y el codigo SQL son obligatorios'}), 400
    if 'tiene_anomalia_real' not in data:
        return jsonify({'error': 'Debes indicar la etiqueta real: si el caso SI o NO contiene una anomalia'}), 400
    tiene_anomalia_real = bool(data.get('tiene_anomalia_real'))

    dataset = load_eval_dataset()
    caso = {
        'id':                  int(_t.time() * 1000),
        'nombre':              nombre,
        'motor':               motor,
        'codigo':              codigo,
        'tiene_anomalia_real': tiene_anomalia_real,
        'categoria_real':      categoria_real,
        'notas':               notas,
        'fecha':               datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    }
    dataset.insert(0, caso)
    save_eval_dataset(dataset)
    return jsonify({'ok': True, 'caso': caso})


@app.route('/evaluacion/dataset/eliminar/<int:caso_id>', methods=['POST', 'GET'])
def eval_eliminar_caso(caso_id):
    dataset = load_eval_dataset()
    dataset = [c for c in dataset if c.get('id') != caso_id]
    save_eval_dataset(dataset)
    flash('Caso eliminado del dataset de evaluación.', 'success')
    return redirect(url_for('evaluacion'))


@app.route('/evaluacion/ejecutar', methods=['POST'])
def eval_ejecutar():
    dataset = load_eval_dataset()
    if not dataset:
        return jsonify({'error': 'El dataset de evaluación está vacío. Agrega casos etiquetados primero.'}), 400

    motor_default = session.get('active_connection', {}).get('motor', 'SQL')

    resultados = []
    tp = fp = tn = fn = 0
    errores = 0

    for caso in dataset:
        nombre = caso.get('nombre', 'sp')
        codigo = caso.get('codigo', '')
        motor  = caso.get('motor') or motor_default
        real   = bool(caso.get('tiene_anomalia_real'))

        item = {'caso_id': caso.get('id'), 'nombre': nombre, 'real': real}
        try:
            analysis, metodo = ejecutar_deteccion_anomalias(nombre, codigo, motor)
            anomalias_detectadas = analysis.get('anomalias', []) or []
            predicho = len(anomalias_detectadas) > 0

            item['predicho']      = predicho
            item['nivel_riesgo']  = analysis.get('nivel_riesgo', '')
            item['num_anomalias'] = len(anomalias_detectadas)
            item['metodo']        = metodo

            if real and predicho:
                item['resultado'] = 'TP'; tp += 1
            elif (not real) and predicho:
                item['resultado'] = 'FP'; fp += 1
            elif real and (not predicho):
                item['resultado'] = 'FN'; fn += 1
            else:
                item['resultado'] = 'TN'; tn += 1
        except Exception as e:
            item['error']     = str(e)
            item['resultado'] = 'ERROR'
            errores += 1

        resultados.append(item)

    matriz   = {'tp': tp, 'fp': fp, 'tn': tn, 'fn': fn}
    metricas = calcular_metricas_clasificacion(tp, fp, tn, fn)

    from datetime import datetime
    import time as _t
    run = {
        'id':          int(_t.time() * 1000),
        'fecha':       datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
        'total_casos': len(dataset),
        'evaluados':   tp + fp + tn + fn,
        'errores':     errores,
        'resultados':  resultados,
        'matriz':      matriz,
        'metricas':    metricas
    }
    runs = load_eval_runs()
    runs.insert(0, run)
    save_eval_runs(runs[:50])

    return jsonify(run)


@app.route('/evaluacion/historial/<int:run_id>')
def eval_historial_detalle(run_id):
    runs = load_eval_runs()
    run  = next((r for r in runs if r.get('id') == run_id), None)
    if not run:
        flash('Corrida de evaluación no encontrada.', 'danger')
        return redirect(url_for('evaluacion'))
    active_conn = session.get('active_connection', None)
    return render_template('evaluacion_detalle.html', run=run, active_connection=active_conn, page='evaluacion')


@app.route('/evaluacion/historial/eliminar/<int:run_id>', methods=['POST', 'GET'])
def eval_historial_eliminar(run_id):
    runs = load_eval_runs()
    runs = [r for r in runs if r.get('id') != run_id]
    save_eval_runs(runs)
    flash('Corrida de evaluación eliminada.', 'success')
    return redirect(url_for('evaluacion'))


@app.route('/evaluacion/exportar/<int:run_id>')
def eval_exportar_pdf(run_id):
    runs = load_eval_runs()
    run  = next((r for r in runs if r.get('id') == run_id), None)
    if not run:
        return jsonify({'error': 'Corrida no encontrada'}), 404
    active_conn = session.get('active_connection', {})
    html = generar_html_evaluacion(run, active_conn)
    return jsonify({'html': html})


def generar_html_evaluacion(run, conn_info):
    m   = run.get('metricas', {})
    mat = run.get('matriz', {})
    fecha = run.get('fecha', '')

    def pct(v):
        return 'N/A' if v is None else f"{round(v * 100, 1)}%"

    rows = ''
    for i, r in enumerate(run.get('resultados', []), 1):
        color    = {'TP': '#00875a', 'TN': '#00875a', 'FP': '#f85149', 'FN': '#f85149', 'ERROR': '#888'}.get(r.get('resultado', ''), '#888')
        real_txt = 'CON anomalía' if r.get('real') else 'SIN anomalía'
        pred_txt = ('CON anomalía' if r.get('predicho') else 'SIN anomalía') if 'predicho' in r else 'ERROR'
        rows += f"""<tr>
<td style="padding:6px 8px;border-bottom:1px solid #e9ecef;font-family:monospace;font-size:11px">{i}. {r.get('nombre','')}</td>
<td style="padding:6px 8px;border-bottom:1px solid #e9ecef;font-size:11px">{real_txt}</td>
<td style="padding:6px 8px;border-bottom:1px solid #e9ecef;font-size:11px">{pred_txt}</td>
<td style="padding:6px 8px;border-bottom:1px solid #e9ecef;font-size:11px;font-weight:700;color:{color}">{r.get('resultado','')}</td>
</tr>"""

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<style>*{{margin:0;padding:0;box-sizing:border-box}}body{{font-family:'Segoe UI',Arial,sans-serif;color:#1a1a2e;background:#fff;padding:32px}}
.hdr{{background:linear-gradient(135deg,#1a1a2e,#16213e);color:#fff;padding:24px 28px;border-radius:12px;margin-bottom:24px}}
.hdr h1{{font-size:20px;margin-bottom:4px}}.hdr p{{font-size:12px;opacity:.7}}
.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:20px}}
.box{{background:#f8f9fa;border-radius:8px;padding:14px;text-align:center;border:1px solid #e9ecef}}
.val{{font-size:24px;font-weight:700;line-height:1;color:#00875a}}.lbl{{font-size:10px;color:#666;text-transform:uppercase;letter-spacing:.08em;margin-top:4px}}
.sec{{margin-bottom:20px}}.sec-t{{font-size:14px;font-weight:700;color:#1a1a2e;border-bottom:2px solid #00c6a7;padding-bottom:6px;margin-bottom:12px}}
table{{width:100%;border-collapse:collapse}}
.footer{{margin-top:32px;padding-top:16px;border-top:1px solid #e9ecef;font-size:11px;color:#888;text-align:center}}
.matriz{{display:grid;grid-template-columns:1fr 1fr;gap:8px;max-width:340px}}
.matriz div{{padding:14px;border-radius:8px;text-align:center;font-size:12px}}
</style></head><body>
<div class="hdr"><h1>Informe de Evaluación Científica del Modelo</h1>
<p>Detección de Anomalías con IA (Claude &mdash; Anthropic)</p>
<p style="margin-top:4px">Fecha: {fecha} | Casos evaluados: {run.get('evaluados',0)} de {run.get('total_casos',0)} | Errores: {run.get('errores',0)}</p></div>
<div class="grid">
<div class="box"><div class="val">{pct(m.get('accuracy',0))}</div><div class="lbl">Accuracy</div></div>
<div class="box"><div class="val">{pct(m.get('precision',0))}</div><div class="lbl">Precision</div></div>
<div class="box"><div class="val">{pct(m.get('recall',0))}</div><div class="lbl">Recall</div></div>
<div class="box"><div class="val">{pct(m.get('f1',0))}</div><div class="lbl">F1-Score</div></div>
</div>
<div class="sec"><div class="sec-t">Matriz de Confusión</div>
<div class="matriz">
<div style="background:#d4f7ec;color:#00875a"><strong>TP = {mat.get('tp',0)}</strong><br>Verdaderos Positivos</div>
<div style="background:#fde2e1;color:#c0392b"><strong>FP = {mat.get('fp',0)}</strong><br>Falsos Positivos</div>
<div style="background:#fde2e1;color:#c0392b"><strong>FN = {mat.get('fn',0)}</strong><br>Falsos Negativos</div>
<div style="background:#d4f7ec;color:#00875a"><strong>TN = {mat.get('tn',0)}</strong><br>Verdaderos Negativos</div>
</div></div>
<div class="sec"><div class="sec-t">Detalle por Caso</div>
<table><thead><tr>
<th style="text-align:left;padding:6px 8px;font-size:11px;color:#666">Caso</th>
<th style="text-align:left;padding:6px 8px;font-size:11px;color:#666">Etiqueta real</th>
<th style="text-align:left;padding:6px 8px;font-size:11px;color:#666">Predicción IA</th>
<th style="text-align:left;padding:6px 8px;font-size:11px;color:#666">Resultado</th>
</tr></thead><tbody>{rows}</tbody></table></div>
<div class="footer">Generado por DB System | Módulo de Evaluación Científica | {fecha}</div>
</body></html>"""


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)

