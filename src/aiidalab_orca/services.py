"""Short-lived ORM access. Public UI service methods return plain data only."""

import io

import ase.io
from aiida import orm
from aiida.common.exceptions import NotExistent
from aiida.engine import submit

from . import __version__
from aiida_empa_orca.reuse import PROCESS_TYPE
from aiida_empa_orca.settings import normalize_settings, validate_molecule
from aiida_empa_orca.workchains import get_builder, plan_geometry
from aiida_empa_orca.reference import (
    PROCESS_TYPE as REFERENCE_PROCESS, get_reference_builder, plan_reference, reference_settings,
)
from aiida_empa_orca.native_output import output_content

NO_XYZ = "2\nNO, neutral doublet, stretched test geometry\nN 0 0 0\nO 0 0 1.3\n"


def parse_xyz(text):
    frames = ase.io.read(io.StringIO(text), format="xyz", index=":")
    if len(frames) != 1:
        raise ValueError("Please provide exactly one XYZ geometry")
    atoms = frames[0]
    atoms.pbc = False
    return atoms


def codes():
    result = []
    for uuid, label in orm.QueryBuilder().append(orm.InstalledCode, project=["uuid", "label"]).all():
        code = orm.load_code(uuid)
        if (not code.is_hidden and code.default_calc_job_plugin in
                ("orca.orca", "empa_orca.optimization", "empa_orca.single_point")):
            result.append((f"{label}@{code.computer.label}", str(uuid)))
    return sorted(result)


def execution_context(code_uuid):
    """Describe the selected Computer without connecting or retaining ORM nodes."""
    if not code_uuid:
        return None
    try:
        computer = orm.load_code(code_uuid).computer
    except NotExistent:
        return None
    return {"computer": computer.label, "transport": computer.transport_type,
            "scheduler": computer.scheduler_type}


def validate_configuration(atoms, settings, optimize):
    """Check scientific inputs with the backend's existing validation rules."""
    # Resources are confirmed in the following step; use their valid defaults
    # here so a resource error cannot block access to the resource controls.
    values = {k: v for k, v in settings.items()
              if k not in ("nprocs", "memory_mb", "wallclock_seconds")}
    values = normalize_settings(values) if optimize else reference_settings(values)
    validate_molecule(orm.StructureData(ase=atoms), values)


def prepare(xyz, source_uuid, settings, code_uuid, optimize, force_recompute, *, atoms=None, imported=None,
            storage=None, pdos=True, pdos_memory_gib=8, pdos_wallclock_seconds=1800):
    if atoms is not None:
        structure = orm.StructureData(ase=atoms)
    elif source_uuid.strip():
        structure = orm.load_node(source_uuid.strip())
        if not isinstance(structure, orm.StructureData):
            raise ValueError("The identifier must refer to an AiiDA StructureData")
    else:
        structure = orm.StructureData(ase=parse_xyz(xyz))
        structure.label = "ORCA app imported geometry"
    settings = normalize_settings(settings) if optimize else reference_settings(settings)
    code = orm.load_code(code_uuid) if code_uuid else None
    if storage:
        from aiida_empa_orca.artifacts import storage_policy
        from aiida_empa_orca.native_logs import output_policy
        storage = {"policy": storage_policy(storage["policy"]) | {'threshold_mb': 0},
                   "code_uuid": storage["code_uuid"],
                   "native_output_policy": output_policy(storage.get('native_output_policy'))}
        if code and storage['code_uuid'] and orm.load_code(storage["code_uuid"]).computer.uuid != code.computer.uuid:
            raise ValueError("The storage code must run on the ORCA computer")
    plan = (plan_geometry(structure, settings, code, force_recompute=force_recompute) if optimize else
            plan_reference(structure, settings, code, force_recompute=force_recompute))
    if not storage and plan['action'] == 'compute':
        from .property_services import helper_code, default_stash_directory
        storage = {'code_uuid': helper_code(code.computer.uuid),
                   'policy': {'threshold_mb': 0, 'stash_directory': default_stash_directory()},
                   'native_output_policy': {'mode': 'remote'}}
    elif storage and not storage['code_uuid'] and plan['action'] == 'compute':
        from .property_services import helper_code
        storage['code_uuid'] = helper_code(code.computer.uuid)
    from aiida_empa_orca.pdos_workflow import default_plan
    character = default_plan(code.computer.uuid, enabled=pdos, memory_gib=pdos_memory_gib,
                             wallclock_seconds=pdos_wallclock_seconds)
    if atoms is not None:
        from .structure_io import store_reviewed_structure
        structure = orm.load_node(store_reviewed_structure(atoms, source_uuid, imported))
    else:
        structure.store()
    from aiida_empa_orca.input import preview_input
    return {"structure_uuid": str(structure.uuid), "code_uuid": str(code.uuid) if code else None,
            "settings": settings, "storage": storage, "pdos": character,
            "optimize": optimize, "force_recompute": force_recompute,
            "plan": plan, "formula": structure.get_formula(),
            "source_description": structure_origin(structure),
            "input_files": preview_input(structure, settings, single_point=not optimize)}


