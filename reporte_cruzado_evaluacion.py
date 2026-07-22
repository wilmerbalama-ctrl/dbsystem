"""
Reporte cruzado entre:
  - historial.json           (cada SP al que le ejecutaste Deteccion de Anomalias)
  - evaluacion_dataset.json  (los casos con etiqueta real que armaste para el
                              modulo de Evaluacion de Metricas)

Te dice:
  1. Cuantos SP del historial YA tienen su caso de evaluacion (cubiertos)
  2. Cuantos SP del historial TODAVIA NO tienen caso de evaluacion (pendientes)
  3. Cuantos casos del dataset de evaluacion NO corresponden a ningun SP
     actualmente en el historial (huerfanos - informativo, no es un error)
  4. El balance de etiquetas reales (SI/NO anomalia) en el dataset de evaluacion,
     para que sepas si te conviene balancear mas antes de correr la evaluacion

Uso:
    python reporte_cruzado_evaluacion.py
    (ejecutar desde la carpeta del proyecto, junto a historial.json y
     evaluacion_dataset.json)
"""
import json
import os

HISTORIAL_FILE = 'historial.json'
EVAL_FILE      = 'evaluacion_dataset.json'


def cargar(nombre_archivo):
    if not os.path.exists(nombre_archivo):
        print(f'No se encontro "{nombre_archivo}" en esta carpeta.')
        return None
    with open(nombre_archivo, encoding='utf-8') as f:
        return json.load(f)


def clave(nombre):
    return (nombre or '').strip().lower()


def main():
    historial = cargar(HISTORIAL_FILE)
    dataset   = cargar(EVAL_FILE)
    if historial is None or dataset is None:
        return

    # SP unicos con Deteccion de Anomalias ya ejecutada (el pool del que se puede importar)
    anom_items = [h for h in historial if h.get('tipo') == 'anomalias']
    sp_historial = {}
    for h in anom_items:
        k = clave(h.get('sp_name'))
        if k and k not in sp_historial:  # se queda con el mas reciente (el historial viene mas nuevo primero)
            sp_historial[k] = h.get('sp_name')

    # SP unicos en el dataset de evaluacion
    sp_dataset = {}
    for c in dataset:
        k = clave(c.get('nombre'))
        if k and k not in sp_dataset:
            sp_dataset[k] = c

    cubiertos  = sorted(set(sp_historial) & set(sp_dataset))
    pendientes = sorted(set(sp_historial) - set(sp_dataset))
    huerfanos  = sorted(set(sp_dataset) - set(sp_historial))

    print('=' * 70)
    print('REPORTE CRUZADO: Historial (Anomalias) vs Dataset de Evaluacion')
    print('=' * 70)
    print(f'SP unicos con Deteccion de Anomalias ejecutada : {len(sp_historial)}')
    print(f'Casos unicos en el dataset de Evaluacion        : {len(sp_dataset)}')
    print()
    print(f'>> Cubiertos (ya tienen caso de evaluacion)     : {len(cubiertos)}')
    print(f'>> Pendientes (analizados, sin caso de eval.)   : {len(pendientes)}')
    print(f'>> Huerfanos (en el dataset, sin respaldo hoy)  : {len(huerfanos)}')

    if pendientes:
        print()
        print('-' * 70)
        print(f'SP ANALIZADOS QUE AUN NO TIENEN CASO EN EVALUACION ({len(pendientes)}):')
        print('-' * 70)
        for k in pendientes:
            print(f'  - {sp_historial[k]}')

    if huerfanos:
        print()
        print('-' * 70)
        print(f'CASOS EN EL DATASET SIN UN SP CORRESPONDIENTE EN EL HISTORIAL HOY ({len(huerfanos)}):')
        print('(no es necesariamente un error: puede ser un caso agregado manualmente,')
        print(' o un SP que luego fue eliminado/renombrado en el historial)')
        print('-' * 70)
        for k in huerfanos:
            print(f'  - {sp_dataset[k].get("nombre")}')

    # Balance de etiquetas reales
    positivos = sum(1 for c in dataset if c.get('tiene_anomalia_real'))
    negativos = len(dataset) - positivos
    print()
    print('-' * 70)
    print('BALANCE DE ETIQUETAS REALES EN EL DATASET DE EVALUACION')
    print('-' * 70)
    print(f'  CON anomalia real : {positivos}  ({round(100*positivos/len(dataset),1) if dataset else 0}%)')
    print(f'  SIN anomalia real : {negativos}  ({round(100*negativos/len(dataset),1) if dataset else 0}%)')
    if dataset:
        ratio = min(positivos, negativos) / max(positivos, negativos) if max(positivos, negativos) else 0
        if ratio < 0.3:
            print('  Aviso: el dataset esta bastante desbalanceado (menos del 30% de la clase')
            print('  minoritaria). Para metricas mas confiables en tu tesis, conviene sumar mas')
            print('  casos de la clase con menos representacion.')


if __name__ == '__main__':
    main()
