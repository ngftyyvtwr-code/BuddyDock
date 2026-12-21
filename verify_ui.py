"""Exercise demo-mode GUI callbacks against a private state file."""
import json, os, tempfile, time, traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

def verify(td):
    from ui.app import BuddyDockApp
    from core.store import format_logs
    state = Path(td)/"state.json"
    app = BuddyDockApp(demo=True,state_path=state,demo_delay=0.01)
    root = app.root
    errors = []
    root.report_callback_exception = lambda *args: errors.append(''.join(traceback.format_exception(*args)))
    root.geometry("1344x884+10000+10000")
    root.deiconify()
    root.update()
    def wait():
        deadline = time.monotonic()+15
        while app._active_jobs or app.engine.revision_id()!=app._last_revision:
            root.update()
            assert time.monotonic()<deadline, "UI job timeout"
            time.sleep(.015)
        root.update()
        assert not errors, errors
    try:
        node = app._canvas_nodes()[0]
        nid,sid = node['id'], node['slot_id']
        other = app._canvas_nodes()[1]['slot_id']
        card = app._slot_cards[other][1]
        primary = app._slot_cards[sid][1]
        for status in ['starting','running','stopping','ready']:
            with app.engine.lock:
                app.engine.store.data['slots'][0]['status']=status
                app.engine._persist_locked()
            app._force_state_refresh()
            root.update()
            assert app._slot_cards[sid][1] is primary
            assert primary.primary_button.cget('text')==app._primary_action(app._slot(sid))[0]
            assert (primary.remove_button.cget('state')=='disabled')==(status in ('starting','stopping'))
            assert bool(primary.desktop_button and primary.desktop_button.winfo_manager())==(status=='running')
        print('OK status transitions without rebuilding dashboard card')
        app._switch_view("canvas")
        app._select_canvas_node(nid)
        root.update()
        for size in ['1120x740','1344x884']:
            root.geometry(size+'+10000+10000')
            root.update()
            btn = app._canvas_bridge_btn
            assert btn.winfo_ismapped() and btn.winfo_width()>=110, (size,btn.winfo_geometry())
            print('OK', size, 'HTTP button visible',btn.winfo_geometry())
        app._refresh_environment()
        wait()
        assert 'l2' in app._env_rows and nid in app._side_rows
        for status,caption in [('running','停止'),('ready','启动')]:
            app._side_primary_action()
            wait()
            assert app._slot(sid)['status']==status, app._slot(sid)['status']
            assert app._side_detail_primary_btn.cget('text')==caption
        print('OK environment refresh, launch, stop, live canvas status')
        app._toggle_canvas_control(nid,True)
        assert app._canvas_node(nid)['ai_control']
        app._disable_all_canvas_control()
        assert not app._canvas_node(nid)['ai_control']
        print('OK demo toggle and emergency stop')
        line = app._canvas_hit_nodes[0]
        x,y = int(line[1]+80),int(line[2]+42)
        app._on_canvas_click(SimpleNamespace(x=x,y=y))
        old_x = app._canvas_node(nid)['x']
        ev = SimpleNamespace(x=x+30,y=y+20)
        app._on_canvas_drag(ev)
        root.update_idletasks()
        assert app._canvas_node(nid)['x']==old_x
        app.engine.set_plan_objective('balanced')
        app._force_state_refresh()
        app._on_canvas_drag(SimpleNamespace(x=x+40,y=y+22))
        app._on_canvas_release(ev)
        moved=app._canvas_node(nid)['x']
        assert moved!=old_x and moved==json.loads(state.read_text('utf8'))['canvas']['nodes'][0]['x']
        print('OK drag across revisions, immediate release, persisted coordinates')
        app._remove_canvas_node(nid)
        wait()
        assert app._canvas_node(nid) is None and app._slot(sid)
        app._switch_view('dashboard')
        assert app._slot_cards[other][1] is card
        with patch.object(app, '_ensure_bridge_for_canvas',return_value=True):
            app._add_slot_to_canvas(sid)
            app._add_slot_to_canvas(sid)
            wait()
        assert app.active_view=='canvas' and len(app._canvas_nodes())==2
        print('OK remove, re-add, deduplication, unaffected card reused')
        app._switch_view('settings')
        for mode,label in [('all','全部隐藏（含未加入画布）'),('canvas','只隐藏画布内应用'),('off','关闭')]:
            app._set_hidden_mode(mode)
            assert app.engine.hidden_mode()==mode
            assert app._hidden_var.get()==label
            assert label in app._hidden_hint.cget('text')
        app._switch_view('canvas')
        root.update()
        assert app._side_connect_btn.cget('text').startswith('＋ 选择应用')
        print('OK hidden-desktop mode options and choose-app entry')
        # 画布选择应用弹窗：默认在「已安装的应用」页（未运行也能选），并可切换到「运行中的窗口」
        import customtkinter as ctk
        fake_apps=[{"name":"FakeNote","exe":r"C:\Fake\FakeNote.exe","workdir":r"C:\Fake","args":[]},
                   {"name":"FakeCalc","exe":r"C:\Fake\FakeCalc.exe","workdir":r"C:\Fake","args":[]}]
        def walk(w):
            yield w
            for c in w.winfo_children():
                yield from walk(c)
        with patch.object(app.engine,'installed_apps',return_value=fake_apps):
            app._choose_app()
            dialog=None
            for w in root.winfo_children():
                if isinstance(w,ctk.CTkToplevel) and w.title()=="选择应用加入画布":
                    dialog=w
            assert dialog is not None,'选择应用弹窗未创建'
            deadline=time.monotonic()+10
            widgets=[]; seg=None; texts=[]; vals=[]
            while time.monotonic()<deadline:
                root.update()
                widgets=list(walk(dialog))
                seg=next((x for x in widgets if isinstance(x,ctk.CTkSegmentedButton)),None)
                assert seg is not None,'缺少分区切换控件'
                vals=list(seg.cget('values'))
                texts=[]
                for x in widgets:
                    if isinstance(x,(ctk.CTkButton,ctk.CTkLabel)):
                        try: texts.append(str(x.cget('text')))
                        except Exception: pass
                if any('FakeNote' in t for t in texts) and any('FakeCalc' in t for t in texts):
                    break
                time.sleep(.05)
            assert any(v.startswith('已安装的应用（') for v in vals),vals
            assert any(v.startswith('运行中的窗口（') for v in vals),vals
            assert any('FakeNote' in t for t in texts) and any('FakeCalc' in t for t in texts),texts[:12]
            seg._command(vals[1])
            root.update()
            texts=[]
            for x in walk(dialog):
                if isinstance(x,(ctk.CTkButton,ctk.CTkLabel)):
                    try: texts.append(str(x.cget('text')))
                    except Exception: pass
            assert any(t.startswith('运行中的窗口（') for t in texts),texts[:8]
            dialog.destroy(); root.update()
        print('OK choose-app dialog: installed apps tab first, switch to running windows')
        with app.engine.lock:
            for i in range(410):
                app.engine._log_locked('warn',f'message_{i:03d}')
            app.engine._persist_locked()
        app._force_state_refresh()
        app._switch_view('logs')
        logs=app._logs_box.get('1.0','end')
        assert logs.count('message_')==120 and 'message_409' in logs and 'message_289' not in logs
        assert app._logs_box.cget('state')=='disabled'
        path = Path(td)/'export.txt'
        with patch('ui.app.filedialog.asksaveasfilename',return_value=str(path)):
            app._export_logs()
        assert path.read_text('utf-8-sig')==format_logs(app.state['logs'][::-1])
        assert len(app.state['logs'])==400
        app._switch_view('dashboard')
        assert app._recent_box.get('1.0','end').count('message_')==5
        wait()
        print('OK 120 displayed, 400 exported, five recent, no callback errors')
    finally:
        app._on_close()

with tempfile.TemporaryDirectory() as td:
    os.environ.update(LOCALAPPDATA=td,APPDATA=td,BUDDYDOCK_DEMO="1")
    verify(td)
