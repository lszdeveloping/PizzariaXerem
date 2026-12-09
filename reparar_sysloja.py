"""Auditoria e reparo assistido de pré-vendas repetidas, inclusive em MyISAM.

Sem --aplicar, executa apenas SELECT. Nunca altera as vendas locais.
"""
import argparse
import base64
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from config import DB_CONFIG, DB_PIZZARIA, DB_SYSLOJA
from recebimentos import dinheiro, preco_produto


TABELAS = ('orcament', 'orca_ite', 'orca_fpg')


class ReparoBloqueado(ValueError):
    pass


def nome_sql(nome):
    return '`' + nome.replace('`', '``') + '`'


def tabela(banco, nome):
    return f'{nome_sql(banco)}.{nome_sql(nome)}'


def codificar(valor):
    if isinstance(valor, Decimal):
        return {'__tipo__': 'decimal', 'valor': str(valor)}
    if isinstance(valor, (datetime, date, time)):
        return {'__tipo__': type(valor).__name__, 'valor': valor.isoformat()}
    if isinstance(valor, timedelta):
        return {'__tipo__': 'timedelta', 'valor': (valor.days * 86400 + valor.seconds) * 1000000 + valor.microseconds}
    if isinstance(valor, bytes):
        return {'__tipo__': 'bytes', 'valor': base64.b64encode(valor).decode('ascii')}
    raise TypeError(f'Tipo de backup não suportado: {type(valor).__name__}')


def decodificar(valor):
    if set(valor) != {'__tipo__', 'valor'}:
        return valor
    tipos = {'decimal': Decimal, 'datetime': datetime.fromisoformat, 'date': date.fromisoformat,
             'time': time.fromisoformat, 'timedelta': lambda v: timedelta(microseconds=v),
             'bytes': lambda v: base64.b64decode(v)}
    return tipos[valor['__tipo__']](valor['valor']) if valor['__tipo__'] in tipos else valor


def canonico(valor):
    return json.dumps(valor, default=codificar, sort_keys=True, ensure_ascii=True, separators=(',', ':'))


def assinatura(dados):
    # O contador pode avançar sem mudar os registros aprovados para reparo.
    conteudo = {chave: valor for chave, valor in dados.items() if chave != 'numeracao'}
    return hashlib.sha256(canonico(conteudo).encode('utf-8')).hexdigest()


def consultar(cur, sql, parametros=()):
    cur.execute(sql, parametros)
    return cur.fetchall()


def escalar(cur, sql, parametros=()):
    return next(iter(consultar(cur, sql, parametros)[0].values()))


