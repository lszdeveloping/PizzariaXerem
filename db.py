"""Camada de acesso a dados: produtos do sysloja (leitura) e vendas no banco próprio."""
from decimal import Decimal, InvalidOperation

import mysql.connector

from config import DB_CONFIG, DB_SYSLOJA, DB_PIZZARIA
from recebimentos import codigo_forma_legada, dinheiro, preco_produto, preparar_itens

# Grupos do sysloja (produtos.CodGru) que viram seções do cardápio
GRUPOS_SECAO = {19: 'Pizzas', 20: 'Esfihas', 21: 'Beirutes', 10: 'Bebidas'}
# Ordem fixa das seções na tela de vendas (Bebidas por último)
ORDEM_SECOES = ('Pizzas', 'Esfihas', 'Beirutes', 'Lanches', 'Adicionais', 'Bebidas')
PRODUTO_RODIZIO = 'PIZZA RODIZIO POR PESSOA'
# Códigos aprovados manualmente que não estão nos grupos mapeados
EXTRAS_APROVADOS = (67,)       # PASTEL ASSADO SABORES (Lanches)

# Formas de pagamento espelhadas do sysloja (cdfrecto)
FORMAS_SYSLOJA = (1, 2, 3, 4)  # DINHEIRO, CARTOES, GETNET, PIX
# Fluxo de status dos pedidos ("Saiu pra entrega" é opcional: consumo no local/retirada)
STATUS_PEDIDO = ('Recebido', 'Preparando', 'Saiu pra entrega', 'Entregue')
# Status que aparecem no monitor da cozinha: o pedido só sai da tela quando é marcado
# como "Entregue" (último status do fluxo)
STATUS_MONITOR = STATUS_PEDIDO[:-1]
# Combos: produto que conta como quantidades em outros grupos na contagem de vendidos.
# codpro -> ((grupo, qtd por unidade vendida), ...); o valor fica todo no primeiro grupo.
COMBOS = {
    910: (('Esfihas', 3), ('Bebidas', 1)),  # ESFIHA PROMOCAO 3 MAIS COCA
}
USUARIO_PREVENDA = 'PIZZARIA'  # NomUsu gravado nas pré-vendas enviadas
IDENTIFICADOR_PREVENDA = 'PIZZARIA'  # orcament.NomeCliente aparece como "Identificação" no SysLoja.
FORMA_DIVIDIDA = 0  # Marcador interno; nunca é enviado como FormaRec ao sysloja.


def conectar(database):
    return mysql.connector.connect(database=database, **DB_CONFIG)


def criar_banco_vendas():
    """Cria o banco/tabelas de vendas se ainda não existirem."""
    cn = mysql.connector.connect(**DB_CONFIG)
    cur = cn.cursor()
    cur.execute(f"CREATE DATABASE IF NOT EXISTS {DB_PIZZARIA} CHARACTER SET utf8mb4")
    cur.execute(f"USE {DB_PIZZARIA}")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS vendas (
            id INT AUTO_INCREMENT PRIMARY KEY,
            data_hora DATETIME NOT NULL,
            total DECIMAL(10,2) NOT NULL,
            forma_pagamento VARCHAR(20) NOT NULL,
            observacao VARCHAR(255) NULL
        ) ENGINE=InnoDB
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS venda_itens (
            id INT AUTO_INCREMENT PRIMARY KEY,
            venda_id INT NOT NULL,
            codpro INT NOT NULL,
            descricao VARCHAR(200) NOT NULL,
            categoria VARCHAR(20) NOT NULL,
            qtd INT NOT NULL,
            preco_unit DECIMAL(10,2) NOT NULL,
            subtotal DECIMAL(10,2) NOT NULL,
            CONSTRAINT fk_venda FOREIGN KEY (venda_id) REFERENCES vendas(id)
        ) ENGINE=InnoDB
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS turnos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            operador VARCHAR(60) NOT NULL,
            aberto_em DATETIME NOT NULL,
            fechado_em DATETIME NULL
        ) ENGINE=InnoDB
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pagamentos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            turno_id INT NOT NULL,
            operador VARCHAR(60) NOT NULL,
            descricao VARCHAR(255) NOT NULL,
            valor DECIMAL(10,2) NOT NULL,
            data_hora DATETIME NOT NULL,
            CONSTRAINT fk_pag_turno FOREIGN KEY (turno_id) REFERENCES turnos(id)
        ) ENGINE=InnoDB
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS secoes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(50) NOT NULL UNIQUE,
            ordem INT NOT NULL DEFAULT 0
        ) ENGINE=InnoDB
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS secao_itens (
            id INT AUTO_INCREMENT PRIMARY KEY,
            secao_id INT NOT NULL,
            codpro INT NOT NULL UNIQUE,
            CONSTRAINT fk_secao FOREIGN KEY (secao_id) REFERENCES secoes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB
    """)
    # Migrações: código da forma (cdfrecto) e nº da pré-venda enviada ao sysloja
    for coluna, ddl in (
        ('forma_codigo', "ALTER TABLE vendas ADD COLUMN forma_codigo SMALLINT NULL"),
        ('sysloja_orc', "ALTER TABLE vendas ADD COLUMN sysloja_orc INT NULL"),
        ('turno_id', "ALTER TABLE vendas ADD COLUMN turno_id INT NULL"),
        ('cliente_nome', "ALTER TABLE vendas ADD COLUMN cliente_nome VARCHAR(80) NULL"),
        ('cliente_zap', "ALTER TABLE vendas ADD COLUMN cliente_zap VARCHAR(20) NULL"),
        ('endereco', "ALTER TABLE vendas ADD COLUMN endereco VARCHAR(255) NULL"),
        ('status', "ALTER TABLE vendas ADD COLUMN status VARCHAR(20) NULL"),
    ):
        cur.execute("""
            SELECT COUNT(*) FROM information_schema.columns
            WHERE table_schema = %s AND table_name = 'vendas' AND column_name = %s
        """, (DB_PIZZARIA, coluna))
        if cur.fetchone()[0] == 0:
            cur.execute(ddl)
    # Nomes de seção podem passar de 20 caracteres
    cur.execute("ALTER TABLE venda_itens MODIFY categoria VARCHAR(50) NOT NULL")
    _criar_recebimentos(cur)
    cn.commit()
    cur.close()
    cn.close()
    _seed_secoes()
    _organizar_secoes()
    _sincronizar_grupos()


def _criar_recebimentos(cur):
    """Migração aditiva: preserva as vendas antigas e permite várias formas por venda."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS venda_recebimentos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            venda_id INT NOT NULL,
            forma_codigo SMALLINT NOT NULL,
            forma_pagamento VARCHAR(50) NOT NULL,
            valor DECIMAL(10,2) NOT NULL,
            UNIQUE KEY uk_recebimento_forma (venda_id, forma_codigo),
            CONSTRAINT fk_recebimento_venda FOREIGN KEY (venda_id)
                REFERENCES vendas(id) ON DELETE CASCADE
        ) ENGINE=InnoDB
    """)
    cur.execute("SELECT id, forma_pagamento FROM vendas WHERE forma_codigo IS NULL")
    legadas = [(codigo_forma_legada(nome), vid) for vid, nome in cur.fetchall()]
    cur.executemany("UPDATE vendas SET forma_codigo = %s WHERE id = %s AND forma_codigo IS NULL",
                    [(codigo, vid) for codigo, vid in legadas if codigo is not None])
    placeholders = ','.join(['%s'] * len(FORMAS_SYSLOJA))
    cur.execute(f"""
        INSERT INTO venda_recebimentos (venda_id, forma_codigo, forma_pagamento, valor)
        SELECT v.id, v.forma_codigo, v.forma_pagamento, v.total
        FROM vendas v
        WHERE v.forma_codigo IN ({placeholders})
          AND NOT EXISTS (SELECT 1 FROM venda_recebimentos r WHERE r.venda_id = v.id)
    """, FORMAS_SYSLOJA)


def _seed_secoes():
    """Popula o cadastro na primeira execução com as categorias e produtos originais."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("SELECT COUNT(*) FROM secoes")
    if cur.fetchone()[0] > 0:
        cur.close()
        cn.close()
        return
    for ordem, nome in enumerate(ORDEM_SECOES, start=1):
        cur.execute("INSERT INTO secoes (nome, ordem) VALUES (%s, %s)", (nome, ordem))
    cur.execute("SELECT id, nome FROM secoes")
    ids = {nome: sid for sid, nome in cur.fetchall()}
    placeholders_gr = ','.join(['%s'] * len(GRUPOS_SECAO))
    placeholders_ap = ','.join(['%s'] * len(EXTRAS_APROVADOS))
    cur.execute(f"""
        SELECT DesPro, COALESCE(CodGru, 0), CodPro
        FROM {DB_SYSLOJA}.produtos
        WHERE COALESCE(Inativo, 0) = 0
          AND COALESCE(PcoVen, 0) > 0
          AND (CodGru IN ({placeholders_gr})
               OR UPPER(DesPro) LIKE 'ADICIONAL%'
               OR CodPro IN ({placeholders_ap}))
    """, tuple(GRUPOS_SECAO) + EXTRAS_APROVADOS)
    linhas = [(ids[_categoria(des, gru)], cod) for des, gru, cod in cur.fetchall()]
    cur.executemany("INSERT INTO secao_itens (secao_id, codpro) VALUES (%s, %s)", linhas)
    cn.commit()
    cur.close()
    cn.close()


