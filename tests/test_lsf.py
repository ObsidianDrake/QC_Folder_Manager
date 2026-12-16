import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FakeGitea, FakeDrone, wait_for
from qcmanager import fs_helper, lsf, presentation
from qcmanager.config import validate_config, ConfigError
from qcmanager.database import Database
from qcmanager.service import Manager


def configure(config, **options):
    config['hosts']['local'].update(transport='ssh', hostname='submit-test',
        lsf=dict({'enabled': True, 'forwarding_queues': ['to_A.q', 'to_B.q']}, **options))
    return validate_config(config, config['_source_path'])


@pytest.mark.parametrize('bad', [
    {'forwarding_queues': []}, {'forwarding_queues': ['q', 'q']}, {'forwarding_queues': ['-x']},
    {'forwarding_queues': ['a;exit']}, {'poll_interval_seconds': False}, {'strategy': 'wrong'},
    {'max_concurrent_jobs': 0}, {'pending_timeout_seconds': -1}, {'enabled': 'yes'},
    {'job_name_prefix': '*'}, {'queues': []},
])
def test_bad_config(configuration, bad):
    with pytest.raises(ConfigError, match='lsf'):
        configure(configuration, **bad)


def test_local_cannot_enable_lsf(configuration):
    configuration['hosts']['local']['lsf'] = {'enabled':True, 'forwarding_queues':['queue']}
    with pytest.raises(ConfigError):
        validate_config(configuration, configuration['_source_path'])


class TestStorage:
    def request(self, project, action, **fields):
        assert action == 'check_lsf'
        return fs_helper.execute(dict(project, root=project['run_folder'], action=action, **fields))


class Scheduler:
    def __init__(self):
        self.calls = []
        self.submissions = []
        self.state = 'PEND'
        self.start = '-'

    def __call__(self, *args):
        self.calls.append(args)
        output = ''
        if args[0] == 'bsub':
            self.submissions.append(args)
            output = 'Job <%d> is submitted to queue <%s>.' % (len(self.submissions), args[2])
        elif args[0] == 'bjobs':
            number = args[-1]
            name = self.submissions[int(number)-1][4]
            output = '|'.join([number, self.state, name, self.start])
        else:
            assert args[:4] == ('bkill', '-stat', 'pend', '-J')
        return SimpleNamespace(stdout=output, returncode=0)


@pytest.fixture
def setup(configuration, tmp_path, monkeypatch):
    configure(configuration)
    scheduler = Scheduler()
    monkeypatch.setattr(lsf, 'command', scheduler)
    db = Database(tmp_path/'lsf.db')
    project = configuration['projects'][0]
    root = Path(project['run_folder'])
    folder = root/'qc_1234'
    folder.mkdir()
    (folder/'data').write_text('x')
    result = fs_helper.execute(dict(project, root=str(root), action='scan'))
    db.start_scan(project['id'])
    db.finish_scan(project['id'], result)
    row = db.inventory({project['id']})[0][0]
    row.update(host='local', path=str(folder), drone_checked_at=1)
    db.patch_record(row, {'drone_checked_at':1})
    manager = SimpleNamespace(config=configuration, db=db, projects={project['id']:project},
                              storage=TestStorage(), disks=SimpleNamespace(invalidate=lambda pid: None))
    monitor = lsf.Monitor(manager, 'local')
    def retry_delete(oid, row, actor, token, retry):
        monitor.submit(oid, row, project, actor, token, retry)
    manager._delete = retry_delete
    def submit():
        oid = db.enqueue(FakeGitea().actor, row, 'batch')
        db.update_operation(oid, 'running')
        monitor.submit(oid, row, project, FakeGitea().actor, 'secret')
        return oid, row, monitor.active.get(oid, (None, None))[1]
    return monitor, scheduler, folder, submit


def operation(monitor):
    return monitor.db.operations({'example-project'})[0]