def carregar_dados(cur, turno, venda, numeracao=None):
    from db import _prefixo_obs_prevenda
    v = tabela(DB_PIZZARIA, 'vendas')
    vi = tabela(DB_PIZZARIA, 'venda_itens')
    vr = tabela(DB_PIZZARIA, 'venda_recebimentos')
    cab = tabela(DB_SYSLOJA, 'orcament')
    origem = consultar(cur, f'SELECT * FROM {v} WHERE id = %s', (venda,))
    if len(origem) != 1:
        raise ReparoBloqueado('Venda de origem não encontrada de forma única.')
    fonte = origem[0]
    pendentes = consultar(cur, f'''SELECT * FROM {v}
        WHERE turno_id = %s AND sysloja_orc IS NULL AND forma_codigo = %s AND total = %s ORDER BY id''',
        (turno, fonte['forma_codigo'], fonte['total']))
    fontes = []
    for pendente in pendentes:
        vid = pendente['id']
        fontes.append({'venda': pendente,
                       'itens': consultar(cur, f'SELECT * FROM {vi} WHERE venda_id = %s ORDER BY id', (vid,)),
                       'recebimentos': consultar(cur, f'SELECT * FROM {vr} WHERE venda_id = %s ORDER BY id', (vid,))})
    cabecalhos = consultar(cur, f'''SELECT * FROM {cab} WHERE NomUsu = %s
        AND COALESCE(TotOrc, 0) > 0 AND Obs LIKE %s ORDER BY NroOrc''',
        ('PIZZARIA', _prefixo_obs_prevenda(turno) + '%'))
    registros = []
    for cabecalho in cabecalhos:
        numero = int(cabecalho['NroOrc'])
        if escalar(cur, f'SELECT COUNT(*) FROM {v} WHERE turno_id = %s AND sysloja_orc = %s', (turno, numero)):
            continue
        if escalar(cur, f'SELECT COUNT(*) FROM {cab} WHERE NroOrc = %s', (numero,)) != 1:
            raise ReparoBloqueado(f'Número #{numero} repetido nos cabeçalhos do SysLoja.')
        registros.append({'orcament': cabecalho,
                          'orca_ite': consultar(cur, f'SELECT * FROM {tabela(DB_SYSLOJA, "orca_ite")} WHERE NroOrc = %s ORDER BY Item', (numero,)),
                          'orca_fpg': consultar(cur, f'SELECT * FROM {tabela(DB_SYSLOJA, "orca_fpg")} WHERE NroOrc = %s ORDER BY Id', (numero,))})
    numeros = [int(r['orcament']['NroOrc']) for r in registros]
    historico = []
    if numeros:
        marcas = ','.join(['%s'] * len(numeros))
        historico = consultar(cur, f'SELECT * FROM {v} WHERE sysloja_orc IN ({marcas}) ORDER BY id', numeros)
    if numeracao is None:
        proximo = escalar(cur, '''SELECT AUTO_INCREMENT FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s''', (DB_SYSLOJA, 'orcament'))
        maior = int(escalar(cur, f'SELECT COALESCE(MAX(sysloja_orc), 0) FROM {v}'))
        for nome in TABELAS:
            maior = max(maior, int(escalar(cur, f'SELECT COALESCE(MAX(NroOrc), 0) FROM {tabela(DB_SYSLOJA, nome)}')))
        numeracao = {'proximo': int(proximo or 0), 'minimo': maior + 1}
    return {'banco_sysloja': DB_SYSLOJA, 'banco_pizzaria': DB_PIZZARIA, 'turno': turno, 'venda_id': venda,
            'origem': fonte, 'pendentes': fontes, 'registros': registros,
            'historico_local': historico, 'numeracao': numeracao}


