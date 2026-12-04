"""GCE Next process boundary; legacy internal flag names are implementation-only.

Public configuration uses GCE_NEXT_*. Inherited GCE_* flags and provider secrets
are not authority for this installation. There is no old .env loading.
"""
from __future__ import annotations
import os
from pathlib import Path

APP_ID = 'global-career-engine-next'
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
OLD_SOURCE_ROOT = REPOSITORY_ROOT.parent / 'global-career-engine'

def validate_path(value: str | Path) -> Path:
    path = Path(value).expanduser().resolve()
    old_data = Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData/Local'))) / 'global-career-engine'
    for denied in (OLD_SOURCE_ROOT.resolve(), old_data.resolve()):
        if path == denied or denied in path.parents:
            raise ValueError('GCE Next refuses an old operational/source root')
    return path

def runtime_root() -> Path:
    base = Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData/Local')))
    root = validate_path(os.environ.get('GCE_NEXT_RUNTIME_ROOT', str(base/APP_ID)))
    if 'onedrive' in str(root).lower():
        raise ValueError('Runtime state must be outside OneDrive')
    return root

def initialize_runtime() -> None:
    """Explicit startup I/O, kept separate from import-time path resolution."""
    import tempfile
    root=runtime_root()
    for name in ('db','data','config','sessions','logs','tmp','output','backups','browser-profiles'):
        (root/name).mkdir(parents=True,exist_ok=True)
    os.environ['TEMP']=os.environ['TMP']=str(root/'tmp')
    tempfile.tempdir=str(root/'tmp')

def configure_environment() -> None:
    # Called once before any src submodule imports; no filesystem writes.
    settings = {k[len('GCE_NEXT_'):]: v for k,v in os.environ.items() if k.startswith('GCE_NEXT_')}
    for key in list(os.environ):
        if key.startswith('GCE_') and not key.startswith('GCE_NEXT_'):
            del os.environ[key]
    for key in ('OPENAI_API_KEY','ANTHROPIC_API_KEY','DEEPSEEK_API_KEY','TELEGRAM_BOT_TOKEN',
                'BRAVE_API_KEY','SERPAPI_API_KEY','TYPESAFE_API_KEY'):
        os.environ.pop(key, None)
    for key,value in settings.items():
        if key.endswith(('_PATH','_DIR','_ROOT','_FILE')) and value:
            validate_path(value)
        os.environ['GCE_'+key] = value
    root = runtime_root()
    defaults = {'DB_DIR':str(root/'db'), 'APPLY_SESSION_DIR':str(root/'sessions'),
                'LLM_LOG_DIR':str(root/'logs/llm'), 'SKIP_DOTENV':'1'}
    for key,value in defaults.items(): os.environ.setdefault('GCE_'+key,value)
    # Playwright binaries are installed separately for Next; never old profiles.
    binaries = settings.get('BROWSER_BINARIES_ROOT') or str(root/'browser-binaries')
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(validate_path(binaries))
