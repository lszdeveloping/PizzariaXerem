"""Regressão de pagamentos divididos, sem conectar ao banco da operação.

Executar: python -m unittest discover -s tests -v
Os testes de persistência usam SQLite em memória, adaptando a sintaxe MySQL.
"""
import re
import sqlite3
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

import app as application
import db
from recebimentos import dinheiro, preparar_itens, preparar_recebimentos


FORMAS = [
    {'codigo': 1, 'nome': 'DINHEIRO'}, {'codigo': 2, 'nome': 'CARTOES'},
    {'codigo': 3, 'nome': 'GETNET'}, {'codigo': 4, 'nome': 'PIX'},
]
ITENS = [{'codpro': 101, 'descricao': 'Pizza teste', 'categoria': 'Pizzas',
          'qtd': 1, 'preco_unit': 130}]
DIVIDIDO = [{'forma_codigo': 1, 'valor': '50,00'},
            {'forma_codigo': 2, 'valor': '50.00'},
            {'forma_codigo': 4, 'valor': '30.00'}]


class CursorMemoria:
    def __init__(self, connection, dictionary=False):
        self.connection = connection
        self.cursor = connection.raw.cursor()
        self.dictionary = dictionary

    def execute(self, sql, params=()):
        sql = sql.replace('%s', '?').replace('FOR UPDATE', '')
        sql = sql.replace('START TRANSACTION', 'BEGIN')
        sql = sql.replace('INT AUTO_INCREMENT PRIMARY KEY', 'INTEGER PRIMARY KEY AUTOINCREMENT')
        sql = sql.replace('UNIQUE KEY uk_recebimento_forma', 'UNIQUE')
        sql = sql.replace('ENGINE=InnoDB', '')
        sql = re.sub(r'CAST\((\?) AS DECIMAL\(\d+,\d+\)\)', r'CAST(\1 AS NUMERIC)', sql)
        if self.connection.falhar_tabela and f'INSERT INTO {self.connection.falhar_tabela}' in sql:
            raise RuntimeError('Falha de gravação simulada')
        params = [str(v) if isinstance(v, Decimal) else v for v in params]
        self.cursor.execute(sql, params)
        return self

    def executemany(self, sql, rows):
        for row in rows:
            self.execute(sql, row)

    @property
    def lastrowid(self):
        return self.cursor.lastrowid

    @property
    def rowcount(self):
        return self.cursor.rowcount

    def _row(self, row):
        if row is not None and self.dictionary:
            return dict(zip((column[0] for column in self.cursor.description), row))
        return row

    def fetchone(self):
        return self._row(self.cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self.cursor.fetchall()]

    def close(self):
        self.cursor.close()


class BancoMemoria:
    def __init__(self):
        sqlite3.register_converter('TIMESTAMP', lambda value: datetime.fromisoformat(value.decode()))
        self.raw = sqlite3.connect(':memory:', detect_types=sqlite3.PARSE_DECLTYPES)
        self.raw.execute('PRAGMA foreign_keys = ON')
        self.raw.execute("ATTACH DATABASE ':memory:' AS sysloja")
        self.raw.create_function('NOW', 0, lambda: '2026-12-07 18:00:00')
        self.raw.create_function('CURDATE', 0, lambda: '2026-12-07')
        self.raw.create_function('CURTIME', 0, lambda: '18:00:00')
        self.falhar_tabela = None
        self.raw.executescript('''
            CREATE TABLE turnos (id INTEGER PRIMARY KEY, operador TEXT,
                aberto_em TIMESTAMP, fechado_em TIMESTAMP);
            INSERT INTO turnos VALUES (1, 'Caixa teste', '2026-12-07 18:00:00', NULL);
            CREATE TABLE vendas (id INTEGER PRIMARY KEY AUTOINCREMENT, data_hora TIMESTAMP,
                total NUMERIC, forma_pagamento TEXT, forma_codigo INT, observacao TEXT,
                turno_id INT, status TEXT, sysloja_orc INT, cliente_nome TEXT,
                cliente_zap TEXT, endereco TEXT);
            CREATE TABLE venda_itens (id INTEGER PRIMARY KEY AUTOINCREMENT, venda_id INT,
                codpro INT, descricao TEXT, categoria TEXT, qtd INT, preco_unit NUMERIC,
                subtotal NUMERIC, FOREIGN KEY (venda_id) REFERENCES vendas(id));
            CREATE TABLE secoes (id INTEGER PRIMARY KEY, nome TEXT, ordem INT);
            CREATE TABLE secao_itens (id INTEGER PRIMARY KEY, secao_id INT, codpro INT);
            CREATE TABLE pagamentos (id INTEGER PRIMARY KEY, turno_id INT, operador TEXT,
                descricao TEXT, valor NUMERIC, data_hora TIMESTAMP);
            CREATE TABLE sysloja.cdfrecto (Forma INT, DescForma TEXT, Inativo INT);
            INSERT INTO sysloja.cdfrecto VALUES
                (1, 'DINHEIRO', 0), (2, 'CARTOES', 0), (3, 'GETNET', 0), (4, 'PIX', 0);
            CREATE TABLE sysloja.orcament (NroOrc INTEGER PRIMARY KEY, DatOrc TEXT,
                HorOrc TEXT, TotOrc NUMERIC, ValDes NUMERIC, PerDes NUMERIC,
                ValDesAuto NUMERIC, ValDesDig NUMERIC, NomUsu TEXT, TipoPreco INT,
                Obs TEXT, NomeCliente TEXT);
            CREATE TABLE sysloja.orca_ite (NroOrc INT, Item INT, CodPro INT, QntVen NUMERIC,
                PcoUnt NUMERIC, TotVen NUMERIC, ValDesDig NUMERIC, PcoOri NUMERIC,
                PRIMARY KEY (NroOrc, Item));
            CREATE TABLE sysloja.orca_fpg (NroOrc INT, FormaRec INT, ValRec NUMERIC,
                PRIMARY KEY (NroOrc, FormaRec));
        ''')
        cur = self.cursor()
        db._criar_recebimentos(cur)
        cur.close()
        self.commit()

    def cursor(self, dictionary=False):
        return CursorMemoria(self, dictionary)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        # Cada chamada da aplicação fecha seu wrapper, mantendo o banco do teste.
        pass


