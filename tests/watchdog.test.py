#!/usr/bin/env python3
"""Runs the real watchdog against a fake SteamCMD, Steam feed and add-on mirror.

main.js hardcodes /repo, /steamcmd and /tmp, so each run gets a copy rewritten onto a temp dir,
as shutdown.test.py does for main.cpp.
"""

import io
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path

WATCHDOG = Path(__file__).parents[1] / 'watchdog'

assert shutil.which('rsync'), 'the watchdog needs rsync for DIFF.txt, as installed in its image'

# Writes a CS2 (730) or CS:GO-shaped build into +force_install_dir. steam.inf is replaced rather than
# written through, as real SteamCMD does, because older builds share its inode.
FAKE_STEAMCMD = r'''#!/bin/bash
while [[ $# -gt 0 ]]; do
	case $1 in +force_install_dir) dir=$2; shift;; +app_update) app=$2; shift;; esac
	shift
done
if [[ $FAKE_STALL ]]; then
	echo "Loading Steam API...OK"
	sleep 29.123 &
	wait
fi
# Real SteamCMD reports success when it cannot create the install dir and installs elsewhere
[[ $FAKE_ELSEWHERE ]] && dir=$HOME/Steam/steamapps/common/app
if [[ $app == 730 ]]; then
	mod=$dir/game/csgo bin=$dir/game/bin/linuxsteamrt64/cs2
else
	mod=$dir/csgo bin=$dir/${FAKE_BINARY:-srcds_linux}
fi
mkdir -p "$mod/maps" "$dir/bin" "$(dirname "$bin")"
printf 'appID=730\nPatchVersion=%s\n' "$FAKE_PATCH" > "$mod/steam.inf.new"
mv "$mod/steam.inf.new" "$mod/steam.inf"
touch "$mod/maps/de_dust2.bsp"
[[ $FAKE_NO_BINARY ]] || touch "$bin"
seq 1 "${FAKE_FILES:-0}" | sed "s#^#$mod/f#" | xargs -r touch
echo "Success! App '$app' fully installed."
exit "${FAKE_EXIT:-0}"
'''

FAKE_FETCH = r'''
const fs = require("fs");
global.fetch = async (url) => {
	url = String(url);
	const name = url.split("/").pop();
	const feed = /appid=(\d+)/.exec(url);
	let res;
	if(feed)
		res = new Response(process.env[`FEED_${feed[1]}`] ?? "{}");
	else if(name === "mmsource-latest-linux")
		res = process.env.MM_META_FAIL ? new Response("<html>502</html>", {status: 502}) : new Response(process.env.MM_LATEST);
	else if(name === "sourcemod-latest-linux")
		res = new Response(process.env.SM_LATEST);
	else {
		console.log("[fake] GET %s", name);
		const body = fs.readFileSync(`${process.env.MIRROR}/${name}`);
		const delay = name.startsWith("sourcemod") ? Number(process.env.SLOW_SM || 0) * 1000 : 0;
		res = new Response(new ReadableStream({async start(c) {
			await new Promise(r => setTimeout(r, delay));
			c.enqueue(body);
			c.close();
		}}));
	}
	Object.defineProperty(res, "url", {value: url});
	return res;
};
process.on("SIGUSR2", () => console.log("[timers] %d", process.getActiveResourcesInfo().filter(r => r === "Timeout").length));
'''

MM1 = 'mmsource-1.12.0-git1-linux.tar.gz'
SM1 = 'sourcemod-1.12.0-git1-linux.tar.gz'
SM2 = 'sourcemod-1.12.0-git2-linux.tar.gz'
FEED_100 = '{"response":{"required_version":100}}'
PATH_RE = re.compile(r'(?<=[\s"\'`])/(repo|steamcmd|tmp)(?=[/"\'`\s])')

failed = []


def check(label, ok):
    print(f'{label}: ' + ('ok' if ok else 'FAILED'))
    if not ok:
        failed.append(label)


def tarball(path, top, files):
    with tarfile.open(path, 'w:gz') as tar:
        for name in files:
            info = tarfile.TarInfo(f'addons/{top}/{name}')
            tar.addfile(info, io.BytesIO(b''))


