"""The image workspace of the runner: native activity, the stopped daemon and the checkpoint protocol."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_tmux_guard  # noqa: F401  Before the workspace code.
import air_image_workspace as image
import codex_workspace as workspace

INSPECT_CLAUDE = image.inspect_claude


def codex_image(test, present=True):
    """The tests do not depend on the harness of the runner that runs them."""
    mock=patch.object(workspace,'codex_in_image',return_value=present);mock.start();test.addCleanup(mock.stop)


class NativeActivity(unittest.TestCase):
    def setUp(self):
        codex_image(self)
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        for name,value in (('ROOT',Path(temporary.name)),):
            mock=patch.object(image.workspace,name,value);mock.start();self.addCleanup(mock.stop)
        mock=patch.object(image.workspace,'codex_binary',return_value='/test/codex');mock.start();self.addCleanup(mock.stop)
        mock=patch.object(image,'inspect_claude',return_value=[]);mock.start();self.addCleanup(mock.stop)
        # The work check reads the live process table; its own tests give it fixed rows.
        mock=patch.object(image,'inspect_work');mock.start();self.addCleanup(mock.stop)

    def test_image_selection_links_the_app_server_package_and_no_home_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);home=root/'home/agent/.codex';home.mkdir(parents=True)
            (root/'klokast-codex.json').write_text('{"version": "0.163.0"}')
            with patch.object(image.workspace,'HOME',home),patch.object(image,'stop_daemon') as stop, \
                    patch.object(workspace,'CODEX_RECORD',root/'klokast-codex.json'):
                image.select_image_package()
            stop.assert_called_once_with('/usr/local/bin/codex')
            self.assertEqual(str((home/'packages/app-server-daemon/current').readlink()),'/opt/codex')
            self.assertFalse((root/'home/agent/.local').exists())
            self.assertFalse(json.loads((home/'app-server-daemon/settings.json').read_text())['updater']['autoUpdateEnabled'])

    def test_active_approval_and_error_threads_block_shutdown(self):
        panes=subprocess.CompletedProcess([],0,'9\tmain\t6\tcodex\t/home/agent/src\tReview | src\t1\t.\n','')
        for status,activity in (({'type':'active','activeFlags':[]},'runs a turn'),
                                ({'type':'active','activeFlags':['waitingOnApproval']},'waits for an approval'),
                                ({'type':'systemError'},'stopped on a system error'),({'type':'notLoaded'},'is not loaded')):
            rpc=Mock();rpc.__enter__=Mock(return_value=rpc);rpc.__exit__=Mock(return_value=False)
            thread={'id':'t','name':'Review','cwd':'/home/agent/src','status':status}
            with patch.object(image.subprocess,'check_output',return_value='{"status":"running"}'), \
                    patch.object(workspace,'tmux',return_value=panes), \
                    patch.object(image,'LiveRPC',return_value=rpc),patch.object(workspace,'loaded',return_value=[thread]):
                with self.assertRaisesRegex(RuntimeError,'active or needs attention: tmux window main:6 "codex" '+activity):
                    image.inspect()

    def test_claude_refusal_names_its_tmux_window(self):
        rows={8:dict(parent=5),5:dict(parent=1)}
        panes=subprocess.CompletedProcess([],0,'5\tmain\t2\tclaude\t/home/agent\ttitle\t1\t.\n','')
        clients={8:{'session':'s','status':'waiting','cwd':'/home/agent','kind':'interactive'}}
        with patch('air_workspace.processes',return_value=rows),patch('air_workspace.claude_clients',return_value=clients), \
                patch.object(workspace,'tmux',return_value=panes):
            with self.assertRaisesRegex(RuntimeError,'PID 8 in tmux window main:2 "claude" is waiting'):
                INSPECT_CLAUDE()
    def test_claude_refusal_names_a_detached_session_without_status(self):
        rows={8:dict(parent=5),5:dict(parent=1)}
        panes=subprocess.CompletedProcess([],0,'5\t1\t2\tclaude\t/home/agent\ttitle\t0\t.\n','')
        clients={8:{'session':'s','status':'unknown','cwd':'/home/agent','kind':'interactive'}}
        with patch('air_workspace.processes',return_value=rows),patch('air_workspace.claude_clients',return_value=clients), \
                patch.object(workspace,'tmux',return_value=panes),patch.object(workspace,'claude_transcript',return_value=True):
            with self.assertRaisesRegex(RuntimeError,r'PID 8 in tmux window 1:2 "claude" of detached session "1" '
                                        r'\(tmux attach -t 1\) records no status yet and has a conversation'):
                INSPECT_CLAUDE()
    def test_background_jobs_block_shutdown(self):
        rpc=Mock();rpc.__enter__=Mock(return_value=rpc);rpc.__exit__=Mock(return_value=False)
        rpc.call.return_value={'data':[{'id':'job'}]}
        with patch.object(image.subprocess,'check_output',return_value='{"status":"running"}'), \
                patch.object(image,'LiveRPC',return_value=rpc),patch.object(workspace,'loaded',return_value=[{'id':'t','updatedAt':10,'status':{'type':'idle'}}]):
            with self.assertRaisesRegex(RuntimeError,'background terminals'):image.inspect()
    def test_no_daemon_needs_no_rpc(self):
        with patch.object(image.subprocess,'check_output',return_value='{"status":"stopped"}'),patch.object(image,'LiveRPC') as rpc:
            self.assertEqual(image.inspect()['threads'],[]);rpc.assert_not_called()
        # Every probe also refuses agent work outside a turn.
        image.inspect_work.assert_called_once_with({'threads':[],'latest':0})
    def test_idle_fork_reports_its_native_parent_for_process_matching(self):
        rpc=Mock();rpc.__enter__=Mock(return_value=rpc);rpc.__exit__=Mock(return_value=False)
        rpc.call.return_value={'data':[], 'nextCursor':None}
        thread={'id':'child','forkedFromId':'parent','updatedAt':10,'status':{'type':'idle'}}
        with patch.object(image.subprocess,'check_output',return_value='{"status":"running"}'), \
                patch.object(image,'LiveRPC',return_value=rpc),patch.object(workspace,'loaded',return_value=[thread]):
            self.assertEqual(image.inspect(),{'threads':['child'],'fork_parents':['parent'],'latest':10,'claude':[],'claude_background':[]})
    def test_activity_after_fencing_never_stops_daemon(self):
        with tempfile.TemporaryDirectory() as d,patch.object(image.workspace,'ROOT',Path(d)), \
                patch.object(image,'inspect',side_effect=[{'threads':['t'],'claude':[]},RuntimeError('new turn')]), \
                patch.object(workspace,'inventory',return_value={'sessions':[],'discussions':['t']}), \
                patch.object(workspace,'frozen_tuis',return_value=contextlib.nullcontext()),patch.object(image.subprocess,'run') as stop:
            with self.assertRaisesRegex(RuntimeError,'new turn'):image.checkpoint('a'*24)
            stop.assert_not_called()
    def test_empty_tmux_server_can_be_saved_without_codex(self):
        with patch.object(workspace,'tmux',return_value=Mock(returncode=1,stderr='no server running',stdout='')),patch.object(workspace,'LiveRPC') as rpc:
            value=workspace.inventory('a'*24)
            self.assertEqual(value['sessions'],[]);rpc.assert_not_called()
    def test_checkpoint_keeps_only_the_open_fork_and_closes_its_loaded_parent(self):
        with tempfile.TemporaryDirectory() as d,patch.object(image.workspace,'ROOT',Path(d)), \
                patch.object(image,'inspect',return_value={'threads':['child','parent'],'fork_parents':['parent'],'claude':[],'claude_background':[]}), \
                patch.object(workspace,'inventory',return_value={'sessions':[],'discussions':['child']}), \
                patch.object(workspace,'frozen_tuis',return_value=contextlib.nullcontext()), \
                patch.object(image,'stop_daemon') as stop:
            self.assertEqual(image.checkpoint('a'*24)['workspace']['discussions'],['child'])
            stop.assert_called_once()
    def test_checkpoint_does_not_close_unrepresented_discussions(self):
        with tempfile.TemporaryDirectory() as d,patch.object(image.workspace,'ROOT',Path(d)), \
                patch.object(image,'inspect',return_value={'threads':['external']}), \
                patch.object(workspace,'inventory',return_value={'discussions':[]}),patch.object(image.subprocess,'run') as stop:
            with self.assertRaisesRegex(RuntimeError,'outside'):image.checkpoint('a'*24)
            stop.assert_not_called()


class StoppedDaemon(unittest.TestCase):
    def setUp(self):
        codex_image(self)
        mock=patch.object(image,'inspect_claude',return_value=[]);mock.start();self.addCleanup(mock.stop)
        mock=patch.object(image,'inspect_work');mock.start();self.addCleanup(mock.stop)

    def test_connection_refused_with_writers_is_busy(self):
        import subprocess
        with patch.object(image.workspace,'codex_binary',return_value='/fixture/codex'), \
                patch.object(image.subprocess,'check_output',side_effect=subprocess.CalledProcessError(1,['codex'])), \
                patch.object(workspace,'live_writers',return_value={'thread'}):
            with self.assertRaisesRegex(RuntimeError,'writers exist'):image.inspect()
    def test_connection_refused_without_writers_allows_offline_checkpoint(self):
        import subprocess
        with patch.object(image.workspace,'codex_binary',return_value='/fixture/codex'), \
                patch.object(image.subprocess,'check_output',side_effect=[subprocess.CalledProcessError(1,['codex']),'codex-cli 0.166.0']), \
                patch.object(workspace,'live_writers',return_value=set()):
            self.assertEqual(image.inspect(),{'threads':[],'latest':0,'claude':[],'claude_background':[]})


class ImageWithoutCodex(unittest.TestCase):
    """The image of a Claude Code runner: no Codex program, release record or home folder."""
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup);self.root=Path(temporary.name)
        for target,name,value in ((workspace,'CODEX_RECORD',self.root/'missing.json'),(workspace,'CODEX',str(self.root/'codex')),
                                  (workspace,'HOME',self.root/'.codex'),(workspace,'ROOT',self.root/'handoffs')):
            mock=patch.object(target,name,value);mock.start();self.addCleanup(mock.stop)
        for name in ('inspect_claude','inspect_work'):
            mock=patch.object(image,name,return_value=[]);mock.start();self.addCleanup(mock.stop)
        empty=Mock(returncode=1,stderr='no server running',stdout='')
        mock=patch.object(workspace,'tmux',return_value=empty);mock.start();self.addCleanup(mock.stop)

    def test_checkpoint_and_restore_never_call_codex(self):
        operation='a'*24
        with patch.object(image.subprocess,'run') as run,patch.object(image.subprocess,'check_output') as output:
            self.assertEqual(image.checkpoint(operation)['phase'],'closed')
            with patch.object(workspace,'restore',return_value={'phase':'complete'}):
                self.assertEqual(image.restore(operation),{'phase':'complete'})
        run.assert_not_called();output.assert_not_called()
        self.assertFalse((self.root/'.codex').exists())

    def test_an_open_discussion_of_another_codex_stops_the_checkpoint(self):
        with patch.object(workspace,'live_writers',return_value={'thread'}), \
                self.assertRaisesRegex(RuntimeError,'not of the runner image has an open discussion'):
            image.inspect()


class WorkspaceProtocol(unittest.TestCase):
    def test_native_status_does_not_pollute_checkpoint_json(self):
        import os, subprocess
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            cli=root/'codex'
            cli.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps(dict(status="stopped")))\n')
            cli.chmod(0o755)
            code=f"""
import json,contextlib
from pathlib import Path
from unittest.mock import patch
import air_image_workspace as image
with patch.object(image.workspace,'ROOT',Path({str(root)!r})), patch.object(image.workspace,'codex_in_image',return_value=True), patch.object(image.workspace,'codex_binary',return_value={str(cli)!r}), patch.object(image,'inspect',return_value={{'threads':[],'claude':[]}}), patch.object(image.workspace,'inventory',return_value={{'sessions':[],'discussions':[]}}), patch.object(image.workspace,'frozen_tuis',return_value=contextlib.nullcontext()):
    print(json.dumps(image.checkpoint('a'*24)))
"""
            env=dict(os.environ,PYTHONPATH=str(Path(__file__).resolve().parents[1]/'lib'))
            result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,check=True,env=env)
            self.assertEqual(json.loads(result.stdout)['phase'],'closed')

    def test_failed_native_stop_is_reported(self):
        with patch.object(image.subprocess,'run',return_value=Mock(returncode=1,stderr='native failure')):
            with self.assertRaisesRegex(RuntimeError,'cannot stop.*native failure'):
                image.stop_daemon('/fixture/codex')


if __name__ == '__main__':
    unittest.main()
