"""Local process identity evidence; never kill/reuse a recorded PID.

Missing dependencies, inaccessible processes, another machine, incomplete identity
or a surviving owned process leave closure unconfirmed. No portal values persist.
"""
import os
import platform


def capture(process):
    if process is None:return None
    try:
        import psutil
    except ImportError:return None
    try:
        if process.poll() is not None:return None
        owner=psutil.Process(process.pid)
        if owner.ppid()!=os.getpid():return None
        processes=[owner,*owner.children(recursive=True)]
        return {'machine':platform.node(),'processes':[{'pid':p.pid,'created':p.create_time()} for p in processes]}
    except (AttributeError,OSError,ValueError,psutil.Error):
        return None


def closed(evidence):
    if not isinstance(evidence,dict) or evidence.get('machine')!=platform.node():return False
    identities=evidence.get('processes')
    if not isinstance(identities,list) or not identities:return False
    try:
        import psutil
    except ImportError:return False
    try:
        pids=set()
        for identity in identities:
            if type(identity.get('pid')) is not int or not isinstance(identity.get('created'),(float,int)):return False
            pid=identity['pid'];pids.add(pid)
            try:
                current=psutil.Process(pid)
                if current.create_time()==identity['created']:return False
            except psutil.NoSuchProcess:
                pass
        # Conservatively retain the fence for any surviving descendant, including
        # children created after capture. PID reuse can only block, not stop it.
        for process in psutil.process_iter(['pid','ppid']):
            if process.info['ppid'] in pids:return False
        return True
    except (AttributeError,OSError,ValueError,psutil.Error):
        return False
