"""Regression for review finding: inherited Next DB overrides cannot escape smoke."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
def main():
    base=Path(os.environ['LOCALAPPDATA'])/'global-career-engine-next/tmp'
    with tempfile.TemporaryDirectory(prefix='m0-review-regression-',dir=base) as temporary:
        victim=Path(temporary)/'preexisting-next-state'
        env={**os.environ,'GCE_NEXT_STATE_DB_PATH':str(victim/'state.sqlite'),
             'GCE_NEXT_DB_DIR':str(victim),'GCE_NEXT_CHECKPOINT_DB_PATH':str(victim/'checkpoints.sqlite'),
             'GCE_NEXT_ANALYTICS_DB_PATH':str(victim/'analytics.duckdb')}
        result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/check_isolation.py')],
            cwd=temporary,env=env,capture_output=True,text=True,timeout=150)
        print(result.stdout);print(result.stderr)
        assert result.returncode==0
        assert not victim.exists(),'A synthetic conflicting override was opened or created'
    print('PASS: conflicting inherited Next DB overrides ignored before any state access')

if __name__=='__main__':main()
