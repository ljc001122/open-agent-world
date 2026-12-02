"""Prepared Python commands and Skills retain progress across termination."""
import subprocess
import sys
from pathlib import Path
from backend.sandbox import pack_profile_runner as runner


def test_profile_python_preserves_printed_output_on_forced_termination():
    argv=runner.command_in_profile(['python3','-c',"import time; print('progress'); time.sleep(10)"],Path(sys.executable),{})
    assert '-u' in argv and '-E' in argv and '-s' in argv
    p=subprocess.Popen(argv,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        # Wait for the actual flushed line instead of guessing interpreter startup time.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as readers:
            line = readers.submit(p.stdout.readline)
            try:
                assert line.result(timeout=5)==b'progress\n'
            finally:
                p.kill()
    finally:
        p.kill();p.communicate(timeout=5)


def test_skill_launcher_also_passes_unbuffered_flag(tmp_path,monkeypatch):
    package=tmp_path/'_oaw_profile';package.mkdir();script=tmp_path/'skill.py';script.write_text('print(1)')
    monkeypatch.setattr(runner,'prepare',lambda recipe:(Path(sys.executable),{}))
    seen=[]
    monkeypatch.setattr(runner.subprocess,'call',lambda command,**kwargs:seen.append(command) or 0)
    monkeypatch.setattr(sys,'argv',['runner','command-id'])
    assert runner.execute({'mode':'python','script_path':'skill.py'},package)==0
    assert seen[0][1:4]==['-u','-I','-c']