class ValidacaoRecebimentosTest(unittest.TestCase):
    def test_exemplo_130_em_tres_formas(self):
        recebimentos = preparar_recebimentos(DIVIDIDO, Decimal('130.00'), FORMAS)
        self.assertEqual([r['valor'] for r in recebimentos],
                         [Decimal('50'), Decimal('50'), Decimal('30')])

    def test_centavos_nao_acumulam_erro_de_float(self):
        itens = [dict(ITENS[0], preco_unit=0.1), dict(ITENS[0], preco_unit=0.2)]
        _, total = preparar_itens(itens)
        self.assertEqual(total, Decimal('0.30'))
        recebimentos = preparar_recebimentos(
            [{'forma_codigo': 1, 'valor': '.10'}, {'forma_codigo': 4, 'valor': '.20'}], total, FORMAS)
        self.assertEqual(sum(r['valor'] for r in recebimentos), total)

    def test_preco_float_do_catalogo_e_normalizado_para_centavos(self):
        itens, total = preparar_itens([dict(ITENS[0], preco_unit=59.900001525878906)])
        self.assertEqual(itens[0]['preco_unit'], Decimal('59.90'))
        self.assertEqual(total, Decimal('59.90'))

    def test_mesma_forma_repetida_e_consolidada(self):
        resultado = preparar_recebimentos(
            [{'forma_codigo': 1, 'valor': 50}, {'forma_codigo': 1, 'valor': 80}], 130, FORMAS)
        self.assertEqual(resultado, [{'codigo': 1, 'forma': 'DINHEIRO', 'valor': Decimal('130')}])

    def test_bloqueia_soma_incompleta_ou_excedente(self):
        for valor in (129.99, 130.01):
            with self.subTest(valor=valor), self.assertRaisesRegex(ValueError, 'soma dos pagamentos'):
                preparar_recebimentos([{'forma_codigo': 1, 'valor': valor}], 130, FORMAS)

    def test_bloqueia_valores_invalidos(self):
        for valor in ('NaN', 'Infinity', '-Infinity', 'abc', None, True, '1.001', '100000000'):
            with self.subTest(valor=valor), self.assertRaises(ValueError):
                dinheiro(valor)

    def test_bloqueia_parcela_zero_ou_negativa(self):
        for valor in (0, -1):
            with self.subTest(valor=valor), self.assertRaises(ValueError):
                preparar_recebimentos([{'forma_codigo': 1, 'valor': valor}], 130, FORMAS)

    def test_bloqueia_forma_inativa_inexistente_ou_fracionaria(self):
        for codigo in (99, None, True, 1.9):
            with self.subTest(codigo=codigo), self.assertRaises(ValueError):
                preparar_recebimentos([{'forma_codigo': codigo, 'valor': 130}], 130, FORMAS)
        with self.assertRaises(ValueError):
            preparar_recebimentos([{'forma_codigo': 4, 'valor': 130}], 130, FORMAS[:2])