def build(path, patch, files=0, binary=True):
    """A published-looking build, aged so a fresh publication is the newest."""
    (path / 'csgo' / 'maps').mkdir(parents=True, exist_ok=True)
    (path / 'csgo' / 'steam.inf').write_text(f'appID=4465480\nPatchVersion={patch}\n')
    (path / 'csgo' / 'maps' / 'de_dust2.bsp').touch()
    for i in range(files):
        (path / 'csgo' / f'f{i}').touch()
    if binary:
        (path / 'srcds_linux').touch()
    os.utime(path, (time.time() - 3600,) * 2)
    return path


def file_count(path):
    return sum(len(files) for _, _, files in os.walk(path))


def complete(path, files=0):
    """What a server needs: the binary, steam.inf after cleanup patched it, every file."""
    inf = path / 'csgo' / 'steam.inf'
    return ((path / 'srcds_linux').exists() and inf.exists() and 'appID=4465480' in inf.read_text()
            and file_count(path) >= files + 3)


def leftovers(app_dir):
    return [p.name for p in app_dir.iterdir() if p.name.startswith('.')] if app_dir.exists() else []


def live_pids(cmdline):
    """Running (not zombie) processes whose argv starts with `cmdline`."""
    pids = []
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            argv = proc.joinpath('cmdline').read_bytes().split(b'\0')[:-1]
            state = proc.joinpath('stat').read_text().rsplit(')', 1)[1].split()[0]
        except OSError:
            continue
        if argv[:len(cmdline)] == [a.encode() for a in cmdline] and state != 'Z':
            pids.append(int(proc.name))
    return pids


