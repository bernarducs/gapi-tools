"""Operações específicas do Google Sheets (API v4)."""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

from googleapiclient.errors import HttpError

from .auth import get_service
from .drive import find_file_id
from .exceptions import DriveOperationError

if TYPE_CHECKING:
    import pandas as pd


_CELL_PATTERN = re.compile(r'^([A-Za-z]+)(\d+)$')
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (1, 2)


def _sheets():
    return get_service('sheets', 'v4').spreadsheets()


def _parse_cell(cell_address: str) -> Tuple[str, int]:
    """Separa ``'C5'`` em ``('C', 5)``."""
    match = _CELL_PATTERN.match(cell_address.strip())
    if not match or int(match.group(2)) < 1:
        raise ValueError(f'Endereço de célula inválido: {cell_address!r}')
    return match.group(1).upper(), int(match.group(2))


def _col_index_to_letters(index: int) -> str:
    """Converte índice 1-based de coluna em letras (1 -> A, 27 -> AA)."""
    letters = ''
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord('A') + remainder) + letters
    return letters


def _letters_to_col_index(letters: str) -> int:
    """Converte letras de coluna em índice 1-based (A -> 1, AA -> 27)."""
    index = 0
    for char in letters.upper():
        index = index * 26 + (ord(char) - ord('A') + 1)
    return index


def _quote_sheet(sheet_name: str) -> str:
    """Coloca o nome da aba entre aspas simples (notação A1), escapando ``'``."""
    escaped = sheet_name.replace("'", "''")
    return f"'{escaped}'"


def _grid_size(gsheet_id: str, sheet_name: str) -> Tuple[int, int]:
    """Retorna ``(row_count, column_count)`` da grade da aba."""
    response = (
        _sheets()
        .get(
            spreadsheetId=gsheet_id,
            fields='sheets.properties(title,gridProperties)',
        )
        .execute()
    )
    for sheet in response.get('sheets', []):
        properties = sheet.get('properties', {})
        if properties.get('title') == sheet_name:
            grid = properties.get('gridProperties', {})
            return int(grid.get('rowCount', 0)), int(grid.get('columnCount', 0))
    raise DriveOperationError(f'Aba {sheet_name!r} não encontrada na planilha.')


def _region_range(
    sheet_name: str, cell_address: str, row_count: int, col_count: int
) -> Optional[str]:
    """Intervalo de ``cell_address`` até o fim da grade (``None`` se fora dela)."""
    start_col, start_row = _parse_cell(cell_address)
    if start_row > row_count or _letters_to_col_index(start_col) > col_count:
        return None
    end_col = _col_index_to_letters(col_count)
    return f'{_quote_sheet(sheet_name)}!{start_col}{start_row}:{end_col}{row_count}'


def _read_region(gsheet_id: str, region: str) -> List[List[Any]]:
    """Lê os valores do intervalo (a API omite linhas/colunas vazias no fim)."""
    response = (
        _sheets().values().get(spreadsheetId=gsheet_id, range=region).execute()
    )
    return response.get('values', [])


def _pad_values(
    new_values: List[List[Any]], old_values: List[List[Any]]
) -> List[List[Any]]:
    """Completa ``new_values`` com ``''`` até cobrir toda a área de ``old_values``.

    Assim uma única escrita sobrescreve (e apaga) todo o conteúdo antigo.
    """
    n_rows = max(len(new_values), len(old_values))
    n_cols = max(
        [len(row) for row in new_values] + [len(row) for row in old_values] + [0]
    )
    padded = []
    for i in range(n_rows):
        row = list(new_values[i]) if i < len(new_values) else []
        padded.append(row + [''] * (n_cols - len(row)))
    return padded


def _has_leftovers(read_back: List[List[Any]], n_rows: int, n_cols: int) -> bool:
    """Indica se há valor não vazio fora da área ``n_rows`` x ``n_cols``."""
    for i, row in enumerate(read_back):
        limit = n_cols if i < n_rows else 0
        if any(cell not in ('', None) for cell in row[limit:]):
            return True
    return False


def _is_retryable(error: HttpError) -> bool:
    status = getattr(getattr(error, 'resp', None), 'status', None)
    try:
        return int(status) in _RETRYABLE_STATUS
    except (TypeError, ValueError):
        return False


