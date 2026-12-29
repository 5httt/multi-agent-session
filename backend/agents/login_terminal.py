"""Short-lived local terminal for a workbench-selected login command."""

import errno
import os
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager

from backend.agents import drivers


class _Terminal:
    def __init__(self, proc, reader, writer, *, protocol=False):
        self._proc = proc
        self.poll = proc.poll
        self.reader = reader
        self.writer = writer
        self.protocol = protocol
        self._write_lock = threading.Lock()
        self._tail = b""

    def write(self, data):
        if os.name == "nt" and not self.protocol:
            data = data.replace(b"\n", b"\r")
        with self._write_lock:
            if self.writer is None or self.poll() is not None:
                raise BrokenPipeError("登录终端已关闭")
            if os.write(self.writer, data) != len(data):
                raise BrokenPipeError("登录终端未收到完整输入")

    def _stop_input(self):
        # A late HTTP submission must not write to a reused descriptor.
        with self._write_lock:
            self.writer = None

    def _eof(self, timeout):
        # Closing stdout can precede process exit. Do not mistake an absent
        # exit status for success, or block a caller's cancellation checks.
        if self.poll() is None:
            time.sleep(min(.02, max(timeout, 0)))
            return b""
        return None

    def read(self, timeout=.15):
        """Read a chunk without waiting for a line. Timeout is b'', EOF is None."""
        if os.name == "nt":
            import _winapi
            import msvcrt
            handle = msvcrt.get_osfhandle(self.reader)
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if not self.protocol and self.poll() is not None:
                        self._proc.drain()
                    if _winapi.PeekNamedPipe(handle, 0)[0]:
                        break
                except BrokenPipeError:
                    return self._eof(timeout)
                delay = deadline - time.monotonic()
                if delay <= 0:
                    return b""
                time.sleep(min(.015, delay))
        else:
            import select
            if not select.select([self.reader], [], [], timeout)[0]:
                return None if self.poll() is not None else b""
        try:
            chunk = os.read(self.reader, 8192)
        except OSError as exc:
            if exc.errno != errno.EIO:  # Linux reports EIO when the slave closes.
                raise
            chunk = b""
        if not chunk:
            return self._eof(timeout)
        # Raw-mode pickers may query the cursor before displaying any choices.
        buffered = self._tail + chunk
        if not self.protocol and b"\x1b[6n" in buffered and self.poll() is None:
            self.write(b"\x1b[1;1R")
        self._tail = buffered[-3:]
        return chunk


@contextmanager
def LoginTerminal(argv, cwd, env, *, protocol=False):
    if not isinstance(argv, (tuple, list)) or not argv:
        raise ValueError("登录需要客户端程序和参数数组")
    with ExitStack() as stack:
        if protocol:
            # ACP needs newline-delimited JSON on ordinary pipes. In a TTY some
            # clients enter interactive UI mode and never read initialize.
            proc = stack.enter_context(subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, bufsize=0, start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | drivers.SUSPENDED))
            reader, writer = proc.stdout.fileno(), proc.stdin.fileno()
        elif os.name == "nt":
            proc, reader, writer = _conpty(stack, argv, cwd, env)
        else:
            import pty
            import termios
            reader, slave = pty.openpty()
            writer = reader
            stack.callback(os.close, reader)
            try:
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~(termios.ECHO | termios.ECHONL)
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                termios.tcsetwinsize(slave, (40, 4096))
                os.set_blocking(reader, False)
                # Acquire /dev/tty after setsid without preexec_fn in a threaded server.
                setup = ("import fcntl,os,sys,termios\n"
                         "fcntl.ioctl(0,termios.TIOCSCTTY,0)\n"
                         "os.execvp(sys.argv[1],sys.argv[1:])")
                proc = stack.enter_context(subprocess.Popen(
                    [sys.executable, "-I", "-S", "-c", setup, *argv], cwd=cwd, env=env,
                    stdin=slave, stdout=slave, stderr=slave, start_new_session=True))
            finally:
                os.close(slave)
        with drivers._process_tree(proc, suspended=bool(drivers.SUSPENDED)):
            terminal = _Terminal(proc, reader, writer, protocol=protocol)
            try:
                yield terminal
            finally:
                terminal._stop_input()