class Repo:
    """A temp root holding the repository, the fake SteamCMD and the add-on mirror."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp())
        self.repo = self.root / 'repo'
        self.csgo = self.repo / 'csgo'
        for d in ('repo', 'steamcmd/linux64', 'home', 'mirror', 'tmp'):
            (self.root / d).mkdir(parents=True)
        self.steamcmd = self.root / 'steamcmd' / 'steamcmd.sh'
        self.steamcmd.write_text(FAKE_STEAMCMD)
        self.steamcmd.chmod(0o755)
        (self.root / 'steamcmd' / 'linux64' / 'steamclient.so').touch()
        (self.root / 'fakefetch.js').write_text(FAKE_FETCH)
        tarball(self.root / 'mirror' / MM1, 'metamod', ['x.vdf'])
        tarball(self.root / 'mirror' / SM1, 'sourcemod', ['plugins/basebans.smx', 'scripting/x.sp'])
        self.running = []

    def versions(self, app='csgo'):
        d = self.repo / app
        return sorted(p.name for p in d.iterdir() if p.name.startswith('v_')) if d.exists() else []

    def start(self, patch=None, **env):
        return Watchdog(self, patch or {}, env)

    def clean(self):
        for wd in self.running:
            wd.stop()
        shutil.rmtree(self.root, ignore_errors=True)


class Watchdog:
    def __init__(self, repo, patch, env):
        self.repo = repo
        repo.running.append(self)
        app = repo.root / 'watchdog'
        app.mkdir(exist_ok=True)
        for js in WATCHDOG.glob('*.js'):
            src = PATH_RE.sub(lambda m: f'\0ROOT\0/{m[1]}', js.read_text())
            for old, new in patch.items():
                assert old in src or js.name != 'main.js', f'patch target gone from main.js: {old}'
                src = src.replace(old, new)
            assert not PATH_RE.search(src), f'{js.name} still uses a real path'
            (app / js.name).write_text(src.replace('\0ROOT\0', str(repo.root)))

        env = {'PATH': os.environ['PATH'], 'HOME': str(repo.root / 'home'), 'APPS': 'csgo:740',
               'MM_VERSION': '', 'SM_VERSION': '', 'CHECK_INTERVAL': '3600', 'KEEPCOUNT': '3',
               'MIRROR': str(repo.root / 'mirror'), 'MM_LATEST': MM1, 'SM_LATEST': SM1, **env}
        self.lines = []
        self.proc = subprocess.Popen(['node', '-r', repo.root / 'fakefetch.js', app / 'main.js'], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     start_new_session=True)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            self.lines.append(line)

    def log(self):
        return ''.join(self.lines)

    def wait_for(self, pred, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    def after_steamcmd(self):
        """Wait for SteamCMD to report success, then for the watchdog to finish acting on it."""
        self.wait_for(lambda: 'fully installed' in self.log())
        self.settle()

    def settle(self, quiet=0.5, timeout=10):
        """Wait until the log has been quiet for `quiet` seconds."""
        deadline = time.time() + timeout
        seen, since = -1, time.time()
        while time.time() < deadline:
            if len(self.lines) != seen:
                seen, since = len(self.lines), time.time()
            elif time.time() - since >= quiet:
                return
            time.sleep(0.05)

    def exited(self, timeout=5):
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self):
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait()
        # SteamCMD runs detached in its own process group
        wrapper = str(self.repo.steamcmd)
        for pid in live_pids(['/bin/bash', wrapper]) + live_pids(['bash', wrapper]):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass


def run(label, case):
    repo = Repo()
    try:
        case(repo)
    except Exception as ex:
        check(f'{label} ({type(ex).__name__}: {ex})', False)
    finally:
        repo.clean()


# --- Publication

def happy_path(r):
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100')
    wd.wait_for(lambda: complete(r.csgo / 'v_100'))
    wd.settle()
    wd.stop()
    check('download publishes a complete v_100', complete(r.csgo / 'v_100'))
    check('publication leaves no staging dir', leftovers(r.csgo) == [])

    build(r.csgo / 'v_99', 99)
    wd = r.start(FEED_740='{"response":{"required_version":101}}', FAKE_PATCH='101', KEEPCOUNT='2')
    wd.wait_for(lambda: complete(r.csgo / 'v_101') and 'v_99' not in r.versions())
    wd.settle()
    wd.stop()
    check('update publishes v_101 and prunes beyond KEEPCOUNT', r.versions() == ['v_100', 'v_101'])
    check('update writes DIFF.txt', (r.csgo / 'v_101' / 'DIFF.txt').exists())
    check('update leaves the previous build untouched',
          'PatchVersion=100' in (r.csgo / 'v_100' / 'csgo' / 'steam.inf').read_text())
    check('builds share unchanged files as hardlinks',
          (r.csgo / 'v_100' / 'srcds_linux').stat().st_ino == (r.csgo / 'v_101' / 'srcds_linux').stat().st_ino)


def nonzero_exit(r):
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_EXIT='1')
    wd.after_steamcmd()
    wd.stop()
    check('success text with exit 1 publishes nothing', r.versions() == [])


def empty_patch_version(r):
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='')
    wd.after_steamcmd()
    wd.stop()
    check('a build without PatchVersion publishes nothing', r.versions() == [])


def missing_binary(r):
    build(r.csgo / 'v_98', 98)
    build(r.csgo / 'v_99', 99)
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_NO_BINARY='1', KEEPCOUNT='2')
    wd.after_steamcmd()
    wd.stop()
    check('a build without srcds_linux is not published and prunes nothing', r.versions() == ['v_98', 'v_99'])
    check('a rejected build leaves no staging dir', leftovers(r.csgo) == [])
    check('a rejected build keeps the watchdog running', wd.proc.returncode == -signal.SIGKILL)


def binary_64(r):
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_BINARY='srcds_linux64')
    wd.after_steamcmd()
    wd.stop()
    check('a build with only srcds_linux64 is published', (r.csgo / 'v_100' / 'srcds_linux64').exists())


def cs2(r):
    app = r.repo / 'cs2cl'
    wd = r.start(APPS='cs2cl:730', FEED_730=FEED_100, FAKE_PATCH='100')
    wd.after_steamcmd()
    wd.stop()
    check('cs2cl publishes with its binary, launcher and Steam client library',
          all((app / 'v_100' / f).exists() for f in ('game/bin/linuxsteamrt64/cs2', 'srcds_run', 'steamclient.so')))

    shutil.rmtree(app)
    (r.root / 'steamcmd' / 'linux64' / 'steamclient.so').unlink()
    wd = r.start(APPS='cs2cl:730', FEED_730=FEED_100, FAKE_PATCH='100')
    wd.after_steamcmd()
    wd.stop()
    check('cs2cl without the Steam client library is not published', r.versions('cs2cl') == [])


def installed_elsewhere(r):
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_ELSEWHERE='1')
    wd.after_steamcmd()
    wd.stop()
    check('success outside the install dir publishes nothing', r.versions() == [])


def latest_only(r):
    for label, feed in (('feed at the installed version', FEED_100), ('frozen feed', '{}')):
        shutil.rmtree(r.csgo, ignore_errors=True)
        build(r.csgo / 'latest', 100)
        wd = r.start(FEED_740=feed, FAKE_PATCH='100')
        wd.wait_for(lambda: complete(r.csgo / 'v_100'), 5)
        wd.stop()
        check(f'a build only in latest/ is published at startup, {label}', complete(r.csgo / 'v_100'))


def published_restart(r):
    for label, feed in (('feed at the installed version', FEED_100), ('frozen feed', '{}')):
        shutil.rmtree(r.csgo, ignore_errors=True)
        build(r.csgo / 'latest', 100)
        build(r.csgo / 'v_100', 100)
        wd = r.start(FEED_740=feed, FAKE_PATCH='100')
        wd.wait_for(lambda: 'Checking csgo' in wd.log())
        wd.settle()
        wd.stop()
        check(f'a published version is not downloaded again at startup, {label}', 'Downloading app' not in wd.log())


def incomplete_published(r):
    build(r.csgo / 'latest', 100)
    build(r.csgo / 'v_100', 100, binary=False)
    wd = r.start(FEED_740=FEED_100)
    wd.wait_for(lambda: 'Checking csgo' in wd.log())
    wd.stop()
    check('an incomplete published version is reported at startup', 'delete it to have it published again' in wd.log())


def visible_while_copying(r):
    files = 20000
    seen = {}

    def reader():
        # The linker's choice: the newest v_*/ by modification time
        deadline = time.time() + 20
        while time.time() < deadline and not seen:
            try:
                dirs = [p for p in r.csgo.iterdir() if p.name.startswith('v_') and p.is_dir()]
                newest = max(dirs, key=lambda p: p.stat().st_mtime, default=None)
            except OSError:
                continue
            if newest:
                seen['complete'] = complete(newest, files)
            time.sleep(0.001)

    t = threading.Thread(target=reader)
    t.start()
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_FILES=str(files))
    t.join()
    wd.wait_for(lambda: complete(r.csgo / 'v_100', files), 20)
    wd.stop()
    check('a version is complete when servers can first select it', seen.get('complete', False))


def interrupted(r):
    files = 20000

    # SIGKILL as soon as publication starts, as an OOM kill or an expired stop grace period would
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_FILES=str(files))
    deadline = time.time() + 20
    while time.time() < deadline:
        names = [p.name for p in r.csgo.iterdir()] if r.csgo.exists() else []
        if any(n.startswith('v_') or (n.startswith('.') and n != '.write-test') for n in names):
            break
        time.sleep(0.001)
    wd.stop()
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100', FAKE_FILES=str(files))
    wd.wait_for(lambda: complete(r.csgo / 'v_100', files), 10)
    wd.settle()
    wd.stop()
    check('a restart repairs a publication killed midway', complete(r.csgo / 'v_100', files))
    check('a restart leaves no staging leftovers', leftovers(r.csgo) == [])


def existing_version(r):
    build(r.csgo / 'v_100', 100)
    (r.csgo / 'v_100' / 'csgo' / 'kept').touch()
    wd = r.start(FEED_740=FEED_100, FAKE_PATCH='100')
    wd.after_steamcmd()
    wd.stop()
    check('an existing v_100 is not emptied and recopied', (r.csgo / 'v_100' / 'csgo' / 'kept').exists())


# --- SteamCMD process handling

def stall(r):
    wd = r.start({'const stallCheckInterval = 60000 * 3;': 'const stallCheckInterval = 1000;'},
                 FEED_740=FEED_100, FAKE_STALL='1')
    wd.wait_for(lambda: 'killing it' in wd.log())
    time.sleep(0.3)
    orphans = live_pids(['sleep', '29.123'])
    wd.stop()
    check('a stall kills the program the wrapper started', orphans == [])


def spawn_failure(r):
    r.steamcmd.unlink()
    wd = r.start(FEED_740=FEED_100)
    counts = []
    for failures in (1, 2):
        wd.wait_for(lambda: wd.log().count('Failed to update') >= failures)
        before = wd.log().count('[timers]')
        os.kill(wd.proc.pid, signal.SIGUSR2)
        wd.wait_for(lambda: wd.log().count('[timers]') > before, 3)
        counts.append(re.findall(r'\[timers\] (\d+)', wd.log())[-1:])
    alive = wd.proc.poll() is None
    wd.stop()
    check('a failed SteamCMD start keeps the watchdog running', alive)
    check('a failed SteamCMD start leaks no timer', counts[0] == counts[1] and counts[0] != [])


# --- Add-ons

LINKER = Path(__file__).parents[1] / 'srcds' / 'linkLatest.sh'
SM3 = 'sourcemod-1.12.0-git3-linux.tar.gz'


def active(r, what='sm'):
    """The version /repo/mm or /repo/sm points at, or None when it is not a symlink."""
    link = r.repo / what
    return os.readlink(link) if link.is_symlink() else None


def install(r, sm, plugins=1, **env):
    """Serves `sm` with `plugins` plugins and runs the watchdog until it is active."""
    if not (r.root / 'mirror' / sm).exists():
        tarball(r.root / 'mirror' / sm, 'sourcemod', [f'plugins/p{i}.smx' for i in range(plugins)])
    wd = r.start(SM_VERSION='1.12', SM_LATEST=sm, **env)
    wd.wait_for(lambda: active(r) == f'.addons/{sm[:-7]}')
    wd.settle()
    wd.stop()
    return wd


def addons(r):
    wd = r.start(MM_VERSION='1.12', SM_VERSION='1.12')
    wd.wait_for(lambda: (r.repo / 'mm' / 'version').exists() and (r.repo / 'sm' / 'version').exists())
    wd.stop()
    check('both add-ons install', (r.repo / 'mm' / 'addons' / 'metamod' / 'x.vdf').exists()
          and (r.repo / 'sm' / 'addons' / 'sourcemod' / 'plugins' / 'basebans.smx').exists())
    check('add-ons are symlinks to their version', active(r, 'mm') == f'.addons/{MM1[:-7]}' and active(r) == f'.addons/{SM1[:-7]}')
    check('the version file names the installed tarball', (r.repo / 'sm' / 'version').read_text() == SM1)
    check('the Sourcemod scripting folder is dropped', not (r.repo / 'sm' / 'addons' / 'sourcemod' / 'scripting').exists())
    check('installation leaves no staging dir', not [p for p in (r.repo / '.addons').iterdir() if p.name.endswith('.staging')])


def addon_mirror_failure(r):
    wd = r.start(MM_VERSION='1.12', SM_VERSION='1.12', MM_META_FAIL='1')
    wd.wait_for(lambda: (r.repo / 'sm' / 'version').exists())
    wd.stop()
    check('a failed Metamod mirror does not block Sourcemod', (r.repo / 'sm' / 'version').exists())


def addon_overlap(r):
    wd = r.start({'setInterval(runAddonUpdates, 1000 * 60 * 10)': 'setInterval(runAddonUpdates, 1000)'},
                 SM_VERSION='1.12', SLOW_SM='3')
    wd.wait_for(lambda: (r.repo / 'sm' / 'version').exists())
    time.sleep(1.5)
    wd.stop()
    check('a slow add-on download is not started again while running', wd.log().count(f'GET {SM1}') == 1
          and (r.repo / 'sm' / 'version').exists())


def seed_sourcemod(r, plugins):
    """Add-ons as installed before versions were kept apart: a real directory."""
    sm = r.repo / 'sm'
    (sm / 'addons' / 'sourcemod' / 'plugins').mkdir(parents=True)
    for i in range(plugins):
        (sm / 'addons' / 'sourcemod' / 'plugins' / f'p{i}.smx').touch()
    (sm / 'version').write_text(SM1)
    return sm


def addon_corrupt(r):
    sm = seed_sourcemod(r, 2)
    (r.root / 'mirror' / SM2).write_bytes(b'not a tarball')
    wd = r.start(SM_VERSION='1.12', SM_LATEST=SM2)
    wd.wait_for(lambda: 'Failed to Update / Download Sourcemod' in wd.log())
    wd.settle()
    wd.stop()
    check('a corrupt add-on download keeps the installed one',
          (sm / 'version').read_text() == SM1 and len(os.listdir(sm / 'addons' / 'sourcemod' / 'plugins')) == 2)
    check('a failed install leaves no staging dir', not [p for p in (r.repo / '.addons').iterdir() if p.name.endswith('.staging')])


def addon_invalid(r):
    install(r, SM1)
    tarball(r.root / 'mirror' / SM2, 'notsourcemod', ['x.smx'])
    wd = r.start(SM_VERSION='1.12', SM_LATEST=SM2, MM_VERSION='1.12', MM_LATEST=SM1)
    wd.wait_for(lambda: wd.log().count('Failed to Update / Download') >= 2)
    wd.settle()
    wd.stop()
    check('a tarball without addons/sourcemod is not activated', active(r) == f'.addons/{SM1[:-7]}'
          and not (r.repo / '.addons' / SM2[:-7]).exists())
    check('a Metamod tarball named like Sourcemod is refused', 'Refusing suspicious addon filename' in wd.log()
          and active(r, 'mm') is None)


def addon_migration(r):
    seed_sourcemod(r, 2)
    install(r, SM2, plugins=3)
    legacy = [p for p in (r.repo / '.addons').iterdir() if p.name.startswith('sourcemod-legacy-')]
    check('an add-on from the old layout is replaced by a symlink', active(r) == f'.addons/{SM2[:-7]}'
          and len(os.listdir(r.repo / 'sm' / 'addons' / 'sourcemod' / 'plugins')) == 3)
    check('the old layout is kept as the previous version', len(legacy) == 1
          and len(os.listdir(legacy[0] / 'addons' / 'sourcemod' / 'plugins')) == 2)


def addon_retention(r):
    for sm in (SM1, SM2, SM3):
        install(r, sm)
    kept = sorted(p.name for p in (r.repo / '.addons').iterdir())
    check('only the active and the previous add-on version are kept', kept == [SM2[:-7], SM3[:-7]])

    wd = install(r, SM2)
    check('a kept version is activated again without a download', active(r) == f'.addons/{SM2[:-7]}'
          and f'GET {SM2}' not in wd.log())


def addon_swap(r):
    plugins = 2000
    for sm in (SM1, SM2):
        tarball(r.root / 'mirror' / sm, 'sourcemod', [f'plugins/p{i}.smx' for i in range(plugins)])
    install(r, SM1)
    sm = r.repo / 'sm'
    low, missing = [plugins], [False]

    def reader():
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                low[0] = min(low[0], len(os.listdir(sm / 'addons' / 'sourcemod' / 'plugins')))
                done = (sm / 'version').read_text() == SM2
            except OSError:
                low[0], missing[0], done = 0, True, False
            if done:
                return

    t = threading.Thread(target=reader)
    t.start()
    wd = r.start(SM_VERSION='1.12', SM_LATEST=SM2)
    t.join()
    wd.stop()
    check('servers never see a partial add-on during an update', low[0] == plugins and not missing[0])


def addon_linker(r):
    """The server's linker reaches add-ons through the symlink, before and after a swap."""
    install(r, SM1)
    srv = r.root / 'srv'
    (srv / 'csgo').mkdir(parents=True)
    env = {'PATH': os.environ['PATH'], 'HOME': str(r.root / 'home'), 'APP_NAME': 'csgo', 'REPO': str(r.repo), 'SRV': str(srv)}
    subprocess.run(['bash', '-c', 'source "$1"; loadCleanAddons', '_', LINKER], env=env, check=True, capture_output=True)
    plugin = srv / 'csgo' / 'addons' / 'sourcemod' / 'plugins' / 'basebans.smx'
    check('the server linker links add-ons through the symlink', plugin.is_symlink() and plugin.exists())

    tarball(r.root / 'mirror' / SM2, 'sourcemod', ['plugins/basebans.smx'])
    install(r, SM2)
    check("a running server's add-on links still resolve after an update", plugin.exists())


