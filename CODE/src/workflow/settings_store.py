"""Atomic JSON settings mutations, shared by Discovery accounting/preferences.

The stable sidecar lock fences threads and processes; replacement never exposes
half-written JSON. Unknown keys survive. Corrupt settings fail without overwrite.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading
import time

class SettingsConflict(ValueError):
    """A revision-bound settings edit is stale."""


_locks={}
_guard=threading.Lock()


@contextmanager
def locked(path):
    path=Path(path).resolve();path.parent.mkdir(parents=True,exist_ok=True)
    with _guard:mutex=_locks.setdefault(str(path),threading.RLock())
    with mutex:
        with path.with_name(path.name+'.lock').open('a+b') as handle:
            handle.seek(0,2)
            if handle.tell()==0:handle.write(b'0');handle.flush()
            deadline=time.monotonic()+15
            while True:
                try:
                    handle.seek(0)
                    if os.name=='nt':
                        import msvcrt
                        msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic()>=deadline:raise TimeoutError('Settings are busy; retry the saved operation')
                    time.sleep(.025)
            try:yield
            finally:
                handle.seek(0)
                if os.name=='nt':msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
                else:fcntl.flock(handle.fileno(),fcntl.LOCK_UN)


def update(path, mutate, *, skip_unchanged=False):
    path=Path(path)
    with locked(path):
        existing=json.loads(path.read_text(encoding='utf8') or '{}') if path.exists() else {}
        if not isinstance(existing,dict):raise ValueError('Settings must be a JSON object; no file was changed')
        before=json.dumps(existing,ensure_ascii=False,sort_keys=True) if skip_unchanged else None
        result=mutate(existing)
        if skip_unchanged and json.dumps(existing,ensure_ascii=False,sort_keys=True)==before:
            return existing if result is None else result
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf8',dir=path.parent,prefix=path.name+'.',suffix='.tmp',delete=False) as handle:
                temporary=Path(handle.name)
                json.dump(existing,handle,ensure_ascii=False,sort_keys=True,indent=2)
                handle.flush();os.fsync(handle.fileno())
            # Windows readers/sync scanners can briefly deny replacement even
            # while our cooperative writers hold the sidecar lock. Retry the
            # same bytes under that lock; never reapply the mutation or truncate.
            deadline=time.monotonic()+3
            while True:
                try:
                    os.replace(temporary,path)
                    break
                except PermissionError:
                    if time.monotonic()>=deadline:raise
                    time.sleep(.025)
        finally:
            if temporary is not None and temporary.exists():temporary.unlink()
        return existing if result is None else result
