# DB System — Análisis Inteligente de Bases de Datos con IA (Claude / Anthropic)

Aplicación web (Flask + AdminLTE) que utiliza la API de Claude (Anthropic) para analizar
bases de datos SQL Server, MySQL y PostgreSQL: detección de anomalías en stored procedures,
optimización de consultas con benchmark real, y evaluación científica del modelo mediante
métricas de clasificación (Accuracy, Precision, Recall, F1-Score).

Este repositorio acompaña el trabajo de tesis/artículo científico: Sistema inteligente basado en Inteligencia Artificial para la detección de anomalías y optimización de consultas en bases de datos SQL.

## Módulos implementados

| Módulo | Descripción |
|---|---|
| **Configuración de Conexión** | Alta/baja de conexiones a SQL Server, MySQL y PostgreSQL |
| **Detección de Anomalías** | Analiza el código de un stored procedure con Claude y detecta problemas de seguridad, rendimiento, lógica y buenas prácticas |
| **Optimización SQL** | Genera una versión optimizada del SP/vista/función y mide su impacto real con benchmark (tiempo, CPU, lecturas lógicas/físicas vía `sys.dm_exec_procedure_stats`) |
| **Vistas y Funciones** | Igual que Anomalías/Optimización, aplicado a vistas y funciones |
| **Evaluación de Métricas** | Valida científicamente el módulo de Anomalías: dataset etiquetado (ground-truth) + matriz de confusión + Accuracy/Precision/Recall/F1 |
| **Historial de Análisis** | Registro de todos los análisis ejecutados, exportable a PDF (por caso) y a Excel (reporte consolidado con tablas, gráficos y estadísticos) |
| **Dashboard** | Estadísticas y gráficas generales del uso del sistema |

## Requisitos

- Python 3.10+
- Acceso de red a la base de datos que se desea analizar (SQL Server, MySQL o PostgreSQL)
- Una API key de Anthropic (Claude) — se obtiene en <https://console.anthropic.com/>

## Instalación

```bash
# 1. Clonar el repositorio
git clone https://github.com/<tu-usuario>/dbsystem.git
cd dbsystem

# 2. Crear entorno virtual (opcional pero recomendado)
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # Linux/Mac

# 3. Instalar dependencias
pip install -r requirements.txt

# 4. Configurar variables de entorno
copy .env.example .env        # Windows
# cp .env.example .env         # Linux/Mac
# Edita .env y completa ANTHROPIC_API_KEY y FLASK_SECRET_KEY

# 5. Ejecutar
python app.py

# 6. Abrir en el navegador
http://localhost:5000
```

En Windows también puedes usar `run.bat`, que instala/actualiza dependencias y levanta el
servidor en un solo paso (ajusta la ruta al intérprete de Python dentro del archivo según tu
instalación).

## Variables de entorno (`.env`)

| Variable | Descripción |
|---|---|
| `ANTHROPIC_API_KEY` | API key de Claude, requerida para los módulos de Anomalías, Optimización, Vistas/Funciones y Evaluación |
| `FLASK_SECRET_KEY` | Clave para firmar la sesión de Flask. Usa un valor aleatorio largo en cualquier entorno que no sea tu máquina local (`python -c "import secrets; print(secrets.token_hex(32))"`) |

Ningún dato de conexión a bases de datos ni el historial de análisis se versiona en este
repositorio (ver `.gitignore`): cada instalación genera sus propios archivos
`connections.json`, `historial.json`, `evaluacion_dataset.json` y `evaluaciones.json` en
tiempo de ejecución, ya que pueden contener credenciales y código fuente propietario de la
organización que lo use.

## Reproducibilidad de resultados (para revisión científica)

Los resultados de Accuracy/Precision/Recall/F1 y de las métricas de rendimiento (tiempo,
CPU, lecturas lógicas) reportados en el artículo se generan así:

1. **Anomalías**: se etiqueta manualmente un conjunto de stored procedures con su condición
   real (¿contiene o no una anomalía?) en el módulo *Evaluación de Métricas*, y se ejecuta
   la evaluación — el sistema compara la predicción del modelo contra la etiqueta real y
   calcula la matriz de confusión y las 4 métricas de clasificación.
2. **Rendimiento**: se ejecuta *Optimización → Benchmark* sobre cada stored procedure, lo
   que crea temporalmente la versión optimizada en la base de datos, ejecuta ambas versiones
   varias veces y mide tiempo/CPU/lecturas reales.
3. **Reporte consolidado**: desde *Historial → Exportar a Excel* se genera un libro con las
   tablas, gráficos y estadísticos descriptivos (incluida una prueba *t* pareada de
   significancia estadística) usados en el artículo.

## Licencia

Este proyecto se distribuye bajo la licencia MIT — ver [`LICENSE`](./LICENSE).

## Cómo citar este software

Ver [`CITATION.cff`](./CITATION.cff). GitHub genera automáticamente una cita en formato
APA/BibTeX desde el botón **"Cite this repository"** en la barra lateral del repositorio.

## Aviso

Este software analiza código SQL con un modelo de lenguaje de terceros (Claude, de
Anthropic) y sus resultados (detección de anomalías, sugerencias de optimización) deben
ser revisados por un profesional antes de aplicarse en un entorno de producción.
