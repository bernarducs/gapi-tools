"""Testes do módulo sheets."""

from __future__ import annotations

import httplib2
import pandas as pd
import pytest
from googleapiclient.errors import HttpError

from gapi_tools import sheets
from gapi_tools.exceptions import DriveOperationError


@pytest.fixture(autouse=True)
def no_sleep(mocker):
    """Evita esperas reais entre tentativas."""
    return mocker.patch('gapi_tools.sheets.time.sleep')


def _mock_grid(service, title='Plan1', rows=1000, cols=26):
    """Configura a resposta de ``spreadsheets().get`` com o tamanho da aba."""
    service.spreadsheets.return_value.get.return_value.execute.return_value = {
        'sheets': [
            {
                'properties': {
                    'title': title,
                    'gridProperties': {'rowCount': rows, 'columnCount': cols},
                }
            }
        ]
    }


def _values(service):
    return service.spreadsheets.return_value.values.return_value


def _mock_reads(service, *reads):
    """Define as respostas sucessivas de ``values().get`` (antes/depois da escrita)."""
    _values(service).get.return_value.execute.side_effect = [
        {'values': r} if r else {} for r in reads
    ]


def _http_error(status):
    return HttpError(httplib2.Response({'status': status}), b'erro')


@pytest.fixture
def gid(mocker):
    return mocker.patch('gapi_tools.sheets.find_file_id', return_value='gid')


def test_export_writes_values_in_single_update(mock_drive_service, gid):
    _mock_grid(mock_drive_service)
    _mock_reads(mock_drive_service, [], [[1, 3], [2, 4]])
    update = _values(mock_drive_service).update
    update.return_value.execute.return_value = {'updatedRange': 'Plan1!A2:B3'}

    df = pd.DataFrame({'a': [1, 2], 'b': [3, 4]})
    result = sheets.export_dataframe_to_gsheet(df, 'minha-planilha', 'Plan1')

    assert result == {'updatedRange': 'Plan1!A2:B3'}
    kwargs = update.call_args.kwargs
    assert kwargs['spreadsheetId'] == 'gid'
    assert kwargs['range'] == "'Plan1'!A2"
    assert kwargs['valueInputOption'] == 'RAW'
    assert kwargs['body'] == {'values': [[1, 3], [2, 4]]}
    _values(mock_drive_service).clear.assert_not_called()


def test_export_pads_payload_to_cover_old_area(mock_drive_service, gid):
    _mock_grid(mock_drive_service)
    old = [['o'] * 3 for _ in range(5)]
    _mock_reads(mock_drive_service, old, [[1, 3], [2, 4]])
    update = _values(mock_drive_service).update

    df = pd.DataFrame({'a': [1, 2], 'b': [3, 4]})
    sheets.export_dataframe_to_gsheet(df, 'g', 'Plan1')

    assert update.call_count == 1
    assert update.call_args.kwargs['body'] == {
        'values': [
            [1, 3, ''],
            [2, 4, ''],
            ['', '', ''],
            ['', '', ''],
            ['', '', ''],
        ]
    }


def test_export_reads_region_from_cell_to_grid_end(mock_drive_service, gid):
    _mock_grid(mock_drive_service, title='Sheet1')
    _mock_reads(mock_drive_service, [], [[1]])
    sheets.export_dataframe_to_gsheet(
        pd.DataFrame({'x': [1]}),
        'g',
        'Sheet1',
        cell_address='C5',
        value_input_option='USER_ENTERED',
    )
    values = _values(mock_drive_service)
    assert values.get.call_args.kwargs['range'] == "'Sheet1'!C5:Z1000"
    assert values.update.call_args.kwargs['range'] == "'Sheet1'!C5"
    assert values.update.call_args.kwargs['valueInputOption'] == 'USER_ENTERED'


def test_export_quotes_sheet_name_with_spaces_and_quotes(mock_drive_service, gid):
    _mock_grid(mock_drive_service, title="Aba d'Água", rows=50, cols=28)
    _mock_reads(mock_drive_service, [], [[1]])

    sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', "Aba d'Água")

    get = _values(mock_drive_service).get
    assert get.call_args.kwargs['range'] == "'Aba d''Água'!A2:AB50"