def _organizar_secoes():
    """Garante as seções padrão na ordem fixa e move os ADICIONAL% pra seção Adicionais."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    for ordem, nome in enumerate(ORDEM_SECOES, start=1):
        cur.execute("INSERT IGNORE INTO secoes (nome, ordem) VALUES (%s, %s)", (nome, ordem))
        cur.execute("UPDATE secoes SET ordem = %s WHERE nome = %s", (ordem, nome))
    cur.execute("SELECT id FROM secoes WHERE nome = 'Adicionais'")
    adicionais_id = cur.fetchone()[0]
    cur.execute(f"""
        UPDATE secao_itens si
        JOIN {DB_SYSLOJA}.produtos p ON p.CodPro = si.codpro
        SET si.secao_id = %s
        WHERE UPPER(p.DesPro) LIKE 'ADICIONAL%%'
    """, (adicionais_id,))
    cn.commit()
    cur.close()
    cn.close()


def _sincronizar_grupos():
    """Produto novo dos grupos mapeados (ou ADICIONAL%) entra sozinho na seção correspondente."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("SELECT id, nome FROM secoes")
    ids = {nome: sid for sid, nome in cur.fetchall()}
    grupos = {g: ids[nome] for g, nome in GRUPOS_SECAO.items() if nome in ids}
    if grupos and 'Adicionais' in ids:
        placeholders = ','.join(['%s'] * len(grupos))
        cur.execute(f"""
            SELECT p.DesPro, p.CodGru, p.CodPro
            FROM {DB_SYSLOJA}.produtos p
            LEFT JOIN secao_itens si ON si.codpro = p.CodPro
            WHERE si.codpro IS NULL
              AND COALESCE(p.Inativo, 0) = 0
              AND COALESCE(p.PcoVen, 0) > 0
              AND (p.CodGru IN ({placeholders}) OR UPPER(p.DesPro) LIKE 'ADICIONAL%%')
        """, tuple(grupos))
        novos = [(ids[_categoria(des, gru)], cod) for des, gru, cod in cur.fetchall()]
        if novos:
            cur.executemany("INSERT IGNORE INTO secao_itens (secao_id, codpro) VALUES (%s, %s)", novos)
            cn.commit()
    cur.close()
    cn.close()


def listar_formas_pagamento():
    """Formas de pagamento ativas espelhadas do sysloja.cdfrecto."""
    cn = conectar(DB_SYSLOJA)
    cur = cn.cursor()
    placeholders = ','.join(['%s'] * len(FORMAS_SYSLOJA))
    cur.execute(f"""
        SELECT Forma, DescForma FROM cdfrecto
        WHERE Forma IN ({placeholders}) AND COALESCE(Inativo, 0) = 0
        ORDER BY Forma
    """, FORMAS_SYSLOJA)
    formas = [{'codigo': f, 'nome': d} for f, d in cur.fetchall()]
    cur.close()
    cn.close()
    return formas


def _categoria(despro, codgru):
    if despro.upper().startswith('ADICIONAL'):
        return 'Adicionais'
    return GRUPOS_SECAO.get(codgru, 'Lanches')


def listar_produtos():
    """Produtos do cadastro (seções), com descrição e preço atuais do sysloja.
    Sincroniza os grupos antes de listar: produto novo cadastrado no sysloja entra
    no cardápio sem precisar reiniciar o sistema."""
    _sincronizar_grupos()
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute(f"""
        SELECT p.CodPro, p.DesPro, p.PcoVen, s.nome
        FROM secoes s
        JOIN secao_itens si ON si.secao_id = s.id
        JOIN {DB_SYSLOJA}.produtos p ON p.CodPro = si.codpro
        WHERE COALESCE(p.Inativo, 0) = 0 AND COALESCE(p.PcoVen, 0) > 0
        ORDER BY s.ordem, s.nome, p.DesPro
    """)
    produtos = [
        {'codpro': cod, 'descricao': des, 'preco': float(preco_produto(pco)), 'categoria': secao}
        for cod, des, pco, secao in cur.fetchall()
    ]
    cur.close()
    cn.close()
    return produtos


def listar_cadastro():
    """Seções com seus itens (inclui inativos/sem preço, sinalizados) para a tela de cadastro."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("SELECT id, nome, ordem FROM secoes ORDER BY ordem, nome")
    secoes = [{'id': sid, 'nome': nome, 'ordem': ordem, 'itens': []} for sid, nome, ordem in cur.fetchall()]
    por_id = {s['id']: s for s in secoes}
    cur.execute(f"""
        SELECT si.id, si.secao_id, si.codpro, p.DesPro, p.PcoVen,
               COALESCE(p.Inativo, 0), (p.CodPro IS NULL)
        FROM secao_itens si
        LEFT JOIN {DB_SYSLOJA}.produtos p ON p.CodPro = si.codpro
        ORDER BY p.DesPro
    """)
    for iid, sid, codpro, despro, pco, inativo, orfao in cur.fetchall():
        por_id[sid]['itens'].append({
            'id': iid,
            'codpro': codpro,
            'descricao': despro or '(não existe no sysloja)',
            'preco': float(pco or 0),
            'problema': bool(orfao) or bool(inativo) or not pco,
        })
    cur.close()
    cn.close()
    return secoes


def criar_secao(nome):
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("SELECT COALESCE(MAX(ordem), 0) + 1 FROM secoes")
    ordem = cur.fetchone()[0]
    cur.execute("INSERT INTO secoes (nome, ordem) VALUES (%s, %s)", (nome, ordem))
    cn.commit()
    cur.close()
    cn.close()


def excluir_secao(secao_id):
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("DELETE FROM secoes WHERE id = %s", (secao_id,))  # itens caem em cascata
    cn.commit()
    cur.close()
    cn.close()


def buscar_produto_sysloja(codpro):
    """Consulta um produto no sysloja pelo código. Retorna None se não existir."""
    cn = conectar(DB_SYSLOJA)
    cur = cn.cursor()
    cur.execute("""
        SELECT CodPro, DesPro, COALESCE(PcoVen, 0), COALESCE(Inativo, 0)
        FROM produtos WHERE CodPro = %s
    """, (codpro,))
    r = cur.fetchone()
    cur.close()
    cn.close()
    if not r:
        return None
    return {'codpro': r[0], 'descricao': r[1], 'preco': float(r[2]), 'inativo': bool(r[3])}


def adicionar_item(secao_id, codpro):
    """Vincula um produto do sysloja a uma seção. Retorna (ok, mensagem)."""
    produto = buscar_produto_sysloja(codpro)
    if produto is None:
        return False, f'Código {codpro} não existe no sysloja.'
    if produto['inativo']:
        return False, f"Código {codpro} ({produto['descricao']}) está INATIVO no sysloja."
    if produto['preco'] <= 0:
        return False, f"Código {codpro} ({produto['descricao']}) está sem preço de venda no sysloja."
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    try:
        cur.execute("INSERT INTO secao_itens (secao_id, codpro) VALUES (%s, %s)", (secao_id, codpro))
        cn.commit()
    except mysql.connector.IntegrityError:
        cn.rollback()
        return False, f"Código {codpro} ({produto['descricao']}) já está cadastrado em uma seção."
    finally:
        cur.close()
        cn.close()
    return True, f"{produto['descricao']} adicionado."


def remover_item(item_id):
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("DELETE FROM secao_itens WHERE id = %s", (item_id,))
    cn.commit()
    cur.close()
    cn.close()


def turno_aberto():
    """Turno em andamento (fechado_em nulo) ou None."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    cur.execute("SELECT id, operador, aberto_em FROM turnos WHERE fechado_em IS NULL ORDER BY id DESC LIMIT 1")
    turno = cur.fetchone()
    cur.close()
    cn.close()
    return turno


