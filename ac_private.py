"""Fail-closed private storage: POSIX modes or a verified Windows user-only DACL."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import stat


class PrivateStorageError(OSError):
    """The requested storage boundary could not be verified."""


def _path(path):
    path = Path(os.path.abspath(os.fspath(path)))
    # macOS publishes these root-owned aliases; do not follow arbitrary links.
    if platform.system() == 'Darwin' and len(path.parts) > 1:
        prefix = '/' + path.parts[1]
        if prefix in ('/var', '/tmp', '/etc'):
            info = os.lstat(prefix)
            if stat.S_ISLNK(info.st_mode) and info.st_uid == 0 and os.readlink(prefix) == 'private' + prefix:
                path = Path('/private').joinpath(*path.parts[1:])
    return path


def _supported():
    if os.name != 'posix' or not hasattr(os, 'O_NOFOLLOW'):
        raise PrivateStorageError('Private storage unavailable: no verified permission backend; refusing to write')


def _clear_macos_acl(fd):
    """POSIX mode bits do not revoke macOS extended ACL grants."""
    if platform.system() != 'Darwin':
        return
    import ctypes
    import errno
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    libc.acl_init.argtypes = [ctypes.c_int]; libc.acl_init.restype = ctypes.c_void_p
    libc.acl_set_fd.argtypes = [ctypes.c_int, ctypes.c_void_p]; libc.acl_set_fd.restype = ctypes.c_int
    libc.acl_get_fd.argtypes = [ctypes.c_int]; libc.acl_get_fd.restype = ctypes.c_void_p
    libc.acl_get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]; libc.acl_get_entry.restype = ctypes.c_int
    libc.acl_free.argtypes = [ctypes.c_void_p]; libc.acl_free.restype = ctypes.c_int
    empty = actual = None
    try:
        empty = libc.acl_init(0)
        if not empty or libc.acl_set_fd(fd, empty) != 0:
            raise PrivateStorageError('Cannot remove macOS extended ACL: ' + os.strerror(ctypes.get_errno()))
        ctypes.set_errno(0)
        actual = libc.acl_get_fd(fd)
        entry = ctypes.c_void_p()
        if not actual:
            if ctypes.get_errno() == errno.ENOENT:
                return  # Darwin represents a missing extended ACL this way.
            raise PrivateStorageError('macOS extended ACL is unavailable')
        ctypes.set_errno(0)
        # Darwin returns 0 for a found entry; a valid empty ACL has no index 0.
        if libc.acl_get_entry(actual, 0, ctypes.byref(entry)) != -1 or ctypes.get_errno() != errno.EINVAL:
            raise PrivateStorageError('macOS extended ACL removal could not be verified')
    finally:
        if actual: libc.acl_free(actual)
        if empty: libc.acl_free(empty)


def _windows_secure(path, directory):
    """Apply and re-read a protected current-user-only DACL through a pinned handle.

    No shell or localized ACL output is trusted. Parent handles deny deletion
    while traversing, reparse points are rejected, and files with multiple hard
    links are refused. Any unsupported filesystem/security API fails closed.
    """
    import ctypes
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    security = ctypes.WinDLL('advapi32', use_last_error=True)
    pointer = ctypes.c_void_p
    class SecurityAttributes(ctypes.Structure):
        _fields_ = [('length', w.DWORD), ('descriptor', pointer), ('inherit', w.BOOL)]
    class FileInfo(ctypes.Structure):
        _fields_ = [('attributes', w.DWORD), ('creation', w.FILETIME), ('access', w.FILETIME),
                    ('write', w.FILETIME), ('volume', w.DWORD), ('size_high', w.DWORD),
                    ('size_low', w.DWORD), ('links', w.DWORD), ('index_high', w.DWORD), ('index_low', w.DWORD)]
    class AclInfo(ctypes.Structure):
        _fields_ = [('count', w.DWORD), ('used', w.DWORD), ('free', w.DWORD)]
    class AceHeader(ctypes.Structure):
        _fields_ = [('kind', w.BYTE), ('flags', w.BYTE), ('size', w.WORD)]

    def bind(library, name, args, result=w.BOOL):
        function = getattr(library, name); function.argtypes = args; function.restype = result
        return function
    close = bind(kernel, 'CloseHandle', [w.HANDLE])
    local_free = bind(kernel, 'LocalFree', [pointer], pointer)
    current_process = bind(kernel, 'GetCurrentProcess', [], w.HANDLE)
    open_token = bind(security, 'OpenProcessToken', [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)])
    token_info = bind(security, 'GetTokenInformation', [w.HANDLE, w.DWORD, pointer, w.DWORD, ctypes.POINTER(w.DWORD)])
    sid_string = bind(security, 'ConvertSidToStringSidW', [pointer, ctypes.POINTER(w.LPWSTR)])
    parse_sd = bind(security, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', [w.LPCWSTR, w.DWORD, ctypes.POINTER(pointer), pointer])
    get_dacl = bind(security, 'GetSecurityDescriptorDacl', [pointer, ctypes.POINTER(w.BOOL), ctypes.POINTER(pointer), ctypes.POINTER(w.BOOL)])
    get_control = bind(security, 'GetSecurityDescriptorControl', [pointer, ctypes.POINTER(w.WORD), ctypes.POINTER(w.DWORD)])
    set_info = bind(security, 'SetSecurityInfo', [w.HANDLE, w.DWORD, w.DWORD, pointer, pointer, pointer, pointer], w.DWORD)
    get_info = bind(security, 'GetSecurityInfo', [w.HANDLE, w.DWORD, w.DWORD, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer)], w.DWORD)
    get_acl = bind(security, 'GetAclInformation', [pointer, pointer, w.DWORD, w.DWORD])
    get_ace = bind(security, 'GetAce', [pointer, w.DWORD, ctypes.POINTER(pointer)])
    equal_sid = bind(security, 'EqualSid', [pointer, pointer])
    create_dir = bind(kernel, 'CreateDirectoryW', [w.LPCWSTR, ctypes.POINTER(SecurityAttributes)])
    create_file = bind(kernel, 'CreateFileW', [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(SecurityAttributes), w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
    file_info = bind(kernel, 'GetFileInformationByHandle', [w.HANDLE, ctypes.POINTER(FileInfo)])
    file_type = bind(kernel, 'GetFileType', [w.HANDLE], w.DWORD)

    def require(ok, context):
        if not ok:
            raise PrivateStorageError(context + ': ' + str(ctypes.WinError(ctypes.get_last_error())))
    def security_ok(code, context):
        if code:
            raise PrivateStorageError(context + ': ' + str(ctypes.WinError(code)))
    def inspect(handle, is_directory):
        info = FileInfo(); require(file_info(handle, ctypes.byref(info)), 'Cannot inspect private storage')
        if file_type(handle) != 1 or info.attributes & 0x400 or bool(info.attributes & 0x10) != is_directory or (not is_directory and info.links != 1):
            raise PrivateStorageError('Private storage cannot be a reparse point, shared hard link or special file')
    def private_owner(owner):
        if equal_sid(owner, user_sid):
            return True
        # Elevated Windows programs can create files owned by Administrators.
        # Administrators/SYSTEM are privileged principals, equivalent to POSIX
        # root; ordinary user/group owners remain forbidden.
        text = w.LPWSTR()
        require(sid_string(owner, ctypes.byref(text)), 'Cannot verify Windows owner SID')
        try:
            return text.value in ('S-1-5-32-544', 'S-1-5-18')
        finally:
            local_free(ctypes.cast(text, pointer))
    def has_private_acl(handle, is_directory):
        owner, dacl, descriptor = pointer(), pointer(), pointer()
        try:
            security_ok(get_info(handle, 1, 5, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor)), 'Cannot read Windows owner/DACL')
            if not owner or not private_owner(owner):
                raise PrivateStorageError('Private storage must be owned by the current Windows user or a privileged system principal')
            control, revision, acl = w.WORD(), w.DWORD(), AclInfo()
            require(get_control(descriptor, ctypes.byref(control), ctypes.byref(revision)), 'Cannot verify DACL protection')
            if not dacl or not control.value & 0x1000:
                return False
            require(get_acl(dacl, ctypes.byref(acl), ctypes.sizeof(acl), 2), 'Cannot inspect Windows DACL')
            if acl.count != 1:
                return False
            ace = pointer(); require(get_ace(dacl, 0, ctypes.byref(ace)), 'Cannot inspect Windows ACE')
            header = ctypes.cast(ace, ctypes.POINTER(AceHeader)).contents
            if header.kind != 0 or header.flags != (3 if is_directory else 0) or header.size < 16:
                return False
            mask = ctypes.cast(ace.value + 4, ctypes.POINTER(w.DWORD)).contents.value
            return mask == 0x1F01FF and bool(equal_sid(pointer(ace.value + 8), user_sid))
        finally:
            if descriptor: local_free(descriptor)

    def verify_and_set(handle, is_directory):
        # Reapplying an inheritable directory DACL can propagate to children
        # while another worker is protecting a newly created capture file.
        if has_private_acl(handle, is_directory):
            return
        security_ok(set_info(handle, 1, 0x80000004, None, None, directory_dacl if is_directory else file_dacl, None), 'Cannot protect Windows DACL')
        if not has_private_acl(handle, is_directory):
            raise PrivateStorageError('Windows DACL protection or access verification failed')

    path = Path(os.path.abspath(os.fspath(path)))
    if path == Path(path.anchor):
        raise PrivateStorageError('Refusing to change root directory permissions')
    token, sid_text = w.HANDLE(), w.LPWSTR()
    descriptors, handles = [], []
    try:
        require(open_token(current_process(), 8, ctypes.byref(token)), 'Cannot query current Windows identity')
        length = w.DWORD()
        token_info(token, 1, None, 0, ctypes.byref(length))
        if not length.value:
            raise PrivateStorageError('Cannot determine Windows identity size')
        token_buffer = ctypes.create_string_buffer(length.value)
        require(token_info(token, 1, token_buffer, length, ctypes.byref(length)), 'Cannot read Windows identity')
        user_sid = ctypes.cast(token_buffer, ctypes.POINTER(pointer)).contents
        require(sid_string(user_sid, ctypes.byref(sid_text)), 'Cannot format current Windows SID')
        dacl_values, attribute_values = [], []
        for inheritance in ('', 'OICI'):
            descriptor = pointer()
            require(parse_sd('O:' + sid_text.value + 'D:P(A;' + inheritance + ';FA;;;' + sid_text.value + ')', 1, ctypes.byref(descriptor), None), 'Cannot create private Windows descriptor')
            descriptors.append(descriptor)
            present, defaulted, dacl = w.BOOL(), w.BOOL(), pointer()
            require(get_dacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)), 'Cannot read private Windows descriptor')
            if not present or not dacl:
                raise PrivateStorageError('Private Windows descriptor has no DACL')
            dacl_values.append(dacl)
            attribute_values.append(SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False))
        file_dacl, directory_dacl = dacl_values
        file_attributes, directory_attributes = attribute_values
        for component in list(reversed(path.parents)) + [path]:
            final = component == path
            is_directory = directory if final else True
            created = False
            if is_directory and component != Path(path.anchor):
                created = bool(create_dir(str(component), ctypes.byref(directory_attributes)))
                if not created and ctypes.get_last_error() != 183:
                    require(False, 'Cannot create private Windows directory')
            desired_access = 0x60080 if final or created else 0x80
            attributes = directory_attributes if is_directory else file_attributes
            handle = create_file(str(component), desired_access, 3, ctypes.byref(attributes), 3 if is_directory else 4, 0x02200000, None)
            if handle == pointer(-1).value:
                require(False, 'Cannot open private Windows storage')
            handles.append(handle)
            inspect(handle, is_directory)
            if final or created:
                verify_and_set(handle, is_directory)
        return path
    except (OSError, AttributeError, ValueError) as error:
        if isinstance(error, PrivateStorageError): raise
        raise PrivateStorageError('Cannot verify private Windows storage: ' + str(error)) from error
    finally:
        for handle in reversed(handles): close(handle)
        for descriptor in descriptors: local_free(descriptor)
        if sid_text: local_free(ctypes.cast(sid_text, pointer))
        if token: close(token)


def _open_parent(path):
    """Open each directory without following links, creating private parents."""
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            try:
                os.mkdir(component, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            new_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _secure(path, directory):
    if os.name == 'nt':
        return _windows_secure(path, directory)
    _supported()
    path = _path(path)
    if path == Path(path.anchor):
        raise PrivateStorageError('Refusing to change root directory permissions')
    parent_fd = fd = None
    try:
        parent_fd = _open_parent(path)
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if directory:
            try:
                os.mkdir(path.name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            flags |= os.O_DIRECTORY
            fd = os.open(path.name, flags, dir_fd=parent_fd)
        else:
            flags |= os.O_NONBLOCK
            # On macOS, concurrent relative openat(O_CREAT) calls can return
            # ENOENT to the losing creator despite a valid pinned parent.
            # Exclusive creation gives an unambiguous EEXIST transition; the
            # existing-file open still uses the same parent and O_NOFOLLOW.
            try:
                fd = os.open(path.name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent_fd)
            except FileExistsError:
                fd = os.open(path.name, flags, dir_fd=parent_fd)
        before = os.fstat(fd)
        if before.st_uid != os.geteuid():
            raise PrivateStorageError('Private storage must belong to the current user')
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected_type(before.st_mode) or (not directory and before.st_nlink != 1):
            raise PrivateStorageError('Private storage cannot be a link, special file or shared hard link')
        mode = 0o700 if directory else 0o600
        _clear_macos_acl(fd)
        os.fchmod(fd, mode)
        after = os.fstat(fd)
        current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_IMODE(after.st_mode) != mode or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino):
            raise PrivateStorageError('Private storage permission or identity verification failed')
        return path
    except OSError as error:
        if isinstance(error, PrivateStorageError):
            raise
        raise PrivateStorageError('Unable to secure private storage: ' + str(error)) from error
    finally:
        if fd is not None:
            os.close(fd)
        if parent_fd is not None:
            os.close(parent_fd)


def secure_directory(path):
    """Create/tighten a directory to 0700 or a verified private Windows DACL."""
    return _secure(path, True)


def secure_file(path):
    """Create/tighten a file to 0600 or a private DACL, preserving contents."""
    return _secure(path, False)
