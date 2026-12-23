"""Tests for peer/run.py. Real subprocesses with fake clients; never a model call."""
import argparse
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_packet import example  # also puts peer/ on sys.path
import run as runner


class RunTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory(prefix='peer-test-')
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name).resolve()

    def setup_case(self,model='fake-fixture'):
        root=self.root
        source=root/'packet.json';source.write_text(json.dumps(example()))
        models=root/'models.json'
        models.write_text(json.dumps({seat:{'FAST':model,'REASONING':model} for seat in runner.TARGETS}))
        return root,source,argparse.Namespace(packet=str(source),kind='simple',to='gemini',
            out=str(root/'attempt'),timeout=2,models=str(models))

    def _fake_client(self,script):
        """Put a fake `claude` first on PATH. Its script finds this test's folder in $FLAGS."""
        fake=self.root/'bin'/'claude';fake.parent.mkdir()
        fake.write_text('#!/bin/sh\n'+script+'\n');fake.chmod(0o755)
        return dict(os.environ,PATH=str(fake.parent)+os.pathsep+os.environ['PATH'],
                    PEER_MODELS=str(self.root/'models.json'),FLAGS=str(self.root))

    def _start(self,source,out,env):
        return subprocess.Popen([sys.executable,str(runner.HERE/'run.py'),'run','simple',str(source),'--to','claude','--out',str(out)],
                                env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def _until(self,ready):
        deadline=time.time()+20
        while not ready():
            self.assertLess(time.time(),deadline,'waited too long')
            time.sleep(.02)

    def _kill_group(self,pid):
        try:os.killpg(pid,signal.SIGKILL)
        except OSError:pass

    def test_success_and_no_redispatch(self):
        root,source,args=self.setup_case()
        cmd=[sys.executable,'-c','import json; print(json.dumps({"conversation_id":"fake-s","status":"SUCCESS","response":"candidate"}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
            with self.assertRaises(FileExistsError):runner.run(args)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual(receipt['status'],'RECEIVED');self.assertEqual(receipt['business_verdict'],'NOT_VERIFIED')
        self.assertEqual(receipt['timeout_seconds'],2)

    def _fake_running_sibling(self,root,name):
        d=root/name;d.mkdir();(d/'launch.json').write_text('{"pid":1}')
        return d

    def test_worker_limit_counts_launched_without_receipt(self):
        root,source,args=self.setup_case()
        self._fake_running_sibling(root,'running-1');self._fake_running_sibling(root,'running-2')
        done=self._fake_running_sibling(root,'finished');(done/'receipt.json').write_text('{"status":"RECEIVED"}')
        with self.assertRaisesRegex(ValueError,'worker limit: 2'): runner.run(args)
        self.assertFalse(Path(args.out).exists())

    def test_unconfirmed_stop_and_half_written_receipt_keep_their_slot(self):
        root,source,args=self.setup_case()
        for name,text in (('unconfirmed','{"status":"STOP_UNCONFIRMED"}'),('half','{"status":')):
            (self._fake_running_sibling(root,name)/'receipt.json').write_text(text)
        with patch.object(runner,'argv_for',return_value=['true']),contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError,'worker limit: 2'):runner.run(args)
        self.assertFalse(Path(args.out).exists())

    def test_worker_limit_parallel_repeat_allows_the_limit(self):
        limit=runner.PARALLEL_REPEAT_LIMIT
        self.assertEqual((runner.WORKER_LIMIT,limit),(2,7))  # the numbers in the README
        root,source,args=self.setup_case();args.parallel_repeat=True
        for i in range(limit-1): self._fake_running_sibling(root,'running-%d'%i)
        cmd=[sys.executable,'-c','import json; print(json.dumps({"conversation_id":"fake-s","status":"SUCCESS","response":"candidate"}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        self._fake_running_sibling(root,'running-last')
        args.out=str(root/'attempt-over')
        with self.assertRaisesRegex(ValueError,'worker limit: %d'%limit): runner.run(args)

    def test_worker_limit_flag_parsed(self):
        argv=['run.py','run','simple','/packet.json','--to','gemini','--out','/attempt','--parallel-repeat']
        with patch.object(sys,'argv',argv),patch.object(runner,'run',return_value=0) as launch:
            self.assertEqual(runner.main(),0)
        self.assertTrue(launch.call_args.args[0].parallel_repeat)

    def test_missing_target_has_no_default_route(self):
        argv=['run.py','run','simple','/packet.json','--out','/attempt']
        with patch.object(sys,'argv',argv),patch.object(runner,'run') as launch,contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:runner.main()
        self.assertEqual(stop.exception.code,2);launch.assert_not_called()
        root,source,args=self.setup_case();args.to=None
        with patch.object(runner,'resolve_model') as resolve,patch.object(runner.subprocess,'Popen') as spawn:
            with self.assertRaisesRegex(ValueError,'no default route'):runner.run(args)
        resolve.assert_not_called();spawn.assert_not_called();self.assertFalse(Path(args.out).exists())

    def test_cli_two_hour_default_and_shorter_override(self):
        argv=['run.py','run','simple','/packet.json','--to','gemini','--out','/attempt']
        for extra,expected in [([],7200),(['--timeout','90'],90)]:
            with patch.object(sys,'argv',argv+extra),patch.object(runner,'run',return_value=0) as launch:
                self.assertEqual(runner.main(),0)
            self.assertEqual(launch.call_args.args[0].timeout,expected)
        root,source,args=self.setup_case();source.write_text('inline task')
        child=runner.argv_for('gemini','fixture',source)
        self.assertEqual(child[child.index('--print-timeout')+1],'7195s')

    def test_timeout_stops_owned_process_and_keeps_receipt(self):
        root,source,args=self.setup_case();args.timeout=1
        cmd=[sys.executable,'-c','import time; time.sleep(60)']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        launch=json.loads((Path(args.out)/'launch.json').read_text())
        self.assertEqual(receipt['status'],'CANCELLED_OR_TIMEOUT')
        self.assertIsNotNone(receipt['exit_code'])
        with self.assertRaises(ProcessLookupError):os.kill(launch['pid'],0)

    def test_timeout_stops_a_descendant_that_ignores_sigterm(self):
        root,source,args=self.setup_case();args.timeout=1
        child='trap "" TERM; echo $$ > "$0/child"; sleep 20'
        cmd=['sh','-c','sh -c "$1" "$2" & echo $! > /dev/null; wait','x',child,str(root)]
        with patch.object(runner,'argv_for',return_value=cmd),patch.object(runner,'STOP_WAIT',.3,create=True),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        leader=json.loads((Path(args.out)/'launch.json').read_text())['pid']
        self.addCleanup(self._kill_group,leader)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual((receipt['status'],receipt['owned_process_state']),('CANCELLED_OR_TIMEOUT','EXITED'))
        for pid in (leader,int((root/'child').read_text())):
            with self.assertRaises(ProcessLookupError):os.kill(pid,0)

    def test_empty_native_success_is_failure(self):
        root,source,args=self.setup_case()
        cmd=[sys.executable,'-c','import json; print(json.dumps({"conversation_id":"fake-s","status":"SUCCESS","response":""}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        self.assertEqual(json.loads((Path(args.out)/'receipt.json').read_text())['status'],'FAILED')
        self.assertFalse((Path(args.out)/'answer.md').exists())

    def test_packet_hash_binds_validated_bytes(self):
        root,source,args=self.setup_case();original=source.read_bytes()
        real_resolve=runner.resolve_model
        def change_after_read(*a):
            source.write_text('changed after validation')
            return real_resolve(*a)
        cmd=[sys.executable,'-c','import json; print(json.dumps({"conversation_id":"fake-s","status":"SUCCESS","response":"candidate"}))']
        with patch.object(runner,'resolve_model',change_after_read),patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual(receipt['packet_sha256'],runner.digest(original))
        self.assertNotEqual(receipt['packet_sha256'],runner.digest(source.read_bytes()))

    def test_gemini_timeout_tracks_outer_timeout(self):
        root,source,args=self.setup_case();prompt=root/'prompt.md';prompt.write_text('text')
        argv=runner.argv_for('gemini','fake-fixture',prompt,1200)
        self.assertEqual(argv[argv.index('--print-timeout')+1],'1195s')

    def test_claude_receives_exact_prompt_on_stdin(self):
        root,source,args=self.setup_case();args.kind='review';args.to='claude'
        data=example();data['goal']='中文任务与emoji ✅';source.write_text(json.dumps(data,ensure_ascii=False))
        cmd=[sys.executable,'-c','import sys,json; text=sys.stdin.read(); print(json.dumps({"type":"result","subtype":"success","session_id":"fake-s","result":text}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        out=Path(args.out);prompt=(out/'prompt.md').read_bytes()
        self.assertEqual((out/'answer.md').read_bytes(),prompt)
        self.assertEqual(json.loads((out/'receipt.json').read_text())['prompt_sha256'],runner.digest(prompt))

    def test_interrupt_during_launch_receipt_stops_child(self):
        root,source,args=self.setup_case()
        real_save=runner.save
        pid=[]
        def interrupted_save(path,value):
            if Path(path).name=='launch.json':
                pid.append(value['pid']);raise KeyboardInterrupt()
            return real_save(path,value)
        cmd=[sys.executable,'-c','import time; time.sleep(60)']
        with patch.object(runner,'argv_for',return_value=cmd),patch.object(runner,'save',interrupted_save),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual(receipt['status'],'CANCELLED_OR_TIMEOUT')
        self.assertEqual(receipt['owned_process_state'],'EXITED')
        with self.assertRaises(ProcessLookupError):os.kill(pid[0],0)

    def test_unconfirmed_cleanup_never_claims_stopped(self):
        class Stubborn:
            pid=123456789
            def poll(self):return None
            def wait(self,timeout):raise subprocess.TimeoutExpired('fixture',timeout)
        class LeaderGone(Stubborn):
            def poll(self):return 0
        for proc in (Stubborn(),LeaderGone()):
            with self.subTest(proc=type(proc).__name__):
                with patch.object(runner.os,'killpg') as kill,patch.object(runner,'STOP_WAIT',.1,create=True):
                    self.assertEqual(runner.stop_owned(proc),'UNCONFIRMED')
                sent=[x.args[1] for x in kill.call_args_list if x.args[1]]
                self.assertEqual(sent,[signal.SIGTERM,signal.SIGKILL])

    def test_target_override_and_caller_label_are_receipted(self):
        root,source,args=self.setup_case()
        args.to='claude';args.role='FAST';args.caller='grok'
        cmd=[sys.executable,'-c','import json; print(json.dumps({"type":"result","session_id":"s","result":"answer"}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual((receipt['caller_label'],receipt['selectedprovider'],receipt['mode']),('grok','claude','text'))

    def test_files_reject_scope_outside_workspace_before_resolution(self):
        root,source,args=self.setup_case();workspace=root/'workspace';workspace.mkdir()
        args.mode='files';args.workspace=str(workspace);args.to='codex'
        with patch.object(runner,'resolve_model') as resolve:
            with self.assertRaisesRegex(ValueError,'outside workspace'): runner.run(args)
        resolve.assert_not_called();self.assertFalse(Path(args.out).exists())

    def test_files_rejects_out_overlap_before_resolution(self):
        root,source,args=self.setup_case();workspace=root/'workspace';workspace.mkdir()
        data=example();data['read_scope']=[str(workspace/'input.json')];data['write_scope']=[str(workspace/'candidate.json')]
        source.write_text(json.dumps(data));args.mode='files';args.workspace=str(workspace);args.to='codex';args.out=str(workspace/'attempt')
        with self.assertRaisesRegex(ValueError,'disjoint'): runner.run(args)
        self.assertFalse(Path(args.out).exists())

    def test_unsupported_files_target_fails_before_model_start(self):
        root,source,args=self.setup_case();workspace=root/'workspace';workspace.mkdir()
        data=example();data['read_scope']=[str(workspace/'input.json')];data['write_scope']=[str(workspace/'candidate.json')]
        source.write_text(json.dumps(data));args.mode='files';args.workspace=str(workspace);args.to='gemini'
        with patch.object(runner,'resolve_model') as resolve:
            with self.assertRaisesRegex(ValueError,'native front end'): runner.run(args)
        resolve.assert_not_called();self.assertFalse(Path(args.out).exists())

    def test_resume_receipt_requires_exact_provider_and_model_binding(self):
        root,source,args=self.setup_case();prior=root/'prior.json';args.resume_from=str(prior)
        prior.write_text(json.dumps({'status':'RECEIVED','selectedprovider':'claude','mode':'text',
                                     'role_resolution':{'model':'fixture'},'session_id':'valid_1'}))
        with self.assertRaisesRegex(ValueError,'selected provider'): runner.run(args)
        self.assertFalse(Path(args.out).exists())
        args.out=str(root/'attempt-model');prior.write_text(json.dumps({'status':'RECEIVED','selectedprovider':'gemini','mode':'text',
                                     'role_resolution':{'model':'other'},'session_id':'valid_1'}))
        with self.assertRaisesRegex(ValueError,'same model'): runner.run(args)
        self.assertFalse(Path(args.out).exists())

    def test_codex_and_resume_argv_are_fixed(self):
        root,source,args=self.setup_case();prompt=root/'prompt.md';prompt.write_text('text')
        self.assertEqual(runner.argv_for('codex','model',prompt),
                         ['codex','exec','--model','model','--sandbox','read-only','--json','--skip-git-repo-check','-'])
        self.assertEqual(runner.argv_for('codex','model',prompt,mode='files',resume_session='s'),
                         ['codex','exec','-c','sandbox_mode="workspace-write"','resume','s','--model','model','--json','--skip-git-repo-check','-'])
        self.assertIn('--resume',runner.argv_for('claude','model',prompt,resume_session='s'))
        self.assertIn('--conversation',runner.argv_for('gemini','model',prompt,resume_session='s'))
        self.assertIn('--resume',runner.argv_for('grok','model',prompt,resume_session='s'))

    def test_resume_returned_identity_must_match(self):
        root,source,args=self.setup_case();prior=root/'prior.json';args.resume_from=str(prior)
        prior.write_text(json.dumps({'status':'RECEIVED','selectedprovider':'gemini','mode':'text',
            'role_resolution':{'model':'fake-fixture'},'session_id':'original-session'}))
        cmd=[sys.executable,'-c','import json; print(json.dumps({"conversation_id":"different-session","status":"SUCCESS","response":"answer"}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual(receipt['status'],'FAILED')
        self.assertIn('different session',receipt['error'])
        self.assertFalse((Path(args.out)/'answer.md').exists())

    def test_grok_is_called_directly_with_the_model(self):
        root,source,args=self.setup_case()
        argv=runner.argv_for('grok','some-model',source)
        self.assertEqual(argv[:5],['grok','--model','some-model','--prompt-file',str(source)])
        self.assertNotIn('--model',runner.argv_for('grok','inherit',source))

    def test_inherit_passes_no_model_flag(self):
        root,source,args=self.setup_case()
        for seat in runner.TARGETS:
            with self.subTest(seat=seat):
                self.assertNotIn('--model',runner.argv_for(seat,'inherit',source))
                self.assertIn('--model',runner.argv_for(seat,'some-model',source))

    def test_effort_reaches_every_client_that_supports_it(self):
        root,source,args=self.setup_case()
        self.assertIn('model_reasoning_effort="high"',runner.argv_for('codex','inherit',source,effort='high'))
        for seat in ('claude','gemini'):
            argv=runner.argv_for(seat,'inherit',source,effort='high')
            self.assertEqual(argv[argv.index('--effort')+1],'high')
        args.to='grok';args.effort='high'
        with self.assertRaisesRegex(ValueError,'unsupported effort'):runner.run(args)

    def test_real_command_line_with_a_fake_client_on_path(self):
        root,source,args=self.setup_case(model='inherit')
        env=self._fake_client('printf "%s\\n" "$@" > "$FLAGS/arguments"\ncat >/dev/null\n'
                              'echo \'{"type":"result","session_id":"s","result":"hi"}\'')
        done=subprocess.run([sys.executable,str(runner.HERE/'run.py'),'run','simple',str(source),'--to','claude','--out',args.out],
                            env=env,capture_output=True,text=True)
        self.assertEqual(done.returncode,0,done.stderr)
        self.assertEqual((Path(args.out)/'answer.md').read_text(),'hi')
        self.assertEqual((root/'arguments').read_text().splitlines(),
                         ['--print','--restricted','--tools','','--disable-slash-commands','--strict-mcp-config',
                          '--mcp-config','{"mcpServers":{}}','--permission-prompts','none','--output-format','json'])
        self.assertEqual(json.loads((Path(args.out)/'receipt.json').read_text())['caller_label'],'other')

    def test_prepare_prints_exactly_what_run_sends(self):
        root,source,args=self.setup_case(model='inherit')
        env=self._fake_client('cat >/dev/null\necho \'{"type":"result","session_id":"s","result":"hi"}\'')
        self.assertEqual(self._start(source,args.out,env).wait(timeout=20),0)
        shown=subprocess.run([sys.executable,str(runner.HERE/'run.py'),'prepare',str(source)],capture_output=True)
        self.assertEqual(shown.stdout,(Path(args.out)/'prompt.md').read_bytes())

    def test_receipt_hashes_match_the_saved_files(self):
        root,source,args=self.setup_case()
        cmd=[sys.executable,'-c','import sys; sys.stdout.buffer.write(b\'{"conversation_id":"s",\\r\\n"status":"SUCCESS","response":"a"}\\r\\n\')']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        out=Path(args.out);receipt=json.loads((out/'receipt.json').read_text())
        for name,key in [('packet.json','packet_sha256'),('prompt.md','prompt_sha256'),
                         ('stdout.json','raw_sha256'),('answer.md','answer_sha256')]:
            with self.subTest(name):self.assertEqual(runner.digest((out/name).read_bytes()),receipt[key])

    def test_slot_is_reserved_before_the_client_starts(self):
        root,source,args=self.setup_case();self._fake_running_sibling(root,'running-1')
        seen=[]
        def while_starting(*_a,**_k):
            seen.append(runner.running_attempts(root/'another'))
            return [sys.executable,'-c','pass']
        with patch.object(runner,'argv_for',while_starting),contextlib.redirect_stdout(io.StringIO()):
            runner.run(args)
        self.assertEqual(seen,[2])

    def test_start_waits_for_the_lock_of_its_task_folder(self):
        root,source,args=self.setup_case(model='inherit')
        env=self._fake_client('cat >/dev/null\necho \'{"type":"result","session_id":"s","result":"hi"}\'')
        with (root/'.peer.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            job=self._start(source,args.out,env)
            time.sleep(.5)
            self.assertFalse(Path(args.out).exists())
        self.assertEqual(job.wait(timeout=20),0)

    @contextlib.contextmanager
    def _lock_held(self,seconds,then=lambda:None):
        """Hold the task lock for some seconds. Call then shortly after run() starts to wait for it."""
        real_flock=fcntl.flock;timers=[]
        with (self.root/'.peer.lock').open('w') as lock:
            real_flock(lock,fcntl.LOCK_EX)
            def flock(*a):
                if not timers:
                    timers.extend([threading.Timer(.2,then),threading.Timer(seconds,real_flock,(lock,fcntl.LOCK_UN))])
                    for timer in timers:timer.start()
                return real_flock(*a)
            with patch.object(runner.fcntl,'flock',flock):
                try:yield
                finally:
                    for timer in timers:timer.cancel()
                    for timer in timers:timer.join()

    def test_waiting_for_the_lock_ends_at_the_timeout_or_a_signal(self):
        root,source,args=self.setup_case()
        for name,number,seconds in (('timeout',None,1),('cancelled',signal.SIGTERM,60),('cancelled',signal.SIGINT,60)):
            with self.subTest(name,signal=number):
                args.timeout=seconds;args.out=str(root/('attempt-%s'%number))
                then=(lambda:os.kill(os.getpid(),number)) if number else (lambda:None)
                with self._lock_held(3,then),patch.object(runner,'argv_for',return_value=['true']),contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(ValueError,name+' while waiting.*no client was started'):runner.run(args)
                self.assertFalse(Path(args.out).exists())

    def test_waiting_for_the_lock_uses_up_the_timeout(self):
        root,source,args=self.setup_case();args.timeout=2
        began=time.monotonic()
        with self._lock_held(1.2),patch.object(runner,'argv_for',return_value=['sleep','20']) as argv,contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        self.assertLess(time.monotonic()-began,2.9)
        self.assertEqual(argv.call_args.args[3],1)  # whole seconds left, rounded up
        self.assertEqual(json.loads((Path(args.out)/'receipt.json').read_text())['status'],'CANCELLED_OR_TIMEOUT')

    def test_unconfirmed_cleanup_after_normal_exit_calls_stop_once(self):
        root,source,args=self.setup_case()
        with patch.object(runner,'argv_for',return_value=['true']), \
             patch.object(runner,'stop_owned',return_value='UNCONFIRMED') as stop_mock, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),1)
        self.assertEqual(stop_mock.call_count,1)
        self.assertEqual(json.loads((Path(args.out)/'receipt.json').read_text())['status'],'STOP_UNCONFIRMED')

    def test_simultaneous_starts_respect_the_limit(self):
        root,source,args=self.setup_case(model='inherit')
        env=self._fake_client('cat >/dev/null\ntouch "$FLAGS/started-$$"\n'
                              'while ! test -f "$FLAGS/release"; do sleep 0.05; done\n'
                              'echo \'{"type":"result","session_id":"s","result":"hi"}\'')
        task=root/'task';task.mkdir()
        jobs=[self._start(source,task/('attempt-%d'%i),env) for i in range(8)]
        started=lambda:len(list(root.glob('started-*')))
        try:
            self._until(lambda:started()+sum(x.poll() is not None for x in jobs)==8)
            running=started()
        finally:
            (root/'release').touch()
            codes=[x.wait(timeout=20) for x in jobs]
        self.assertEqual(running,2)
        self.assertEqual(sorted(codes),[0]*2+[1]*6)

    def test_signal_to_the_wrapper_stops_the_group_and_leaves_a_receipt(self):
        root,source,args=self.setup_case(model='inherit')
        env=self._fake_client('sleep 20 &\necho $! > "$FLAGS/helper"\necho $$ > "$FLAGS/client"\nwait')
        for number in (signal.SIGTERM,signal.SIGINT):
            with self.subTest(signal=number):
                out=root/('attempt-%d'%number)
                job=self._start(source,out,env)
                self._until(lambda:(out/'launch.json').is_file() and (root/'client').is_file())
                pids=[int((root/name).read_text()) for name in ('client','helper')]
                self.addCleanup(self._kill_group,pids[0])
                job.send_signal(number)
                self.assertEqual(job.wait(timeout=20),1)
                receipt=json.loads((out/'receipt.json').read_text())
                self.assertEqual(receipt['status'],'CANCELLED_OR_TIMEOUT')
                self.assertEqual(receipt['owned_process_state'],'EXITED')
                for pid in pids:
                    with self.assertRaises(ProcessLookupError):os.kill(pid,0)
                (root/'client').unlink()

    def test_signal_around_the_start_is_not_lost(self):
        root,source,args=self.setup_case()
        real_popen=subprocess.Popen;started=[]
        def interrupted_popen(*a,**k):
            started.append(real_popen(*a,**k))
            self.addCleanup(self._kill_group,started[0].pid)
            os.kill(os.getpid(),signal.SIGINT)
            return started[0]
        def interrupted_argv(*_a,**_k):
            os.kill(os.getpid(),signal.SIGINT)
            return ['sleep','20']
        for name,where,patches in [
                ('before','',patch.object(runner,'argv_for',interrupted_argv)),
                ('during','EXITED',patch.object(runner.subprocess,'Popen',interrupted_popen))]:
            with self.subTest(name):
                args.out=str(root/name)
                with patch.object(runner,'argv_for',return_value=['sleep','20']),patches,contextlib.redirect_stdout(io.StringIO()):
                    try:self.assertEqual(runner.run(args),1)
                    except KeyboardInterrupt:self.fail('the signal escaped')
                receipt=json.loads((root/name/'receipt.json').read_text())
                self.assertEqual(receipt['status'],'CANCELLED_OR_TIMEOUT')
                self.assertEqual(receipt.get('owned_process_state',''),where)
                self.assertEqual(len(started),1 if where else 0)

    def test_helper_left_by_a_successful_client_is_stopped(self):
        root,source,args=self.setup_case()
        cmd=['sh','-c','sleep 20 & echo $! > "$1/helper"; echo \'{"conversation_id":"s","status":"SUCCESS","response":"a"}\'','x',str(root)]
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        self.addCleanup(self._kill_group,json.loads((Path(args.out)/'launch.json').read_text())['pid'])
        with self.assertRaises(ProcessLookupError):os.kill(int((root/'helper').read_text()),0)

    def test_models_file_lookup_order(self):
        root,source,args=self.setup_case()
        with patch.object(runner,'HERE',root/'empty'),patch.dict(os.environ):
            os.environ.pop('PEER_MODELS',None)
            self.assertEqual(runner.models_path().name,'models.example.json')
            runner.HERE.mkdir();(runner.HERE/'models.json').write_text('{}')
            self.assertEqual(runner.models_path(),runner.HERE/'models.json')
            os.environ['PEER_MODELS']='/from/env.json'
            self.assertEqual(runner.models_path(),Path('/from/env.json'))
            self.assertEqual(runner.models_path('/from/flag.json'),Path('/from/flag.json'))

    def test_model_roles_literals_and_bad_files(self):
        models=self.root/'m.json';models.write_text('{"claude":{"FAST":"small-model"}}')
        pick=lambda seat,role:runner.resolve_model(seat,role,str(models))['model']
        self.assertEqual(pick('claude','FAST'),'small-model')
        self.assertEqual(pick('claude','exact-model-id'),'exact-model-id')
        for seat,role in [('claude','REASONING'),('grok','FAST')]:
            with self.assertRaisesRegex(ValueError,'no '+role+' entry'):pick(seat,role)
        for bad in ['not json','[]','{"claude":[]}','{"claude":{"FAST":""}}']:
            with self.subTest(bad=bad):
                models.write_text(bad)
                with self.assertRaises(ValueError):pick('claude','FAST')

    def test_shipped_example_covers_every_target(self):
        shipped=runner.HERE/'models.example.json'
        for seat in runner.TARGETS:
            for role in runner.DEFAULT_ROLES:
                self.assertEqual(runner.resolve_model(seat,role,str(shipped))['model'],'inherit')

    def test_late_interrupt_is_never_not_started(self):
        root,source,args=self.setup_case()
        cmd=[sys.executable,'-c','print("native output already produced")']
        with patch.object(runner,'argv_for',return_value=cmd),patch.object(runner,'accept',side_effect=KeyboardInterrupt),contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):runner.run(args)
        receipt=json.loads((Path(args.out)/'receipt.json').read_text())
        self.assertEqual(receipt['status'],'FAILED')
        self.assertEqual(receipt['owned_process_state'],'EXITED')
        self.assertEqual(receipt['exit_code'],0)
        self.assertTrue((Path(args.out)/'stdout.json').exists())

    def test_files_launch_uses_workspace_and_candidate_prompt(self):
        root,source,args=self.setup_case();workspace=root/'workspace';workspace.mkdir()
        data=example();data['read_scope']=[];data['write_scope']=[str(workspace/'candidate.txt')]
        source.write_text(json.dumps(data));args.to='claude';args.mode='files';args.workspace=str(workspace)
        cmd=[sys.executable,'-c','import pathlib,sys,json; p=sys.stdin.read(); pathlib.Path("candidate.txt").write_text(p); print(json.dumps({"type":"result","session_id":"files-s","result":str(pathlib.Path.cwd())}))']
        with patch.object(runner,'argv_for',return_value=cmd),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(args),0)
        self.assertEqual((Path(args.out)/'answer.md').read_text(),str(workspace))
        self.assertIn('Use Read, Write and Edit only',(workspace/'candidate.txt').read_text())
        self.assertFalse((Path(args.out)/'candidate.txt').exists())
        argv=runner.argv_for('claude','fixture',source,mode='files')
        self.assertIn('--restricted',argv)
        self.assertEqual(argv[argv.index('--tools')+1],'Read,Write,Edit')
        self.assertEqual(argv[argv.index('--allowedTools')+1],'Read,Write,Edit')
        self.assertNotIn('Bash',argv)

    def test_files_empty_scope_and_workspace_scope_are_rejected(self):
        root,source,args=self.setup_case();workspace=root/'workspace';workspace.mkdir()
        args.mode='files';args.workspace=str(workspace);args.to='codex'
        data=example();data['read_scope']=[];data['write_scope']=[]
        for scope,expected in [([], 'nonempty'),([str(workspace)],'workspace itself')]:
            data['write_scope']=scope;source.write_text(json.dumps(data))
            with patch.object(runner,'resolve_model') as resolve:
                with self.assertRaisesRegex(ValueError,expected):runner.run(args)
            resolve.assert_not_called()

    def test_files_resume_cannot_change_workspace(self):
        root,source,args=self.setup_case();workspace=root/'workspace';workspace.mkdir()
        data=example();data['read_scope']=[];data['write_scope']=[str(workspace/'candidate')]
        source.write_text(json.dumps(data));args.to='claude';args.mode='files';args.workspace=str(workspace)
        prior=root/'prior.json';args.resume_from=str(prior)
        prior.write_text(json.dumps({'status':'RECEIVED','selectedprovider':'claude','mode':'files',
            'role_resolution':{'model':'fixture'},'session_id':'original','workspace':str(root/'other-workspace')}))
        with patch.object(runner.subprocess,'Popen') as launch:
            with self.assertRaisesRegex(ValueError,'workspace does not match'):runner.run(args)
        launch.assert_not_called()


if __name__=='__main__':unittest.main()
