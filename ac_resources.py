"""Bounded subprocess capture. Output limits stop the producer, never hide truncation."""
from __future__ import annotations

import codecs
import os
import subprocess
import tempfile
import threading
import time

DEFAULT_OUTPUT_BYTES = 8 * 1024 * 1024
DEFAULT_LOG_BYTES = 8 * 1024 * 1024
MAX_ACP_LINE_BYTES = 1024 * 1024
MAX_ACP_EVENTS = 10000


def terminate_windows_tree(proc):
    """Stop only the still-running tree started by this caller."""
    if proc.poll() is not None:
        return
    taskkill = os.path.join(os.environ['SystemRoot'], 'System32', 'taskkill.exe')
    try:
        subprocess.run([taskkill, '/T', '/F', '/PID', str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=True)
        proc.wait(timeout=2)
    except (OSError, subprocess.SubprocessError) as exc:
        if proc.poll() is not None:
            return
        proc.kill()
        proc.wait(timeout=2)
        raise OSError('Could not confirm cleanup of the Windows process tree') from exc


class ResourceLimitError(Exception):
    def __init__(self, message, partial=b''):
        super().__init__(message)
        self.partial = partial


class BoundedLog:
    """Share one byte budget between protocol messages and the stderr reader."""
    def __init__(self, stream, limit):
        self.stream, self.limit, self.used = stream, limit, 0
        self.lock = threading.RLock()

    def write(self, text):
        raw = text.encode('utf-8', errors='replace')
        with self.lock:
            room = max(0, self.limit - self.used)
            accepted = raw[:room].decode('utf-8', errors='ignore')
            self.stream.write(accepted)
            self.stream.flush()
            self.used += len(accepted.encode('utf-8'))
            if len(raw) > room:
                raise ResourceLimitError('ACP 日志超过上限，输出不完整')
        return len(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def capture(command, *, cwd, env, input_data, stderr, timeout, check, terminate,
            max_output_bytes=DEFAULT_OUTPUT_BYTES, max_log_bytes=DEFAULT_LOG_BYTES,
            progress=None, live_stats=None):
    """Capture at most the configured bytes; own all reader/writer threads."""
    deadline=time.monotonic()+timeout
    started=time.perf_counter()
    proc=subprocess.Popen(command,cwd=cwd,env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=os.name=='posix')
    stats=live_stats if live_stats is not None else {}
    stats.update(backend_pid=proc.pid, startup=time.perf_counter()-started, stdout_bytes=0, stderr_bytes=0,
                 last_output_at=None, cleanup_errors=[])
    stopped=threading.Event(); overflow=threading.Event(); failures=[]
    partial_file=tempfile.TemporaryFile('w+b')
    def drain(stream, output, key, limit, text=False):
        decoder=codecs.getincrementaldecoder('utf-8')('replace')
        accepted=0
        try:
            while not stopped.is_set():
                chunk=stream.read1(16384)
                if not chunk: break
                stats[key]+=len(chunk); stats['last_output_at']=time.time()
                room=max(0,limit-accepted); allowed=chunk[:room]
                if allowed:
                    output.write(decoder.decode(allowed) if text else allowed)
                    output.flush(); accepted+=len(allowed)
                if len(chunk)>room:
                    overflow.set(); break
            if text and not overflow.is_set():
                output.write(decoder.decode(b'',final=True)); output.flush()
        except (OSError,ValueError) as err:
            if not stopped.is_set(): failures.append(err)
        finally: stream.close()
    def feed():
        try:
            raw=input_data.encode('utf-8') if isinstance(input_data,str) else input_data
            proc.stdin.write(raw); proc.stdin.flush()
        except (BrokenPipeError,OSError,ValueError): pass
        finally:
            try: proc.stdin.close()
            except (OSError,ValueError): pass
    threads=[threading.Thread(target=drain,args=(proc.stdout,partial_file,'stdout_bytes',max_output_bytes),daemon=True),
             threading.Thread(target=drain,args=(proc.stderr,stderr,'stderr_bytes',max_log_bytes,True),daemon=True)]
    if input_data is None:
        # NUL is a character device on Windows. Supply EOF on a non-terminal pipe.
        proc.stdin.close()
    else:
        threads.append(threading.Thread(target=feed,daemon=True))
    for thread in threads: thread.start()
    error=None
    try:
        while proc.poll() is None:
            check()
            if overflow.is_set(): raise ResourceLimitError('后端输出超过配置上限，已终止；保留有界部分输出')
            if failures: raise failures[0]
            if time.monotonic()>=deadline: raise subprocess.TimeoutExpired(command,timeout)
            time.sleep(.02)
        # A child may leave a pipe open after its leader exits: do not wait forever.
        for thread in threads[:2]:
            while thread.is_alive():
                check()
                if overflow.is_set(): raise ResourceLimitError('后端输出超过配置上限，已终止；保留有界部分输出')
                if time.monotonic()>=deadline: raise subprocess.TimeoutExpired(command,timeout)
                thread.join(.02)
        if overflow.is_set(): raise ResourceLimitError('后端输出超过配置上限，已终止；保留有界部分输出')
        if failures: raise failures[0]
    except BaseException as err:
        error=err
        try: terminate(proc)
        except Exception as cleanup:
            stats['cleanup_errors'].append('process cleanup: '+str(cleanup))
    finally:
        stopped.set()
        for thread in threads: thread.join(.5)
        partial_file.seek(0)
        raw=partial_file.read(max_output_bytes)
        partial_file.close()
        stats['elapsed']=time.perf_counter()-started
        if progress: progress(stats)
    if error:
        if isinstance(error,ResourceLimitError): error.partial=raw
        if isinstance(error,subprocess.TimeoutExpired): error.output=raw
        raise error
    return proc.returncode,raw


def tail_text(log, start=0, limit=400):
    """Seek from the end; reading a suffix must not load the whole log."""
    log.flush()
    try:
        fd=log.fileno()
        size=os.fstat(fd).st_size
        offset=max(start,size-max(4096,limit*4))
        if hasattr(os,'pread'): raw=os.pread(fd,min(size-offset,max(4096,limit*4)),offset)
        else:
            with os.fdopen(os.dup(fd),'rb') as stream:
                original=stream.tell(); stream.seek(offset); raw=stream.read(max(4096,limit*4)); stream.seek(original)
        return raw.decode('utf-8',errors='replace').strip()[-limit:]
    except (AttributeError,OSError):
        pos=log.tell()
        try:
            log.seek(0,os.SEEK_END); end=log.tell()
            log.seek(max(start,end-max(4096,limit*4)))
            return log.read(max(4096,limit*4)).strip()[-limit:]
        finally: log.seek(pos)
