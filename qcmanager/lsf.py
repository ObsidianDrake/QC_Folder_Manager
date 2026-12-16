"""Local LSF client and per-host deletion scheduler. Never replay an uncertain submission."""
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time

from .storage import StorageError


def command(*args):
    env = os.environ.copy()
    if getattr(sys, 'frozen', False):
        if 'LD_LIBRARY_PATH_ORIG' in env:
            env['LD_LIBRARY_PATH'] = env['LD_LIBRARY_PATH_ORIG']
        else:
            env.pop('LD_LIBRARY_PATH', None)
    env['LC_ALL'] = 'C'
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors='replace', env=env, timeout=30)


def deletion_command(project, row, oid):
    # Devices can differ across NFS clients. Require matching inodes and a physical
    # root, then isolate the directory before removing anything on the compute node.
    name = row['name']
    if (not re.fullmatch(re.escape(project['prefix']) + r'_[1-9][0-9]*', name)
            or not re.fullmatch('[a-f0-9]{32}', oid)):
        raise ValueError('Invalid LSF target')
    root = shlex.quote(project['run_folder'])
    source = shlex.quote('./' + name)
    isolated = './.qcfm-delete-' + oid
    root_ino, ino = row['root_identity'][1], row['identity'][1]
    if any(type(i) is not int or i <= 0 for i in (root_ino, ino)):
        raise ValueError('Invalid inode')
    # mountinfo escapes spaces and backslashes. Reject bind mounts too, which
    # --one-file-system cannot distinguish from another directory on this device.
    path = (project['run_folder'] + '/' + name).replace('\\', r'\134').replace(' ', r'\040')
    mount_check = ("QC_TARGET=" + shlex.quote(path) +
                   """ awk 'BEGIN {p=ENVIRON["QC_TARGET"]} $5==p || index($5,p"/")==1 {exit 1}' /proc/self/mountinfo""")
    return ' && '.join([
        f'cd -P {root}', f'[ "$(pwd -P)" = {root} ]',
        f'[ "$(stat -c %i .)" = {root_ino} ]',
        f'[ -d {source} ]', f'[ ! -L {source} ]',
        f'[ "$(stat -c %d:%i {source})" = "$(stat -c %d .):{ino}" ]',
        mount_check,
        f'[ ! -e {isolated} ]', f'[ ! -L {isolated} ]',
        f'mv -T -n -- {source} {isolated}',
        f'[ "$(stat -c %i {isolated})" = {ino} ]',
        f'rm -rf --one-file-system -- {isolated}',
    ])


def status(job):
    result = command('bjobs', '-a', '-noheader', '-o',
                     "jobid stat job_name start_time delimiter='|'", job['job_id'])
    fields = [s.strip() for s in result.stdout.strip().split('|')]
    if (result.returncode or len(fields) != 4 or fields[0] != job['job_id']
            or fields[2] != job['name'] or not fields[3]):
        raise ValueError('Cannot identify LSF job')
    return fields[1], fields[3] != '-'