def abrir_turno(operador):
    """Abre um turno novo. Retorna (turno, erro)."""
    if turno_aberto():
        return None, 'Já existe um turno aberto. Feche-o no Resumo antes de abrir outro.'
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("INSERT INTO turnos (operador, aberto_em) VALUES (%s, NOW())", (operador,))
    cn.commit()
    turno_id = cur.lastrowid
    cur.close()
    cn.close()
    return {'id': turno_id, 'operador': operador}, None


def fechar_turno():
    """Fecha o turno aberto. Retorna o id fechado ou None."""
    turno = turno_aberto()
    if not turno:
        return None
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("UPDATE turnos SET fechado_em = NOW() WHERE id = %s", (turno['id'],))
    cn.commit()
    cur.close()
    cn.close()
    return turno['id']


def listar_turnos(limite=60):
    """Turnos mais recentes primeiro, para o seletor do resumo."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    cur.execute("""
        SELECT id, operador, aberto_em, fechado_em
        FROM turnos ORDER BY id DESC LIMIT %s
    """, (limite,))
    turnos = cur.fetchall()
    cur.close()
    cn.close()
    return turnos


def registrar_pagamento(descricao, valor):
    """Grava um pagamento feito pelo operador do turno aberto. Retorna (ok, erro)."""
    turno = turno_aberto()
    if not turno:
        return False, 'Nenhum turno aberto — abra um turno na tela de Vendas.'
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("""
        INSERT INTO pagamentos (turno_id, operador, descricao, valor, data_hora)
        VALUES (%s, %s, %s, %s, NOW())
    """, (turno['id'], turno['operador'], descricao, valor))
    cn.commit()
    cur.close()
    cn.close()
    return True, None


def excluir_pagamento(pagamento_id):
    """Exclui um pagamento do turno ABERTO (turno fechado é histórico). Retorna (ok, erro)."""
    turno = turno_aberto()
    if not turno:
        return False, 'Nenhum turno aberto.'
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("DELETE FROM pagamentos WHERE id = %s AND turno_id = %s", (pagamento_id, turno['id']))
    apagou = cur.rowcount > 0
    cn.commit()
    cur.close()
    cn.close()
    if not apagou:
        return False, 'Pagamento não encontrado no turno aberto.'
    return True, None


def listar_pagamentos(turno_id):
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    cur.execute("""
        SELECT id, operador, descricao, valor, data_hora
        FROM pagamentos WHERE turno_id = %s ORDER BY id
    """, (turno_id,))
    pagamentos = cur.fetchall()
    for p in pagamentos:
        p['valor'] = float(p['valor'])
    cur.close()
    cn.close()
    return pagamentos


def _buscar_turno(cur, turno_id=None):
    """Turno pelo id; sem id, o aberto ou o último fechado. Cursor dictionary."""
    if turno_id:
        cur.execute("SELECT id, operador, aberto_em, fechado_em FROM turnos WHERE id = %s", (turno_id,))
    else:
        cur.execute("SELECT id, operador, aberto_em, fechado_em FROM turnos ORDER BY (fechado_em IS NULL) DESC, id DESC LIMIT 1")
    return cur.fetchone()


def resumo_turno(turno_id=None):
    """Resumo de um turno: dados, quantidades por grupo, total vendido e pagamentos.
    Sem turno_id, usa o turno aberto ou o último fechado. Retorna None se não há turnos."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    turno = _buscar_turno(cur, turno_id)
    if not turno:
        cur.close()
        cn.close()
        return None
    vendidos = _somar_por_grupo(cur, "v.turno_id = %s", (turno['id'],), separar_rodizio=True)
    ordem_resumo = ORDEM_SECOES + (PRODUTO_RODIZIO,)
    grupos = [
        {'categoria': nome, **vendidos.get(nome, {'qtd': 0, 'total': 0.0})}
        for nome in ordem_resumo
    ]
    grupos += [
        {'categoria': nome, **dados} for nome, dados in vendidos.items() if nome not in ordem_resumo
    ]
    cur.execute("SELECT COUNT(*) AS qtd, COALESCE(SUM(total), 0) AS total FROM vendas WHERE turno_id = %s",
                (turno['id'],))
    tot = cur.fetchone()
    por_pagamento = _resumo_recebimentos(cur, turno['id'])
    cur.close()
    cn.close()
    pagamentos = listar_pagamentos(turno['id'])
    return {
        'turno': turno,
        'grupos': grupos,
        'qtd_vendas': int(tot['qtd']),
        'total_vendido': float(tot['total']),
        'por_pagamento': por_pagamento,
        'pagamentos': pagamentos,
        'total_pagamentos': sum(p['valor'] for p in pagamentos),
    }


def registrar_venda(itens, recebimentos, observacao=None):
    """Grava itens e recebimentos em uma transação, sem duplicar a venda dividida."""
    turno = turno_aberto()
    if not turno:
        raise ValueError('Nenhum turno aberto — abra um turno para vender.')
    itens, total = preparar_itens(itens)
    if not recebimentos or sum((dinheiro(r['valor']) for r in recebimentos), Decimal('0')) != total:
        raise ValueError('A soma dos pagamentos deve ser igual ao total da venda.')
    dividido = len(recebimentos) > 1
    forma_codigo = FORMA_DIVIDIDA if dividido else recebimentos[0]['codigo']
    forma_nome = 'Dividido' if dividido else recebimentos[0]['forma']
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    try:
        cur.execute(
            "INSERT INTO vendas (data_hora, total, forma_pagamento, forma_codigo, observacao, turno_id, status) "
            "VALUES (NOW(), %s, %s, %s, %s, %s, %s)",
            (total, forma_nome, forma_codigo, observacao, turno['id'], STATUS_PEDIDO[0]),
        )
        venda_id = cur.lastrowid
        cur.executemany(
            "INSERT INTO venda_itens (venda_id, codpro, descricao, categoria, qtd, preco_unit, subtotal) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (venda_id, i['codpro'], i['descricao'], i['categoria'],
                 i['qtd'], i['preco_unit'], i['qtd'] * i['preco_unit'])
                for i in itens
            ],
        )
        cur.executemany(
            "INSERT INTO venda_recebimentos (venda_id, forma_codigo, forma_pagamento, valor) "
            "VALUES (%s, %s, %s, %s)",
            [(venda_id, r['codigo'], r['forma'], r['valor']) for r in recebimentos],
        )
        cn.commit()
        return venda_id, total
    except Exception:
        cn.rollback()
        raise
    finally:
        cur.close()
        cn.close()


