import contextlib
import copy
import functools
import logging
import os
import shutil
import subprocess
from concurrent.futures import ProcessPoolExecutor

logger = logging.getLogger(__name__)


# https://stackoverflow.com/questions/6194499/pushd-through-os-system
@contextlib.contextmanager
def pushd(new_dir: str):
    previous_dir = os.getcwd()
    os.chdir(new_dir)
    try:
        yield
    finally:
        os.chdir(previous_dir)


@contextlib.contextmanager
def override_env(name, value):
    """Override an environment variable temporarily."""
    old = os.environ.get(name)
    try:
        if value is None:
            del os.environ[name]
        else:
            os.environ[name] = value
        yield
    finally:
        if old is None:
            del os.environ[name]
        else:
            os.environ[name] = old


def eval_cmd(cmd: list[str], **kwargs) -> str:
    """run a command capturing stdout

    stderr is printed for debugging
    any kwargs are added to the env
    """
    env = copy.deepcopy(os.environ)
    timeout = kwargs.pop("timeout", None)
    env.update(kwargs)
    c = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        env=env,
        timeout=timeout,
    )
    if c.returncode != 0:
        print(c.stdout.decode("utf-8"), flush=True)
        c.check_returncode()

    return c.stdout.decode("utf-8")


def _all_fnames_except_git(root_dir):
    fnames = set()
    for root, dirs, files in os.walk(root_dir):
        for file in files:
            fnames.add(os.path.join(root, file))
        for dr in dirs:
            if dr in [".", ".."]:
                continue
            fnames.add(os.path.join(root, dr))

    # a trailing / can cause problems in certain functions for
    # file handling since the os can be directed to follow symlinks
    # so we remove them if they occur
    fnames = {fn.rstrip("/") for fn in fnames}

    # remove any entry with ".git"
    fnames = {fn for fn in fnames if ".git" not in fn.split(os.path.sep)}

    return fnames


# the next three routines and some changes to various symlink handling
# in the routines below were generated from claude and reviewed by humans
def _unlink_dest(dest_fname):
    """Remove an existing destination path (file, symlink, or dir) in place.

    Always unlink before writing so content is never copied *through* a symlink
    that happens to sit at the destination.
    """
    if os.path.islink(dest_fname) or os.path.isfile(dest_fname):
        os.remove(dest_fname)
    elif os.path.isdir(dest_fname):
        shutil.rmtree(dest_fname)


def _path_is_within(root_dir, path):
    """Return True if ``path`` is ``root_dir`` or lives underneath it."""
    root_dir = os.path.realpath(root_dir)
    path = os.path.realpath(path)
    return os.path.commonpath([root_dir, path]) == root_dir


def _raise_for_unsafe_symlinks(root_dir, fnames):
    """Reject symlinks that are never legitimate in a feedstock tree.

    In-tree symlinks (e.g. ``recipe/LICENSE -> ../LICENSE``) are allowed and are
    copied *as symlinks* by ``sync_dirs`` -- their targets are never followed for
    reading or writing. But two kinds of link can never be legitimate and are
    refused here so they are neither propagated nor acted upon:

    * links whose target resolves **outside** ``root_dir`` -- following one on the
      read side would copy an arbitrary host file (e.g. ``/proc/self/environ``)
      into the clone, and on the write side would clobber an arbitrary host file
      (e.g. ``~/.gitconfig``);
    * links whose target resolves **into the tree's own ``.git`` directory**
      (e.g. ``recipe/x -> ../.git/config``) -- writing through one is a
      code-execution vector via ``core.fsmonitor``. A plain containment check
      misses these because ``.git`` is inside the root.
    * links whose target is an absolute path -- would point to the absolute path
      on the destination side which is not sensible for the context of syncing
      directory contents
    """
    real_root = os.path.realpath(root_dir)
    for fname in fnames:
        if not os.path.islink(fname):
            continue

        if os.path.isabs(os.readlink(fname)):
            raise RuntimeError(
                f"Directories with symlinks to absolute paths "
                f"cannot be synced! "
                f"root={real_root} symlink={fname} -> {os.readlink(fname)}"
            )

        real_fname = os.path.realpath(fname)
        if not _path_is_within(real_root, real_fname):
            raise RuntimeError(
                f"Directories with out-of-tree symlinks cannot be synced! "
                f"root={real_root} symlink={fname} -> {os.readlink(fname)}"
            )
        rel = os.path.relpath(real_fname, real_root)
        if ".git" in rel.split(os.path.sep) or ".git" in os.readlink(fname).split(
            os.path.sep
        ):
            raise RuntimeError(
                f"Symlinks into the git directory cannot be synced! "
                f"root={real_root} symlink={fname} -> {os.readlink(fname)}"
            )


