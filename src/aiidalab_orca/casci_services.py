"""Operation-local ORM access for common orbitals and CASCI state energies."""

from aiida import orm
from aiida.engine import submit

from aiida_empa_orca import casci, common_orbitals
from aiida_empa_orca.artifacts import resolve_electronic
from aiida_empa_orca.reference import reference_settings
from aiida_empa_orca.native_logs import output_policy
from .property_services import helper_code, source_node, source_remote, wavefunction_status
from aiida_empa_orca.native_output import open_output


def reference_runs(source_uuid):
    source = source_node(source_uuid)
    choices, seen = [], set()
    from .casscf_services import optimized_references
    from .reordering_services import references
    uuids = [*references(source.outputs.retrieved.uuid, source.inputs.code.uuid),
             *optimized_references(source.outputs.retrieved.uuid, source.inputs.code.uuid),
             *common_orbitals.matching_references(source.outputs.retrieved.uuid, source.inputs.code.uuid)]
    for uuid in uuids:
        node = orm.load_node(uuid)
        key = str(node.outputs.orbital_reference.uuid)
        if key in seen:
            continue
        seen.add(key)
        data = node.outputs.orbital_reference.get_dict()
        label = data['kind'] + (' · reordered' if data.get('preparation') == 'signed_permutation_verified_v1' else '')
        choices.append({'uuid':uuid, 'reference_uuid':key, 'kind':label,
                        'n_orbitals':data['n_orbitals'], 'charge':data['charge']})
    return choices


def execution_details(uuid):
    """Return the inherited execution target and resources as plain values."""
    node = orm.load_node(uuid)
    if 'orbital_reference' in node.outputs:
        settings = node.outputs.orbital_reference.get_dict()['settings']
    else:
        node = source_node(uuid)
        settings = node.inputs.settings.get_dict()
    code = orm.load_code(node.inputs.code.uuid)
    return {'code':code.label,'computer':code.computer.label,
            'stash_directory':node.inputs.storage_policy.get_dict().get('stash_directory', '')
                if 'storage_policy' in node.inputs else '',
            **{key:settings[key] for key in ('nprocs','memory_mb','wallclock_seconds')}}


def prepare_common(source_uuid, force=False, *, native_output_policy=None, pdos_memory_gib=8, pdos_wallclock_seconds=1800):
    retention = output_policy(native_output_policy)
    source = source_node(source_uuid)
    unavailable = []
    for row in ([] if force else reference_runs(source_uuid)):
        if row['kind'] == 'CASSCF':
            continue  # Orbital optimization is an explicit choice, never implicit SCF preparation.
        try:
            common_orbitals.reference_location(orm.load_node(row['uuid']))
            return {'source_uuid':source_uuid, 'action':'reuse', 'reference_uuid':row['uuid'], 'unavailable':unavailable,
                    'native_output_policy':retention}
        except (FileNotFoundError, KeyError, ValueError) as exc:
            unavailable.append(str(exc))
    resolve_electronic(source_remote(source))
    s = reference_settings(source.inputs.settings.get_dict())
    from aiida_empa_orca.pdos_workflow import default_plan
    return {'source_uuid':source_uuid, 'action':'prepare', 'reference_uuid':None,
            'native_output_policy':retention,
            'kind':'QRO' if common_orbitals.orbital_filename(s).endswith('qro') else 'restricted',
            'force_recompute':bool(force), 'unavailable':unavailable,
            'pdos':default_plan(source.inputs.code.computer.uuid, memory_gib=pdos_memory_gib,
                                wallclock_seconds=pdos_wallclock_seconds)}


def common_builder(source_uuid, force=False, character_plan=None, *, native_output_policy=None):
    source = source_node(source_uuid)
    b = common_orbitals.CommonOrbitalsWorkChain.get_builder()
    b.structure, b.settings, b.code = source.outputs.structure, source.inputs.settings, source.inputs.code
    b.source_retrieved, b.source_remote = source.outputs.retrieved, source_remote(source)
    b.storage_code = orm.load_code(helper_code(source.inputs.code.computer.uuid))
    b.storage_policy = orm.Dict(dict=wavefunction_status(source_uuid)['policy'])
    b.native_output_policy = orm.Dict(dict=output_policy(native_output_policy))
    b.force_recompute = orm.Bool(force)
    from aiida_empa_orca.pdos_workflow import configure, default_plan
    configure(b, character_plan or default_plan(source.inputs.code.computer.uuid))
    b.metadata.label = source.outputs.structure.get_formula()+' common spatial orbitals'
    return b


