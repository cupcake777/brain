from __future__ import annotations

import pytest

from hermes.environment_registry import register
from hermes.environment_scope import ACADEMIC_OWNER_SCOPE, context, get_scope, scope_matches
from hermes.exporter import ExportCompiler
from hermes.integrate import integrate
from hermes.repository import HermesRepository


@pytest.fixture
def academic_preference(tmp_path):
    repo = HermesRepository(tmp_path / 'brain.sqlite3')
    machines = [dict(machine_id=name, display_name=name, kind='server' if name == 'fixture-research-server' else 'hpc', purpose='academic',
                     user_root=root, aliases=[], evidence='test://owner-confirmation')
                for name, root in [('fixture-cluster-a', '/gpfs/home/owner'), ('fixture-cluster-b', '/hpc/home/owner'),
                                   ('fixture-research-server', '/zs32/home/owner')]]
    with repo._connect() as conn:
        register(conn, machines)
    result = integrate(content='Prefer scientific figures without panel numbering.', source='test',
                       category='preference', domain='science', evidence=['test://confirmation'],
                       repo=repo, environment={'server_id': ACADEMIC_OWNER_SCOPE})
    repo.update_knowledge_node(result.node_id, stage='verified')
    return repo, result.node_id, machines, tmp_path


def test_owner_preference_retrieved_on_each_registered_academic_account(academic_preference):
    repo, node_id, machines, _ = academic_preference
    for machine in machines:
        env = dict(server_id=machine['machine_id'], user_root=machine['user_root'],
                   project_root=machine['user_root'] + '/project/any')
        with repo._connect() as conn:
            assert scope_matches(get_scope(conn, 'knowledge', node_id), env, connection=conn)
        assert node_id in [r['id'] for r in repo.search_knowledge_nodes('panel numbering', environment=env)]


@pytest.mark.parametrize('env', [None, {'server_id': ACADEMIC_OWNER_SCOPE},
    {'server_id': 'fixture-cluster-a'}, {'server_id': 'fixture-cluster-a', 'user_root': '/gpfs/home/other'},
    {'server_id': 'unregistered', 'user_root': '/unregistered/home/owner'},
    {'server_id': 'vps', 'user_root': '/root'}])
def test_owner_preference_withheld_without_registered_academic_account(academic_preference, env):
    repo, node_id, _, _ = academic_preference
    with repo._connect() as conn:
        assert not scope_matches(get_scope(conn, 'knowledge', node_id), env, connection=conn)
    assert node_id not in [r['id'] for r in repo.search_knowledge_nodes('panel numbering', environment=env)]


def test_owner_preference_excluded_from_global_exports_and_invalid_scopes(academic_preference):
    repo, node_id, _, root = academic_preference
    assert node_id not in [n.id for n in ExportCompiler(repo=repo, sync_root=root)._exportable_knowledge_nodes()]
    assert not scope_matches({'server_id': ACADEMIC_OWNER_SCOPE}, {'server_id': 'fixture-cluster-a'})
    with pytest.raises(ValueError, match='registered account catalog'):
        context({'server_id': ACADEMIC_OWNER_SCOPE, 'project_root': '/project'})