# Windows has no termios. Disable the console's own echo before starting the
# client. No user input is passed in argv or interpreted as a command.
_WINDOWS_SETUP = """
import ctypes, msvcrt, os, subprocess, sys
k = ctypes.WinDLL("kernel32", use_last_error=True)
reader = os.open("CONIN$", os.O_RDWR)
writer = os.open("CONOUT$", os.O_RDWR)
stdin = ctypes.c_void_p(msvcrt.get_osfhandle(reader))
mode = ctypes.c_ulong()
if not k.GetConsoleMode(stdin, ctypes.byref(mode)) or not k.SetConsoleMode(stdin, mode.value & ~4):
    raise ctypes.WinError(ctypes.get_last_error())
k.SetConsoleCP(65001)
k.SetConsoleOutputCP(65001)
sys.exit(subprocess.call(sys.argv[1:], stdin=reader, stdout=writer, stderr=writer))
"""


def _conpty(stack, argv, cwd, env):
    """CreateProcessW with PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE and our normal job."""
    import _winapi
    import ctypes as c
    import msvcrt
    from ctypes.wintypes import DWORD, HANDLE, WORD

    class StartupInfoEx(c.Structure):
        _fields_ = [("cb", DWORD), ("strings", c.c_void_p * 3), ("options", DWORD * 8),
                    ("show", WORD), ("reserved", WORD), ("reserved2", c.c_void_p),
                    ("handles", HANDLE * 3), ("attributes", c.c_void_p)]

    class ProcessInfo(c.Structure):
        _fields_ = [("_handle", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]

        def poll(self):
            if _winapi.WaitForSingleObject(self._handle, 0) == _winapi.WAIT_OBJECT_0:
                return _winapi.GetExitCodeProcess(self._handle)

        def kill(self):
            _winapi.TerminateProcess(self._handle, 1)

        def wait(self):
            _winapi.WaitForSingleObject(self._handle, _winapi.INFINITE)

        def drain(self):
            # Process exit can precede the final frame. Keep reading the pipe
            # through EOF while Windows flushes and closes the pseudoconsole.
            if closer.ident is None:
                closer.start()

    kernel = c.WinDLL("kernel32", use_last_error=True)
    console = HANDLE()
    closer = threading.Thread(target=kernel.ClosePseudoConsole, args=(console,), daemon=True)

    def close_console():
        # On cancellation close the output side first to avoid a blocked flush.
        if closer.ident is not None:
            closer.join()
        elif console.value:
            kernel.ClosePseudoConsole(console)

    stack.callback(close_console)
    with ExitStack() as setup:
        input_read, writer = os.pipe()
        setup.callback(os.close, input_read)
        stack.callback(os.close, writer)
        reader, output_write = os.pipe()
        setup.callback(os.close, output_write)
        stack.callback(os.close, reader)
        result = kernel.CreatePseudoConsole(
            4096 | (40 << 16), HANDLE(msvcrt.get_osfhandle(input_read)),
            HANDLE(msvcrt.get_osfhandle(output_write)), 0, c.byref(console))
        if result:
            raise c.WinError(result)
        size = c.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, c.byref(size))
        attrs = c.create_string_buffer(size.value)
        if not kernel.InitializeProcThreadAttributeList(attrs, 1, 0, c.byref(size)):
            raise c.WinError(c.get_last_error())
        setup.callback(kernel.DeleteProcThreadAttributeList, attrs)
        if not kernel.UpdateProcThreadAttribute(attrs, 0, 0x20016, console, c.sizeof(console), None, None):
            raise c.WinError(c.get_last_error())
        startup = StartupInfoEx(cb=c.sizeof(StartupInfoEx), attributes=c.addressof(attrs))
        proc = ProcessInfo()
        flags = 0x80000 | 0x400 | drivers.SUSPENDED  # Extended startup, Unicode environment
        command = subprocess.list2cmdline([sys.executable, "-I", "-S", "-c", _WINDOWS_SETUP, *argv])
        block = None
        if env is not None:
            if any(not k or "=" in k or "\0" in k or "\0" in v for k, v in env.items()):
                raise ValueError("登录环境变量无效")
            block = c.create_unicode_buffer("\0".join(f"{k}={env[k]}" for k in sorted(env, key=str.upper)) + "\0")
        if not kernel.CreateProcessW(sys.executable, c.create_unicode_buffer(command), None, None, False,
                                     flags, block, os.fspath(cwd), c.byref(startup), c.byref(proc)):
            raise c.WinError(c.get_last_error())
        setup.callback(_winapi.CloseHandle, proc.thread)
        stack.callback(_winapi.CloseHandle, proc._handle)
        return proc, reader, writer
