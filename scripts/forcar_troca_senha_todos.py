#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Ativa (ou desativa) a troca obrigatória de senha para todos os usuários.

O que faz, no modo normal:
  1. Grava em config_relatorio a chave troca_senha_obrigatoria_desde com o
     instante atual (ISO, fuso de Belém). A partir desse corte, no próximo
     login só vale senha alterada depois dele.
  2. Marca trocar_senha=1 para todos os usuários ativos (ativo=1).

Uso (rodar com o mesmo ambiente do app, ex. no shell do Render ou local
com DATABASE_URL apontando para o banco certo):
  python scripts/forcar_troca_senha_todos.py            # ativa
  python scripts/forcar_troca_senha_todos.py --dry-run  # só mostra o que faria
  python scripts/forcar_troca_senha_todos.py --desativar  # limpa o corte;
      as flags individuais trocar_senha=1 NÃO são mexidas

Não contém senha, token ou credencial. Depois de ativar, cada usuário troca
a senha uma única vez na tela "Atualize sua senha"; ao trocar, a flag é
limpa e a data da troca é registrada, então não há loop.
"""
import argparse
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app


def _contar(conn):
    """Retorna (total_ativos, ja_marcados) entre os usuários ativos."""
    total = app._fetchone(
        conn, "SELECT COUNT(*) AS total FROM usuarios WHERE ativo=1"
    )
    marcados = app._fetchone(
        conn,
        "SELECT COUNT(*) AS total FROM usuarios WHERE ativo=1 AND trocar_senha=1",
    )
    return int(total["total"]), int(marcados["total"])


def main():
    parser = argparse.ArgumentParser(
        description="Ativa/desativa a troca obrigatória de senha para todos os usuários."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Só mostra quantos usuários seriam marcados, sem alterar nada.",
    )
    parser.add_argument(
        "--desativar",
        action="store_true",
        help="Limpa o corte global (desliga a exigência). Não mexe nas flags individuais.",
    )
    args = parser.parse_args()

    app.init_db()
    conn = app.get_db()
    try:
        app._assegurar_colunas_usuarios_conn(conn)
        total, marcados = _contar(conn)
    finally:
        conn.close()

    if args.desativar:
        app.set_config("troca_senha_obrigatoria_desde", "")
        print("[TROCA-SENHA] Exigência global DESATIVADA (corte limpo).")
        print(f"[TROCA-SENHA] Flags individuais não alteradas: {marcados} de {total} usuários ativos seguem com trocar_senha=1.")
        return 0

    from datetime import datetime

    corte = datetime.now(app._TZ_BELEM).isoformat()
    if args.dry_run:
        print(f"[TROCA-SENHA] [dry-run] Corte que seria aplicado: {corte}")
        print(f"[TROCA-SENHA] [dry-run] Usuários ativos: {total} (já marcados: {marcados}; a marcar: {total - marcados}).")
        print("[TROCA-SENHA] [dry-run] Nada foi alterado.")
        return 0

    app.set_config("troca_senha_obrigatoria_desde", corte)
    conn = app.get_db()
    try:
        cur = app._exec(
            conn, "UPDATE usuarios SET trocar_senha=1 WHERE ativo=1"
        )
        marcados_agora = cur.rowcount
        conn.commit()
    finally:
        conn.close()

    print(f"[TROCA-SENHA] Corte aplicado: {corte}")
    print(f"[TROCA-SENHA] Usuários ativos marcados com trocar_senha=1: {marcados_agora} (de {total} ativos).")
    print("[TROCA-SENHA] No próximo login, cada um será levado à tela 'Atualize sua senha'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