def montar_plano(dados):
    from db import _assinatura_itens_prevenda, _obs_prevenda
    fonte = dados['origem']
    if fonte['turno_id'] != dados['turno'] or fonte['sysloja_orc'] is not None:
        raise ReparoBloqueado('A venda de origem deve continuar pendente no turno informado.')
    candidatas = [f for f in dados['pendentes'] if f['venda']['id'] == dados['venda_id']]
    if len(candidatas) != 1:
        raise ReparoBloqueado('Venda pendente não encontrada de forma única.')
    origem = candidatas[0]
    total = dinheiro(fonte['total'])
    codigo = fonte['forma_codigo']
    if len(origem['recebimentos']) != 1 or codigo not in (1, 2, 3, 4):
        raise ReparoBloqueado('Este reparo exige uma venda com uma única forma de pagamento.')
    pagamento = origem['recebimentos'][0]
    if pagamento['forma_codigo'] != codigo or dinheiro(pagamento['valor']) != total or total <= 0:
        raise ReparoBloqueado('O recebimento local não confere com a venda.')
    sig = lambda itens: _assinatura_itens_prevenda(
        [(i['codpro'], i['qtd'], i['preco_unit'], i['subtotal']) for i in itens])
    produtos = sig(origem['itens'])
    if not produtos or sum(dinheiro(i['subtotal']) for i in origem['itens']) != total:
        raise ReparoBloqueado('Os itens locais não conferem com o total.')
    iguais = [f for f in dados['pendentes'] if sig(f['itens']) == produtos
              and len(f['recebimentos']) == 1 and f['recebimentos'][0]['forma_codigo'] == codigo
              and dinheiro(f['recebimentos'][0]['valor']) == total]
    if len(iguais) != 1:
        raise ReparoBloqueado('Há mais de uma venda pendente com os mesmos itens e pagamentos; exige conferência manual.')
    if not dados['registros']:
        raise ReparoBloqueado('Não há pré-vendas sem vínculo para este reparo.')
    atuais = []
    for registro in dados['registros']:
        cab = registro['orcament']
        numero = int(cab['NroOrc'])
        if not {'NotaFiscal', 'NroVenCxa', 'EmVenda', 'CodCli'}.issubset(cab):
            raise ReparoBloqueado(f'#{numero}: estrutura insuficiente para conferir a situação fiscal e o cliente.')
        if any(Decimal(str(cab.get(c) or 0)) != 0 for c in ('NotaFiscal', 'NroVenCxa', 'EmVenda')):
            raise ReparoBloqueado(f'#{numero}: existe nota fiscal, venda ou atendimento em andamento.')
        if Decimal(str(cab['CodCli'] or 0)) != 0:
            raise ReparoBloqueado(f'#{numero}: cliente cadastrado vinculado; exige conferência manual.')
        if ((cab.get('NomeCliente') or '').strip().upper() not in ('', 'PIZZARIA', 'PIZZARIA XEREM')
                or cab['Obs'] != _obs_prevenda(dados['turno'], fonte['forma_pagamento'], 1)
                or preco_produto(cab['TotOrc']) != total):
            raise ReparoBloqueado(f'#{numero}: há outro envio sem vínculo neste turno; não corresponde à venda escolhida.')
        itens = _assinatura_itens_prevenda([(i['CodPro'], i['QntVen'], i['PcoUnt'], i['TotVen']) for i in registro['orca_ite']])
        if itens != produtos:
            raise ReparoBloqueado(f'#{numero}: produtos, quantidades ou preços diferentes da venda escolhida.')
        recebimentos = registro['orca_fpg']
        candidatos = [r for r in recebimentos if r['FormaRec'] == codigo and preco_produto(r['ValRec']) == total]
        if len(candidatos) != 1:
            raise ReparoBloqueado(f'#{numero}: não é possível distinguir um único recebimento atual dos antigos.')
        atual = candidatos[0]
        if (atual.get('Id') is None or atual['Id'] != max(r['Id'] for r in recebimentos)
                or sum(r['Id'] == atual['Id'] for r in recebimentos) != 1):
            raise ReparoBloqueado(f'#{numero}: o recebimento atual não é o último registro único por Id.')
        atuais.append({'numero': numero, 'id': int(atual['Id']), 'forma': int(codigo), 'valor': str(total)})
    if dados['numeracao']['proximo'] < dados['numeracao']['minimo']:
        raise ReparoBloqueado(f'Numeração insegura: mínimo {dados["numeracao"]["minimo"]}. Nenhum ajuste automático será feito.')
    return {'turno': dados['turno'], 'venda_pendente': dados['venda_id'], 'valor': str(total),
            'pre_vendas_a_retirar': [r['numero'] for r in atuais],
            'itens_a_retirar': sum(len(r['orca_ite']) for r in dados['registros']),
            'recebimentos_atuais_a_retirar': atuais,
            'recebimentos_historicos_preservados': sum(len(r['orca_fpg']) for r in dados['registros']) - len(atuais),
            'vendas_locais_preservadas': len(dados['historico_local']),
            'numeracao': dados['numeracao'], 'confirmacao': assinatura(dados)}


def bloquear(cur):
    # Não usar START TRANSACTION após LOCK TABLES: liberaria os bloqueios.
    alvos = [f'{tabela(DB_SYSLOJA, n)} WRITE' for n in TABELAS]
    alvos += [f'{tabela(DB_PIZZARIA, n)} READ' for n in ('vendas', 'venda_itens', 'venda_recebimentos')]
    cur.execute('LOCK TABLES ' + ', '.join(alvos))


def salvar_backup(dados, pasta):
    pasta = Path(pasta)
    pasta.mkdir(parents=True, exist_ok=True)
    nome = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '_' + uuid.uuid4().hex[:8] + '.json'
    destino = pasta / nome
    with destino.open('x', encoding='utf-8') as arquivo:
        json.dump({'versao': 1, 'assinatura': assinatura(dados), 'dados': dados}, arquivo,
                  default=codificar, ensure_ascii=True, indent=2)
        arquivo.flush()
        os.fsync(arquivo.fileno())
    return destino


