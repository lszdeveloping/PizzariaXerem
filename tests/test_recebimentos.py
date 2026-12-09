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

import mysql.connector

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
        if sql.startswith(('LOCK TABLES ', 'UNLOCK TABLES')):
            sql, params = 'SELECT 1', ()
        sql = sql.replace(f'`{db.DB_PIZZARIA}`.', '')
        if 'SELECT AUTO_INCREMENT FROM information_schema.TABLES' in sql:
            sql = "SELECT COALESCE((SELECT seq + 1 FROM sysloja.sqlite_sequence WHERE name = 'orcament'), 1)"
            params = ()
        sql = sql.replace('%s', '?').replace('FOR UPDATE', '')
        sql = sql.replace('START TRANSACTION', 'BEGIN')
        sql = sql.replace('INT AUTO_INCREMENT PRIMARY KEY', 'INTEGER PRIMARY KEY AUTOINCREMENT')
        sql = sql.replace('UNIQUE KEY uk_recebimento_forma', 'UNIQUE')
        sql = sql.replace('ENGINE=InnoDB', '')
        sql = re.sub(r'CAST\((\?) AS DECIMAL\(\d+,\d+\)\)', r'CAST(\1 AS NUMERIC)', sql)
        if self.connection.falhar_tabela and f'INSERT INTO {self.connection.falhar_tabela}' in sql:
            raise RuntimeError('Falha de gravação simulada')
        if self.connection.falhar_operacao and self.connection.falhar_operacao in sql:
            self.connection.falhar_operacao = None
            raise mysql.connector.IntegrityError('Falha de integridade simulada')
        params = [str(v) if isinstance(v, Decimal) else v for v in params]
        self.cursor.execute(sql, params)
        if self.connection.myisam and re.match(r'(?:INSERT INTO|UPDATE|DELETE FROM)\s+`?sysloja`?\.', sql.lstrip()):
            self.connection.raw.commit()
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
        self.falhar_operacao = None
        self.myisam = False
        self.autocommit = False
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
            CREATE TABLE sysloja.orcament (NroOrc INTEGER PRIMARY KEY AUTOINCREMENT, DatOrc TEXT,
                HorOrc TEXT, TotOrc NUMERIC, ValDes NUMERIC, PerDes NUMERIC, CodVen INT,
                NomUsu TEXT, ValDesAuto NUMERIC, CodCli INT, TipoPreco INT, ValDesDig NUMERIC,
                NotaFiscal NUMERIC, Modelo TEXT, Serie TEXT, Turno INT, NroVenCxa INT,
                COO TEXT, CCF TEXT, EmVenda INT, PrazoEntrega DATE, Obs TEXT,
                Origem INT, NomeCliente TEXT);
            CREATE TABLE sysloja.orca_ite (NroOrc INT, Item INT, CodPro INT, QntVen NUMERIC,
                PcoUnt NUMERIC, TotVen NUMERIC, ValDesDig NUMERIC, PcoOri NUMERIC,
                PRIMARY KEY (NroOrc, Item));
            CREATE TABLE sysloja.orca_fpg (Id INTEGER PRIMARY KEY AUTOINCREMENT,
                NroOrc NUMERIC, FormaRec INT, ValRec NUMERIC);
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

    def simular_envio_persistido_sem_vinculo(self, recebimentos=None, valor=130):
        venda_id = self.criar_venda(recebimentos, valor=valor)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE vendas SET sysloja_orc = NULL WHERE id = ?', (venda_id,))
        self.banco.commit()
        return venda_id, numero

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

    def test_prevendas_simples_e_divididas_tem_identificacao_pizzaria(self):
        self.criar_venda()
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT NomeCliente, NomUsu, CodCli, Origem FROM sysloja.orcament'),
                         [('PIZZARIA', 'PIZZARIA', None, None), ('PIZZARIA', 'PIZZARIA', None, None)])

    def test_identificador_ja_e_preenchido_no_insert(self):
        self.banco.raw.executescript('''CREATE TRIGGER sysloja.exigir_identificador
            BEFORE INSERT ON orcament WHEN NEW.NomeCliente IS NULL OR NEW.NomeCliente <> 'PIZZARIA' BEGIN
                SELECT RAISE(ABORT, 'Identificacao deve ser informada no INSERT');
            END;''')
        self.criar_venda()
        db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT NomeCliente FROM sysloja.orcament'), [('PIZZARIA',)])

    def test_identificacao_antiga_e_atualizada_sem_alterar_cliente_vinculado(self):
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute("UPDATE sysloja.orcament SET NomeCliente = 'PIZZARIA XEREM', CodCli = 123, Origem = 7")
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 3, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(1)[0]
        self.assertTrue(enviado['mesclada'])
        self.assertEqual(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT NomeCliente, CodCli, Origem, TotOrc FROM sysloja.orcament'),
                         [('PIZZARIA', 123, 7, 70)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(3, 70)])

    def test_prevenda_sem_identificacao_recebe_marca_no_proximo_acumulo(self):
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orcament SET NomeCliente = NULL, CodCli = 321')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 3, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(1)[0]
        self.assertTrue(enviado['mesclada'])
        self.assertEqual(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT NomeCliente, CodCli, TotOrc FROM sysloja.orcament'),
                         [('PIZZARIA', 321, 70)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(3, 70)])

    def test_identificador_alterado_nao_e_sobrescrito_por_novo_envio(self):
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        db.enviar_prevendas(1)
        self.banco.raw.execute("UPDATE sysloja.orcament SET NomeCliente = 'OUTRO', CodCli = 123")
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 3, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'identificação'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT NomeCliente, CodCli, TotOrc FROM sysloja.orcament'),
                         [('OUTRO', 123, 40)])

    def test_identificacao_divergente_no_destino_desfaz_envio(self):
        self.criar_venda()
        self.banco.raw.executescript('''CREATE TRIGGER sysloja.alterar_identificacao
            AFTER INSERT ON orcament BEGIN
                UPDATE orcament SET NomeCliente = 'OUTRO' WHERE NroOrc = NEW.NroOrc;
            END;''')
        with self.assertRaisesRegex(ValueError, 'identificação'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas'), [(None,)])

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

    def test_quatro_formas_com_valores_diferentes_em_envios_sucessivos(self):
        for codigo, valor in ((1, 11), (2, 23), (3, 37), (4, 41)):
            self.criar_venda([{'forma_codigo': codigo, 'valor': valor}], valor=valor)
        db.enviar_prevendas(1)
        dividido = [{'forma_codigo': 4, 'valor': 47}, {'forma_codigo': 3, 'valor': 31},
                    {'forma_codigo': 2, 'valor': 19}, {'forma_codigo': 1, 'valor': 13}]
        self.criar_venda(dividido, valor=110)
        for codigo, valor in ((4, 43), (3, 29), (2, 17), (1, 7)):
            self.criar_venda([{'forma_codigo': codigo, 'valor': valor}], valor=valor)
        enviados = db.enviar_prevendas(1)
        self.assertEqual(len(enviados), 5)
        self.assertEqual(self.consultar('''SELECT FormaRec, SUM(ValRec)
            FROM sysloja.orca_fpg GROUP BY FormaRec ORDER BY FormaRec'''),
            [(1, 31), (2, 59), (3, 97), (4, 131)])
        self.assertEqual(db.enviar_prevendas(1), [])

    def test_nao_mescla_se_recebimento_foi_trocado_no_sysloja(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orca_fpg SET FormaRec = 4')
        self.banco.commit()
        nova = self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'recebimentos'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(40,)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(4, 40)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (nova,)), [(None,)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id <> ?', (nova,)), [(numero,)])

    def test_nao_recria_recebimento_apagado_de_prevenda_aberta(self):
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        db.enviar_prevendas(1)
        self.banco.raw.execute('DELETE FROM sysloja.orca_fpg')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 3, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'recebimentos'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(40,)])

    def test_codigo_dinheiro_com_nome_getnet_nao_e_enviado(self):
        venda_id = self.criar_venda([{'forma_codigo': 3, 'valor': 80}], valor=80)
        self.banco.raw.execute('UPDATE vendas SET forma_codigo = 1 WHERE id = ?', (venda_id,))
        self.banco.raw.execute('UPDATE venda_recebimentos SET forma_codigo = 1 WHERE venda_id = ?', (venda_id,))
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'Venda #'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])

    def test_totais_de_duas_vendas_nao_compensam_recebimentos_incorretos(self):
        primeira = self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        segunda = self.criar_venda([{'forma_codigo': 1, 'valor': 60}], valor=60)
        self.banco.raw.execute('UPDATE venda_recebimentos SET valor = 50 WHERE venda_id IN (?, ?)',
                              (primeira, segunda))
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'Venda #'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])

    def test_confere_destino_antes_de_confirmar_envio(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        self.criar_venda([{'forma_codigo': 3, 'valor': 30}], valor=30)
        self.banco.raw.executescript('''CREATE TRIGGER sysloja.trocar_forma
            AFTER INSERT ON orca_fpg WHEN NEW.FormaRec = 3 BEGIN
                UPDATE orca_fpg SET FormaRec = 4 WHERE NroOrc = NEW.NroOrc;
            END;''')
        with self.assertRaisesRegex(ValueError, 'recebimentos'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM vendas WHERE sysloja_orc IS NOT NULL'), [(0,)])

    def test_valores_float_no_sysloja_sao_conferidos_em_centavos(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': '59.90'}], valor='59.90')
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orcament SET TotOrc = 59.900001525878906')
        self.banco.raw.execute('UPDATE sysloja.orca_fpg SET ValRec = 59.900001525878906')
        self.banco.raw.execute('UPDATE sysloja.orca_ite SET TotVen = 59.900001525878906')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': '.10'}], valor='.10')
        enviado = db.enviar_prevendas(1)[0]
        self.assertTrue(enviado['mesclada'])
        self.assertEqual(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT FormaRec, ROUND(ValRec, 2) FROM sysloja.orca_fpg'), [(1, 60)])

    def test_nao_mescla_com_prevenda_que_ja_tinha_legado_getnet_incorreto(self):
        antiga = self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        db.enviar_prevendas(1)
        self.banco.raw.execute('UPDATE vendas SET forma_codigo = 1 WHERE id = ?', (antiga,))
        self.banco.raw.execute('UPDATE venda_recebimentos SET forma_codigo = 1')
        self.banco.raw.execute('UPDATE sysloja.orca_fpg SET FormaRec = 1')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'Venda #'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(40,)])

    def test_recebimento_duplicado_no_sysloja_nao_recebe_soma_duas_vezes(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('DROP TABLE sysloja.orca_fpg')
        self.banco.raw.execute('CREATE TABLE sysloja.orca_fpg (NroOrc INT, FormaRec INT, ValRec NUMERIC)')
        self.banco.raw.executemany('INSERT INTO sysloja.orca_fpg VALUES (?, 1, 20)', [(numero,), (numero,)])
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'recebimentos'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT ValRec FROM sysloja.orca_fpg'), [(20,), (20,)])

    def test_prevenda_com_identificacao_alterada_nao_recebe_novos_valores(self):
        self.criar_venda([{'forma_codigo': 4, 'valor': 40}], valor=40)
        db.enviar_prevendas(1)
        self.banco.raw.execute("UPDATE sysloja.orcament SET NomUsu = 'OUTRO'")
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 4, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'identificação'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(40,)])

    def test_diferenca_de_valor_no_sysloja_e_informada_com_numero(self):
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orca_fpg SET ValRec = 39')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 3, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, f'#{numero}.*recebimentos.*40,00.*39,00'):
            db.enviar_prevendas(1)

    def test_forma_inativada_depois_da_venda_nao_e_enviada(self):
        self.criar_venda([{'forma_codigo': 3, 'valor': 40}], valor=40)
        self.banco.raw.execute('UPDATE sysloja.cdfrecto SET Inativo = 1 WHERE Forma = 3')
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'inativa'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])

    def test_catalogo_com_seis_meios_nao_desloca_codigos_das_quatro_formas(self):
        self.banco.raw.executemany('INSERT INTO sysloja.cdfrecto VALUES (?, ?, 0)',
                                  [(5, 'VENDA A PRAZO'), (6, 'FUNCIONARIOS')])
        self.banco.commit()
        self.assertEqual(db.listar_formas_pagamento(), FORMAS)
        for codigo in (5, 6):
            resposta = self.client.post('/api/vendas', json={'itens': ITENS, 'forma_codigo': codigo})
            self.assertEqual(resposta.status_code, 400)

    def test_admin_discrimina_valores_das_quatro_formas_enviadas(self):
        dividido = [{'forma_codigo': codigo, 'valor': valor}
                    for codigo, valor in ((4, 59), (3, 37), (2, 23), (1, 11))]
        self.criar_venda(dividido)
        self.client.get('/admin')
        with self.client.session_transaction() as sessao:
            token = sessao['token_envio']
        resposta = self.client.post('/admin/enviar', data={'turno': 1, 'token': token}, follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        texto = resposta.get_data(as_text=True)
        for trecho in ('1 - DINHEIRO: R$ 11,00', '2 - CARTOES: R$ 23,00',
                       '3 - GETNET: R$ 37,00', '4 - PIX: R$ 59,00'):
            self.assertIn(trecho, texto)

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

    def test_numero_de_prevenda_apagada_nao_e_reutilizado_no_mesmo_turno(self):
        antiga = self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        for tabela in ('orca_fpg', 'orca_ite', 'orcament'):
            self.banco.raw.execute(f'DELETE FROM sysloja.{tabela} WHERE NroOrc = ?', (numero,))
        self.banco.commit()
        nova = self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(1)[0]
        self.assertGreater(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT id, sysloja_orc FROM vendas ORDER BY id'),
                         [(antiga, numero), (nova, enviado['nro_orc'])])
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(30,)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(1, 30)])

    def test_numero_de_prevenda_apagada_nao_mistura_turnos(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        for tabela in ('orca_fpg', 'orca_ite', 'orcament'):
            self.banco.raw.execute(f'DELETE FROM sysloja.{tabela} WHERE NroOrc = ?', (numero,))
        self.banco.raw.execute("UPDATE turnos SET fechado_em = '2026-12-07 23:00:00'")
        self.banco.raw.execute("INSERT INTO turnos VALUES (2, 'Outro caixa', '2026-12-08 18:00:00', NULL)")
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(2)[0]
        self.assertGreater(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT turno_id, sysloja_orc FROM vendas ORDER BY id'),
                         [(1, numero), (2, enviado['nro_orc'])])
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(30,)])

    def test_envio_respeita_auto_increment_do_sysloja_apos_exclusao(self):
        self.banco.raw.execute('INSERT INTO sysloja.orcament (NroOrc, TotOrc) VALUES (5271, 0)')
        self.banco.raw.execute('DELETE FROM sysloja.orcament WHERE NroOrc = 5271')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        self.assertGreater(db.enviar_prevendas(1)[0]['nro_orc'], 5271)

    def test_contador_atrasado_nao_cria_cabecalho_com_recebimentos_antigos(self):
        self.banco.raw.execute('INSERT INTO sysloja.orca_fpg (NroOrc, FormaRec, ValRec) VALUES (10, 4, 900)')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'próximo número 1; mínimo seguro 11'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])
        self.assertEqual(self.consultar('SELECT NroOrc, FormaRec, ValRec FROM sysloja.orca_fpg'), [(10, 4, 900)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas'), [(None,)])

    def test_numeracao_confere_tambem_historico_local_e_itens_antigos(self):
        self.banco.raw.execute('''INSERT INTO vendas (total, forma_codigo, forma_pagamento, turno_id, sysloja_orc)
            VALUES (20, 1, 'DINHEIRO', 12, 20)''')
        self.banco.raw.execute('''INSERT INTO sysloja.orca_ite (NroOrc, Item, CodPro, QntVen, PcoUnt, TotVen)
            VALUES (30, 1, 101, 1, 25, 25)''')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, 'mínimo seguro 31'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])

    def test_contador_adiantado_envia_sem_tocar_em_recebimentos_historicos(self):
        self.banco.raw.execute('INSERT INTO sysloja.orca_fpg (NroOrc, FormaRec, ValRec) VALUES (10, 4, 900)')
        self.banco.raw.execute('INSERT INTO sysloja.orcament (NroOrc, TotOrc) VALUES (20, 0)')
        self.banco.raw.execute('DELETE FROM sysloja.orcament WHERE NroOrc = 20')
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(1)[0]
        self.assertEqual(enviado['nro_orc'], 21)
        self.assertEqual(self.consultar('SELECT NroOrc, FormaRec, ValRec FROM sysloja.orca_fpg ORDER BY NroOrc'),
                         [(10, 4, 900), (21, 1, 30)])

    def test_divergencia_de_total_informa_valores_de_cada_banco(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orcament SET TotOrc = 39.99')
        self.banco.commit()
        nova = self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        with self.assertRaisesRegex(ValueError, f'#{numero}.*total divergente.*39,99.*40,00.*turno 1'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (nova,)), [(None,)])
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(39.99,)])

    def test_historico_de_outro_turno_nao_entra_no_total_da_prevenda_atual(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('''INSERT INTO vendas
            (total, forma_codigo, forma_pagamento, turno_id, sysloja_orc)
            VALUES (10, 1, 'DINHEIRO', 2, ?)''', (numero,))
        self.banco.commit()
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(1)[0]
        self.assertEqual(enviado['nro_orc'], numero)
        self.assertTrue(enviado['mesclada'])
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament'), [(70,)])
        self.assertEqual(self.consultar('SELECT total, sysloja_orc FROM vendas WHERE turno_id = 2'), [(10, numero)])

    def test_recupera_5271_do_turno_atual_preservando_historico_de_quatro_turnos(self):
        self.banco.raw.execute('INSERT INTO sysloja.orcament (NroOrc, TotOrc) VALUES (5270, 0)')
        self.banco.raw.execute('DELETE FROM sysloja.orcament WHERE NroOrc = 5270')
        self.banco.raw.execute("UPDATE turnos SET fechado_em = '2026-12-07 23:00:00'")
        self.banco.raw.execute("INSERT INTO turnos VALUES (125, 'Caixa atual', '2026-12-08 18:00:00', NULL)")
        self.banco.commit()
        atual = self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        numero = db.enviar_prevendas(125)[0]['nro_orc']
        self.assertEqual(numero, 5271)
        self.banco.raw.execute('UPDATE vendas SET sysloja_orc = NULL WHERE id = ?', (atual,))
        for turno, codigo, nome, valor in ((12, 1, 'DINHEIRO', 20), (14, 4, 'PIX', 30),
                                           (15, 4, 'PIX', 40), (16, 4, 'PIX', 50)):
            cur = self.banco.raw.execute('''INSERT INTO vendas
                (turno_id, total, forma_codigo, forma_pagamento, sysloja_orc) VALUES (?, ?, ?, ?, ?)''',
                (turno, valor, codigo, nome, numero))
            self.banco.raw.execute('''INSERT INTO venda_recebimentos
                (venda_id, forma_codigo, forma_pagamento, valor) VALUES (?, ?, ?, ?)''',
                (cur.lastrowid, codigo, nome, valor))
        self.banco.commit()
        historico = self.consultar('SELECT id, turno_id, total, sysloja_orc FROM vendas WHERE turno_id <> 125')
        enviado = db.enviar_prevendas(125)[0]
        self.assertTrue(enviado['recuperada'])
        self.assertEqual(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT COUNT(*), SUM(TotOrc) FROM sysloja.orcament'), [(1, 30)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(1, 30)])
        self.assertEqual(self.consultar('SELECT QntVen, TotVen FROM sysloja.orca_ite'), [(1, 30)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (atual,)), [(numero,)])
        self.assertEqual(self.consultar('SELECT id, turno_id, total, sysloja_orc FROM vendas WHERE turno_id <> 125'), historico)
        self.assertEqual(db.enviar_prevendas(125), [])

    def test_recuperacao_de_pagamento_dividido_nao_repete_produtos_ou_valores(self):
        venda_id, numero = self.simular_envio_persistido_sem_vinculo()
        enviado = db.enviar_prevendas(1)[0]
        self.assertTrue(enviado['recuperada'])
        self.assertEqual(enviado['nro_orc'], numero)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(1,)])
        self.assertEqual(self.consultar('SELECT QntVen, TotVen FROM sysloja.orca_ite'), [(1, 130)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg ORDER BY FormaRec'),
                         [(1, 50), (2, 50), (4, 30)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (venda_id,)), [(numero,)])

    def test_recuperacao_nao_vincula_produto_diferente_com_mesmo_total(self):
        venda_id, _ = self.simular_envio_persistido_sem_vinculo([{'forma_codigo': 1, 'valor': 30}], valor=30)
        self.banco.raw.execute('UPDATE sysloja.orca_ite SET CodPro = 999')
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'sem vínculo local'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (venda_id,)), [(None,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(1,)])
        self.assertEqual(self.consultar('SELECT CodPro FROM sysloja.orca_ite'), [(999,)])

    def test_recuperacao_nao_troca_forma_com_mesmo_total(self):
        venda_id, _ = self.simular_envio_persistido_sem_vinculo([{'forma_codigo': 1, 'valor': 30}], valor=30)
        self.banco.raw.execute('UPDATE sysloja.orca_fpg SET FormaRec = 4')
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'sem vínculo local'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(1,)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (venda_id,)), [(None,)])
        self.assertEqual(self.consultar('SELECT FormaRec, ValRec FROM sysloja.orca_fpg'), [(4, 30)])

    def test_recuperacao_incompleta_bloqueia_antes_de_gravar_outros_lotes(self):
        primeira, _ = self.simular_envio_persistido_sem_vinculo([{'forma_codigo': 4, 'valor': 30}], valor=30)
        segunda = self.criar_venda([{'forma_codigo': 1, 'valor': 20}], valor=20)
        self.banco.raw.execute('DELETE FROM sysloja.orca_fpg')
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'sem vínculo local'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT id, sysloja_orc FROM vendas ORDER BY id'),
                         [(primeira, None), (segunda, None)])
        self.assertEqual(self.consultar('SELECT COUNT(*), SUM(TotOrc) FROM sysloja.orcament'), [(1, 30)])

    def test_recuperacao_nao_reenvia_pedido_que_virou_parte_de_lote_maior(self):
        self.simular_envio_persistido_sem_vinculo([{'forma_codigo': 1, 'valor': 30}], valor=30)
        self.criar_venda([{'forma_codigo': 1, 'valor': 20}], valor=20)
        with self.assertRaisesRegex(ValueError, 'sem vínculo local'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(1,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM vendas WHERE sysloja_orc IS NULL'), [(2,)])

    def test_recuperacao_nao_escolhe_entre_duas_prevendas_iguais(self):
        venda_id, numero = self.simular_envio_persistido_sem_vinculo([{'forma_codigo': 1, 'valor': 30}], valor=30)
        outra = self.banco.raw.execute('''INSERT INTO sysloja.orcament (TotOrc, NomUsu, NomeCliente, Obs)
            SELECT TotOrc, NomUsu, NomeCliente, Obs FROM sysloja.orcament WHERE NroOrc = ?''', (numero,)).lastrowid
        self.banco.raw.execute('''INSERT INTO sysloja.orca_ite (NroOrc, Item, CodPro, QntVen, PcoUnt, TotVen)
            SELECT ?, Item, CodPro, QntVen, PcoUnt, TotVen FROM sysloja.orca_ite WHERE NroOrc = ?''', (outra, numero))
        self.banco.raw.execute('''INSERT INTO sysloja.orca_fpg (NroOrc, FormaRec, ValRec)
            SELECT ?, FormaRec, ValRec FROM sysloja.orca_fpg WHERE NroOrc = ?''', (outra, numero))
        self.banco.commit()
        with self.assertRaisesRegex(ValueError, 'mesmas vendas pendentes'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(2,)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas WHERE id = ?', (venda_id,)), [(None,)])

    def test_numero_reutilizado_por_outro_turno_nao_recebe_acumulo(self):
        antiga = self.criar_venda([{'forma_codigo': 1, 'valor': 40}], valor=40)
        numero = db.enviar_prevendas(1)[0]['nro_orc']
        self.banco.raw.execute('UPDATE sysloja.orcament SET Obs = ?', (db._obs_prevenda(2, 'DINHEIRO', 1),))
        self.banco.commit()
        nova = self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        enviado = db.enviar_prevendas(1)[0]
        self.assertNotEqual(enviado['nro_orc'], numero)
        self.assertFalse(enviado['mesclada'])
        self.assertEqual(self.consultar('SELECT TotOrc FROM sysloja.orcament ORDER BY NroOrc'), [(40,), (30,)])
        status = {v['id']: v['sysloja_status'] for v in db.relatorio_vendas(1)['vendas']}
        self.assertEqual(status, {antiga: 'processada', nova: 'enviada'})

    def test_turno_da_observacao_e_conferido_antes_de_confirmar(self):
        self.criar_venda()
        self.banco.raw.executescript('''CREATE TRIGGER sysloja.alterar_turno
            AFTER INSERT ON orcament BEGIN
                UPDATE orcament SET Obs = 'PIZZARIA TURNO #00002 - DINHEIRO (1 venda(s))'
                WHERE NroOrc = NEW.NroOrc;
            END;''')
        with self.assertRaisesRegex(ValueError, 'não identifica o turno 1'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(0,)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas'), [(None,)])

    def test_falha_nos_recebimentos_desfaz_venda_e_itens(self):
        self.banco.falhar_tabela = 'venda_recebimentos'
        with self.assertRaises(RuntimeError):
            self.criar_venda()
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM vendas'), [(0,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM venda_itens'), [(0,)])

    def test_falha_myisam_informa_numero_sem_repetir_o_envio(self):
        self.criar_venda([{'forma_codigo': 1, 'valor': 30}], valor=30)
        self.banco.myisam = True
        self.banco.falhar_operacao = 'INSERT INTO sysloja.orca_fpg'
        with self.assertRaisesRegex(ValueError, 'pré-vendas #1.*antes de repetir'):
            db.enviar_prevendas(1)
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orcament'), [(1,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orca_ite'), [(1,)])
        self.assertEqual(self.consultar('SELECT COUNT(*) FROM sysloja.orca_fpg'), [(0,)])
        self.assertEqual(self.consultar('SELECT sysloja_orc FROM vendas'), [(None,)])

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

    def test_migracao_legada_identifica_getnet_e_nao_adivinha_forma_desconhecida(self):
        self.banco.raw.executemany('''INSERT INTO vendas (total, forma_pagamento, turno_id)
            VALUES (80, ?, 1)''', [(' GETNET ',), ('Cartão de crédito',), ('PIX',), ('Outra',)])
        cur = self.banco.cursor()
        db._criar_recebimentos(cur)
        cur.close()
        self.banco.commit()
        self.assertEqual(self.consultar('SELECT forma_codigo FROM vendas ORDER BY id'),
                         [(3,), (2,), (4,), (None,)])
        self.assertEqual(self.consultar('SELECT forma_codigo, valor FROM venda_recebimentos ORDER BY venda_id'),
                         [(3, 80), (2, 80), (4, 80)])
        self.assertTrue(any(p['forma'] == 'Outra' for p in db.pendentes_envio(1)))
        with self.assertRaisesRegex(ValueError, 'Venda #'):
            db.enviar_prevendas(1)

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
