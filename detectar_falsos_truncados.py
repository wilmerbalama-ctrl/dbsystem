"""
Detecta, dentro de historial.json, los analisis de Anomalias que probablemente fueron
afectados por el bug de truncamiento (limite viejo de 2500 caracteres) — es decir,
donde la IA reporto el SP como "incompleto/truncado" porque nosotros le mandamos el
codigo cortado a la mitad, no porque el SP real tuviera ese problema.

Uso:
    python detectar_falsos_truncados.py
    (ejecutar desde la carpeta del proyecto, junto a historial.json)

Genera en pantalla la lista de SP afectados, y opcionalmente un archivo
"sp_para_reanalizar.txt" con un SP por linea, listo para ir tachando conforme
los vuelvas a analizar.
"""
import json
import os

HISTORIAL_FILE = 'historial.json'

# Palabras/frases que delatan un falso positivo de truncamiento artificial.
PISTAS_TRUNCAMIENTO = [
    'truncad',            # truncado / truncada / truncando
    'incomplet',          # incompleto / incompleta
    'termina abrupt',     # "termina abruptamente"
    'corta abrupt',       # "se corta abruptamente"
    'sin cerrar',         # "sin cerrar la operacion/ciclo/transaccion"
    'codigo esta incompleto',
    'procedimiento esta incompleto',
    'linea final del codigo',
    '[recortado]',        # marca literal que dejaba el bug viejo
]


def texto_de_anomalia(a):
    return ' '.join([
        str(a.get('titulo', '')),
        str(a.get('descripcion', '')),
        str(a.get('recomendacion', '')),
    ]).lower()


def analisis_sospechoso(datos):
    """Revisa resumen, conclusiones y cada anomalia individual en busca de pistas."""
    texto_general = (str(datos.get('resumen', '')) + ' ' + str(datos.get('conclusiones', ''))).lower()
    if any(p in texto_general for p in PISTAS_TRUNCAMIENTO):
        return True
    for a in (datos.get('anomalias') or []):
        if any(p in texto_de_anomalia(a) for p in PISTAS_TRUNCAMIENTO):
            return True
    return False


def main():
    if not os.path.exists(HISTORIAL_FILE):
        print(f'No se encontro "{HISTORIAL_FILE}" en esta carpeta. '
              f'Copia primero tu historial recuperado aqui y vuelve a correr el script.')
        return

    with open(HISTORIAL_FILE, encoding='utf-8') as f:
        historial = json.load(f)

    anom_items = [h for h in historial if h.get('tipo') == 'anomalias']
    afectados = []
    for it in anom_items:
        datos = it.get('datos', {})
        if analisis_sospechoso(datos):
            afectados.append({
                'sp_name': it.get('sp_name', ''),
                'fecha':   it.get('fecha', ''),
                'bd':      it.get('bd', ''),
                'motor':   it.get('motor', ''),
                'nivel_riesgo': datos.get('nivel_riesgo', ''),
            })

    print(f'Total de analisis de Anomalias en el historial: {len(anom_items)}')
    print(f'Analisis con posible falso positivo de "codigo truncado/incompleto": {len(afectados)}')
    print()

    if not afectados:
        print('No se detecto ningun caso sospechoso. Tu historial deberia estar limpio.')
        return

    # Nombres unicos (por si un mismo SP aparece varias veces con el mismo problema)
    sp_unicos = sorted(set(a['sp_name'] for a in afectados))

    print('SP a re-analizar (Deteccion de Anomalias):')
    print('-' * 60)
    for a in afectados:
        print(f"  - {a['sp_name']:<40} | {a['fecha']} | riesgo: {a['nivel_riesgo']}")

    with open('sp_para_reanalizar.txt', 'w', encoding='utf-8') as f:
        for nombre in sp_unicos:
            f.write(nombre + '\n')

    print()
    print(f'Se guardo la lista de {len(sp_unicos)} SP unicos en "sp_para_reanalizar.txt"')


if __name__ == '__main__':
    main()