def test_switch_requires_unstarted_exit_and_unchanged_target(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    job['submitted'] = 0
    monitor.poll(oid, row, job)
    assert scheduler.calls[-1] == ('bkill', '-stat', 'pend', '-J', job['name'])
    monitor.poll(oid, row, job)
    assert len(scheduler.submissions) == 1
    scheduler.state = 'EXIT'
    monitor.poll(oid, row, job)
    assert [args[2] for args in scheduler.submissions] == ['to_A.q', 'to_B.q']
    assert job['job_id'] == '2'
    job['submitted'] = 0
    scheduler.state = 'PEND'
    monitor.poll(oid, row, job)
    scheduler.state = 'EXIT'
    monitor.poll(oid, row, job)
    assert operation(monitor)['state'] == 'failed' and folder.exists()
    assert len(scheduler.submissions) == 2


@pytest.mark.parametrize('strategy,expected', [('round_robin','to_B.q'), ('priority','to_A.q')])
def test_strategy(setup, strategy, expected):
    monitor, scheduler, folder, submit = setup
    monitor.options['strategy'] = strategy
    oid, row, _ = submit()
    monitor.finish(oid, row, 'failed')
    submit()
    assert scheduler.submissions[1][2] == expected


def test_restart_and_success_only_after_verified_removal(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    scheduler.state = 'RUN'
    monitor.poll(oid, row, job)
    monitor.db.recover()
    resumed = lsf.Monitor(monitor.manager, 'local')
    assert resumed.active[oid][1]['started']
    assert operation(monitor)['state'] == 'running'
    assert presentation.operations([operation(monitor)])[0]['lsf'] == {'phase':'RUN'}
    assert presentation.operations([operation(monitor)], True)[0]['lsf']['queue'] == 'to_A.q'
    subprocess.run(['/bin/sh', '-c', scheduler.submissions[0][-1]], check=True)
    assert not folder.exists()
    scheduler.state = 'DONE'
    resumed.poll(oid, *resumed.active[oid])
    assert operation(monitor)['state'] == 'deleted'
    assert not monitor.db.active_lsf() and len(scheduler.submissions) == 1


@pytest.mark.parametrize('state,expected', [('DONE','unknown'), ('EXIT','failed')])
def test_race_started_during_cancel(setup, state, expected):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    job['submitted'] = 0
    monitor.poll(oid, row, job)
    scheduler.start = 'Dec 12 10:00'
    scheduler.state = state
    monitor.poll(oid, row, job)
    assert operation(monitor)['state'] == expected
    assert len(scheduler.submissions) == 1 and folder.exists()


def test_guard_against_replacement_and_symlink(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    moved = folder.rename(folder.parent/'original')
    for symlink in (False, True):
        if symlink:
            folder.symlink_to(moved, target_is_directory=True)
        else:
            folder.mkdir()
        assert subprocess.run(['/bin/sh', '-c', scheduler.submissions[0][-1]]).returncode != 0
        assert folder.exists() and (moved/'data').exists()
        if not symlink:
            folder.rmdir()
    scheduler.state = 'EXIT'
    monitor.poll(oid, row, job)
    assert operation(monitor)['state'] == 'unknown'


def test_partial_never_switches(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    folder.rename(folder.parent/('.qcfm-delete-' + oid))
    scheduler.state = 'EXIT'
    monitor.poll(oid, row, job)
    assert operation(monitor)['state'] == 'partial'


def test_ambiguous_submission_never_replayed(setup, monkeypatch):
    monitor, scheduler, folder, submit = setup
    def timeout(*args):
        raise subprocess.TimeoutExpired('bsub', 30)
    monkeypatch.setattr(lsf, 'command', timeout)
    submit()
    monitor.db.recover()
    assert operation(monitor)['state'] == 'unknown'
    assert not monitor.db.active_lsf() and folder.exists()


def test_manager_dispatches_without_ssh_deletion(setup):
    monitor, scheduler, folder, _ = setup
    manager = Manager(monitor.manager.config, monitor.db, FakeGitea(), FakeDrone(), TestStorage())
    try:
        rid = manager.db.inventory(manager.projects)[0][0]['id']
        manager.delete([rid], FakeGitea().actor, 'token')
        wait_for(lambda: monitor.db.active_lsf())
        assert scheduler.submissions[0][:3] == ('bsub','-q','to_A.q')
        assert 'rm -rf' in scheduler.submissions[0][-1]
        assert 'python' not in scheduler.submissions[0][-1]
    finally:
        manager.shutdown()


def test_started_then_requeued_is_not_cancelled(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    scheduler.state = 'RUN'
    monitor.poll(oid, row, job)
    job['submitted'] = 0
    scheduler.state = 'PEND'
    monitor.poll(oid, row, job)
    assert not any(call[0] == 'bkill' for call in scheduler.calls)
    assert oid not in monitor.credentials


def test_wrong_job_never_cancelled(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    job['submitted'] = 0
    job['name'] = 'different'
    with pytest.raises(ValueError):
        monitor.poll(oid, row, job)
    assert not any(call[0] == 'bkill' for call in scheduler.calls)


def test_shell_quotes_and_keeps_symlink_destination(tmp_path):
    root = tmp_path/"example ' $(false) ; test"
    folder = root/'qc_1'
    folder.mkdir(parents=True)
    safe = tmp_path/'outside'
    safe.write_text('preserve')
    (folder/'link').symlink_to(safe)
    project = dict(prefix='qc', run_folder=str(root))
    row = dict(name=folder.name, identity=fs_helper.identity(folder.stat()),
               root_identity=fs_helper.identity(root.stat()))
    script = lsf.deletion_command(project, row, 'a'*32)
    subprocess.run(['/bin/sh', '-c', script], check=True)
    assert not folder.exists() and safe.read_text() == 'preserve'


def test_command_preserves_lsf_environment(monkeypatch):
    monkeypatch.setenv('LSF_ENVDIR', '/test/lsf')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/lib/original')
    monkeypatch.setattr(lsf.sys, 'frozen', True, raising=False)
    def run(args, **kwargs):
        assert args == ('bjobs', '1')
        assert kwargs['env']['LSF_ENVDIR'] == '/test/lsf'
        assert kwargs['env']['LD_LIBRARY_PATH'] == '/lib/original'
    monkeypatch.setattr(subprocess, 'run', run)
    lsf.command('bjobs', '1')


def test_restart_during_submit_requires_manual_reconciliation(setup):
    monitor, scheduler, folder, submit = setup
    oid, row, job = submit()
    job['job_id'] = None
    monitor.save(oid, job, 'SUBMIT')
    monitor.db.recover()
    assert operation(monitor)['state'] == 'unknown'
    assert not monitor.db.active_lsf()


def test_retry_rechecks_drone(setup):
    monitor, scheduler, folder, _ = setup
    opts = monitor.options
    opts.update(pending_timeout_seconds=1, poll_interval_seconds=1)
    drone = FakeDrone()
    manager = Manager(monitor.manager.config, monitor.db, FakeGitea(), drone, TestStorage())
    try:
        rid = manager.db.inventory(manager.projects)[0][0]['id']
        manager.delete([rid], FakeGitea().actor, 'user-secret')
        wait_for(lambda: any(c[0] == 'bkill' for c in scheduler.calls))
        drone.status = 'running'
        scheduler.state = 'EXIT'
        wait_for(lambda: operation(monitor)['state'] == 'rejected')
        assert len(scheduler.submissions) == 1
        assert 'user-secret' not in str(operation(monitor))
        assert folder.exists()
    finally:
        manager.shutdown()