def executar_reparo(cn, dados, confirmacao, pasta_backup):
    if confirmacao != assinatura(dados):
        raise ReparoBloqueado('Confirmação diferente do plano. Execute a auditoria novamente.')
    cn.autocommit = False
    cur = cn.cursor(dictionary=True)
    bloqueado = False
    backup = None
    try:
        bloquear(cur)
        bloqueado = True
        atual = carregar_dados(cur, dados['turno'], dados['venda_id'], dados['numeracao'])
        if assinatura(atual) != confirmacao:
            raise ReparoBloqueado('Os dados mudaram desde a auditoria. Nenhuma remoção foi iniciada.')
        plano = montar_plano(atual)
        backup = salvar_backup(atual, pasta_backup)
        for recebimento in plano['recebimentos_atuais_a_retirar']:
            cur.execute(f'DELETE FROM {tabela(DB_SYSLOJA, "orca_fpg")} WHERE Id = %s AND NroOrc = %s',
                        (recebimento['id'], recebimento['numero']))
            if cur.rowcount != 1:
                raise ReparoBloqueado('Quantidade inesperada ao retirar recebimento atual.')
        numeros = plano['pre_vendas_a_retirar']
        marcas = ','.join(['%s'] * len(numeros))
        cur.execute(f'DELETE FROM {tabela(DB_SYSLOJA, "orca_ite")} WHERE NroOrc IN ({marcas})', numeros)
        if cur.rowcount != plano['itens_a_retirar']:
            raise ReparoBloqueado('Quantidade inesperada ao retirar itens.')
        cur.execute(f'DELETE FROM {tabela(DB_SYSLOJA, "orcament")} WHERE NroOrc IN ({marcas})', numeros)
        if cur.rowcount != len(numeros):
            raise ReparoBloqueado('Quantidade inesperada ao retirar cabeçalhos.')
        # Confere todos os recebimentos antigos, inclusive seus Ids e números.
        for registro, recibo in zip(atual['registros'], plano['recebimentos_atuais_a_retirar']):
            encontrados = consultar(cur, f'SELECT * FROM {tabela(DB_SYSLOJA, "orca_fpg")} WHERE NroOrc = %s ORDER BY Id', (recibo['numero'],))
            esperados = [r for r in registro['orca_fpg'] if r['Id'] != recibo['id']]
            if Counter(canonico(r) for r in encontrados) != Counter(canonico(r) for r in esperados):
                raise ReparoBloqueado('Os recebimentos históricos não passaram na conferência final.')
        cn.commit()
        return backup, plano
    except Exception as erro:
        cn.rollback()
        if backup is not None:
            raise ReparoBloqueado(f'Reparo interrompido. MyISAM pode manter remoções parciais. '
                                 f'Backup completo: {backup}. Use a restauração antes de tentar novamente.') from erro
        raise
    finally:
        if bloqueado:
            cur.execute('UNLOCK TABLES')
        cur.close()