def sync_dirs(
    source_dir,
    dest_dir,
    ignore_dot_git=True,
    update_git=True,
    sync_stat_metadata=False,
):
    """Sync the contents of source_dir to dest_dir.

    By default, this function ignores `.git` directories and will update the git index
    via `git add` and `git rm`.

    Parameters
    ----------
    source_dir : str
        The source directory
    dest_dir : str
        The destination directory
    ignore_dot_git : bool, optional
        Deprecated: All inputs are ignored and passing any false-y value
        will raise an error.
    update_git : bool, optional
        Update the git index via `git add` and `git rm`, by default True
    sync_stat_metadata : bool, optional
        If True, synchronize the file/directory permissions, access/modification
        times, and flags in addition to the contents. Default is False.

    Raises
    ------
    RuntimeError
        If either directory contains a symlink whose target escapes the tree or
        points into the tree's ``.git`` directory. See
        ``_raise_for_unsafe_symlinks``.
    """
    if not ignore_dot_git:
        raise RuntimeError(
            "The `ignore_dot_git` keyword for the `sync_dirs` function is ignored "
            "due to security issues and the behavior is now always equivalent to "
            "`ignore_dot_git=True`. Please update your code.",
        )

    # a trailing / can cause problems in certain functions for
    # file handling since the os can be directed to follow symlinks
    # so we remove them if they occur
    dest_dir = dest_dir.rstrip("/")
    source_dir = source_dir.rstrip("/")

    os.makedirs(dest_dir, exist_ok=True)

    src_fnames = _all_fnames_except_git(source_dir)
    dest_fnames = _all_fnames_except_git(dest_dir)

    # Refuse to process trees with dangerous symlinks before touching anything.
    # In-tree symlinks are allowed and are handled below without ever being
    # followed for reading or writing.
    _raise_for_unsafe_symlinks(source_dir, src_fnames)
    _raise_for_unsafe_symlinks(dest_dir, dest_fnames)

    # remove files in dest that do not exist in source
    for dest_fname in dest_fnames:
        if not os.path.lexists(dest_fname):
            continue

        rel_fname = os.path.relpath(dest_fname, dest_dir)
        src_fname = os.path.join(source_dir, rel_fname)
        if src_fname not in src_fnames:
            # a symlink is a leaf even when it points at a directory: unlink it,
            # never rmtree through it
            if os.path.isdir(dest_fname) and not os.path.islink(dest_fname):
                shutil.rmtree(dest_fname)
            else:
                os.remove(dest_fname)
                if update_git:
                    subprocess.run(
                        ["git", "rm", "-f", rel_fname],
                        check=True,
                        capture_output=True,
                        cwd=dest_dir,
                    )

    # Sort to process parents first
    for src_fname in sorted(src_fnames):
        rel_fname = os.path.relpath(src_fname, source_dir)
        dest_fname = os.path.join(dest_dir, rel_fname)

        if os.path.islink(src_fname):
            # copy the link itself; do not follow it for reading or writing
            os.makedirs(os.path.dirname(dest_fname), exist_ok=True)
            _unlink_dest(dest_fname)
            os.symlink(os.readlink(src_fname), dest_fname)
            if update_git:
                subprocess.run(
                    ["git", "add", "-f", rel_fname],
                    check=True,
                    capture_output=True,
                    cwd=dest_dir,
                )
        elif os.path.isdir(src_fname):
            # Remove it just in case destination is not a dir
            if os.path.islink(dest_fname) or os.path.isfile(dest_fname):
                _unlink_dest(dest_fname)
            os.makedirs(dest_fname, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dest_fname), exist_ok=True)
            # unlink any existing destination first so we write a fresh regular
            # file and never write *through* a symlink sitting at dest_fname
            _unlink_dest(dest_fname)
            shutil.copyfile(src_fname, dest_fname, follow_symlinks=False)
            if update_git:
                subprocess.run(
                    ["git", "add", "-f", rel_fname],
                    check=True,
                    capture_output=True,
                    cwd=dest_dir,
                )

        if sync_stat_metadata and not os.path.islink(src_fname):
            shutil.copystat(src_fname, dest_fname, follow_symlinks=False)