def _somar_por_grupo(cur, cond_sql, params, separar_rodizio=False):
    """Soma qtd/valor por grupo (seção ATUAL do produto; item fora do cadastro usa a
    categoria gravada na venda). Expande COMBOS: ex. 910 vira 3 Esfihas + 1 Bebida.
    No resumo, destaca o rodízio por pessoa sem duplicar quantidade ou valor."""
    cur.execute(f"""
        SELECT i.codpro, i.descricao, COALESCE(s.nome, i.categoria) AS categoria,
               SUM(i.qtd) AS qtd, SUM(i.subtotal) AS total
        FROM venda_itens i
        JOIN vendas v ON v.id = i.venda_id
        LEFT JOIN secao_itens si ON si.codpro = i.codpro
        LEFT JOIN secoes s ON s.id = si.secao_id
        WHERE {cond_sql}
        GROUP BY i.codpro, i.descricao, COALESCE(s.nome, i.categoria)
    """, params)
    somas = {}
    for r in cur.fetchall():
        qtd, total = int(r['qtd']), float(r['total'])
        descricao = ' '.join(r['descricao'].upper().replace('Í', 'I').split())
        if separar_rodizio and descricao == PRODUTO_RODIZIO:
            destinos = ((PRODUTO_RODIZIO, 1),)
        else:
            destinos = COMBOS.get(r['codpro']) or ((r['categoria'], 1),)
        for idx, (grupo, mult) in enumerate(destinos):
            g = somas.setdefault(grupo, {'qtd': 0, 'total': 0.0})
            g['qtd'] += qtd * mult
            if idx == 0:
                g['total'] += total
    return somas


def _anexar_itens(cur, vendas):
    """Preenche v['itens'] para uma lista de vendas (cursor dictionary)."""
    ids = [v['id'] for v in vendas]
    itens_por_venda = {}
    if ids:
        placeholders = ','.join(['%s'] * len(ids))
        cur.execute(f"""
            SELECT venda_id, descricao, qtd, preco_unit, subtotal
            FROM venda_itens WHERE venda_id IN ({placeholders}) ORDER BY id
        """, ids)
        for item in cur.fetchall():
            itens_por_venda.setdefault(item['venda_id'], []).append(item)
    for v in vendas:
        v['itens'] = itens_por_venda.get(v['id'], [])


def _anexar_recebimentos(cur, vendas):
    """Carrega as parcelas recebidas para pedidos, impressão e relatórios."""
    por_venda = {}
    if vendas:
        ids = [v['id'] for v in vendas]
        placeholders = ','.join(['%s'] * len(ids))
        cur.execute(f"""
            SELECT venda_id, forma_codigo AS codigo, forma_pagamento AS forma, valor
            FROM venda_recebimentos WHERE venda_id IN ({placeholders}) ORDER BY id
        """, ids)
        for r in cur.fetchall():
            r['valor'] = float(r['valor'])
            por_venda.setdefault(r['venda_id'], []).append(r)
    for v in vendas:
        v['recebimentos'] = por_venda.get(v['id'], [])


def _resumo_recebimentos(cur, turno_id):
    cur.execute("""
        SELECT r.forma_codigo, r.forma_pagamento, COUNT(DISTINCT v.id) AS qtd,
               SUM(r.valor) AS total
        FROM venda_recebimentos r JOIN vendas v ON v.id = r.venda_id
        WHERE v.turno_id = %s
        GROUP BY r.forma_codigo, r.forma_pagamento
        ORDER BY SUM(r.valor) DESC, r.forma_codigo
    """, (turno_id,))
    return [
        {'forma': r['forma_pagamento'], 'qtd': int(r['qtd']), 'total': float(r['total'])}
        for r in cur.fetchall()
    ]


def listar_pedidos():
    """Pedidos (vendas) do turno aberto, mais recentes primeiro, com itens."""
    turno = turno_aberto()
    if not turno:
        return None, []
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    cur.execute("""
        SELECT id, data_hora, total, forma_pagamento, observacao,
               cliente_nome, cliente_zap, endereco, COALESCE(status, %s) AS status
        FROM vendas WHERE turno_id = %s ORDER BY id DESC
    """, (STATUS_PEDIDO[0], turno['id']))
    pedidos = cur.fetchall()
    _anexar_itens(cur, pedidos)
    _anexar_recebimentos(cur, pedidos)
    for p in pedidos:
        p['total'] = float(p['total'])
    cur.close()
    cn.close()
    return turno, pedidos


def buscar_pedido(venda_id):
    """Busca um pedido com os valores e itens registrados na venda para impressão."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT id, data_hora, total, forma_pagamento, observacao,
                   cliente_nome, cliente_zap, endereco
            FROM vendas WHERE id = %s
        """, (venda_id,))
        pedido = cur.fetchone()
        if pedido is not None:
            _anexar_itens(cur, [pedido])
            _anexar_recebimentos(cur, [pedido])
        return pedido
    finally:
        cur.close()
        cn.close()


def atualizar_pedido(venda_id, nome, zap, endereco, status, observacao=None):
    """Atualiza dados do cliente, status e observação de um pedido do turno aberto.
    A observação é o recado do atendimento para a cozinha (aparece no monitor).
    Retorna (ok, erro)."""
    if status not in STATUS_PEDIDO:
        return False, 'Status inválido.'
    turno = turno_aberto()
    if not turno:
        return False, 'Nenhum turno aberto.'
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("""
        UPDATE vendas SET cliente_nome = %s, cliente_zap = %s, endereco = %s,
                          status = %s, observacao = %s
        WHERE id = %s AND turno_id = %s
    """, (nome or None, zap or None, endereco or None, status,
          observacao or None, venda_id, turno['id']))
    achou = cur.rowcount > 0 or _pedido_do_turno(cur, venda_id, turno['id'])
    cn.commit()
    cur.close()
    cn.close()
    if not achou:
        return False, 'Pedido não encontrado no turno aberto.'
    return True, None


def _pedido_do_turno(cur, venda_id, turno_id):
    cur.execute("SELECT COUNT(*) FROM vendas WHERE id = %s AND turno_id = %s", (venda_id, turno_id))
    return cur.fetchone()[0] > 0


def pedidos_monitor():
    """Pedidos do turno aberto ainda não entregues, mais antigos primeiro.
    Marcar o pedido como "Entregue" na tela de Pedidos tira o card do monitor."""
    turno = turno_aberto()
    if not turno:
        return []
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    placeholders = ','.join(['%s'] * len(STATUS_MONITOR))
    cur.execute(f"""
        SELECT id, data_hora, cliente_nome, observacao, COALESCE(status, %s) AS status
        FROM vendas
        WHERE turno_id = %s AND COALESCE(status, %s) IN ({placeholders})
        ORDER BY id
    """, (STATUS_PEDIDO[0], turno['id'], STATUS_PEDIDO[0]) + STATUS_MONITOR)
    pedidos = cur.fetchall()
    _anexar_itens(cur, pedidos)
    for p in pedidos:
        p['hora'] = p.pop('data_hora').strftime('%H:%M')
        p['itens'] = [{'qtd': i['qtd'], 'descricao': i['descricao']} for i in p['itens']]
    cur.close()
    cn.close()
    return pedidos