def restaurar_backup(cn, caminho, confirmacao, aplicar=False):
    documento = json.loads(Path(caminho).read_text(encoding='utf-8'), object_hook=decodificar)
    dados = documento['dados']
    if (documento['versao'] != 1 or documento['assinatura'] != assinatura(dados)
            or dados['banco_sysloja'] != DB_SYSLOJA or dados['banco_pizzaria'] != DB_PIZZARIA):
        raise ReparoBloqueado('Backup inválido ou de outros bancos.')
    plano = montar_plano(dados)
    if not aplicar:
        return plano
    if confirmacao != documento['assinatura']:
        raise ReparoBloqueado('Confirmação diferente da assinatura do backup.')
    cn.autocommit = False
    cur = cn.cursor(dictionary=True)
    bloqueado = False
    try:
        bloquear(cur)
        bloqueado = True
        fonte = consultar(cur, f'SELECT * FROM {tabela(DB_PIZZARIA, "vendas")} WHERE id = %s', (dados['venda_id'],))
        if canonico(fonte) != canonico([dados['origem']]):
            raise ReparoBloqueado('A venda local mudou ou já foi enviada; restauração automática bloqueada.')
        # Recusa sobrescrever mudanças externas; só restaura um subconjunto do backup.
        for registro in dados['registros']:
            numero = registro['orcament']['NroOrc']
            for nome in TABELAS:
                originais = [registro[nome]] if nome == 'orcament' else registro[nome]
                existentes = consultar(cur, f'SELECT * FROM {tabela(DB_SYSLOJA, nome)} WHERE NroOrc = %s', (numero,))
                contagem = Counter(canonico(r) for r in originais)
                if Counter(canonico(r) for r in existentes) - contagem:
                    raise ReparoBloqueado(f'#{numero}: {nome} mudou fora do reparo; restauração bloqueada.')
        for registro in dados['registros']:
            numero = registro['orcament']['NroOrc']
            for nome in reversed(TABELAS):
                cur.execute(f'DELETE FROM {tabela(DB_SYSLOJA, nome)} WHERE NroOrc = %s', (numero,))
            for nome in TABELAS:
                linhas = [registro[nome]] if nome == 'orcament' else registro[nome]
                if linhas:
                    colunas = list(linhas[0])
                    campos = ','.join(nome_sql(c) for c in colunas)
                    marcas = ','.join(['%s'] * len(colunas))
                    cur.executemany(f'INSERT INTO {tabela(DB_SYSLOJA, nome)} ({campos}) VALUES ({marcas})',
                                    [[r[c] for c in colunas] for r in linhas])
        for registro in dados['registros']:
            numero = registro['orcament']['NroOrc']
            for nome in TABELAS:
                esperados = [registro[nome]] if nome == 'orcament' else registro[nome]
                encontrados = consultar(cur, f'SELECT * FROM {tabela(DB_SYSLOJA, nome)} WHERE NroOrc = %s', (numero,))
                if Counter(canonico(r) for r in encontrados) != Counter(canonico(r) for r in esperados):
                    raise ReparoBloqueado(f'#{numero}: a restauração de {nome} não passou na conferência final.')
        cn.commit()
        return plano
    finally:
        if bloqueado:
            cur.execute('UNLOCK TABLES')
        cur.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--turno', type=int)
    parser.add_argument('--venda', type=int)
    parser.add_argument('--aplicar', action='store_true')
    parser.add_argument('--confirmar')
    parser.add_argument('--restaurar', type=Path)
    args = parser.parse_args()
    if not args.restaurar and (not args.turno or not args.venda):
        parser.error('Informe --turno e --venda para auditar.')
    try:
        import mysql.connector
    except ModuleNotFoundError:
        from iniciar import preparar_ambiente
        raiz = Path(__file__).resolve().parent
        python = preparar_ambiente(raiz, raiz)
        return subprocess.call([str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
    cn = None
    try:
        cn = mysql.connector.connect(database=DB_PIZZARIA, autocommit=True, **DB_CONFIG)
        if args.restaurar:
            plano = restaurar_backup(cn, args.restaurar, args.confirmar, args.aplicar)
        else:
            cur = cn.cursor(dictionary=True)
            try:
                dados = carregar_dados(cur, args.turno, args.venda)
                plano = montar_plano(dados)
            finally:
                cur.close()
            if args.aplicar:
                backup, plano = executar_reparo(cn, dados, args.confirmar, Path(__file__).resolve().parent / '.backups' / 'reparos_sysloja')
                print(f'Backup: {backup}')
        print(json.dumps(plano, ensure_ascii=True, indent=2))
        print('REPARO APLICADO.' if args.aplicar else 'SOMENTE AUDITORIA. Nenhum registro foi alterado.')
        return 0
    except (ReparoBloqueado, mysql.connector.Error, OSError) as erro:
        print(f'BLOQUEADO: {erro}')
        return 1
    finally:
        if cn is not None:
            cn.close()


if __name__ == '__main__':
    raise SystemExit(main())
