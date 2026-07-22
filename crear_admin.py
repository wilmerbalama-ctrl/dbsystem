"""
Crea o restablece el usuario administrador de DB System.

Uso:
    python crear_admin.py

Ejecutar desde la carpeta del proyecto (junto a app.py). Pide un nombre de
usuario y una contraseña por consola (la contraseña no se guarda en texto
plano, solo su hash) y genera/reemplaza el archivo usuarios.json.
"""
import json
import getpass
from werkzeug.security import generate_password_hash

USUARIOS_FILE = 'usuarios.json'


def main():
    print('=' * 50)
    print('  DB System - Configuracion del usuario administrador')
    print('=' * 50)

    usuario = input('Nombre de usuario (ej: admin): ').strip()
    if not usuario:
        print('El nombre de usuario no puede estar vacio.')
        return

    password = getpass.getpass('Contraseña (no se muestra en pantalla): ')
    if len(password) < 6:
        print('La contraseña debe tener al menos 6 caracteres.')
        return

    confirmar = getpass.getpass('Confirma la contraseña: ')
    if password != confirmar:
        print('Las contraseñas no coinciden. Intenta de nuevo.')
        return

    data = {'usuario': usuario, 'password_hash': generate_password_hash(password)}
    with open(USUARIOS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)

    print()
    print(f'Listo. Usuario "{usuario}" configurado correctamente en "{USUARIOS_FILE}".')
    print('Ya puedes iniciar sesion en la aplicacion con estas credenciales.')


if __name__ == '__main__':
    main()
