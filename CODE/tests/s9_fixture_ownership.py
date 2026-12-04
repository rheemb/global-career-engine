"""Identity-checked cleanup for S9's synthetic processes, never production."""
from pathlib import Path
import json,sqlite3,time
import psutil


def record_worker(process,runtime):
    owned=psutil.Process(process.pid)
    path=Path(runtime)/'fixture-worker-identities.json'
    records=json.loads(path.read_text(encoding='utf8')) if path.exists() else []
    records.append({'pid':owned.pid,'created':owned.create_time(),'command':owned.cmdline(),'cwd':owned.cwd()})
    path.write_text(json.dumps(records,indent=2),encoding='utf8')


def close_idle_workers(runtime,project):
    runtime=Path(runtime).resolve();project=Path(project).resolve()
    path=runtime/'fixture-worker-identities.json'
    if not path.exists():return []
    closed=[]
    for identity in json.loads(path.read_text(encoding='utf8')):
        try:owned=psutil.Process(identity['pid'])
        except psutil.NoSuchProcess:continue
        if owned.create_time()!=identity['created']:continue  # Reused PID is not ours.
        assert owned.cmdline()==identity['command'] and Path(owned.cwd()).resolve()==project
        assert identity['command'][-1].replace('\\','/').endswith('/tests/s9_worker_process.py')
        assert Path(owned.environ()['GCE_STATE_DB_PATH']).resolve()==runtime/'state.sqlite'
        deadline=time.monotonic()+20
        while True:
            with sqlite3.connect('file:'+(runtime/'state.sqlite').as_posix()+'?mode=ro',uri=True) as conn:
                slots=conn.execute('SELECT COUNT(*) FROM apply_sessions WHERE slot=1').fetchone()[0]
                commands=conn.execute("SELECT COUNT(*) FROM workflow_commands WHERE status IN ('leased','pending')").fetchone()[0]
            children=owned.children(recursive=True)
            # Windows venv python.exe is a launcher: its actual interpreter is
            # a permanent child, not an active browser capability. Accept only
            # that exact script/cwd/runtime child, with no other descendants.
            interpreter_children=[]
            for child in children:
                if (child.name().lower()=='python.exe'
                    and child.ppid()==owned.pid
                    and child.cmdline()[1:]==identity['command'][1:]
                    and Path(child.cwd()).resolve()==project
                    and Path(child.environ().get('GCE_NEXT_STATE_DB_PATH',child.environ().get('GCE_STATE_DB_PATH',''))).resolve()==runtime/'state.sqlite'):
                    interpreter_children.append(child)
            if slots==commands==0 and len(children)==len(interpreter_children):break
            if time.monotonic()>=deadline:raise AssertionError('Fixture cleanup is not quiescent; preserve ownership metadata, never kill an unacknowledged tab')
            time.sleep(.2)
        assert owned.create_time()==identity['created'] and owned.cmdline()==identity['command']
        identified=[(child,child.create_time()) for child in interpreter_children]
        for child,created in identified:
            assert child.create_time()==created and child.cmdline()[1:]==identity['command'][1:]
            child.terminate()
        owned.terminate();owned.wait(timeout=10)
        _,alive=psutil.wait_procs([child for child,_ in identified],timeout=10)
        assert not alive,'owned interpreter children must terminate'
        closed.append(identity['pid'])
    (runtime/'fixture-cleanup.json').write_text(json.dumps({'identity_checked_idle_workers_stopped':closed,'no_unacknowledged_slot_or_command_killed':True}),encoding='utf8')
    return closed