def submit_common(plan):
    if plan['action'] == 'reuse':
        common_orbitals.reference_location(orm.load_node(plan['reference_uuid']))
        return plan['reference_uuid']
    return str(submit(common_builder(plan['source_uuid'],plan.get('force_recompute',False),plan.get('pdos'),
                      native_output_policy=plan.get('native_output_policy'))).uuid)


def reference_data(uuid):
    node = orm.load_node(uuid)
    if node.process_type not in (common_orbitals.PROCESS_TYPE, 'aiida.workflows:empa_orca.casscf',
                                'aiida.workflows:empa_orca.orbital_reordering') or not node.is_finished_ok:
        raise ValueError('Select completed common-orbital preparation')
    return node.outputs.orbital_reference.get_dict()


def prepare_casci(reference_uuid, electrons, norb, values, force=False, *, native_output_policy=None):
    from aiida_empa_orca.native_logs import output_policy
    retention = output_policy(native_output_policy)
    node = orm.load_node(reference_uuid)
    ref = reference_data(reference_uuid)
    if type(norb) is not int or norb < 1:
        raise ValueError('Choose a positive number of active orbitals')
    start = (ref['n_electrons']-electrons)//2
    space = casci.active_space({'electrons':electrons, 'orbitals':list(range(start,start+norb))}, ref)
    s = casci.casci_settings(values, ref, space)
    expected = casci.signature(node.outputs.orbital_reference.uuid, space, s, node.inputs.code.uuid)
    reuse_uuid = None
    if not force:
        for uuid in casci.existing_calculations(node.outputs.orbital_reference.uuid):
            old = orm.load_node(uuid)
            if not (old.is_finished_ok or (old.is_finished and old.exit_status == 402)):
                continue
            old_settings = casci.casci_settings(old.inputs.settings.get_dict(), ref, old.inputs.active_space.get_dict())
            if casci.signature(node.outputs.orbital_reference.uuid, old.inputs.active_space.get_dict(), old_settings, old.inputs.code.uuid) == expected:
                with open_output(old.outputs.retrieved.base.repository, 'aiida.out', mode='r') as handle:
                    parsed = casci.parse_states(casci.read_state_summary(handle), ref, space, s)
                if (parsed['states'] == old.outputs.state_energies.get_dict()['states'] and
                        parsed['model'] == old.outputs.state_energies.get_dict().get('model')):
                    reuse_uuid = str(uuid)
                    break
    if reuse_uuid is None:
        common_orbitals.reference_location(node)
    return {'reference_uuid':reference_uuid, 'active_space':space, 'settings':s,
            'native_output_policy': retention,
            'force_recompute':force, 'action':'reuse' if reuse_uuid else 'compute', 'reuse_uuid':reuse_uuid,
            'input':casci.casci_input(ref, space, s)}


def casci_builder(plan):
    node = orm.load_node(plan['reference_uuid'])
    b = casci.CasciWorkChain.get_builder()
    b.orbital_reference, b.source_remote = node.outputs.orbital_reference, node.outputs.remote_folder
    b.active_space, b.settings = orm.Dict(dict=plan['active_space']), orm.Dict(dict=plan['settings'])
    b.code, b.storage_code = node.inputs.code, node.inputs.storage_code
    b.storage_policy = node.inputs.storage_policy  # Historical input; new full-file policy is explicit below.
    b.force_recompute = orm.Bool(plan['force_recompute'])
    from aiida_empa_orca.native_logs import output_policy
    b.native_output_policy = orm.Dict(dict=output_policy(plan.get('native_output_policy')))
    s = plan['settings']
    b.metadata.label = f'CASCI charge {s["charge"]:+d}, multiplicity {s["multiplicity"]}, {s["nroots"]} roots'
    return b


def submit_casci(plan):
    return str(submit(casci_builder(plan)).uuid)


def _state_label(node):
    state = node.process_state
    return state.value if state is not None else 'initializing'


def progress(uuid):
    node = orm.load_node(uuid)
    from aiida_empa_orca.native_output import retrieval_warnings
    return {'uuid':str(uuid), 'finished':node.is_terminated, 'success':node.is_finished_ok,
            'state':_state_label(node), 'process_type':node.process_type, 'message':node.exit_message or '',
            'reports':[entry.message for entry in orm.Log.collection.get_logs_for(node)] + retrieval_warnings(node)}


