#!/usr/bin/env python3
"""Runs main.cpp against a launcher that fails in different ways and checks what it logs.

stdout is a pipe here, as it is under Docker without a TTY.
"""

import signal
import subprocess
import tempfile
import time
from pathlib import Path

SOURCE = Path(__file__).parents[1] / 'srcds' / 'main.cpp'

tmp = Path(tempfile.mkdtemp())

(tmp / 'linkLatest.sh').write_text('#!/bin/sh\nexit 0\n')
# Each start takes the next step: a failure, a crash, then a server that runs until stopped
(tmp / 'runServer.sh').write_text(f'''#!/bin/bash
n=$(cat {tmp}/runs 2>/dev/null || echo 0)
echo $((n + 1)) > {tmp}/runs
case $n in
	0) exit 7 ;;
	1) ulimit -c 0; kill -SEGV $$ ;;
esac
trap "exit 0" TERM
touch {tmp}/started
while :; do sleep 0.1; done
''')
for script in ('linkLatest.sh', 'runServer.sh'):
    (tmp / script).chmod(0o755)

(tmp / 'main.cpp').write_text(SOURCE.read_text().replace('/srcds/', f'{tmp}/'))
subprocess.run(['g++', '-Wall', '-Wextra', '-Werror', '-o', tmp / 'main', tmp / 'main.cpp'], check=True)

# A session of its own, because main signals its whole process group
main = subprocess.Popen([tmp / 'main'], stdout=subprocess.PIPE, text=True, start_new_session=True)
deadline = time.time() + 20
while not (tmp / 'started').exists():
    assert time.time() < deadline, 'fake server never started'
    time.sleep(0.05)

main.send_signal(signal.SIGTERM)
out, _ = main.communicate(timeout=10)
lines = out.splitlines()
print(*lines, sep='\n')

assert 'Server exited with code 7' in lines, 'exit status was lost'
assert 'Server exited with code 139' in lines, 'crash was not reported'
assert len(lines) == len(set(lines)), 'a log line was written twice'

print('all ok')
