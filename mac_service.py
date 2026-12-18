"""Run or install this repository as a per-user macOS launch agent."""
import os
import plistlib
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
ROLE = 'ledger'
LABEL = 'com.gymmmm.' + ROLE
DATA = Path.home() / 'Library' / 'Application Support' / LABEL
CONFIG = DATA / 'bot.env'
ENTRY = ROOT / 'main.py'
TOKEN = 'BOT_TOKEN'


def plist():
    return dict(Label=LABEL, ProgramArguments=[sys.executable, str(ROOT/'mac_service.py')],
                WorkingDirectory=str(ROOT), RunAtLoad=True, KeepAlive=True,
                ThrottleInterval=30, StandardErrorPath=str(DATA/'error.log'),
                StandardOutPath=str(DATA/'service.log'))


def run():
    os.umask(0o077)
    DATA.mkdir(mode=0o700,parents=True,exist_ok=True)
    if not CONFIG.is_file() or CONFIG.stat().st_mode & 0o077:
        raise SystemExit(f'Missing or insecure service configuration: {CONFIG} (0600)')
    env = {k:os.environ[k] for k in ('HOME','PATH','LANG','TMPDIR') if k in os.environ}
    for line in CONFIG.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#'):
            k,v=line.split('=',1)
            if k.strip() in (TOKEN,'SUPER_ADMIN_ID','TRONGRID_API_KEY','TIMEZONE','ACCOUNTING_TIMEZONE'):
                env[k.strip()]=v.strip()
    if not env.get(TOKEN):
        raise SystemExit('Missing '+TOKEN)
    if ROLE=='flow':
        env['ACCOUNTING_DATA_DIR']=str(DATA)
    else:
        env['DATABASE_URL']='sqlite+aiosqlite:///'+str(DATA/'accounting_bot.db')
        env.setdefault('TIMEZONE','Asia/Phnom_Penh')
        env['PYTHON_DOTENV_DISABLED']='1'
        env['GYM_LEDGER_LOCAL']='1'
    if sys.argv[1:]==['--install']:
        if sys.platform!='darwin':
            raise SystemExit('macOS only')
        agent=Path.home()/'Library'/'LaunchAgents'/(LABEL+'.plist')
        agent.parent.mkdir(parents=True,exist_ok=True)
        agent.write_bytes(plistlib.dumps(plist()))
        domain=f'gui/{os.getuid()}'
        subprocess.run(['launchctl','bootout',domain+'/'+LABEL],check=False)
        subprocess.run(['launchctl','bootstrap',domain,str(agent)],check=True)
        return
    os.chdir(ROOT)
    os.execve(sys.executable,[sys.executable,'-u',str(ENTRY)],env)


if __name__=='__main__':
    run()
