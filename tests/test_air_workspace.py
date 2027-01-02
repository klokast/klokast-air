import contextlib
import fcntl
import importlib.util
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'lib'))
import live_tmux_guard  # noqa: F401  Before the workspace code.


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


workspace = load('workspace_air', ROOT / 'lib/air_workspace.py')


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        state = patch.object(workspace, 'STATE', self.directory)
        state.start(); self.addCleanup(state.stop)

    def test_controller_locale_keeps_the_tmux_fields(self):
        calls=[]
        def run(argv,**kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv,0,'main\t0\t900\t800\t.\nuser|notes\t1\t901\t850\t.\n' if argv[0]=='tmux' else '', '')
        with patch.object(workspace,'run',side_effect=run),patch.object(workspace,'processes',return_value={}), \
                patch.object(workspace,'codex_writers',return_value=[]), \
                patch.object(workspace.os,'geteuid',return_value=0), \
                patch.object(workspace,'REPO',self.directory):
            value=workspace.status()
        self.assertEqual(value['attached'],1)
        self.assertTrue(value['workspace'])
        self.assertEqual(value['sessions'][1]['name'],'user|notes')
        # Without -u, tmux replaces tabs in the C locale.
        self.assertEqual(next(c for c in calls if c[0]=='tmux')[1],'-u')

    def test_missing_runner_prerequisites_are_reported_separately(self):
        for missing in ('repository', 'tmux', 'mosh-server'):
            with self.subTest(missing=missing):
                def run(argv, **kwargs):
                    if argv[0] == 'tmux':
                        self.assertNotEqual(missing, 'tmux')
                        return subprocess.CompletedProcess(argv, 1, '', 'no server running')
                    return subprocess.CompletedProcess(argv, int(argv[-1] == 'command -v ' + missing), '', '')
                repo = self.directory / 'absent' if missing == 'repository' else self.directory
                with patch.object(workspace, 'run', side_effect=run), patch.object(workspace, 'processes', return_value={}), \
                        patch.object(workspace, 'codex_writers', return_value=[]), \
                        patch.object(workspace.os, 'geteuid', return_value=0), patch.object(workspace, 'REPO', repo):
                    value = workspace.status()
                self.assertFalse(value['available'])
                self.assertEqual(len(value['readiness_errors']), 1)
                self.assertIn(missing, value['readiness_errors'][0])

    def test_detached_work_blocks_but_idle_shells_and_probe_do_not(self):
        rows = {1: dict(parent=0, owned=False, name='init', argv=['init']),
                10: dict(parent=1, owned=True, name='tmux: server', argv=['tmux']),
                11: dict(parent=10, owned=True, name='bash', argv=['-bash']),
                12: dict(parent=11, owned=True, name='python3', argv=['python3', 'long-job.py']),
                13: dict(parent=1, owned=True, name='bash', argv=['bash', '-c', 'sleep 90']),
                20: dict(parent=1, owned=True, name='sshd', argv=['sshd']),
                21: dict(parent=20, owned=True, name='python3', argv=['python3', 'probe'])}
        self.assertEqual(workspace.classify(rows, 21), [12, 13])
        self.assertEqual(workspace.describe(rows, [12, 13]), ['12 python3 (parent 11)', '13 bash (parent 1)'])

    def test_idle_has_no_delay_after_activity(self):
        idle = dict(attached=0, busy_pids=[], sessions=[])
        self.assertTrue(workspace.idle_check(idle, now=100)['idle'])
        for active in (dict(idle, attached=1), dict(idle, busy_pids=[42]),
                       dict(idle, codex_threads=['live'])):
            self.assertFalse(workspace.idle_check(active, now=101)['idle'])
            result = workspace.idle_check(idle, now=102)
            self.assertTrue(result['idle'])
            self.assertEqual(result['hold_seconds'], 0)
        idle['sessions'] = [{'activity': 103}]
        self.assertTrue(workspace.idle_check(idle, now=104)['idle'])
        workspace.write(self.directory / 'activity.json',
                        dict(idle_since=None, last_busy=104, latest_tmux=103))
        self.assertTrue(workspace.idle_check(idle, now=104)['idle'])

    def test_image_idle_matches_fork_parent_but_preserves_unknown_work(self):
        rows={42:dict(parent=1,owned=True,name='codex',argv=['codex','fork','parent']),
              43:dict(parent=1,owned=True,name='codex',argv=['codex','fork','other']),
              44:dict(parent=42,owned=True,name='python3',argv=['python3','work.py'])}
        # A forked TUI keeps its parent ID in argv. Codex reports the commands of its threads natively.
        self.assertEqual(workspace.agent_work(rows,{},['child'],['parent']),[(43,None)])
        value=dict(attached=0,busy_pids=[42,43,44],codex_threads=['child'],sessions=[])
        native=dict(threads=['child'],fork_parents=['parent'],latest=10)
        with patch.object(workspace,'status',side_effect=lambda:dict(value)), \
                patch.object(workspace,'run',return_value=subprocess.CompletedProcess([],0,json.dumps(native),'')):
            # The probe that passed decides; status lists every process that is not an idle shell.
            self.assertTrue(workspace.image_idle()['idle'])
            # The final check detaches each tmux client; other maintenance still waits for a detach.
            value['attached']=1
            self.assertTrue(workspace.image_idle()['idle'])
            self.assertFalse(workspace.idle_check(dict(value,busy_pids=[]))['idle'])
        with patch.object(workspace,'status',return_value=dict(value,attached=0)), \
                patch.object(workspace,'run',side_effect=RuntimeError('Codex discussion is active or needs attention')):
            self.assertFalse(workspace.image_idle()['idle'])
        refusal=subprocess.CompletedProcess([],1,'','AIR image workspace: Claude Code discussion is active or needs attention: PID 8 is waiting\n')
        with patch.object(workspace,'status',return_value=dict(value,attached=0)), \
                patch.object(workspace,'run',return_value=refusal):
            self.assertEqual(workspace.image_idle()['reason'],
                             'Claude Code discussion is active or needs attention: PID 8 is waiting')
        self.assertFalse(workspace.known_codex(rows[42]['argv'],['child']))

    def test_exited_process_does_not_block_but_stopped_and_unknown_work_do(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc = Path(temporary)
            for pid, state in ((10, 'Z'), (11, 'T'), (12, 'S')):
                directory = proc / str(pid)
                directory.mkdir()
                (directory / 'status').write_text(
                    'Name:\tcodex\nState:\t' + state + '\nPPid:\t1\nUid:\t1004 1004 1004 1004\n')
                (directory / 'cmdline').write_bytes(b'')
            rows = workspace.processes(1004, proc)
        self.assertEqual(workspace.classify(rows, 99), [11, 12])
        current = dict(attached=0, sessions=[], busy_pids=workspace.classify({10: rows[10]}, 99))
        self.assertTrue(workspace.idle_check(current, now=100)['idle'])
        self.assertTrue(workspace.idle_check(current, now=7300)['idle'])

    def test_idle_daemon_does_not_block_but_loaded_discussions_and_other_commands_do(self):
        rows={10:dict(parent=1,owned=True,name='codex',argv=['/usr/bin/codex','app-server','daemon','pid-update-loop']),
              11:dict(parent=1,owned=True,name='codex',argv=['/usr/bin/codex','app-server','--listen','unix://','--analytics-default-enabled','--managed-daemon']),
              12:dict(parent=11,owned=True,name='python3',argv=['python3','work.py'])}
        self.assertEqual(workspace.classify(rows,99,live_codex=False),[12])
        self.assertEqual(workspace.classify(rows,99,live_codex=True),[10,11,12])
        value=dict(attached=0,busy_pids=[],sessions=[],codex_threads=['live'])
        self.assertFalse(workspace.idle_check(value,now=10000)['idle'])

    def test_closure_belongs_to_one_operation_and_never_expires(self):
        with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace,'image_idle',return_value={'idle':True}):
            self.assertEqual(workspace.close('a'*24,'air'),{'schema_version':2,'operation':'a'*24,'owner':'air'})
            # The same operation closes again on resume; another operation cannot take it over.
            self.assertEqual(workspace.close('a'*24,'air')['operation'],'a'*24)
            with self.assertRaisesRegex(RuntimeError,'closed for runner replacement operation a{24}; resume'):
                workspace.close('b'*24,'dom0')
            with self.assertRaisesRegex(RuntimeError,'not for operation b{24}'):
                workspace.release('b'*24)
        self.assertEqual(workspace.closure(),
                         {'schema_version':2,'operation':'a'*24,'owner':'air'})

    def test_close_refuses_a_running_agent_and_keeps_the_runner_open(self):
        with patch.object(workspace.os,'geteuid',return_value=0), \
                patch.object(workspace,'image_idle',return_value={'idle':False,'reason':'Claude Code session x runs'}):
            with self.assertRaisesRegex(RuntimeError,'an agent runs on the runner.*session x runs'):
                workspace.close('a'*24,'air')
        self.assertIsNone(workspace.closure())

    def test_planned_reservation_of_an_older_helper_does_not_close_the_runner(self):
        workspace.write(self.directory/'maintenance.json',{'operation':'old','phase':'planned','expires_at':10**10})
        self.assertIsNone(workspace.closure())
        with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace,'image_action') as restore:
            self.assertEqual(workspace.release('a'*24),{'cleared':True})
        restore.assert_not_called();self.assertFalse((self.directory/'maintenance.json').exists())

    def test_release_restores_and_reports_a_missing_checkpoint(self):
        for restored,expected in (({'restored':False},'not restored: checkpoint missing'),({'phase':'complete'},'restored')):
            with self.subTest(expected=expected):
                workspace.write(self.directory/'maintenance.json',{'schema_version':2,'operation':'a'*24,'owner':'dom0'})
                with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace,'image_action',return_value=restored):
                    self.assertEqual(workspace.release('a'*24),{'cleared':True,'workspace':expected})
                self.assertFalse((self.directory/'maintenance.json').exists())

    def test_image_begin_detaches_clients_after_the_final_check(self):
        (self.directory/'workspace.lock').touch()
        order=[]
        with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace.time,'time',return_value=100), \
                patch.object(workspace,'image_idle',side_effect=lambda:order.append('check') or {'idle':True}), \
                patch.object(workspace,'detach_clients',side_effect=lambda:order.append('detach') or 2), \
                patch.object(workspace,'image_action',side_effect=lambda action,operation:order.append(action)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(workspace.main(['image-begin','--operation','a'*24,'--owner','air']),0)
        # The closure that refuses a new connection exists before the detach.
        self.assertEqual(order,['check','detach','checkpoint'])
        self.assertEqual((json.loads(out.getvalue())['detached_clients'],json.loads((self.directory/'maintenance.json').read_text())['owner']),
                         (2,'air'))
        (self.directory/'maintenance.json').unlink();order.clear()
        with patch.object(workspace.os,'geteuid',return_value=0), \
                patch.object(workspace,'image_idle',return_value={'idle':False,'reason':'Claude Code discussion is active'}), \
                patch.object(workspace,'detach_clients') as detach,patch.object(workspace,'image_action') as action, \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(workspace.main(['image-begin','--operation','a'*24,'--owner','dom0']),1)
            self.assertEqual(workspace.main(['image-begin','--operation','a'*24]),1)
        detach.assert_not_called();action.assert_not_called()
        self.assertIn('needs --operation and --owner',error.getvalue())
        self.assertIn('an agent runs on the runner or its activity check is unavailable: Claude Code discussion is active',error.getvalue())

    def test_detach_ends_each_client_with_a_message(self):
        listing=subprocess.CompletedProcess([],0,'/dev/pts/3\n/dev/pts/7\nbad;name\n','')
        with patch.object(workspace,'run',side_effect=[listing,None,None]) as run, \
                patch.object(workspace.socket,'gethostname',return_value='k002-air'):
            self.assertEqual(workspace.detach_clients(),2)
        detach=[c.args[0] for c in run.call_args_list[1:]]
        self.assertEqual([argv[:5] for argv in detach],[['tmux','-u','detach-client','-t','/dev/pts/3'],
                                                       ['tmux','-u','detach-client','-t','/dev/pts/7']])
        self.assertEqual(detach[0][5:],['-E','printf "%s\\n" \'k002-air is being updated, so the tmux workspace closed. '
                                       'It returns when the update ends. Check it on the MacBook with `kk status`\''])
        self.assertTrue(all(c.kwargs=={'user':True,'check':False} for c in run.call_args_list))
        # Without a tmux server there is no client; the stop ends any other connection.
        with patch.object(workspace,'run',return_value=subprocess.CompletedProcess([],1,'','no server running')):
            self.assertEqual(workspace.detach_clients(),0)

    def test_an_attached_terminal_does_not_hold_the_lock_of_an_update(self):
        """`open` must become tmux: an update takes the lock before it detaches the clients (k002-air, 2026-12-31)."""
        (self.directory/'workspace.lock').touch()
        fake=self.directory/'bin';fake.mkdir()
        (fake/'tmux').write_text('#!/bin/sh\necho attached\nread line\n');(fake/'tmux').chmod(0o755)
        code=('import sys,types;sys.path.insert(0,%r);import air_workspace as w;from pathlib import Path;w.STATE=Path(%r);'
              'w.pwd=types.SimpleNamespace(getpwnam=lambda n:types.SimpleNamespace(pw_uid=w.os.geteuid()));'
              'w.status=lambda:dict(available=True,reservation=None);w.IMAGE_WORKSPACE=%r;sys.exit(w.main(["open"]))'
              %(str(ROOT/'lib'),str(self.directory),os.devnull))
        terminal=subprocess.Popen([sys.executable,'-B','-c',code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,
                                  env=dict(os.environ,PATH=str(fake)+':'+os.environ['PATH']))
        self.addCleanup(terminal.stdout.close);self.addCleanup(terminal.wait);self.addCleanup(terminal.stdin.close)
        self.assertEqual(terminal.stdout.readline(),'attached\n')
        with (self.directory/'workspace.lock').open() as lock:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_a_used_lock_names_its_cause(self):
        (self.directory/'workspace.lock').touch()
        for mode,uid,argv,cause in ((fcntl.LOCK_SH,0,['image-begin','--operation','a'*24,'--owner','air'],'a terminal opens the tmux workspace now'),
                                    (fcntl.LOCK_EX,1004,['open'],'a controller operation closes the runner now')):
            with self.subTest(argv=argv),(self.directory/'workspace.lock').open() as held, \
                    patch.object(workspace.os,'geteuid',return_value=uid),patch.object(workspace.pwd,'getpwnam') as user, \
                    contextlib.redirect_stderr(io.StringIO()) as error:
                fcntl.flock(held,mode);user.return_value.pw_uid=1004
                self.assertEqual(workspace.main(argv),1)
                self.assertIn(cause,error.getvalue());self.assertIn('workspace.lock',error.getvalue())

    def test_open_reattaches_without_detaching_clients_or_new_name(self):
        (self.directory / 'workspace.lock').touch()
        with patch.object(workspace.os, 'geteuid', return_value=1004), patch.object(workspace.pwd, 'getpwnam') as user, \
                patch.object(workspace, 'status', return_value=dict(available=True, maintenance=False, reservation=None)), \
                patch.object(workspace.subprocess, 'call', return_value=0), patch.object(workspace.os, 'execvp') as execute:
            user.return_value.pw_uid = 1004
            self.assertEqual(workspace.main(['open']), 0)
            self.assertEqual(execute.call_args.args[1], ['tmux', '-u', 'new-session', '-A', '-s', 'main', '-c', str(workspace.REPO)])

    def test_closed_runner_refuses_to_open_and_names_the_operation(self):
        (self.directory/'workspace.lock').touch()
        closed={'schema_version':2,'operation':'a'*24,'owner':'dom0'}
        with patch.object(workspace.os,'geteuid',return_value=1004),patch.object(workspace.pwd,'getpwnam') as user, \
                patch.object(workspace,'status',return_value=dict(available=True,maintenance=True,reservation=closed)), \
                patch.object(workspace.subprocess,'call') as attach,patch('sys.stderr',new_callable=io.StringIO) as error:
            user.return_value.pw_uid=1004
            self.assertEqual(workspace.main(['open','--reconnect']),1)
        attach.assert_not_called()
        self.assertIn('stays closed until dom0 update operation '+'a'*24+' finishes',error.getvalue())

    def test_handoff_and_placement_actions_are_removed(self):
        # Discussions stay on their runner: no action moves, receives or places a workspace.
        for action in ('ready', 'idle', 'handoff-complete', 'placement'):
            with self.subTest(action=action), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                workspace.main([action])

    def test_image_installs_no_handoff_or_placement_file(self):
        files=json.loads((ROOT/'air.json').read_text())['files']
        self.assertFalse({'codex_handoff.py','codex_discussion.py','codex_storage_v0163.json'}
                         &{Path(name).name for name in files})
        self.assertNotIn('usr/local/bin/klokast-codex-handoff',files)

    def test_editor_is_the_busybox_vi_that_the_alpine_image_provides(self):
        shell=(ROOT/'root/etc/bash/klokast-air.sh').read_text()
        for variable in ('EDITOR','VISUAL','GIT_EDITOR'):
            self.assertIn(f'export {variable}=vi\n',shell)
        self.assertNotIn('=vim',shell)

    def test_failed_login_attach_returns_to_the_interactive_shell(self):
        import pty
        import textwrap
        block=(ROOT/'root/etc/bash/klokast-air.sh').read_text()
        helper=self.directory/'helper';helper.write_text('#!/bin/sh\nexit 1\n');helper.chmod(0o700)
        tmux=self.directory/'tmux';tmux.write_text('#!/bin/sh\nexit 0\n');tmux.chmod(0o700)
        block=block.replace('/usr/local/bin/klokast-air-workspace',str(helper))
        env=dict(os.environ,PATH=str(self.directory)+':'+os.environ['PATH']);env.pop('TMUX',None)
        master,slave=pty.openpty()
        try:
            p=subprocess.Popen(['bash','--noprofile','--norc','-ic',block+'\nprintf SHELL_REMAINS_OPEN'],
                stdin=slave,stdout=slave,stderr=slave,env=env)
            p.wait(timeout=10);os.close(slave);slave=None
            output=b''
            while True:
                try:data=os.read(master,4096)
                except OSError:break
                if not data:break
                output+=data
            self.assertIn(b'SHELL_REMAINS_OPEN',output)
        finally:
            if slave is not None:os.close(slave)
            os.close(master)


if __name__ == '__main__':
    unittest.main()