class FluxoRecebimentosTest(unittest.TestCase):
    def setUp(self):
        self.banco = BancoMemoria()
        self.addCleanup(self.banco.raw.close)
        patcher = patch.object(db, 'conectar', return_value=self.banco)
        patcher.start()
        self.addCleanup(patcher.stop)
        guard = patch('mysql.connector.connect', side_effect=AssertionError('Banco real proibido nos testes'))
        guard.start()
        self.addCleanup(guard.stop)
        application.app.config.update(TESTING=True)
        self.client = application.app.test_client()

    def criar_venda(self, recebimentos=None, valor=130):
        itens, total = preparar_itens([dict(ITENS[0], preco_unit=valor)])
        preparados = preparar_recebimentos(recebimentos or DIVIDIDO, total, FORMAS)
        return db.registrar_venda(itens, preparados, 'Teste de divisão')[0]

    def consultar(self, sql, params=()):
        return self.banco.raw.execute(sql, params).fetchall()

    def test_api_grava_uma_venda_com_tres_recebimentos(self):
        resposta = self.client.post('/api/vendas', json={'itens': ITENS, 'recebimentos': DIVIDIDO})
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.json['total'], 130)
        self.assertEqual(self.consultar('SELECT total, forma_codigo, forma_pagamento FROM vendas'),
                         [(130, 0, 'Dividido')])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM venda_itens'), [(1,)])
        self.assertEqual(self.consultar('SELECT forma_codigo, valor FROM venda_recebimentos ORDER BY id'),
                         [(1, 50), (2, 50), (4, 30)])

    def test_api_antiga_continua_aceitando_uma_forma(self):
        resposta = self.client.post('/api/vendas', json={'itens': ITENS, 'forma_codigo': 4})
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(self.consultar('SELECT forma_codigo, valor FROM venda_recebimentos'), [(4, 130)])

    def test_api_rejeita_divisao_incorreta_sem_gravar(self):
        for valor in (129, 131):
            resposta = self.client.post('/api/vendas', json={
                'itens': ITENS, 'recebimentos': [{'forma_codigo': 1, 'valor': valor}]})
            self.assertEqual(resposta.status_code, 400)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM vendas'), [(0,)])

    def test_api_dados_malformados_retornam_400(self):
        for payload in ([1], {'itens': [None]}, {'itens': [dict(ITENS[0], qtd='abc')]},
                        {'itens': ITENS, 'recebimentos': []}):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post('/api/vendas', json=payload).status_code, 400)

    def test_resumo_e_relatorio_somam_cada_parcela(self):
        self.criar_venda()
        self.criar_venda([{'forma_codigo': 1, 'valor': 20}], valor=20)
        esperado = {'DINHEIRO': 70, 'CARTOES': 50, 'PIX': 30}
        for dados in (db.resumo_turno(1), db.relatorio_vendas(1)):
            self.assertEqual({r['forma']: r['total'] for r in dados['por_pagamento']}, esperado)
            self.assertEqual(dados['qtd_vendas'], 2)
        self.assertEqual(db.resumo_turno(1)['total_vendido'], 150)
        self.assertEqual(db.relatorio_vendas(1)['total_geral'], 150)
        self.assertEqual({r['forma']: r['total'] for r in db.pendentes_envio(1)}, esperado)

    def test_pedidos_notinha_e_telas_mostram_os_valores(self):
        venda_id = self.criar_venda()
        self.assertEqual(len(db.listar_pedidos()[1][0]['recebimentos']), 3)
        self.assertEqual(len(db.buscar_pedido(venda_id)['recebimentos']), 3)
        for caminho in ('/pedidos', '/relatorio', '/admin', f'/pedidos/{venda_id}/notinha'):
            resposta = self.client.get(caminho)
            self.assertEqual(resposta.status_code, 200)
            texto = resposta.get_data(as_text=True)
            for trecho in ('DINHEIRO', 'CARTOES', 'PIX', '50,00', '30,00'):
                self.assertIn(trecho, texto)

    def test_sysloja_recebe_produtos_uma_vez_e_as_tres_formas(self):
        venda_id = self.criar_venda()
        enviados = db.enviar_prevendas(1)
        self.assertEqual(len(enviados), 1)
        numero = enviados[0]['nro_orc']
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(130,)])
        self.assertEqual(self.consultar('SELECT CodPro, QntVen, TotVen FROM sysloja.orca_ite'), [(101, 1, 130)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg ORDER BY FormaRec'),
                         [(1, 50), (2, 50), (4, 30)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (venda_id,)), [(numero,)])
        self.assertEqual(db.enviar_prevendas(1), [])
        self.assertEqual(db.pendentes_envio(1), [])

    def test_vendas_divididas_diferentes_nao_se_misturam(self):
        self.criar_venda()
        self.criar_venda()
        enviados = db.enviar_prevendas(1)
        self.assertEqual(len(enviados), 2)
        self.assertEqual(len({e['nro_orc'] for e in enviados}), 2)
        self.assertEqual(self.consultar('SELECT SUM(QntVen), SUM(TotVen) FROM sysloja.orca_ite'), [(2, 260)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orca_fpg'), [(6,)])

    def test_pagamento_unico_continua_agrupando_e_mesclando(self):
        forma = [{'forma_codigo': 1, 'valor': 40}]
        self.criar_venda(forma, valor=40)
        primeiro = db.enviar_prevendas(1)[0]
        self.criar_venda(forma, valor=40)
        segundo = db.enviar_prevendas(1)[0]
        self.assertTrue(segundo['mesclada'])
        self.assertEqual(primeiro['nro_orc'], segundo['nro_orc'])
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(80,)])
        self.assertEqual(self.consultar('SELECT QntVen, TotVen FROM sysloja.orca_ite'), [(2, 80)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(1, 80)])

    def test_vendas_simples_e_divididas_no_mesmo_envio(self):
        self.criar_venda()
        self.criar_venda([{'forma_codigo': 4, 'valor': 20}], valor=20)
        enviados = db.enviar_prevendas(1)
        self.assertEqual(len(enviados), 2)
        self.assertEqual(self.consultar('SELECT SUM(TotOrc) FROM sysloja.orcament'), [(150,)])
        self.assertEqual(self.consultar('SELECT SUM(ValRec) FROM sysloja.orca_fpg'), [(150,)])

    def test_pre_venda_processada_nao_recebe_novas_vendas(self):
        forma = [{'forma_codigo': 1, 'valor': 40}]
        self.criar_venda(forma, valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orcament SET TotOrc = 0')
        self.banco.commit()
        self.criar_venda(forma, valor=40)
        novo = db.enviar_prevendas(1)[0]
        self.assertNotEqual(novo['nro_orc'], numero)
        self.assertFalse(novo['mesclada'])

    def test_falha_nos_recebimentos_desfaz_venda_e_itens(self):
        self.banco.falhar_tabela = 'venda_recebimentos'
        with self.assertRaises(RuntimeError):
            self.criar_venda()
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM vendas'), [(0,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM venda_itens'), [(0,)])

    def test_divergencia_de_recebimentos_desfaz_todo_o_envio(self):
        dividida = self.criar_venda()
        self.criar_venda([{'forma_codigo': 1, 'valor': 20}], valor=20)
        self.banco.raw.execute('UPDATE venda_recebimentos SET valor = 1 WHERE venda_id = ?', (dividida,))
        self.banco.commit()
        with self.assertRaises(ValueError):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orca_ite'), [(0,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orca_fpg'), [(0,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM vendas WHERE sysloja_orc IS NOT NULL'), [(0,)])

    def test_migracao_preserva_antigas_e_nao_duplica_recebimentos(self):
        self.banco.raw.execute('''INSERT INTO vendas (total, forma_codigo, forma_pagamento,
            turno_id, sysloja_orc) VALUES (80, 4, 'PIX', 1, 77)''')
        self.banco.commit()
        self.criar_venda()
        for _ in range(2):
            cur = self.banco.cursor()
            db._criar_recebimentos(cur)
            cur.close()
            self.banco.commit()
        self.assertEqual(self.consultar('SELECT forma_codigo, valor FROM venda_recebimentos WHERE venda_id = 1'), [(4, 80)])
        self.assertEqual(self.consultar('SELECT forma_codigo, sysloja_orc FROM vendas WHERE id = 1'), [(4, 77)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM venda_recebimentos'), [(4,)])

    def test_excluir_venda_remove_recebimentos(self):
        venda_id = self.criar_venda()
        self.assertTrue(db.excluir_venda(venda_id))
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM venda_recebimentos'), [(0,)])

    def test_admin_sem_turnos_renderiza(self):
        self.banco.raw.execute('DELETE FROM turnos')
        self.banco.commit()
        self.assertEqual(self.client.get('/admin').status_code, 200)


if __name__ == '__main__':
    unittest.main()
