import ctypes as c
from ctypes import wintypes as w
import re


kernel = c.WinDLL('kernel32', use_last_error=True)
advapi = c.WinDLL('advapi32', use_last_error=True)


class Credential(c.Structure):
    _fields_ = [('flags', w.DWORD), ('type', w.DWORD), ('target', w.LPWSTR),
                ('comment', w.LPWSTR), ('written', w.FILETIME), ('size', w.DWORD),
                ('data', c.POINTER(c.c_ubyte)), ('persist', w.DWORD),
                ('attribute_count', w.DWORD), ('attributes', c.c_void_p),
                ('alias', w.LPWSTR), ('username', w.LPWSTR)]


TARGET = 'ordo-mentium-openrouter'
# v1.2.7 credential name. Migration-only source: pilot_key() intentionally
# does not fall back to it at runtime, so installed use stays strict.
PREVIOUS_TARGET = 'worker-bridge-openrouter'
LEGACY_TARGET = 'codex-muse-ember-pilot'
KEY_PATTERN = re.compile(r'sk-or-v1-[0-9a-fA-F]{64}')
advapi.CredReadW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(c.POINTER(Credential)))
advapi.CredFree.argtypes = (c.c_void_p,)
advapi.CredFree.restype = None
advapi.CredWriteW.argtypes = (c.POINTER(Credential), w.DWORD)
advapi.CredDeleteW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD)


def read_key(target=TARGET):
    """Read one dedicated generic credential without displaying it."""
    pointer = c.POINTER(Credential)()
    if not advapi.CredReadW(target, 1, 0, c.byref(pointer)):
        raise c.WinError(c.get_last_error())
    try:
        saved = c.string_at(pointer.contents.data, pointer.contents.size).decode('utf-16-le').strip('\x00\r\n \t')
        if target == LEGACY_TARGET:
            keys = re.findall(r'sk-or-v1-[0-9a-fA-F]{64}(?![0-9a-fA-F])', saved)
            if len(keys) == 1:
                return keys[0]
        if not KEY_PATTERN.fullmatch(saved):
            raise ValueError('The saved credential must contain exactly one complete OpenRouter API key')
        return saved
    finally:
        advapi.CredFree(pointer)


def pilot_key():
    from ordo_mentium.installation import SOURCE
    try:
        return read_key()
    except OSError as error:
        if SOURCE and error.winerror == 1168:
            return read_key(LEGACY_TARGET)
        raise


def save_key(key):
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError('Enter the complete OpenRouter API key')
    blob = (c.c_ubyte * len(key.encode('utf-16-le'))).from_buffer_copy(key.encode('utf-16-le'))
    credential = Credential(type=1, target=TARGET, size=len(blob), data=blob, persist=2, username='openrouter')
    try:
        if not advapi.CredWriteW(c.byref(credential), 0):
            raise c.WinError(c.get_last_error())
    finally:
        c.memset(blob, 0, len(blob))


def remove_key():
    if not advapi.CredDeleteW(TARGET, 1, 0):
        error = c.get_last_error()
        if error != 1168:
            raise c.WinError(error)


class BasicLimits(c.Structure):
    _fields_ = [('process_time', c.c_int64), ('job_time', c.c_int64),
                ('flags', w.DWORD), ('min_working_set', c.c_size_t),
                ('max_working_set', c.c_size_t), ('active_process_limit', w.DWORD),
                ('affinity', c.c_size_t), ('priority', w.DWORD), ('scheduling', w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [('basic', BasicLimits), ('io', c.c_uint64 * 6),
                ('memory', c.c_size_t * 4)]


kernel.CreateJobObjectW.restype = w.HANDLE
kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
kernel.OpenProcess.restype = w.HANDLE
kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
kernel.CloseHandle.argtypes = (w.HANDLE,)
kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
kernel.WaitForSingleObject.restype = w.DWORD


def process_running(pid):
    handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if c.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists
            return False
        raise c.WinError(c.get_last_error())
    try:
        return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
    finally:
        kernel.CloseHandle(handle)


class ProcessJob:
    """Own a Windows process tree, with no breakaway and kill on last handle close."""

    def __init__(self):
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def attach(self, pid):
        handle = kernel.OpenProcess(0x101, False, pid)  # SET_QUOTA | TERMINATE
        if not handle:
            raise c.WinError(c.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(self.handle, handle):
                raise c.WinError(c.get_last_error())
        finally:
            kernel.CloseHandle(handle)

    def close(self):
        if self.handle:
            kernel.CloseHandle(self.handle)
            self.handle = None