def _chmod_plus_rw(file_or_dir, skip_on_error=False):
    try:
        # never chmod through a symlink to its (possibly out-of-tree) target
        if os.path.islink(file_or_dir):
            return
        st = os.stat(file_or_dir)
        os.chmod(file_or_dir, st.st_mode | 0o666)
    except Exception as e:
        if not skip_on_error:
            raise e


def _chmod_plus_rwx(file_or_dir, skip_on_error=False):
    try:
        # never chmod through a symlink to its (possibly out-of-tree) target
        if os.path.islink(file_or_dir):
            return
        st = os.stat(file_or_dir)
        os.chmod(file_or_dir, st.st_mode | 0o777)
    except Exception as e:
        if not skip_on_error:
            raise e


def chmod_plus_rwX(file_or_dir, recursive=False, skip_on_error=False):
    """chmod +rwX a file or directory.

    Parameters
    ----------
    file_or_dir : str
        The file or directory to chmod.
    recursive : bool, optional
        Whether to chmod recursively, by default False.
    skip_on_error : bool, optional
        Whether to skip files where chmod fails or to raise. Default is False.
    """
    if os.path.isdir(file_or_dir):
        _chmod_plus_rwx(file_or_dir, skip_on_error=skip_on_error)
        if recursive:
            for root, dirs, files in os.walk(file_or_dir):
                for d in dirs:
                    _chmod_plus_rwx(os.path.join(root, d), skip_on_error=skip_on_error)
                for f in files:
                    _chmod_plus_rw(os.path.join(root, f), skip_on_error=skip_on_error)
    else:
        _chmod_plus_rw(file_or_dir, skip_on_error=skip_on_error)


def get_user_execute_permissions(path):
    """Get the user execute permissions of directory `path` and all of its contents.

    Parameters
    ----------
    path : str
        The path to the directory.

    Returns
    -------
    dict
        A dictionary mapping file paths to True if the user has execute permission or False otherwise.
    """
    fnames = _all_fnames_except_git(path)
    perms = {}
    for fname in sorted(fnames):
        # do not follow symlinks to their targets
        if os.path.islink(fname):
            continue

        perm = os.stat(fname).st_mode
        has_user_exe = os.stat(fname).st_mode & 0o100
        key = os.path.relpath(fname, path)
        logger.debug("got permissions of %s as %#o", key, perm)
        perms[key] = has_user_exe
    return perms


def reset_permissions_with_user_execute(path, perms):
    """Set the execute permissions of a directory `path` and all of its contents
    using the default umask and whether or not exec bits should be set.

    This function is meant to mimic how git sets permissions for files and directories.

    Parameters
    ----------
    path : str
        The path to the directory.
    perms : dict
        A dictionary mapping file paths to True if the user has execute permission or False otherwise.
    """
    fnames = sorted(_all_fnames_except_git(path))
    for fname in fnames:
        # never chmod through a symlink to its (possibly out-of-tree) target
        if os.path.islink(fname):
            continue

        if os.path.exists(fname):
            key = os.path.relpath(fname, path)
            has_exec = perms.get(key, False)

            if os.path.isdir(fname) or has_exec:
                new_perm = get_dir_or_exec_default_permissions()
            else:
                new_perm = get_file_default_permissions()

            logger.debug(
                "setting permissions of %s to %#o from %#o",
                key,
                new_perm,
                os.stat(fname).st_mode,
            )
            os.chmod(fname, new_perm)


def _current_umask():
    tmp = os.umask(0o666)
    os.umask(tmp)
    return tmp


@functools.lru_cache(maxsize=1)
def get_umask():
    """Get the current umask."""
    # done in a separate process for safety
    with ProcessPoolExecutor(max_workers=1) as pool:
        return pool.submit(_current_umask).result()


@functools.lru_cache(maxsize=1)
def get_dir_or_exec_default_permissions():
    """Get the default permissions for directories or executables."""
    return 0o777 ^ get_umask()


@functools.lru_cache(maxsize=1)
def get_file_default_permissions():
    """Get the default permissions for files."""
    return 0o666 ^ get_umask()
