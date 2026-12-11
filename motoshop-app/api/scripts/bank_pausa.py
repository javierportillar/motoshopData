#!/usr/bin/env python3
"""Pausa de accesos al banco: ver el estado y los logins de hoy, o liberarla.

Uso (desde `motoshop-app/api`, en la PC del negocio):

    uv run python scripts/bank_pausa.py            # estado + eventos de hoy
    uv run python scripts/bank_pausa.py --liberar  # quita la pausa a mano

No abre el navegador, no toca el banco y no lee el vault: sólo el archivo de
pausa y el registro de logins dentro del perfil del navegador del nodo.
Libera la pausa sólo cuando el banco ya deja entrar (tablero de canales en
verde o un ingreso manual exitoso).
"""

from __future__ import annotations

import argparse
import json
import sys

import motoshop_api.config  # noqa: F401  (efecto de importación: sincroniza el .env)
from motoshop_api.erp.bankreconciliation.node_config import NodeConfigError, load_node_config
from motoshop_api.erp.bankreconciliation.pausa_acceso import PausaDeAcceso


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--liberar", action="store_true", help="Quita la pausa de logins.")
    parser.add_argument("--ultimos", type=int, default=15, help="Eventos recientes a mostrar.")
    args = parser.parse_args(argv)

    try:
        config = load_node_config()
    except NodeConfigError as exc:
        print(f"ERROR: configuración del nodo inválida: {exc}", file=sys.stderr)
        return 1

    pausa = PausaDeAcceso(config.profile_dir, config.tenant)
    if args.liberar:
        pausa.liberar(por="consola")
        print(f"Pausa liberada para '{config.tenant}'.")
    print(json.dumps(pausa.resumen(ultimos=args.ultimos), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