def structure_origin(structure):
    creator = structure.creator
    if creator is None:
        return f"Supplied geometry ({structure.uuid}); no calculation method recorded."
    if creator.process_label == "record_structure_edit":
        return f"User-edited geometry based on: {structure_origin(creator.inputs.source_structure)}"
    if creator.process_label in ("record_structure_import", "record_cdxml_import"):
        return f"User-reviewed imported starting geometry ({structure.uuid}); no ORCA optimization performed."
    if "parameters" in creator.inputs:
        params = creator.inputs.parameters.get_dict()
        return f"Geometry from {creator.process_label} ({creator.uuid}): " + " ".join(params.get("input_keywords", []))
    return f"Geometry from {creator.process_label} ({creator.uuid})."


def reviewed_builder(review, label):
    """The app's reviewed builder, also usable by bounded native qualification."""
    build = get_builder if review["optimize"] else get_reference_builder
    builder = build(
        orm.load_node(review["structure_uuid"]), review["settings"],
        orm.load_code(review["code_uuid"]) if review["code_uuid"] else None,
        force_recompute=review["force_recompute"], plan=review["plan"],
    )
    if review.get("storage") and review['storage'].get('code_uuid'):
        builder.storage_policy = orm.Dict(dict=review["storage"]["policy"])
        builder.storage_code = orm.load_code(review["storage"]["code_uuid"])
        builder.native_output_policy = orm.Dict(dict=review['storage'].get('native_output_policy', {'mode': 'remote'}))
    if review.get("pdos"):
        from aiida_empa_orca.pdos_workflow import configure
        configure(builder, review["pdos"])
    builder.metadata.label = label.strip() or f"{review['formula']} {'optimization' if review['optimize'] else 'SCF'}"
    builder.metadata.description = "Submitted from AiiDAlab ORCA electronic structure app"
    return builder


def submit_plan(review, label):
    from aiida.engine.daemon.client import get_daemon_client
    if not get_daemon_client().is_daemon_running:
        raise ValueError("The AiiDA daemon is not running. Start it before submitting.")
    node = submit(reviewed_builder(review, label))
    node.base.extras.set("aiidalab_orca", {"version": __version__, "view": "geometry" if review["optimize"] else "scf"})
    return str(node.uuid)


def recent_runs():
    rows = orm.QueryBuilder().append(orm.WorkChainNode, filters={"process_type": {"in": [PROCESS_TYPE, REFERENCE_PROCESS]}},
                                    project=["uuid", "label", "ctime"], tag="run").order_by(
                                        {"run": {"ctime": "desc"}}).limit(50).all()
    return [(f"{date:%Y-%m-%d %H:%M} · {label or 'Geometry'} · {str(uuid)[:8]}", str(uuid)) for uuid, label, date in rows]