def results(reference_uuid, electrons, norb, auxiliary_basis=None):
    node = orm.load_node(reference_uuid)
    datasets, seen = [], set()
    for uuid in casci.existing_calculations(node.outputs.orbital_reference.uuid):
        run = orm.load_node(uuid)
        if 'state_energies' not in run.outputs:
            continue
        data_node = run.outputs.state_energies
        if str(data_node.uuid) in seen:
            continue
        seen.add(str(data_node.uuid))
        data = data_node.get_dict()
        if auxiliary_basis is not None and data.get('model',{}).get('auxiliary_basis') != auxiliary_basis:
            continue
        if data['active_space']['electrons'] != electrons or len(data['active_space']['orbitals']) != norb:
            continue
        # For repeated runs of the same sector prefer the newest; never mix
        # two numerical solutions or roots from separate runs of that sector.
        key = (data['states'][0]['charge'], data['states'][0]['multiplicity'])
        if key in seen:
            continue
        seen.add(key)
        datasets.append(dict(data, workflow_uuid=str(uuid)))
    return datasets


def runs(reference_uuid):
    node = orm.load_node(reference_uuid)
    result = []
    for uuid in casci.existing_calculations(node.outputs.orbital_reference.uuid):
        run = orm.load_node(uuid)
        result.append({'uuid':str(uuid), 'label':run.label, 'state':_state_label(run),
                       'date':run.ctime.isoformat(), 'space':run.inputs.active_space.get_dict(),
                       'settings':run.inputs.settings.get_dict()})
    return result


def active_casci_batch(reference_uuid):
    from aiida_empa_orca.casci_batch import PROCESS_TYPE
    ref = orm.load_node(reference_uuid).outputs.orbital_reference
    rows = orm.QueryBuilder().append(orm.Dict, filters={'uuid':str(ref.uuid)}, tag='ref').append(
        orm.WorkChainNode, with_incoming='ref', edge_filters={'label':'orbital_reference'}, tag='batch',
        filters={'process_type':PROCESS_TYPE, 'or':[
            {'attributes.process_state':{'!in':['finished','excepted','killed']}},
            {'attributes':{'!has_key':'process_state'}}]},
        project='uuid').order_by({'batch':{'ctime':'desc'}}).all(flat=True)
    return str(rows[0]) if rows else None


def casci_batch_builder(plan):
    from aiida_empa_orca.casci_batch import CasciBatchWorkChain
    if not plan['ready']:
        raise ValueError('Review a valid batch before submission')
    if active_casci_batch(plan['reference_uuid']):
        raise ValueError('A serial batch is already active for these orbitals; review to follow it')
    node = orm.load_node(plan['reference_uuid'])
    b = CasciBatchWorkChain.get_builder()
    b.orbital_reference, b.source_remote = node.outputs.orbital_reference, node.outputs.remote_folder
    b.active_space = orm.Dict(dict=plan['active_space'])
    b.code, b.storage_code, b.storage_policy = node.inputs.code, node.inputs.storage_code, node.inputs.storage_policy
    b.native_output_policy = orm.Dict(dict=output_policy(plan.get('native_output_policy')))
    rows = [row for row in plan['rows'] if row['status'] in ('compute','reuse','running')]
    b.requests = orm.List(list=[{'settings':row['settings'], 'action':row['status'], 'uuid':row.get('uuid')}
                               for row in rows])
    b.force_recompute = orm.Bool(any(row.get('plan',{}).get('force_recompute',False) for row in rows))
    b.metadata.label = f"Sequential CASCI batch · {len(rows)} charge/spin sectors"
    return b


def submit_casci_batch(plan):
    return str(submit(casci_batch_builder(plan)).uuid)


def casci_batch_progress(uuid):
    from aiida.common import LinkType
    node = orm.load_node(uuid)
    if 'report' in node.outputs:
        rows = node.outputs.report.get_dict()['sectors']
    else:
        calls = {x.link_label:str(x.node.uuid) for x in node.base.links.get_outgoing(link_type=LinkType.CALL_WORK).all()}
        rows = []
        for index, request in enumerate(node.inputs.requests.get_list()):
            child = calls.get(f'sector_{index:04d}') or request.get('uuid')
            row = {'charge':request['settings']['charge'], 'multiplicity':request['settings']['multiplicity'],
                   'uuid':child, 'state':'queued', 'finished':False, 'success':False, 'message':''}
            if child:
                info = progress(child)
                row.update({key:info[key] for key in ('state','finished','success','message')})
            elif node.is_terminated:
                row.update(state='not submitted',finished=True,message=node.exit_message or 'Batch terminated')
            rows.append(row)
    return {'uuid':str(uuid), 'state':_state_label(node), 'finished':node.is_terminated,
            'success':node.is_finished_ok, 'message':node.exit_message or '', 'sectors':rows}
