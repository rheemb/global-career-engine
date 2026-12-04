"""The UI's Save All URL must reach the batched question service."""
from unittest import mock

from src.workflow import ui_server


def test_needs_input_save_all_route_dispatches():
    body = {'workflow_id': 'wf-1', 'answers': {'q1': {'value': 'Yes'}}}
    expected = (200, 'application/json', b'{}')
    with mock.patch.object(ui_server, '_answer_needs_input_batch', return_value=expected) as handler:
        assert ui_server.route_post('/api/needs-input/answer-batch', body) == expected
    handler.assert_called_once_with(body)