def relatorio_vendas(turno_id=None):
    """Vendas de um turno com itens e totalizadores. Sem turno_id, turno aberto/último."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor(dictionary=True)
    turno = _buscar_turno(cur, turno_id)
    if not turno:
        cur.close()
        cn.close()
        return {'turno': None, 'vendas': [], 'por_pagamento': [], 'por_categoria': [],
                'total_geral': 0, 'qtd_vendas': 0, 'ticket_medio': 0}
    cur.execute("""
        SELECT v.id, v.data_hora, v.total, v.forma_pagamento, v.forma_codigo,
               v.sysloja_orc, v.observacao
        FROM vendas v
        WHERE v.turno_id = %s
        ORDER BY v.data_hora DESC
    """, (turno['id'],))
    vendas = cur.fetchall()
    ids = [v['id'] for v in vendas]
    itens_por_venda = {}
    if ids:
        placeholders = ','.join(['%s'] * len(ids))
        cur.execute(f"""
            SELECT venda_id, descricao, categoria, qtd, preco_unit, subtotal
            FROM venda_itens
            WHERE venda_id IN ({placeholders})
            ORDER BY id
        """, ids)
        for item in cur.fetchall():
            itens_por_venda.setdefault(item['venda_id'], []).append(item)
    for v in vendas:
        v['itens'] = itens_por_venda.get(v['id'], [])
        v['total'] = float(v['total'])
    _anexar_recebimentos(cur, vendas)
    # Status no sysloja: o PDV zera a pré-venda (TotOrc=0, itens apagados) ao processá-la.
    # TotOrc > 0 = enviada aguardando; zerada ou inexistente = processada.
    nros = {v['sysloja_orc'] for v in vendas if v['sysloja_orc']}
    aguardando = set()
    if nros:
        placeholders = ','.join(['%s'] * len(nros))
        cur.execute(f"""
            SELECT NroOrc FROM {DB_SYSLOJA}.orcament
            WHERE NroOrc IN ({placeholders}) AND COALESCE(TotOrc, 0) > 0
              AND Obs LIKE %s
        """, tuple(nros) + (_prefixo_obs_prevenda(turno['id']) + '%',))
        aguardando = {r['NroOrc'] for r in cur.fetchall()}
    for v in vendas:
        if not v['sysloja_orc']:
            v['sysloja_status'] = None
        elif v['sysloja_orc'] in aguardando:
            v['sysloja_status'] = 'enviada'
        else:
            v['sysloja_status'] = 'processada'
    por_pagamento = _resumo_recebimentos(cur, turno['id'])
    somas = _somar_por_grupo(cur, "v.turno_id = %s", (turno['id'],))
    por_categoria = sorted(
        [{'categoria': nome, **dados} for nome, dados in somas.items()],
        key=lambda c: c['total'], reverse=True,
    )
    soma_categorias = sum(c['total'] for c in por_categoria)
    for c in por_categoria:
        c['percentual'] = c['total'] / soma_categorias * 100 if soma_categorias else 0
    cur.close()
    cn.close()
    total_geral = sum(v['total'] for v in vendas)
    return {
        'turno': turno,
        'vendas': vendas,
        'por_pagamento': por_pagamento,
        'por_categoria': por_categoria,
        'total_geral': total_geral,
        'qtd_vendas': len(vendas),
        'ticket_medio': total_geral / len(vendas) if vendas else 0,
    }


def pendentes_envio(turno_id):
    """Resumo das vendas do turno ainda não enviadas ao sysloja, por forma de pagamento."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    cur.execute("""
        SELECT COALESCE(r.forma_codigo, v.forma_codigo),
               COALESCE(r.forma_pagamento, v.forma_pagamento), COUNT(DISTINCT v.id),
               SUM(CASE WHEN r.id IS NULL THEN v.total ELSE r.valor END)
        FROM vendas v LEFT JOIN venda_recebimentos r ON v.id = r.venda_id
        WHERE v.turno_id = %s AND v.sysloja_orc IS NULL
        GROUP BY COALESCE(r.forma_codigo, v.forma_codigo),
                 COALESCE(r.forma_pagamento, v.forma_pagamento)
        ORDER BY 1
    """, (turno_id,))
    resumo = [
        {'codigo': c, 'forma': f, 'qtd': q, 'total': float(t)}
        for c, f, q, t in cur.fetchall()
    ]
    cur.close()
    cn.close()
    return resumo


def _validar_vendas_envio(cur, vendas):
    """Confere cada venda antes do agrupamento, inclusive nomes legados mal migrados."""
    ids = [vid for vid, *_ in vendas]
    placeholders = ','.join(['%s'] * len(ids))
    cur.execute(f"SELECT Forma, DescForma FROM {DB_SYSLOJA}.cdfrecto WHERE COALESCE(Inativo, 0) = 0")
    nomes = {codigo: nome for codigo, nome in cur.fetchall() if codigo in FORMAS_SYSLOJA}
    ativas = set(nomes)
    cur.execute(f"""
        SELECT venda_id, forma_codigo, forma_pagamento, valor FROM venda_recebimentos
        WHERE venda_id IN ({placeholders})
    """, ids)
    por_venda = {}
    for vid, codigo, nome, valor in cur.fetchall():
        legado = codigo_forma_legada(nome)
        if codigo not in ativas or (legado is not None and legado != codigo):
            raise ValueError(f'Venda #{vid}: código {codigo} incompatível com a forma "{nome}" ou forma inativa.')
        valor = dinheiro(valor)
        if valor <= 0:
            raise ValueError(f'Venda #{vid}: recebimento com valor inválido.')
        por_venda.setdefault(vid, []).append((codigo, valor))
    cur.execute(f"SELECT venda_id, subtotal FROM venda_itens WHERE venda_id IN ({placeholders})", ids)
    totais_itens = {}
    for vid, subtotal in cur.fetchall():
        totais_itens[vid] = totais_itens.get(vid, Decimal('0')) + dinheiro(subtotal)
    for vid, codigo, nome, total in vendas:
        recebimentos = por_venda.get(vid, [])
        legado = codigo_forma_legada(nome)
        if (codigo != FORMA_DIVIDIDA and codigo not in ativas) or (
                codigo != FORMA_DIVIDIDA and legado is not None and legado != codigo):
            raise ValueError(f'Venda #{vid}: confira o código da forma "{nome}" antes de enviar.')
        if (not recebimentos or sum(v for _, v in recebimentos) != dinheiro(total)
                or totais_itens.get(vid) != dinheiro(total)
                or (codigo == FORMA_DIVIDIDA and len(recebimentos) < 2)
                or (codigo != FORMA_DIVIDIDA and recebimentos != [(codigo, dinheiro(total))])):
            raise ValueError(f'Venda #{vid}: os recebimentos não conferem com a forma e o total dos itens.')
    return nomes


def _assinatura_itens_prevenda(itens):
    """Compara código, quantidade, preço e subtotal, normalizando FLOAT do SysLoja."""
    try:
        return sorted((int(c), Decimal(str(q)).quantize(Decimal('0.0001')),
                       Decimal(str(p)).quantize(Decimal('0.0001')), preco_produto(t))
                      for c, q, p, t in itens)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _recuperar_prevendas_sem_vinculo(cur, turno_id, lotes):
    """Só recupera um envio persistido quando existe correspondência única e completa."""
    cur.execute(f"""
        SELECT o.NroOrc, o.TotOrc, o.Obs, o.NomeCliente
        FROM {DB_SYSLOJA}.orcament o
        WHERE o.NomUsu = %s AND COALESCE(o.TotOrc, 0) > 0 AND o.Obs LIKE %s
          AND NOT EXISTS (
              SELECT 1 FROM vendas v WHERE v.turno_id = %s AND v.sysloja_orc = o.NroOrc
          )
        ORDER BY o.NroOrc FOR UPDATE
    """, (USUARIO_PREVENDA, _prefixo_obs_prevenda(turno_id) + '%', turno_id))
    candidatas = cur.fetchall()
    if len({n for n, *_ in candidatas}) != len(candidatas):
        raise ValueError('Há cabeçalhos com o mesmo número no SysLoja; confira as pré-vendas antes de enviar.')
    recuperadas = {}
    for numero, total, obs, identificacao in candidatas:
        cur.execute(f"""
            SELECT CodPro, QntVen, PcoUnt, TotVen FROM {DB_SYSLOJA}.orca_ite
            WHERE NroOrc = %s FOR UPDATE
        """, (numero,))
        itens = _assinatura_itens_prevenda(cur.fetchall())
        cur.execute(f"SELECT FormaRec, ValRec FROM {DB_SYSLOJA}.orca_fpg WHERE NroOrc = %s FOR UPDATE",
                    (numero,))
        linhas_recebimentos = cur.fetchall()
        try:
            recebimentos = sorted((int(c), preco_produto(v)) for c, v in linhas_recebimentos)
        except (TypeError, ValueError):
            recebimentos = None
        compativeis = [
            i for i, g in enumerate(lotes)
            if (identificacao or '').strip().upper() in ('', 'PIZZARIA XEREM', IDENTIFICADOR_PREVENDA)
            and obs == _obs_prevenda(turno_id, g['forma'], len(g['ids']))
            and preco_produto(total) == g['total']
            and itens is not None and itens == g['assinatura_itens']
            and recebimentos == g['recebimentos']
        ]
        if len(compativeis) != 1:
            raise ValueError(f'Pré-venda SysLoja #{numero}: existe um envio do turno {turno_id} sem vínculo local, '
                             'mas seus itens e recebimentos não correspondem de forma única às vendas pendentes. '
                             'Confira antes de repetir o envio.')
        indice = compativeis[0]
        if indice in recuperadas:
            raise ValueError(f'Pré-vendas SysLoja #{recuperadas[indice]} e #{numero}: ambas correspondem '
                             'às mesmas vendas pendentes. Confira possível envio duplicado antes de continuar.')
        recuperadas[indice] = int(numero)
    return recuperadas


def _conferir_prevenda(cur, nro_orc, turno_id, permitir_identificador_legado=False):
    """Confere o destino por forma e valor; o total geral sozinho não detecta trocas."""
    cur.execute(f"""
        SELECT TotOrc, NomUsu, NomeCliente, Obs FROM {DB_SYSLOJA}.orcament
        WHERE NroOrc = %s FOR UPDATE
    """, (nro_orc,))
    cabecalho = cur.fetchone()
    identificador = (cabecalho[2] or '').strip().upper() if cabecalho else ''
    if (not cabecalho or (cabecalho[1] or '').strip().upper() != USUARIO_PREVENDA
            or (identificador != IDENTIFICADOR_PREVENDA
                and not (permitir_identificador_legado and identificador in ('', 'PIZZARIA XEREM')))):
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: identificação alterada; confira antes de enviar.')
    if not (cabecalho[3] or '').startswith(_prefixo_obs_prevenda(turno_id)):
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: a observação no SysLoja não identifica o turno {turno_id}.')
    cur.execute("""
        SELECT id, forma_codigo, forma_pagamento, total, turno_id
        FROM vendas WHERE turno_id = %s AND sysloja_orc = %s
    """, (turno_id, nro_orc))
    origens = cur.fetchall()
    total = sum((dinheiro(v) for _, _, _, v, _ in origens), Decimal('0'))
    if not origens:
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: nenhum vínculo com as vendas da pizzaria foi localizado.')
    total_sysloja = preco_produto(cabecalho[0])
    if total_sysloja != total:
        valores = f'SysLoja R$ {total_sysloja:.2f}; vendas vinculadas R$ {total:.2f}'.replace('.', ',')
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: total divergente ({valores}, turno {turno_id}). '
                         'Confira antes de enviar.')
    _validar_vendas_envio(cur, [origem[:4] for origem in origens])
    cur.execute("""
        SELECT r.forma_codigo, r.valor FROM venda_recebimentos r
        JOIN vendas v ON v.id = r.venda_id WHERE v.turno_id = %s AND v.sysloja_orc = %s
    """, (turno_id, nro_orc))
    esperado = {}
    for codigo, valor in cur.fetchall():
        esperado[codigo] = esperado.get(codigo, Decimal('0')) + dinheiro(valor)
    cur.execute(f"SELECT FormaRec, ValRec FROM {DB_SYSLOJA}.orca_fpg WHERE NroOrc = %s FOR UPDATE",
                (nro_orc,))
    atual = sorted((codigo, preco_produto(valor)) for codigo, valor in cur.fetchall())
    if sum(esperado.values()) != total or atual != sorted(esperado.items()):
        def detalhar(valores):
            return ', '.join(f'{c}: R$ {v:.2f}'.replace('.', ',') for c, v in valores) or 'nenhum'
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: recebimentos divergentes '
                         f'(esperado {detalhar(sorted(esperado.items()))}; encontrado {detalhar(atual)}). '
                         'Confira no SysLoja antes de enviar.')
    cur.execute(f"SELECT TotVen FROM {DB_SYSLOJA}.orca_ite WHERE NroOrc = %s FOR UPDATE", (nro_orc,))
    if sum((preco_produto(v) for v, in cur.fetchall()), Decimal('0')) != total:
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: total dos produtos divergente; confira antes de enviar.')


def _prevenda_do_turno(cur, turno_id, codigo):
    """Pré-venda deste turno+forma que ainda está aberta no sysloja (TotOrc > 0), ou None.
    Pré-venda já processada pelo PDV é zerada e não pode mais receber itens."""
    cur.execute("""
        SELECT MAX(sysloja_orc) FROM vendas
        WHERE turno_id = %s AND forma_codigo = %s AND sysloja_orc IS NOT NULL
    """, (turno_id, codigo))
    nro_orc = cur.fetchone()[0]
    if not nro_orc:
        return None
    # Trava a pré-venda: ninguém mexe nela enquanto os itens novos entram
    cur.execute(f"""
        SELECT NroOrc, Obs FROM {DB_SYSLOJA}.orcament
        WHERE NroOrc = %s AND COALESCE(TotOrc, 0) > 0
        FOR UPDATE
    """, (nro_orc,))
    cabecalho = cur.fetchone()
    if not cabecalho or not (cabecalho[1] or '').startswith(_prefixo_obs_prevenda(turno_id)):
        return None
    _conferir_prevenda(cur, nro_orc, turno_id, permitir_identificador_legado=True)
    return int(nro_orc)


def _mesclar_prevenda(cur, nro_orc, codigo, itens, total, turno_id, forma, ids_novos):
    """Soma itens e valores de um envio novo na pré-venda que o turno já tem nessa forma."""
    cur.execute(f"SELECT COALESCE(MAX(Item), 0) FROM {DB_SYSLOJA}.orca_ite WHERE NroOrc = %s",
                (nro_orc,))
    proximo_item = int(cur.fetchone()[0]) + 1
    for codpro, _desc, preco, qtd, subtotal in itens:
        codpro, preco = int(codpro), round(float(preco), 4)
        qtd, subtotal = round(float(qtd), 4), round(float(subtotal), 2)
        # Produto que já está na pré-venda pelo mesmo preço: soma na linha existente.
        # Compara com tolerância porque o preço trafega como float até chegar no banco.
        cur.execute(f"""
            SELECT Item FROM {DB_SYSLOJA}.orca_ite
            WHERE NroOrc = %s AND CodPro = %s AND ABS(PcoUnt - %s) < 0.00005
            FOR UPDATE
        """, (nro_orc, codpro, preco))
        linha = cur.fetchone()
        if linha:
            # CAST pra DECIMAL: somar float direto deixaria resíduo binário no valor
            cur.execute(f"""
                UPDATE {DB_SYSLOJA}.orca_ite
                SET QntVen = QntVen + CAST(%s AS DECIMAL(14,4)),
                    TotVen = TotVen + CAST(%s AS DECIMAL(14,2))
                WHERE NroOrc = %s AND Item = %s
            """, (qtd, subtotal, nro_orc, linha[0]))
        else:
            cur.execute(f"""
                INSERT INTO {DB_SYSLOJA}.orca_ite
                    (NroOrc, Item, CodPro, QntVen, PcoUnt, TotVen, ValDesDig, PcoOri)
                VALUES (%s, %s, %s, %s, %s, %s, 0, %s)
            """, (nro_orc, proximo_item, codpro, qtd, preco, subtotal, preco))
            proximo_item += 1

    cur.execute(f"""
        UPDATE {DB_SYSLOJA}.orcament
        SET TotOrc = TotOrc + CAST(%s AS DECIMAL(14,2)), NomeCliente = %s
        WHERE NroOrc = %s
    """, (total, IDENTIFICADOR_PREVENDA, nro_orc))
    cur.execute(f"""
        SELECT 1 FROM {DB_SYSLOJA}.orca_fpg
        WHERE NroOrc = %s AND FormaRec = %s FOR UPDATE
    """, (nro_orc, codigo))
    if cur.fetchone():
        cur.execute(f"""
            UPDATE {DB_SYSLOJA}.orca_fpg SET ValRec = ValRec + CAST(%s AS DECIMAL(14,2))
            WHERE NroOrc = %s AND FormaRec = %s
        """, (total, nro_orc, codigo))
    else:
        raise ValueError(f'Pré-venda SysLoja #{nro_orc}: recebimentos ausentes; confira antes de enviar.')

    # Observação passa a refletir o total de vendas acumuladas na pré-venda
    cur.execute("SELECT COUNT(*) FROM vendas WHERE turno_id = %s AND sysloja_orc = %s",
                (turno_id, nro_orc))
    vendas_na_prevenda = int(cur.fetchone()[0]) + len(ids_novos)
    cur.execute(f"UPDATE {DB_SYSLOJA}.orcament SET Obs = %s WHERE NroOrc = %s",
                (_obs_prevenda(turno_id, forma, vendas_na_prevenda), nro_orc))
    return vendas_na_prevenda


def _prefixo_obs_prevenda(turno_id):
    return f"PIZZARIA TURNO #{turno_id:05d} - "


def _obs_prevenda(turno_id, forma, qtd_vendas):
    return f"{_prefixo_obs_prevenda(turno_id)}{forma} ({qtd_vendas} venda(s))"


def _validar_numeracao_sysloja(cur):
    """Impede que um cabeçalho novo herde itens ou recebimentos de números antigos."""
    cur.execute("""
        SELECT AUTO_INCREMENT FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
    """, (DB_SYSLOJA, 'orcament'))
    registro = cur.fetchone()
    if not registro or not registro[0]:
        raise ValueError('Não foi possível conferir a numeração automática das pré-vendas do SysLoja.')
    proximo = int(registro[0])
    cur.execute(f"""
        SELECT MAX(numero) FROM (
            SELECT COALESCE(MAX(sysloja_orc), 0) AS numero FROM vendas
            UNION ALL SELECT COALESCE(MAX(NroOrc), 0) FROM {DB_SYSLOJA}.orcament
            UNION ALL SELECT COALESCE(MAX(NroOrc), 0) FROM {DB_SYSLOJA}.orca_ite
            UNION ALL SELECT COALESCE(MAX(NroOrc), 0) FROM {DB_SYSLOJA}.orca_fpg
        ) historico
    """)
    minimo = int(cur.fetchone()[0]) + 1
    if proximo < minimo:
        raise ValueError(f'Numeração do SysLoja abaixo do histórico: próximo número {proximo}; '
                         f'mínimo seguro {minimo}. Ajuste o AUTO_INCREMENT antes de criar novas pré-vendas.')


def enviar_prevendas(turno_id):
    """Agrupa vendas não enviadas do turno por forma de pagamento e grava cada grupo
    como pré-venda no sysloja (orcament + orca_ite + orca_fpg). Retorna resumo do envio.

    Vendas com uma forma continuam agrupadas por forma de pagamento e turno.
    Cada venda dividida gera uma pré-venda própria, com todos os seus recebimentos
    em orca_fpg e seus produtos uma única vez em orca_ite.
    Enviando duas vezes no mesmo turno, as vendas novas são somadas na pré-venda que já
    existe. Se o PDV já tiver processado aquela pré-venda (TotOrc zerado), não dá mais
    pra mexer nela e as vendas novas entram numa pré-venda nova.

    Garantias contra envio duplicado:
    - Só entram vendas com sysloja_orc IS NULL, travadas com FOR UPDATE — um segundo
      envio simultâneo espera a transação e depois não encontra mais nada pendente.
    - Grava as pré-vendas e marca as vendas na mesma conexão/transação. A reversão
      completa em caso de falha depende de todas as tabelas aceitarem transações.
    - NroOrc vem do AUTO_INCREMENT do SysLoja; números apagados não são calculados
      novamente com MAX + 1. Falhas de banco não provocam tentativas automáticas:
      MyISAM pode manter gravações mesmo após o rollback da conexão.
    - Números antigos podem constar em outros turnos: a conferência usa número +
      turno e confirma o turno em Obs. Um envio persistido sem vínculo só é
      recuperado após comparar, de forma única, todos os itens e recebimentos.
    """
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    numeros_afetados = set()
    try:
        cur.execute("START TRANSACTION")
        # Vendas pendentes do turno, travadas contra envio concorrente
        cur.execute("""
            SELECT id, forma_codigo, forma_pagamento, total
            FROM vendas
            WHERE turno_id = %s AND sysloja_orc IS NULL
            FOR UPDATE
        """, (turno_id,))
        vendas = cur.fetchall()
        if not vendas:
            cn.rollback()
            return []

        nomes_formas = _validar_vendas_envio(cur, vendas)
        grupos = {}  # forma_codigo -> {'codigo': código, 'forma': nome, 'ids': [...]}
        divididas = []
        for vid, codigo, nome, _total in vendas:
            if codigo == FORMA_DIVIDIDA:
                divididas.append({'codigo': codigo, 'forma': nome, 'ids': [vid]})
                continue
            g = grupos.setdefault(codigo, {'codigo': codigo, 'forma': nome, 'ids': []})
            g['ids'].append(vid)

        enviados = []
        lotes = [g for _, g in sorted(grupos.items())] + divididas
        for g in lotes:
            codigo = g['codigo']
            dividido = codigo == FORMA_DIVIDIDA
            placeholders = ','.join(['%s'] * len(g['ids']))
            # Itens do grupo somados por produto (mesmo produto+preço vira uma linha).
            # Agrupa só por codpro+preço, não pela descrição: uma pizza vendida inteira e
            # como metade de uma meio a meio (ou renomeada no sysloja) sai numa linha só.
            cur.execute(f"""
                SELECT codpro, MIN(descricao), preco_unit, SUM(qtd), SUM(subtotal)
                FROM venda_itens
                WHERE venda_id IN ({placeholders})
                GROUP BY codpro, preco_unit
                ORDER BY MIN(descricao)
            """, g['ids'])
            itens = cur.fetchall()
            # sysloja trabalha com no máximo 4 casas decimais — arredonda para
            # não gravar resíduo de float (evita divergência na NFC-e)
            total = dinheiro(sum((Decimal(str(t)) for *_, t in itens), Decimal('0')))

            cur.execute(f"""
                SELECT forma_codigo, SUM(valor)
                FROM venda_recebimentos WHERE venda_id IN ({placeholders})
                GROUP BY forma_codigo ORDER BY forma_codigo
            """, g['ids'])
            recebimentos = [(int(c), dinheiro(v)) for c, v in cur.fetchall()]
            if (not recebimentos or any(c not in FORMAS_SYSLOJA or v <= 0 for c, v in recebimentos)
                    or sum(v for _, v in recebimentos) != total
                    or (not dividido and recebimentos != [(codigo, total)])):
                raise ValueError('Os pagamentos da venda não conferem com o total dos itens.')

            g.update(itens=itens, total=total, recebimentos=recebimentos,
                     assinatura_itens=_assinatura_itens_prevenda(
                         [(c, q, p, t) for c, _desc, p, q, t in itens]))

        # Confere todos os envios persistidos sem vínculo antes de gravar qualquer lote.
        recuperadas = _recuperar_prevendas_sem_vinculo(cur, turno_id, lotes)
        destinos = []
        for indice, g in enumerate(lotes):
            numero = recuperadas.get(indice)
            if indice not in recuperadas and g['codigo'] != FORMA_DIVIDIDA:
                numero = _prevenda_do_turno(cur, turno_id, g['codigo'])
            destinos.append(numero)
        if any(numero is None for numero in destinos):
            _validar_numeracao_sysloja(cur)
        for indice, g in enumerate(lotes):
            codigo = g['codigo']
            placeholders = ','.join(['%s'] * len(g['ids']))
            itens, total, recebimentos = g['itens'], g['total'], g['recebimentos']
            recuperada = indice in recuperadas

            # Turno já tem pré-venda aberta nessa forma? Então soma nela em vez de criar outra
            nro_orc = destinos[indice]
            mesclada = not recuperada and nro_orc is not None
            if recuperada:
                # Produtos e pagamentos já estão gravados e foram conferidos: apenas vincula.
                vendas_na_prevenda = len(g['ids'])
                numeros_afetados.add(nro_orc)
                cur.execute(f"UPDATE {DB_SYSLOJA}.orcament SET NomeCliente = %s WHERE NroOrc = %s",
                            (IDENTIFICADOR_PREVENDA, nro_orc))
            elif mesclada:
                numeros_afetados.add(nro_orc)
                vendas_na_prevenda = _mesclar_prevenda(
                    cur, nro_orc, codigo, itens, total, turno_id, g['forma'], g['ids'])
            else:
                vendas_na_prevenda = len(g['ids'])

                # A tabela real tem NroOrc AUTO_INCREMENT. MAX + 1 reutilizava números
                # apagados no PDV que ainda eram referenciados pelo histórico local.
                cur.execute(f"""
                    INSERT INTO {DB_SYSLOJA}.orcament
                        (DatOrc, HorOrc, TotOrc, ValDes, PerDes, ValDesAuto,
                         ValDesDig, NomUsu, TipoPreco, Obs, NomeCliente)
                    VALUES (CURDATE(), CURTIME(), %s, 0, 0, 0, 0, %s, 0, %s, %s)
                """, (total, USUARIO_PREVENDA,
                      _obs_prevenda(turno_id, g['forma'], len(g['ids'])), IDENTIFICADOR_PREVENDA))
                nro_orc = int(cur.lastrowid)
                numeros_afetados.add(nro_orc)

                cur.executemany(f"""
                    INSERT INTO {DB_SYSLOJA}.orca_ite
                        (NroOrc, Item, CodPro, QntVen, PcoUnt, TotVen, ValDesDig, PcoOri)
                    VALUES (%s, %s, %s, %s, %s, %s, 0, %s)
                """, [
                    (nro_orc, seq, int(codpro), round(float(qtd), 4), round(float(preco), 4),
                     round(float(subtotal), 2), round(float(preco), 4))
                    for seq, (codpro, _desc, preco, qtd, subtotal) in enumerate(itens, start=1)
                ])

                cur.executemany(f"""
                    INSERT INTO {DB_SYSLOJA}.orca_fpg (NroOrc, FormaRec, ValRec)
                    VALUES (%s, %s, %s)
                """, [(nro_orc, forma, valor) for forma, valor in recebimentos])

            cur.execute(f"UPDATE vendas SET sysloja_orc = %s WHERE id IN ({placeholders})",
                        [nro_orc] + g['ids'])
            _conferir_prevenda(cur, nro_orc, turno_id)

            enviados.append({
                'nro_orc': nro_orc,
                'forma': g['forma'],
                'codigo': codigo,
                'vendas': len(g['ids']),
                'vendas_prevenda': vendas_na_prevenda,
                'itens': len(itens),
                'total': float(total),
                'mesclada': mesclada,
                'recuperada': recuperada,
                'recebimentos': [
                    {'codigo': c, 'forma': nomes_formas[c], 'valor': float(v)}
                    for c, v in recebimentos
                ],
            })
        cn.commit()
        return enviados
    except mysql.connector.Error as erro:
        cn.rollback()
        numeros = ', '.join(f'#{n}' for n in sorted(numeros_afetados))
        destino = f'as pré-vendas {numeros}' if numeros else f'as pré-vendas do turno {turno_id}'
        raise ValueError(f'Falha de banco no envio. Confira {destino} no SysLoja antes de repetir: '
                         'tabelas MyISAM podem manter gravações parciais.') from erro
    except Exception:
        cn.rollback()
        raise
    finally:
        cur.close()
        cn.close()


def excluir_venda(venda_id):
    """Exclui uma venda e seus itens. Retorna True se a venda existia."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()
    try:
        cur.execute("DELETE FROM venda_itens WHERE venda_id = %s", (venda_id,))
        cur.execute("DELETE FROM vendas WHERE id = %s", (venda_id,))
        existia = cur.rowcount > 0
        cn.commit()
        return existia
    except Exception:
        cn.rollback()
        raise
    finally:
        cur.close()
        cn.close()


