"""Validação de valores e das formas usadas para receber uma venda."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import unicodedata


CENTAVO = Decimal('0.01')
LIMITE_VALOR = Decimal('99999999.99')


def codigo_forma_legada(nome):
    """Reconhece nomes antigos; uma forma desconhecida nunca vira dinheiro."""
    nome = unicodedata.normalize('NFKD', nome or '').encode('ascii', 'ignore').decode().strip().upper()
    for prefixo, codigo in (('DINHEIRO', 1), ('CART', 2), ('GETNET', 3), ('PIX', 4)):
        if nome.startswith(prefixo):
            return codigo
    return None


def dinheiro(valor):
    """Converte um valor em reais sem usar ponto flutuante nos cálculos."""
    try:
        if isinstance(valor, bool):
            raise ValueError
        numero = Decimal(str(valor).replace(',', '.'))
        if not numero.is_finite() or abs(numero) > LIMITE_VALOR:
            raise ValueError
        arredondado = numero.quantize(CENTAVO)
        if numero != arredondado:
            raise ValueError
        return arredondado
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Informe um valor válido com no máximo duas casas decimais.') from None


def preco_produto(valor):
    """Normaliza o preço exibido, inclusive quando o SysLoja o armazena como FLOAT."""
    try:
        if isinstance(valor, bool):
            raise ValueError
        numero = Decimal(str(valor))
        if not numero.is_finite() or abs(numero) > LIMITE_VALOR:
            raise ValueError
        return dinheiro(numero.quantize(CENTAVO, rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Preço do produto inválido.') from None


def preparar_itens(itens):
    """Valida os itens e calcula o total que os recebimentos devem cobrir."""
    if not isinstance(itens, list) or not itens:
        raise ValueError('Venda sem itens.')
    preparados = []
    for item in itens:
        if not isinstance(item, dict) or not all(
            chave in item for chave in ('codpro', 'descricao', 'categoria', 'qtd', 'preco_unit')
        ):
            raise ValueError('Item incompleto.')
        try:
            qtd = int(item['qtd'])
            codpro = int(item['codpro'])
            if isinstance(item['qtd'], bool) or Decimal(str(item['qtd'])) != qtd or qtd <= 0:
                raise ValueError
            if codpro <= 0 or qtd > 2147483647:
                raise ValueError
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            raise ValueError('Quantidade ou código do produto inválido.') from None
        preco = preco_produto(item['preco_unit'])
        if preco < 0:
            raise ValueError('Preço inválido.')
        if not isinstance(item['descricao'], str) or not isinstance(item['categoria'], str):
            raise ValueError('Descrição ou categoria inválida.')
        preparados.append({**item, 'codpro': codpro, 'qtd': qtd, 'preco_unit': preco})
    total = dinheiro(sum((i['qtd'] * i['preco_unit'] for i in preparados), Decimal('0')))
    if total <= 0:
        raise ValueError('O total da venda deve ser maior que zero.')
    return preparados, total


def preparar_recebimentos(recebimentos, total, formas):
    """Confere as formas ativas, soma repetições e exige o total exato da venda."""
    if not isinstance(recebimentos, list) or not recebimentos or len(recebimentos) > 20:
        raise ValueError('Informe as formas de pagamento e seus valores.')
    nomes = {f['codigo']: f['nome'] for f in formas}
    por_forma = {}
    for recebimento in recebimentos:
        if not isinstance(recebimento, dict):
            raise ValueError('Forma de pagamento inválida.')
        codigo = recebimento.get('forma_codigo')
        try:
            if isinstance(codigo, bool):
                raise ValueError
            codigo_int = int(codigo)
            if Decimal(str(codigo)) != codigo_int or codigo_int not in nomes:
                raise ValueError
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            raise ValueError('Forma de pagamento inválida.') from None
        valor = dinheiro(recebimento.get('valor'))
        if valor <= 0:
            raise ValueError('O valor de cada pagamento deve ser maior que zero.')
        por_forma[codigo_int] = por_forma.get(codigo_int, Decimal('0')) + valor
    if sum(por_forma.values()) != total:
        raise ValueError('A soma dos pagamentos deve ser igual ao total da venda.')
    return [
        {'codigo': codigo, 'forma': nomes[codigo], 'valor': valor}
        for codigo, valor in por_forma.items()
    ]
