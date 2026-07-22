"""
Detecta SP duplicados dentro de evaluacion_dataset.json (el dataset de casos con
etiqueta real usado por el modulo de Evaluacion de Metricas).

Uso:
    python detectar_duplicados_evaluacion.py
    (ejecutar desde la carpeta del proyecto, junto a evaluacion_dataset.json)
"""
import json
import os
from collections import defaultdict

ARCHIVO = 'evaluacion_dataset.json'


def main():
    if not os.path.exists(ARCHIVO):
        print(f'No se encontro "{ARCHIVO}" en esta carpeta.')
        return

    with open(ARCHIVO, encoding='utf-8') as f:
        dataset = json.load(f)

    print(f'Total de casos en el dataset: {len(dataset)}')

    # Agrupa por nombre de SP (sin distinguir mayus/minus ni espacios extra)
    grupos = defaultdict(list)
    for caso in dataset:
        clave = (caso.get('nombre', '') or '').strip().lower()
        grupos[clave].append(caso)

    duplicados = {k: v for k, v in grupos.items() if len(v) > 1}

    if not duplicados:
        print('No se encontraron nombres de SP duplicados. El dataset esta limpio.')
        return

    total_casos_duplicados = sum(len(v) for v in duplicados.values())
    print(f'\nSP con mas de una entrada: {len(duplicados)}')
    print(f'Total de filas involucradas en duplicados: {total_casos_duplicados}')
    print('-' * 70)

    for nombre, casos in duplicados.items():
        print(f'\n>> "{casos[0].get("nombre")}"  ({len(casos)} entradas)')
        for c in casos:
            print(f'    id={c.get("id")} | etiqueta_real={"SI" if c.get("tiene_anomalia_real") else "NO"} '
                  f'| categoria={c.get("categoria_real","-")} | fecha={c.get("fecha","-")}')

    print('\nSugerencia: conserva solo 1 entrada por SP (la mas reciente o la que tenga '
          'la etiqueta que consideres correcta) y elimina el resto desde la interfaz '
          '(boton de basurero en la fila correspondiente).')


if __name__ == '__main__':
    main()
