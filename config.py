"""Configuração por computador. Credenciais ficam fora do repositório."""
import json
import os
from pathlib import Path
import secrets


_arquivo = Path(__file__).resolve().with_name('config.local.json')
_local = json.loads(_arquivo.read_text(encoding='utf-8-sig')) if _arquivo.exists() else {}
_banco = _local.get('DB_CONFIG', {})

DB_CONFIG = {
    'host': os.getenv('PIZZARIA_DB_HOST', _banco.get('host', 'servidor')),
    'user': os.getenv('PIZZARIA_DB_USER', _banco.get('user', 'pizzaria')),
    'password': os.getenv('PIZZARIA_DB_PASSWORD', _banco.get('password', '')),
    'port': int(os.getenv('PIZZARIA_DB_PORT', _banco.get('port', 3306))),
}
DB_SYSLOJA = os.getenv('PIZZARIA_DB_SYSLOJA', _local.get('DB_SYSLOJA', 'sysloja'))
DB_PIZZARIA = os.getenv('PIZZARIA_DB_PIZZARIA', _local.get('DB_PIZZARIA', 'pizzaria_xerem'))
APP_SECRET_KEY = os.getenv('PIZZARIA_SECRET_KEY') or _local.get('APP_SECRET_KEY') or secrets.token_hex(32)