def dados_dashboard(dias=30):
    """Agregados para o dashboard: faturamento diário, top produtos, categorias e KPIs."""
    cn = conectar(DB_PIZZARIA)
    cur = cn.cursor()

    cur.execute("""
        SELECT DATE(data_hora), SUM(total), COUNT(*)
        FROM vendas
        WHERE data_hora >= DATE_SUB(CURDATE(), INTERVAL %s DAY)
        GROUP BY DATE(data_hora)
        ORDER BY DATE(data_hora)
    """, (dias,))
    por_dia = [
        {'dia': d.strftime('%d/%m'), 'total': float(t), 'vendas': q}
        for d, t, q in cur.fetchall()
    ]

    cur.execute("""
        SELECT i.descricao, SUM(i.qtd), SUM(i.subtotal)
        FROM venda_itens i
        JOIN vendas v ON v.id = i.venda_id
        WHERE v.data_hora >= DATE_SUB(CURDATE(), INTERVAL %s DAY)
        GROUP BY i.descricao
        ORDER BY SUM(i.qtd) DESC
        LIMIT 10
    """, (dias,))
    top_produtos = [
        {'descricao': d, 'qtd': int(q), 'total': float(t)}
        for d, q, t in cur.fetchall()
    ]

    cur.execute("""
        SELECT i.categoria, SUM(i.qtd), SUM(i.subtotal)
        FROM venda_itens i
        JOIN vendas v ON v.id = i.venda_id
        WHERE v.data_hora >= DATE_SUB(CURDATE(), INTERVAL %s DAY)
        GROUP BY i.categoria
        ORDER BY SUM(i.subtotal) DESC
    """, (dias,))
    por_categoria = [
        {'categoria': c, 'qtd': int(q), 'total': float(t)}
        for c, q, t in cur.fetchall()
    ]

    cur.execute("SELECT COALESCE(SUM(total),0), COUNT(*) FROM vendas WHERE DATE(data_hora) = CURDATE()")
    hoje_total, hoje_qtd = cur.fetchone()

    cur.execute("""
        SELECT COALESCE(SUM(total),0), COUNT(*)
        FROM vendas
        WHERE data_hora >= DATE_SUB(CURDATE(), INTERVAL %s DAY)
    """, (dias,))
    periodo_total, periodo_qtd = cur.fetchone()

    cur.close()
    cn.close()
    return {
        'por_dia': por_dia,
        'top_produtos': top_produtos,
        'por_categoria': por_categoria,
        'kpis': {
            'hoje_total': float(hoje_total),
            'hoje_qtd': hoje_qtd,
            'periodo_total': float(periodo_total),
            'periodo_qtd': periodo_qtd,
            'ticket_medio': float(periodo_total) / periodo_qtd if periodo_qtd else 0,
        },
    }