def result(uuid):
    node = orm.load_node(uuid)
    if node.process_type not in (PROCESS_TYPE, REFERENCE_PROCESS):
        raise ValueError("Select an ORCA geometry or SCF workflow")
    scf = node.process_type == REFERENCE_PROCESS
    data = {"uuid": node.uuid, "label": node.label, "state": node.process_state.value,
            "finished": node.is_terminated, "successful": node.is_finished_ok,
            "scientific_success": node.is_finished_ok or (node.is_finished and node.exit_status == 405),
            "exit_message": node.exit_message, "settings": node.inputs.settings.get_dict(),
            "optimized": not scf and node.inputs.optimize.value, "single_point": scf,
            "source_uuid": node.inputs.reuse_source.value if "reuse_source" in node.inputs else None,
            "reports": [entry.message for entry in orm.Log.collection.get_logs_for(node)]}
    data["calculations"] = []
    for child in node.called_descendants:
        if isinstance(child, orm.CalcJobNode):
            data["calculations"].append({"uuid": child.uuid, "state": child.process_state.value,
                                         "exit_message": child.exit_message,
                                         "cached": child.base.caching.is_created_from_cache})
            if child.is_failed and "retrieved" in child.outputs:
                files = child.outputs.retrieved.base.repository
                if "aiida.out" in files.list_object_names():
                    data["output_tail"] = output_content(files, "aiida.out")[-6000:]
    # Read the actual CalcJob input (including a source run for explicit reuse),
    # rather than regenerating historical input using today's renderer.
    source = orm.load_node(data["source_uuid"]) if data["source_uuid"] else node
    seen = set()
    while "reuse_source" in source.inputs and source.uuid not in seen:
        seen.add(source.uuid)
        source = orm.load_node(source.inputs.reuse_source.value)
    jobs = sorted((c for c in source.called_descendants if isinstance(c, orm.CalcJobNode)), key=lambda c: c.ctime)
    data["input_files"] = {}
    if "retrieved" in node.outputs:
        repository = node.outputs.retrieved.creator.base.repository
    elif jobs:
        repository = jobs[-1].base.repository
    else:
        repository = None
    if repository is not None:
        for filename in ("aiida.inp", "aiida.coords.xyz"):
            try:
                data["input_files"][filename] = repository.get_object_content(filename)
            except (FileNotFoundError, OSError):
                pass
    from aiida_empa_orca.native_output import retrieval_warnings
    data["warnings"] = ([node.exit_message] if node.exit_status == 405 else []) + retrieval_warnings(node)
    if 'pdos_status' in node.outputs:
        data['pdos_status'] = node.outputs.pdos_status.get_dict()
        if data['pdos_status']['state'] in ('unavailable', 'incomplete'):
            data['warnings'].append('PDOS postprocessing is incomplete. Electronic results are available; '
                                    'retry only orbital-character analysis under Orbitals & density.')
    data["source_description"] = ""
    if "structure" in node.outputs:
        try:
            structure = node.outputs.structure
            atoms = structure.get_ase()
            handle = io.StringIO()
            ase.io.write(handle, atoms, format="xyz")
            data.update(structure_uuid=str(structure.uuid), xyz=handle.getvalue(),
                        symbols=atoms.get_chemical_symbols(), positions=atoms.positions.tolist(),
                        source_description=structure_origin(structure))
        except (KeyError, ValueError, OSError) as exc:
            data["warnings"].append(f"Final geometry could not be read: {exc}")
    if "trajectory" in node.outputs:
        try:
            data["frames"] = node.outputs.trajectory.get_positions().tolist()
        except (KeyError, ValueError, OSError) as exc:
            data["warnings"].append(f"Optimization trajectory could not be read: {exc}. Showing the final geometry when available.")
    if "optimization_summary" in node.outputs:
        data["summary"] = node.outputs.optimization_summary.get_dict()
    if "reference_summary" in node.outputs:
        data["summary"] = node.outputs.reference_summary.get_dict()
    if data["scientific_success"] and "retrieved" in node.outputs and "output_parameters" in node.outputs:
        from aiida_empa_orca.levels import orbital_levels
        try:
            data["levels"] = orbital_levels(output_content(node.outputs.retrieved.base.repository, "aiida.out"),
                                             node.outputs.output_parameters.get_dict().get("nmo"))
        except (ValueError, OSError, KeyError) as exc:
            data["warnings"].append(f"Orbital levels unavailable: {exc}")
    if data["scientific_success"] and "retrieved" in node.outputs:
        from .property_services import source_remote
        from aiida_empa_orca.artifacts import resolve_electronic
        try:
            location = resolve_electronic(source_remote(node))
            data["artifact_status"] = {"repository": "Preserved in the AiiDA repository", "stash": "Preserved in the stash", "remote": "Available in the calculation directory; not yet preserved"}[location["kind"]]
        except (FileNotFoundError, ValueError, KeyError) as exc:
            data["artifact_status"] = f"Electronic files unavailable: {exc}"
        except Exception as exc:
            # Results are stored in AiiDA independently of an SSH connection.
            # An unsuccessful probe says nothing about remote file deletion.
            data["artifact_status"] = ("Electronic-file availability could not be checked; stored results remain accessible. "
                                       f"{type(exc).__name__}: {exc}")
    return data