def test_export_retries_when_verification_fails_then_succeeds(
    mock_drive_service, gid, no_sleep
):
    _mock_grid(mock_drive_service)
    _mock_reads(
        mock_drive_service,
        [[9], [9]],  # tentativa 1: antes
        [[1], [9]],  # tentativa 1: depois -> sobra
        [[1], [9]],  # tentativa 2: antes
        [[1]],  # tentativa 2: depois -> ok
    )
    update = _values(mock_drive_service).update
    update.return_value.execute.return_value = {'ok': True}

    result = sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')

    assert result == {'ok': True}
    assert update.call_count == 2
    no_sleep.assert_called_once_with(1)


def test_export_raises_after_three_failed_verifications(
    mock_drive_service, gid, no_sleep
):
    _mock_grid(mock_drive_service)
    _mock_reads(mock_drive_service, *([[[1], [9]]] * 6))
    update = _values(mock_drive_service).update

    with pytest.raises(DriveOperationError, match='3 tentativas'):
        sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')
    assert update.call_count == 3
    assert [c.args[0] for c in no_sleep.call_args_list] == [1, 2]


def test_export_retries_transient_http_error(mock_drive_service, gid, no_sleep):
    _mock_grid(mock_drive_service)
    _mock_reads(mock_drive_service, [], [], [[1]])
    update = _values(mock_drive_service).update
    update.return_value.execute.side_effect = [_http_error(503), {'ok': True}]

    result = sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')

    assert result == {'ok': True}
    assert update.call_count == 2
    no_sleep.assert_called_once()


def test_export_does_not_retry_permanent_http_error(mock_drive_service, gid, no_sleep):
    _mock_grid(mock_drive_service)
    _mock_reads(mock_drive_service, [[9]])
    update = _values(mock_drive_service).update
    update.return_value.execute.side_effect = _http_error(403)

    with pytest.raises(DriveOperationError):
        sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')
    assert update.call_count == 1
    no_sleep.assert_not_called()


def test_export_failure_on_first_read_never_writes(mock_drive_service, gid):
    _mock_grid(mock_drive_service)
    _values(mock_drive_service).get.return_value.execute.side_effect = _http_error(400)

    with pytest.raises(DriveOperationError):
        sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')
    _values(mock_drive_service).update.assert_not_called()


def test_export_skips_reads_when_start_beyond_grid(mock_drive_service, gid):
    _mock_grid(mock_drive_service, rows=1)
    values = _values(mock_drive_service)

    sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')

    values.get.assert_not_called()
    assert values.update.call_args.kwargs['body'] == {'values': [[1]]}


def test_export_without_clear_only_updates(mock_drive_service, gid):
    values = _values(mock_drive_service)

    sheets.export_dataframe_to_gsheet(
        pd.DataFrame({'a': [1]}), 'g', 'Plan1', clear_existing=False
    )

    mock_drive_service.spreadsheets.return_value.get.assert_not_called()
    values.get.assert_not_called()
    assert values.update.call_args.kwargs['range'] == 'Plan1!A2'
    assert values.update.call_args.kwargs['body'] == {'values': [[1]]}


def test_export_raises_when_sheet_missing(mock_drive_service, gid):
    _mock_grid(mock_drive_service, title='OutraAba')

    with pytest.raises(DriveOperationError):
        sheets.export_dataframe_to_gsheet(pd.DataFrame({'a': [1]}), 'g', 'Plan1')
    _values(mock_drive_service).update.assert_not_called()


def test_export_rejects_invalid_cell_address(mock_drive_service, gid):
    with pytest.raises(ValueError):
        sheets.export_dataframe_to_gsheet(
            pd.DataFrame({'a': [1]}), 'g', 'Plan1', cell_address='2A'
        )
    gid.assert_not_called()


@pytest.mark.parametrize(
    'index, letters', [(1, 'A'), (26, 'Z'), (27, 'AA'), (52, 'AZ'), (703, 'AAA')]
)
def test_col_conversion_roundtrip(index, letters):
    assert sheets._col_index_to_letters(index) == letters
    assert sheets._letters_to_col_index(letters) == index


def test_pad_values_without_old_data_is_identity():
    assert sheets._pad_values([[1, 2]], []) == [[1, 2]]


@pytest.mark.parametrize(
    'read_back, expected',
    [
        ([[1, 2], [3, 4]], False),
        ([[1, 2], [3, 4], ['x']], True),  # linha extra
        ([[1, 2, 'x'], [3, 4]], True),  # coluna extra
        ([[1, 2, ''], [3, 4], [], ['']], False),  # só vazios
        ([[1], [3, 4]], False),  # DataFrame com vazio no fim da linha
    ],
)
def test_has_leftovers(read_back, expected):
    assert sheets._has_leftovers(read_back, 2, 2) is expected
