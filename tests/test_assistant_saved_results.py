from types import SimpleNamespace

import ipywidgets as ipw
import pytest

from aiidalab_orca.assistant import OrcaAssistantAdapter
from aiidalab_orca.quantum_energy import QuantumEnergy


def result_adapter(monkeypatch, panel):
    view = SimpleNamespace(data={"uuid": "source"}, open_analysis=lambda _: panel)
    app = SimpleNamespace(
        pages=SimpleNamespace(selected_index=0),
        result_box=SimpleNamespace(children=[view]),
    )
    adapter = OrcaAssistantAdapter(app)

    def check(revision):
        if revision != "current":
            raise ValueError("The form changed")
        return {"process_uuid": "source"}

    monkeypatch.setattr(adapter, "_require_revision", check)
    return adapter


def test_native_export_uses_verified_source_instance_and_no_publish(monkeypatch):
    native = SimpleNamespace(
        openbis_session=SimpleNamespace(url="https://local/"),
        select_experiment_widget=SimpleNamespace(
            experiment_dropdown=ipw.Dropdown(options=["-1", "2-5"])
        ),
    )
    wrapper = SimpleNamespace(source_uuid="source", _exporter=native, status=ipw.HTML())
    a = result_adapter(monkeypatch, wrapper)
    def select(instance, permid):
        if instance != "https://local":
            raise ValueError("another ELN")
        native.select_experiment_widget.experiment_dropdown.value = permid

    native.select_destination_experiment = select
    dest = {"type": "EXPERIMENT", "instance": "https://local", "permid": "2-5"}
    result = a.open_result_export("source", "current", None)
    assert result["experiment"] is None and not result["published"]
    assert "Choose the destination experiment" in wrapper.status.value
    result = a.open_result_export("source", "current", dest)
    assert result["status"] == "export_form_open" and result["experiment"] == "2-5"
    assert not result["published"]
    with pytest.raises(ValueError, match="another ELN"):
        a.open_result_export("source", "current", dict(dest, instance="another"))
    with pytest.raises(ValueError, match="experiment"):
        a.open_result_export("source", "current", dict(dest, type="SAMPLE"))
    with pytest.raises(ValueError, match="completed result"):
        a.open_result_export("different", "current", dest)
    with pytest.raises(ValueError, match="form changed"):
        a.open_result_export("source", "stale", dest)


def test_comparison_requires_matching_saved_selection(monkeypatch):
    from aiidalab_orca import energy_services
    from unittest.mock import Mock

    quantum = Mock(spec=QuantumEnergy)
    quantum.model = ipw.Dropdown(options=["model"])
    quantum.orca = ipw.Dropdown(options=["reference"])
    quantum._sector.return_value = {"charge": 0, "ms2": 1}
    quantum._orca_comparison_table = QuantumEnergy._orca_comparison_table
    levels = [{"root": 0, "spin_squared": 0.75, "energy_hartree": -1.1}]
    sampled = {
        "levels": levels,
        "samples_execution_kind": "ideal_statevector_simulator",
    }

    def stages(model, operation, sector):
        assert (
            model == "model"
            and operation == "solve-sampled"
            and sector == {"charge": 0, "ms2": 1}
        )
        return [
            {"uuid": k, "finished_ok": True, "result": sampled}
            for k in ("left", "right")
        ]

    monkeypatch.setattr(energy_services, "stages", stages)
    monkeypatch.setattr(
        energy_services,
        "orca_comparisons",
        lambda m, s: [
            {"uuid": "reference", "result": {"levels": levels, "multiplicity": 2}}
        ],
    )
    a = result_adapter(monkeypatch, quantum)
    assert (
        a.compare_sampled_levels("source", "current")["status"]
        == "choose_compatible_saved_results"
    )
    assert (
        a.compare_sampled_levels("source", "current", "left", "other")["status"]
        == "choose_compatible_saved_results"
    )
    result = a.compare_sampled_levels("source", "current", "right")
    assert (
        result["casci_uuid"] == "reference"
        and result["sampling"] == "ideal_statevector_simulator"
    )
    assert "0.000e+00" in result["comparison"]