def addon_leftovers(r):
    (r.repo / '.addons' / f'{SM2[:-7]}.staging').mkdir(parents=True)
    (r.repo / '.sm.swap').symlink_to('.addons/gone')
    wd = r.start()
    wd.wait_for(lambda: 'Checking csgo' in wd.log())
    wd.stop()
    check('a crashed add-on install is cleaned up at startup', not (r.repo / '.addons' / f'{SM2[:-7]}.staging').exists()
          and not (r.repo / '.sm.swap').is_symlink())


def addon_unwritable_repo(r):
    if os.geteuid() == 0:
        return print('unwritable repository root: skipped, running as root')
    r.csgo.mkdir()
    r.repo.chmod(0o555)
    wd = r.start(SM_VERSION='1.12')
    wd.wait_for(lambda: 'Failed to Update / Download Sourcemod' in wd.log())
    alive = wd.proc.poll() is None
    wd.stop()
    r.repo.chmod(0o755)
    check('an unwritable repository root only fails add-on installs', alive)


# --- Configuration

def configuration(r):
    for apps, message in (('csgo', 'Invalid APPS entry'), ('csgo:740,csgo:740', 'more than once')):
        wd = r.start(APPS=apps)
        code = wd.exited()
        wd.stop()
        check(f'APPS={apps} stops the watchdog', code == 1 and message in wd.log())

    wd = r.start(APPS='csgo:740,', KEEPCOUNT='1', CHECK_INTERVAL='1')
    wd.wait_for(lambda: 'Checking csgo' in wd.log())
    wd.stop()
    check('a trailing comma in APPS is ignored', 'Invalid' not in wd.log())
    check('KEEPCOUNT=1 and CHECK_INTERVAL=1 warn', 'KEEPCOUNT 1' in wd.log() and 'CHECK_INTERVAL 1s' in wd.log())

    if os.geteuid() == 0:
        return print('unwritable repository: skipped, running as root')
    r.csgo.mkdir(exist_ok=True)
    r.csgo.chmod(0o555)
    wd = r.start()
    code = wd.exited()
    wd.stop()
    r.csgo.chmod(0o755)
    check('an unwritable app dir stops the watchdog', code == 1 and 'Cannot write' in wd.log())


for label, case in (
    ('happy path', happy_path), ('nonzero exit', nonzero_exit), ('empty PatchVersion', empty_patch_version),
    ('missing binary', missing_binary), ('64-bit binary', binary_64), ('cs2', cs2),
    ('installed elsewhere', installed_elsewhere), ('latest only', latest_only),
    ('published restart', published_restart), ('incomplete published', incomplete_published),
    ('visible while copying', visible_while_copying), ('interrupted', interrupted),
    ('existing version', existing_version), ('stall', stall), ('spawn failure', spawn_failure),
    ('add-ons', addons), ('add-on mirror failure', addon_mirror_failure), ('add-on overlap', addon_overlap),
    ('corrupt add-on', addon_corrupt), ('invalid add-on', addon_invalid), ('add-on migration', addon_migration),
    ('add-on retention', addon_retention), ('add-on swap', addon_swap), ('add-on linker', addon_linker),
    ('add-on leftovers', addon_leftovers), ('unwritable repository root', addon_unwritable_repo),
    ('configuration', configuration),
):
    run(label, case)

assert not failed, f'failed: {failed}'
print('all ok')