class Monitor:
    def __init__(self, manager, host):
        self.manager = manager
        self.db = manager.db
        self.host = host
        self.options = manager.config['hosts'][host]['lsf']
        self.waiting = queue.Queue(maxsize=200)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name='qc-lsf-' + host, daemon=True)
        self.cursor = 0
        self.active = {}
        self.credentials = {}  # Never persist user OAuth tokens.
        for oid, row, job in self.db.active_lsf():
            if row['host'] == host:
                self.active[oid] = (row, job)

    def shutdown(self):
        self.stop.set()
        self.thread.join()
        while not self.waiting.empty():
            oid = self.waiting.get_nowait()[0]
            self.db.update_operation(oid, 'failed', 'Stopped before submission')

    def run(self):
        while not self.stop.is_set():
            now = time.monotonic()
            for oid, (row, job) in list(self.active.items()):
                if self.stop.is_set():
                    return
                if now < job.get('next_poll', 0):
                    continue
                try:
                    self.poll(oid, row, job)
                except (ValueError, OSError, subprocess.SubprocessError, StorageError):
                    job['errors'] = job.get('errors', 0) + 1
                    self.manager.log.warning('LSF check failed operation=%s job=%s', oid, job['job_id'])
                    if job['errors'] >= 5:
                        self.finish(oid, row, 'unknown')
                except Exception:
                    self.manager.log.error('LSF tracking interrupted operation=%s', oid)
                    self.finish(oid, row, 'unknown')
                else:
                    job['errors'] = 0
                job['next_poll'] = time.monotonic() + self.options['poll_interval_seconds']
            if len(self.active) >= self.options['max_concurrent_jobs']:
                self.stop.wait(0.5)
                continue
            try:
                args = self.waiting.get(timeout=0.5)
            except queue.Empty:
                continue
            self.manager._delete(*args)

    def save(self, oid, job, phase):
        job['phase'] = phase
        self.db.save_lsf(oid, {k: v for k, v in job.items() if k not in ('next_poll', 'errors')})

    def submit(self, oid, row, project, actor, token, retry=None):
        job = retry
        if job is None:
            queues = self.options['forwarding_queues']
            start = self.cursor
            if self.options['strategy'] == 'round_robin':
                self.cursor = (start + 1) % len(queues)
            job = dict(queues=queues[start:] + queues[:start], index=0, started=False,
                       hostname=self.manager.config['hosts'][self.host]['hostname'])
        self.launch(oid, row, job, project)
        if oid in self.active and job['index'] + 1 < len(job['queues']):
            self.credentials[oid] = (actor, token)

    def launch(self, oid, row, job, project):
        index = job['index']
        job.update(queue=job['queues'][index], job_id=None, cancelling=False, cancel_sent=False,
                   name='%s_%s_%d' % (self.options['job_name_prefix'], oid, index))
        script = deletion_command(project, row, oid)
        # Persist intent before bsub. A crash in this window requires reconciliation.
        self.save(oid, job, 'SUBMIT')
        try:
            result = command('bsub', '-q', job['queue'], '-J', job['name'], script)
        except OSError:
            self.finish(oid, row, 'failed')
            return
        except subprocess.TimeoutExpired:
            self.finish(oid, row, 'unknown')
            return
        ids = re.findall(r'Job <([1-9][0-9]*)>', result.stdout)
        if result.returncode or len(ids) != 1:
            self.finish(oid, row, 'unknown')
            return
        job.update(job_id=ids[0], submitted=time.time())
        self.save(oid, job, 'SUBMITTED')
        self.active[oid] = (row, job)

    def finish(self, oid, row, state):
        self.db.update_operation(oid, state, 'LSF ' + state)
        self.active.pop(oid, None)
        self.credentials.pop(oid, None)
        if state in ('deleted', 'partial', 'unknown'):
            self.manager.disks.invalidate(row['project'])

    def poll(self, oid, row, job):
        project = self.manager.projects.get(row['project'])
        if (not project or project['host'] != self.host or project['run_folder'] + '/' + row['name'] != row['path']
                or self.manager.config['hosts'][self.host]['hostname'] != job['hostname']
                or any(q not in self.options['forwarding_queues'] for q in job['queues'])):
            self.finish(oid, row, 'unknown')
            return
        if job['phase'] in ('DONE', 'EXIT'):
            # The job may age out of bjobs while the SSH endpoint is unavailable.
            state, started = job['phase'], job['started']
        else:
            state, started = status(job)
        if state not in ('PEND', 'RUN', 'DONE', 'EXIT', 'PSUSP', 'USUSP', 'SSUSP', 'WAIT'):
            raise ValueError('Uncertain scheduler state')
        was_started = job['started']
        if started or state in ('RUN', 'USUSP', 'SSUSP', 'DONE'):
            job['started'] = True
            self.credentials.pop(oid, None)
        if job['started'] != was_started or (state != job['phase'] and not (state == 'PEND' and job['cancelling'])):
            self.save(oid, job, state)
        if state == 'PEND' and not job['started'] and not job['cancelling']:
            if time.time() - job['submitted'] >= self.options['pending_timeout_seconds']:
                # Never issue an unconditional kill: the job may have started since bjobs.
                job['cancelling'] = time.time()
                job['cancel_sent'] = False
                self.save(oid, job, 'CANCEL')
                # With a numeric job ID LSF ignores -J. Use the unique attempt name.
                result = command('bkill', '-stat', 'pend', '-J', job['name'])
                if result.returncode == 0:
                    job['cancel_sent'] = True
                    self.save(oid, job, 'CANCELLING')
                else:
                    self.manager.log.warning('LSF cancellation unconfirmed operation=%s', oid)
            return
        if (state == 'PEND' and job['cancelling'] and not job['started']
                and time.time() - job['cancelling'] >= max(60, 3 * self.options['poll_interval_seconds'])):
            # Still pending: retry only the conditional cancellation, never bsub.
            job['cancelling'] = False
        if state not in ('DONE', 'EXIT'):
            return
        check = self.manager.storage.request(project, 'check_lsf', name=row['name'],
                                             operation_id=oid, root_identity=row['root_identity'])
        if check.get('root_identity') != row['root_identity'] or not {'original', 'isolated'} <= check.keys():
            raise ValueError('Unverified filesystem result')
        if check['isolated'] is not None:
            self.finish(oid, row, 'partial')
        elif state == 'DONE':
            self.finish(oid, row, 'deleted' if check['original'] is None else 'unknown')
        elif check['original'] != row['identity']:
            self.finish(oid, row, 'unknown')
        elif (job['cancelling'] and job.get('cancel_sent') and not job['started']
              and job['index'] + 1 < len(job['queues']) and oid in self.credentials):
            job['index'] += 1
            self.active.pop(oid)
            actor, token = self.credentials.pop(oid)
            self.manager._delete(oid, row, actor, token, retry=job)
        else:
            self.finish(oid, row, 'failed')
