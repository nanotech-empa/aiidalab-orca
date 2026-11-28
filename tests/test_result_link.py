
from types import SimpleNamespace

import pytest

from aiidalab_orca.app import OrcaApp
from test_reuse import source  # noqa: F401


def app_state():
    return SimpleNamespace(
        pages=SimpleNamespace(selected_index=0),
        history=SimpleNamespace(detail=SimpleNamespace(value="")),
        error=SimpleNamespace(value=""),
        analysis_chooser=SimpleNamespace(choice=SimpleNamespace(value=None)),
        refresh_status=lambda: None,
        _start_polling=lambda: None,
    )


def test_local_pk_resolves_to_the_checked_workflow_uuid(source):
    app = app_state()
    app.load_run = lambda pk: OrcaApp.load_run(app, pk)
    OrcaApp.open_search(app, f"search.ipynb?pk={source.pk}")
    assert app.pages.selected_index == 2
    assert app.process_uuid == str(source.uuid)


@pytest.mark.parametrize("query", ["bad", "", "2&pk=3"])
def test_invalid_local_pk_stays_on_search(query):
    app = app_state()
    OrcaApp.open_search(app, "search.ipynb?pk=" + query)
    assert app.pages.selected_index == 1
    assert "single numeric" in app.history.detail.value


def test_search_without_deep_link():
    app = app_state()
    OrcaApp.open_search(app)
    assert app.pages.selected_index == 1
    assert not app.history.detail.value


def test_nonworkflow_stays_on_search(source):
    app = app_state()
    app.load_run = lambda pk: OrcaApp.load_run(app, pk)
    app._show_error = lambda exc: setattr(app.error, "value", str(exc))
    OrcaApp.open_search(app, f"search.ipynb?pk={source.outputs.structure.pk}")
    assert app.pages.selected_index == 1
    assert "ORCA geometry or SCF workflow" in app.history.detail.value
