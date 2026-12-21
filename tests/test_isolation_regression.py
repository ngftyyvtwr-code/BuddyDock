import tempfile
from pathlib import Path
from unittest import TestCase, mock
from core.engine import Engine
from core.providers.l2 import L2Provider
from core.providers.l3 import VirtualBoxProvider, L3Error

class IsolationTests(TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.source={"root":d.name,"exe":"Lab.exe"}
        self.v=VirtualBoxProvider(work_root=d.name)
        self.slot={'id':'test','l3':{'vm_name':'qa'}}

    def test_wait_for_shutdown(self):
        with mock.patch.object(self.v,'machine_state',side_effect=['running','stopping','poweroff']), mock.patch.object(self.v,'_run',return_value=(0,'','')), mock.patch('core.providers.l3.time.sleep') as sleep:
            self.assertTrue(self.v.stop(self.slot)['ok'])
            sleep.assert_called_once()

    def test_timeout_does_not_claim_shutdown_or_force_poweroff(self):
        with mock.patch.object(self.v,'machine_state',return_value='running'), mock.patch.object(self.v,'_run',return_value=(0,'','')) as run, mock.patch('core.providers.l3.time.monotonic',side_effect=[0,46]):
            with self.assertRaises(L3Error):
                self.v.stop(self.slot)
            run.assert_called_once_with(['controlvm','qa','acpipowerbutton'],timeout=60)

    def test_offline_vm_already_stopped(self):
        with mock.patch.object(self.v,'_run',return_value=(0,'VMState="poweroff"\n','')) as run:
            self.assertTrue(self.v.stop(self.slot)['ok'])
            self.assertEqual(run.call_count,1)

    def test_new_clone_disables_clipboard_and_drag(self):
        with mock.patch.object(self.v,'_run',return_value=(0,'','')) as run:
            self.v.prepare(self.slot,'template')
            args=run.call_args.args[0]
            for name in ['--clipboard-mode','--drag-and-drop']:
                self.assertEqual(args[args.index(name)+1],'disabled')

    def test_new_l2_no_host_grant(self):
        e=Engine(self.root/'state.json',work_root=self.root)
        e.create_slots(self.source,[{'tier':'L2'}])
        s=e.snapshot()['slots'][0]
        with mock.patch("core.providers.l2.run_elevated_powershell") as run:
            p=L2Provider(work_root=self.root)
            p.provision(s,self.source)
            p.launch(s)
            for c in run.call_args_list:
                self.assertEqual(c.args[1]['hostProfile'],'')
                self.assertEqual(c.args[1]['hostFolders'],[])

    def test_restore_status_not_reused_and_save_error_preserves_metadata(self):
        backend=mock.Mock()
        backend.provision.return_value={}
        backend.launch.side_effect=[{'loginRestored':1},{'loginRestoreError':'bad archive'},{}]
        backend.stop.side_effect=[{'loginSaved':1},{'loginSaved':0,'loginError':'locked'}]
        e=Engine(self.root/'state.json',work_root=self.root,l2_provider=backend)
        sid,=e.create_slots(self.source,[{'tier':'L2'}])
        e.prepare_slot(sid)
        self.assertTrue(e.launch_slot(sid)['login']['restored_at'])
        e.stop_slot(sid)
        login=e.launch_slot(sid)['login']
        self.assertNotIn('restored_at',login)
        self.assertEqual(login['last_error'],'bad archive')
        login=e.stop_slot(sid)['login']
        self.assertEqual(login['files'],1)
        self.assertEqual(login['last_error'],'locked')
        self.assertNotIn('restored_at',e.launch_slot(sid)['login'])