def _write_replacing(
    gsheet_id: str,
    sheet_name: str,
    cell_address: str,
    values: List[List[Any]],
    value_input_option: str,
) -> Dict[str, Any]:
    """Uma tentativa: lê a área antiga, escreve tudo numa só chamada e verifica.

    Levanta ``_LeftoversDetected`` se a releitura encontrar dados antigos.
    """
    row_count, col_count = _grid_size(gsheet_id, sheet_name)
    region = _region_range(sheet_name, cell_address, row_count, col_count)
    old_values = _read_region(gsheet_id, region) if region else []
    payload = _pad_values(values, old_values)
    response = (
        _sheets()
        .values()
        .update(
            spreadsheetId=gsheet_id,
            range=f'{_quote_sheet(sheet_name)}!{cell_address}',
            valueInputOption=value_input_option,
            body={'values': payload},
        )
        .execute()
    )
    if region:
        n_cols = max([len(row) for row in values] + [0])
        if _has_leftovers(_read_region(gsheet_id, region), len(values), n_cols):
            raise _LeftoversDetected()
    return response


class _LeftoversDetected(Exception):
    """A releitura após a escrita encontrou dados antigos remanescentes."""


def export_dataframe_to_gsheet(
    dataframe: 'pd.DataFrame',
    gsheet_name: str,
    sheet_name: str,
    cell_address: str = 'A2',
    value_input_option: str = 'RAW',
    clear_existing: bool = True,
) -> Dict[str, Any]:
    """Escreve um DataFrame em um Google Sheet existente.

    Com ``clear_existing=True`` (padrão), os dados antigos a partir de
    ``cell_address`` são substituídos numa **única** escrita: o payload é
    completado com células vazias até cobrir toda a área ocupada antes.
    Se a escrita falhar, os dados antigos permanecem intactos — a aba nunca
    fica vazia nem com mistura de dados novos e antigos. Linhas acima de
    ``cell_address`` (ex.: o cabeçalho na linha 1) são preservadas.

    Após escrever, a área é relida para confirmar que não restou dado antigo.
    O ciclo (ler, escrever, verificar) é tentado até 3 vezes em caso de erro
    transitório da API (429/5xx) ou falha na verificação; erros definitivos
    (400/403/404) são levantados de imediato. Sobras persistentes indicam
    edição concorrente na aba e resultam em erro.

    Args:
        dataframe: DataFrame com os dados.
        gsheet_name: Nome do arquivo Sheets no Drive (deve ser único).
        sheet_name: Nome da aba dentro do arquivo.
        cell_address: Célula inicial (ex.: ``'A2'``).
        value_input_option: ``'RAW'`` ou ``'USER_ENTERED'``.
        clear_existing: Se ``True``, substitui todos os dados antigos da área;
            se ``False``, apenas sobrescreve as células alcançadas pelo DataFrame.

    Returns:
        Resposta da API (``updatedRange``, ``updatedRows`` etc.).

    Raises:
        ValueError: ``cell_address`` inválido.
        DriveOperationError: falha da API, aba inexistente ou sobras detectadas
            após 3 tentativas.
    """
    # valida o endereço antes de qualquer chamada à API
    _parse_cell(cell_address)
    gsheet_id = find_file_id(gsheet_name)
    values = dataframe.values.tolist()
    target = f'{gsheet_name!r}/{sheet_name!r}'

    if not clear_existing:
        try:
            return (
                _sheets()
                .values()
                .update(
                    spreadsheetId=gsheet_id,
                    range=f'{sheet_name}!{cell_address}',
                    valueInputOption=value_input_option,
                    body={'values': values},
                )
                .execute()
            )
        except HttpError as error:
            raise DriveOperationError(
                f'Falha ao escrever em {target}: {error}'
            ) from error

    last_failure = ''
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return _write_replacing(
                gsheet_id, sheet_name, cell_address, values, value_input_option
            )
        except _LeftoversDetected:
            last_failure = 'dados antigos ainda presentes após a escrita'
        except HttpError as error:
            if not _is_retryable(error):
                raise DriveOperationError(
                    f'Falha ao escrever em {target}: {error}'
                ) from error
            last_failure = str(error)
        if attempt < _MAX_ATTEMPTS:
            time.sleep(_BACKOFF_SECONDS[attempt - 1])

    raise DriveOperationError(
        f'Falha ao escrever em {target} após {_MAX_ATTEMPTS} tentativas: '
        f'{last_failure}'
    )
